from __future__ import annotations

import html
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Union

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

SKIP_IMG_SUBSTRINGS = (
    "thumb-ing.gif",
    "images/post/smile/",
    "images/wind/",
    "images/back.gif",
    "images/notice",
)

BLOCK_TAGS = {
    "p",
    "div",
    "li",
    "tr",
    "blockquote",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "pre",
    "section",
    "article",
}


@dataclass
class ThreadSummary:
    tid: int
    title: str
    url: str
    pub_date: str = ""


@dataclass
class TextBlock:
    text: str


@dataclass
class ImageGroupBlock:
    urls: list[str]


@dataclass
class AttachmentItem:
    aid: str | None
    download_url: str
    filename: str
    size_bytes: int | None = None
    size_text: str = ""
    is_video: bool = False
    is_inline: bool = False


ContentBlock = Union[TextBlock, ImageGroupBlock, AttachmentItem]


@dataclass
class ParsedPost:
    tid: int
    url: str
    title: str
    author: str = ""
    category: str = ""
    published_at: str = ""
    edit_notice: str = ""
    blocks: list[ContentBlock] = field(default_factory=list)
    attachments: list[AttachmentItem] = field(default_factory=list)


def parse_size_to_bytes(text: str) -> int | None:
    """Parse PHPWind size text like '大小：1993 K' or '12.5 MB' into bytes."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(B|K|KB|M|MB|G|GB)\b", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).upper()
    multipliers = {
        "B": 1,
        "K": 1024,
        "KB": 1024,
        "M": 1024 * 1024,
        "MB": 1024 * 1024,
        "G": 1024 * 1024 * 1024,
        "GB": 1024 * 1024 * 1024,
    }
    return int(val * multipliers[unit])


def _extract_tid(url_or_text: str) -> int | None:
    m = re.search(r"tid=(\d+)", url_or_text)
    return int(m.group(1)) if m else None


def parse_rss(xml_text: str, base_url: str) -> list[ThreadSummary]:
    """Parse PHPWind rss.php?fid=XX output into ThreadSummary objects."""
    results: list[ThreadSummary] = []
    seen: set[int] = set()

    # Try standard XML parser first (sanitizing stray bare ampersands)
    sanitized = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", xml_text)
    try:
        root = ET.fromstring(sanitized.strip())
        for item in root.findall(".//item"):
            link = (item.findtext("link") or "").strip()
            guid = (item.findtext("guid") or "").strip()
            title = html.unescape((item.findtext("title") or "").strip())
            pub_date = (item.findtext("pubDate") or "").strip()
            tid = _extract_tid(link) or _extract_tid(guid)
            if tid and tid not in seen:
                seen.add(tid)
                full_url = urllib.parse.urljoin(base_url, link or f"read.php?tid={tid}")
                results.append(ThreadSummary(tid=tid, title=title, url=full_url, pub_date=pub_date))
        if results:
            return results
    except ET.ParseError:
        pass

    # Fallback: BeautifulSoup XML/HTML tolerant parse
    soup = BeautifulSoup(xml_text, "html.parser")
    for item in soup.find_all("item"):
        link_tag = item.find("link")
        link = link_tag.get_text(strip=True) if link_tag else ""
        if not link and link_tag and link_tag.next_sibling:
            link = str(link_tag.next_sibling).strip()
        title_tag = item.find("title")
        title = title_tag.get_text(strip=True) if title_tag else ""
        pub_tag = item.find("pubdate")
        pub_date = pub_tag.get_text(strip=True) if pub_tag else ""
        tid = _extract_tid(link) or _extract_tid(str(item))
        if tid and tid not in seen:
            seen.add(tid)
            results.append(
                ThreadSummary(
                    tid=tid,
                    title=title,
                    url=urllib.parse.urljoin(base_url, f"read.php?tid={tid}"),
                    pub_date=pub_date,
                )
            )
    return results


def parse_thread_list(html_text: str, base_url: str) -> list[ThreadSummary]:
    """Fallback parser for PHPWind thread.php?fid=XX (skips pinned/sticky topics)."""
    soup = BeautifulSoup(html_text, "html.parser")
    results: list[ThreadSummary] = []
    seen: set[int] = set()

    tbody = soup.find("tbody", id="threadlist") or soup
    rows = tbody.find_all("tr")

    # PHPWind separates pinned posts and normal posts with a row containing '普通主题'
    has_normal_divider = any("普通主题" in r.get_text() for r in rows)
    in_normal_section = not has_normal_divider

    for tr in rows:
        row_text = tr.get_text(" ", strip=True)
        if "普通主题" in row_text:
            in_normal_section = True
            continue
        if not in_normal_section:
            continue
        # Skip notice / pinned indicators even when divider isn't present
        if any(k in row_text for k in ("置顶", "公告")):
            if tr.find("img", src=re.compile(r"headtopic|top", re.I)):
                continue

        link = tr.find("a", href=re.compile(r"read\.php\?tid=\d+"))
        if not link:
            continue
        href = link.get("href", "")
        tid = _extract_tid(href)
        title = link.get_text(strip=True)
        if not tid or not title or tid in seen:
            continue
        seen.add(tid)
        results.append(
            ThreadSummary(
                tid=tid,
                title=title,
                url=urllib.parse.urljoin(base_url, f"read.php?tid={tid}"),
            )
        )
    return results


def _normalize_text(raw: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = [line.strip() for line in text.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_valid_content_image(url: str) -> bool:
    low = url.lower().strip()
    if not low or low.startswith("data:") or low.startswith("javascript:"):
        return False
    return not any(skip in low for skip in SKIP_IMG_SUBSTRINGS)


def _guess_is_video(filename: str) -> bool:
    low = filename.lower()
    return low.endswith((".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"))


def _harvest_page_sign(container: Tag) -> tuple[str, str] | None:
    """Extract fresh (time, sign) pair from any job.php?action=download link in the OP block."""
    for a in container.find_all("a", href=True):
        href = str(a["href"])
        if "job.php" in href and "action=download" in href:
            parsed = urllib.parse.urlparse(href)
            qs = urllib.parse.parse_qs(parsed.query)
            ts = (qs.get("time") or [""])[0]
            sign = (qs.get("sign") or [""])[0]
            if ts and sign:
                return ts, sign
    return None


def _parse_attach_cards(op_container: Tag, base_url: str) -> list[AttachmentItem]:
    items: list[AttachmentItem] = []
    seen_aids: set[str] = set()

    for card in op_container.select("div.attach-card"):
        link = card.select_one("a.attach-name-link[href]")
        if not link:
            continue
        href = str(link["href"]).strip()
        full_url = urllib.parse.urljoin(base_url, href)
        aid = None
        card_id = str(card.get("id", ""))
        m_id = re.search(r"att_(\d+)", card_id)
        if m_id:
            aid = m_id.group(1)
        else:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            aid = (qs.get("aid") or [None])[0]

        if aid and aid in seen_aids:
            continue
        if aid:
            seen_aids.add(aid)

        filename = link.get_text(strip=True) or (f"att_{aid}" if aid else "attachment")
        meta = card.select_one("div.attach-meta")
        size_text = ""
        size_bytes = None
        if meta:
            for span in meta.find_all("span"):
                t = span.get_text(strip=True)
                if "大小" in t:
                    size_text = t
                    size_bytes = parse_size_to_bytes(t)
                    break

        items.append(
            AttachmentItem(
                aid=aid,
                download_url=full_url,
                filename=filename,
                size_bytes=size_bytes,
                size_text=size_text,
                is_video=_guess_is_video(filename),
                is_inline=False,
            )
        )
    return items


def parse_post(html_text: str, tid: int, base_url: str) -> ParsedPost:
    """Parse OP (楼主) metadata, interleaved text/image/inline-video blocks, and attachments."""
    soup = BeautifulSoup(html_text, "html.parser")
    post_url = urllib.parse.urljoin(base_url, f"read.php?tid={tid}")

    read_tpc = soup.find(id="read_tpc")
    if not read_tpc:
        raise ValueError(f"Could not locate #read_tpc in post tid={tid}")

    # Enclosing OP floor container (<div class="t5"> ... </div>)
    op_container = read_tpc.find_parent("div", class_="t5") or soup

    # Metadata
    title_el = soup.find("h1", id="subject_tpc")
    if title_el:
        title = title_el.get_text(strip=True)
    elif soup.title:
        title = soup.title.get_text(strip=True).split(" - ")[0].strip()
    else:
        title = f"帖子 #{tid}"

    author = ""
    author_el = op_container.select_one("td.r_two b.fl.black a")
    if author_el:
        author = author_el.get_text(strip=True)

    category = ""
    td_tpc = op_container.find(id="td_tpc") or op_container
    cat_el = td_tpc.select_one("div.fr.blockquote a")
    if cat_el:
        category = cat_el.get_text(strip=True)

    published_at = ""
    time_el = td_tpc.select_one("div.tiptop span.fl.gray")
    if time_el:
        published_at = str(time_el.get("title") or time_el.get_text(strip=True)).strip()

    edit_notice = ""
    alert_el = read_tpc.find(id="alert_tpc")
    if alert_el:
        edit_notice = alert_el.get_text(strip=True)

    # Parse bottom attachment cards & harvest fresh (time, sign)
    card_attachments = _parse_attach_cards(op_container, base_url)
    page_sign_pair = _harvest_page_sign(op_container)

    # Clean noise inside #read_tpc before walking DOM
    for noise in read_tpc.select("div.pw_notice_bar, div#alert_tpc, script, style"):
        noise.decompose()

    # Walk #read_tpc in exact document order -> raw stream of ("text", str) | ("img", url) | ("video", AttachmentItem)
    raw_items: list[tuple[str, object]] = []
    text_buf: list[str] = []
    inline_aids: set[str] = set()

    def flush_text() -> None:
        if not text_buf:
            return
        cleaned = _normalize_text("".join(text_buf))
        text_buf.clear()
        if cleaned:
            raw_items.append(("text", cleaned))

    def walk(node: Tag | NavigableString) -> None:
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            text_buf.append(str(node))
            return
        if not isinstance(node, Tag):
            return

        name = node.name.lower()
        if name in ("script", "style", "noscript"):
            return

        if name == "br":
            text_buf.append("\n")
            return

        if name == "img":
            img_url = str(node.get("data-original") or node.get("src") or "").strip()
            if _is_valid_content_image(img_url):
                flush_text()
                raw_items.append(("img", urllib.parse.urljoin(base_url, img_url)))
            return

        if name == "video":
            flush_text()
            aid = None
            parent_op = node.find_parent("ignore_js_op")
            if parent_op and parent_op.get("id"):
                m = re.search(r"att_(\d+)", str(parent_op["id"]))
                if m:
                    aid = m.group(1)

            source_el = node.find("source")
            src = str(source_el.get("src") if source_el else node.get("src") or "").strip()

            download_url = ""
            if aid:
                inline_aids.add(aid)
                if page_sign_pair:
                    ts, sign = page_sign_pair
                else:
                    ts = sign = str(int(time.time()))
                download_url = urllib.parse.urljoin(
                    base_url, f"job.php?action=download&aid={aid}&time={ts}&sign={sign}"
                )
            elif src and not re.search(r"//(?:127\.|10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)", src):
                download_url = urllib.parse.urljoin(base_url, src)

            if download_url:
                fname = f"video_{aid}.mp4" if aid else Path_name_from_url(src, "video.mp4")
                raw_items.append(
                    (
                        "video",
                        AttachmentItem(
                            aid=aid,
                            download_url=download_url,
                            filename=fname,
                            is_video=True,
                            is_inline=True,
                        ),
                    )
                )
            return

        if name == "a":
            href = str(node.get("href") or "").strip()
            # If the link wraps an image/video, just descend into children
            if node.find(["img", "video"]):
                for child in node.children:
                    walk(child)
                return
            link_text = node.get_text(strip=True)
            if link_text and href and not href.lower().startswith("javascript:"):
                full_href = urllib.parse.urljoin(base_url, href)
                if link_text == full_href or link_text == href:
                    text_buf.append(full_href)
                else:
                    text_buf.append(f"{link_text} ({full_href})")
            elif link_text:
                text_buf.append(link_text)
            return

        is_block = name in BLOCK_TAGS
        if is_block:
            text_buf.append("\n")
        for child in node.children:
            walk(child)
        if is_block:
            text_buf.append("\n")

    for child in read_tpc.children:
        walk(child)
    flush_text()

    # Coalesce adjacent text blocks and adjacent image blocks while preserving exact interleaving
    blocks: list[ContentBlock] = []
    for kind, payload in raw_items:
        if kind == "text":
            txt = str(payload)
            if blocks and isinstance(blocks[-1], TextBlock):
                blocks[-1].text = f"{blocks[-1].text}\n\n{txt}"
            else:
                blocks.append(TextBlock(text=txt))
        elif kind == "img":
            url = str(payload)
            if blocks and isinstance(blocks[-1], ImageGroupBlock):
                if url not in blocks[-1].urls:
                    blocks[-1].urls.append(url)
            else:
                blocks.append(ImageGroupBlock(urls=[url]))
        elif kind == "video":
            assert isinstance(payload, AttachmentItem)
            blocks.append(payload)

    # Deduplicate bottom card attachments against inline video aids
    remaining_attachments = [
        att for att in card_attachments if not (att.aid and att.aid in inline_aids)
    ]

    return ParsedPost(
        tid=tid,
        url=post_url,
        title=title,
        author=author,
        category=category,
        published_at=published_at,
        edit_notice=edit_notice,
        blocks=blocks,
        attachments=remaining_attachments,
    )


def Path_name_from_url(url: str, default: str) -> str:
    parsed = urllib.parse.urlparse(url)
    name = parsed.path.rsplit("/", 1)[-1].strip()
    return name or default
