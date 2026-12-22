from __future__ import annotations

import html
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import requests

from .media import PreparedAttachment, PreparedImage, PreparedPostMedia
from .parser import AttachmentItem, ImageGroupBlock, ParsedPost, TextBlock

log = logging.getLogger(__name__)

TG_MAX_TEXT = 4096
TG_MAX_CAPTION = 1024
TG_MAX_ALBUM = 10


def _fmt_size(size_bytes: int | None, fallback_text: str = "") -> str:
    if size_bytes and size_bytes > 0:
        mb = size_bytes / (1024 * 1024)
        if mb >= 1:
            return f"{mb:.1f} MB"
        return f"{size_bytes / 1024:.0f} KB"
    return fallback_text or "未知大小"


def split_text_chunks(text: str, limit: int = TG_MAX_TEXT) -> list[str]:
    """Split long plain text cleanly at paragraph / line boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return [c for c in chunks if c]


def format_author_hashtag(author: str) -> str:
    """Turn an author name into a valid clickable Telegram #hashtag (e.g. 'alice' -> '#alice')."""
    cleaned = re.sub(r"[^\w]+", "_", author.strip(), flags=re.UNICODE).strip("_")
    return f"#{cleaned}" if cleaned else ""


def build_header_html(post: ParsedPost) -> str:
    lines = [f"<b>{html.escape(post.title)}</b>"]
    meta_parts: list[str] = []
    if post.author:
        tag = format_author_hashtag(post.author) or post.author
        meta_parts.append(f"👤 {html.escape(tag)}")
    if post.category:
        meta_parts.append(f"🏷 {html.escape(post.category)}")
    if post.published_at:
        meta_parts.append(f"🕒 {html.escape(post.published_at)}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    lines.append(f'🔗 <a href="{html.escape(post.url, quote=True)}">查看原帖 (#{post.tid})</a>')
    return "\n".join(lines)


def build_catalog_card(
    post: ParsedPost,
    jump_url: str | None,
) -> tuple[str, dict[str, Any]]:
    """
    Build the single clean catalog message for General topic with author #hashtag
    and inline keyboard buttons linking to the full archived post + original thread.
    """
    lines = [f"<b>{html.escape(post.title)}</b>"]
    meta_parts: list[str] = []
    if post.author:
        tag = format_author_hashtag(post.author) or post.author
        meta_parts.append(f"👤 {html.escape(tag)}")
    if post.published_at:
        meta_parts.append(f"🕒 {html.escape(post.published_at)}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    img_count = sum(len(b.urls) for b in post.blocks if isinstance(b, ImageGroupBlock))
    all_atts = [b for b in post.blocks if isinstance(b, AttachmentItem)] + post.attachments
    vid_count = sum(1 for a in all_atts if a.is_video)
    other_att_count = len(all_atts) - vid_count

    media_parts: list[str] = []
    if img_count:
        media_parts.append(f"{img_count}图")
    if vid_count:
        media_parts.append(f"{vid_count}视频")
    if other_att_count:
        media_parts.append(f"{other_att_count}附件")
    read_label = f"📖 阅读全文 ({' '.join(media_parts)})" if media_parts else "📖 阅读全文"

    row: list[dict[str, str]] = []
    if jump_url:
        row.append({"text": read_label, "url": jump_url})
    row.append({"text": "🔗 查看原帖", "url": post.url})

    reply_markup = {"inline_keyboard": [row]}
    return "\n".join(lines), reply_markup


class TelegramSender:
    """Sends parsed posts to a Telegram private channel or Topics supergroup."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        topic_mode: bool = False,
        archive_topic_id: int | None = None,
        archive_topic_name: str = "📦 正文存档",
        index_topic_id: int | None = None,
        delay: float = 2.0,
        proxy: str | None = None,
    ) -> None:
        self.api_base = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = str(chat_id)
        self.topic_mode = topic_mode
        self.archive_topic_id = archive_topic_id
        self.archive_topic_name = archive_topic_name
        self.index_topic_id = index_topic_id
        self.delay = delay
        self._active_thread_id: int | None = None
        self._first_sent_msg_id: int | None = None
        self.session = requests.Session()
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}

    def ensure_archive_topic(self) -> int:
        """Return the single fixed archive topic ID, creating it once if not yet recorded."""
        if self.archive_topic_id is not None:
            return self.archive_topic_id
        name = " ".join(self.archive_topic_name.split())[:128] or "📦 正文存档"
        body = self._call("createForumTopic", {"name": name})
        thread_id = int(body["result"]["message_thread_id"])
        self.archive_topic_id = thread_id
        log.info("Created single fixed archive topic.")
        return thread_id

    def build_message_link(self, thread_id: int | None, msg_id: int) -> str | None:
        """Build Telegram internal deep link https://t.me/c/<internal_id>/<thread_id>/<msg_id>."""
        cid = self.chat_id.strip()
        if cid.startswith("-100") and cid[4:].isdigit():
            internal_id = cid[4:]
            if thread_id:
                return f"https://t.me/c/{internal_id}/{thread_id}/{msg_id}"
            return f"https://t.me/c/{internal_id}/{msg_id}"
        return None

    def _call(
        self,
        method: str,
        data: dict[str, Any],
        files: dict[str, Any] | None = None,
        retries: int = 5,
    ) -> dict[str, Any]:
        url = f"{self.api_base}/{method}"
        payload: dict[str, Any] = {"chat_id": self.chat_id, **data}
        if self._active_thread_id is not None and method != "createForumTopic":
            payload.setdefault("message_thread_id", self._active_thread_id)
        last_err = ""

        for attempt in range(1, retries + 1):
            # Rewind file handles on retry
            if files:
                for val in files.values():
                    if isinstance(val, tuple) and hasattr(val[1], "seek"):
                        val[1].seek(0)
                    elif hasattr(val, "seek"):
                        val.seek(0)
            try:
                resp = self.session.post(url, data=payload, files=files, timeout=180)
                body = resp.json() if resp.content else {}
                if resp.status_code == 200 and body.get("ok"):
                    if self._first_sent_msg_id is None and method in (
                        "sendMessage",
                        "sendPhoto",
                        "sendAnimation",
                        "sendMediaGroup",
                        "sendVideo",
                        "sendDocument",
                    ):
                        res = body.get("result")
                        if isinstance(res, list) and res and isinstance(res[0], dict):
                            mid = res[0].get("message_id")
                            if mid is not None:
                                self._first_sent_msg_id = int(mid)
                        elif isinstance(res, dict):
                            mid = res.get("message_id")
                            if mid is not None:
                                self._first_sent_msg_id = int(mid)
                    if self.delay > 0:
                        time.sleep(self.delay)
                    return body

                if resp.status_code == 429:
                    retry_after = int(body.get("parameters", {}).get("retry_after", 10))
                    log.warning("Telegram 429 rate limited on %s; sleeping %ds", method, retry_after + 1)
                    time.sleep(retry_after + 1)
                    continue

                desc = body.get("description", resp.text[:200])
                last_err = f"HTTP {resp.status_code}: {desc}"
                if resp.status_code >= 500 and attempt < retries:
                    time.sleep(3 * attempt)
                    continue
                raise RuntimeError(f"Telegram API {method} failed: {last_err}")
            except requests.RequestException as exc:
                last_err = str(exc)
                log.warning("Telegram %s network error (attempt %d/%d): %s", method, attempt, retries, exc)
                if attempt < retries:
                    time.sleep(3 * attempt)

        raise RuntimeError(f"Telegram API {method} exhausted retries: {last_err}")

    def send_text_html(self, html_text: str, disable_preview: bool = True) -> None:
        self._call(
            "sendMessage",
            {
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true" if disable_preview else "false",
            },
        )

    def send_plain_text(self, text: str, prefix_html: str = "") -> None:
        """Send plain text (safely HTML-escaped), splitting at 4096 chars if needed."""
        max_plain = TG_MAX_TEXT - len(prefix_html) - (2 if prefix_html else 0)
        if max_plain < 500 and prefix_html:
            self.send_text_html(prefix_html)
            prefix_html = ""
            max_plain = TG_MAX_TEXT

        # Conservative split accounting for HTML entity expansion (&, <, >)
        chunks = split_text_chunks(text, limit=min(max_plain, 3500))
        for idx, chunk in enumerate(chunks):
            escaped = html.escape(chunk)
            msg = f"{prefix_html}\n\n{escaped}" if (idx == 0 and prefix_html) else escaped
            if len(msg) > TG_MAX_TEXT:
                # Hard fallback split if heavy HTML escaping expanded length past 4096
                for sub in split_text_chunks(chunk, limit=2000):
                    self.send_text_html(html.escape(sub))
            else:
                self.send_text_html(msg)

    def send_animation_file(
        self,
        path: Path,
        filename: str,
        caption_html: str | None = None,
        caption_above: bool = True,
    ) -> None:
        data: dict[str, Any] = {}
        if caption_html:
            data["caption"] = caption_html
            data["parse_mode"] = "HTML"
            if caption_above:
                data["show_caption_above_media"] = "true"
        try:
            with path.open("rb") as fh:
                self._call("sendAnimation", data, files={"animation": (filename, fh)})
        except RuntimeError as exc:
            if "show_caption_above_media" in str(exc) and "show_caption_above_media" in data:
                data.pop("show_caption_above_media", None)
                with path.open("rb") as fh:
                    self._call("sendAnimation", data, files={"animation": (filename, fh)})
            else:
                log.warning("sendAnimation failed (%s), falling back to sendDocument for %s", exc, filename)
                self._send_document_file(path, filename, caption_html=caption_html)

    def send_single_image(
        self,
        img: PreparedImage,
        caption_html: str | None = None,
        caption_above: bool = True,
    ) -> None:
        if img.send_as_animation:
            self.send_animation_file(img.path, img.path.name, caption_html=caption_html, caption_above=caption_above)
            return
        if img.send_as_document:
            self._send_document_file(img.path, img.path.name, caption_html=caption_html)
            return

        data: dict[str, Any] = {}
        if caption_html:
            data["caption"] = caption_html
            data["parse_mode"] = "HTML"
            if caption_above:
                data["show_caption_above_media"] = "true"

        try:
            with img.path.open("rb") as fh:
                self._call("sendPhoto", data, files={"photo": (img.path.name, fh)})
        except RuntimeError as exc:
            # Fallback: retry without show_caption_above_media or as document if dimensions rejected
            if "show_caption_above_media" in str(exc) and "show_caption_above_media" in data:
                data.pop("show_caption_above_media", None)
                with img.path.open("rb") as fh:
                    self._call("sendPhoto", data, files={"photo": (img.path.name, fh)})
            else:
                log.warning("sendPhoto failed (%s), falling back to sendDocument for %s", exc, img.path.name)
                self._send_document_file(img.path, img.path.name, caption_html=caption_html)

    def send_image_group(
        self,
        images: list[PreparedImage],
        caption_html: str | None = None,
        caption_above: bool = True,
    ) -> None:
        if not images:
            if caption_html:
                self.send_text_html(caption_html)
            return

        # Partition into consecutive runs preserving exact original order:
        # Telegram sendMediaGroup only supports static photos/videos, NOT animated GIFs.
        runs: list[tuple[str, list[PreparedImage]]] = []
        for img in images:
            kind = "anim" if img.send_as_animation else ("doc" if img.send_as_document else "photo")
            if runs and runs[-1][0] == kind and kind == "photo":
                runs[-1][1].append(img)
            else:
                runs.append((kind, [img]))

        remaining_caption = caption_html
        for kind, items in runs:
            if kind == "photo":
                for batch_idx in range(0, len(items), TG_MAX_ALBUM):
                    batch = items[batch_idx : batch_idx + TG_MAX_ALBUM]
                    batch_caption = remaining_caption
                    remaining_caption = None
                    if len(batch) == 1:
                        self.send_single_image(batch[0], caption_html=batch_caption, caption_above=caption_above)
                    else:
                        self._send_photo_album(batch, caption_html=batch_caption, caption_above=caption_above)
            elif kind == "anim":
                self.send_animation_file(
                    items[0].path,
                    items[0].path.name,
                    caption_html=remaining_caption,
                    caption_above=caption_above,
                )
                remaining_caption = None
            else:
                # Document fallback (e.g. extreme long screenshot)
                if remaining_caption:
                    self.send_text_html(remaining_caption)
                    remaining_caption = None
                self._send_document_file(items[0].path, items[0].path.name)

    def _send_photo_album(
        self,
        batch: list[PreparedImage],
        caption_html: str | None = None,
        caption_above: bool = True,
    ) -> None:
        handles = []
        try:
            media: list[dict[str, Any]] = []
            files: dict[str, Any] = {}
            for idx, img in enumerate(batch):
                attach_key = f"photo_{idx}"
                fh = img.path.open("rb")
                handles.append(fh)
                files[attach_key] = (img.path.name, fh)
                entry: dict[str, Any] = {"type": "photo", "media": f"attach://{attach_key}"}
                if caption_html and caption_above:
                    entry["show_caption_above_media"] = True
                if idx == 0 and caption_html:
                    entry["caption"] = caption_html
                    entry["parse_mode"] = "HTML"
                media.append(entry)

            try:
                self._call("sendMediaGroup", {"media": json.dumps(media, ensure_ascii=False)}, files=files)
            except RuntimeError as exc:
                log.warning("sendMediaGroup failed (%s); falling back to individual sends", exc)
                for idx, img in enumerate(batch):
                    self.send_single_image(
                        img,
                        caption_html=caption_html if idx == 0 else None,
                        caption_above=caption_above,
                    )
        finally:
            for fh in handles:
                try:
                    fh.close()
                except Exception:
                    pass

    def send_video_file(
        self,
        path: Path,
        filename: str,
        caption_html: str | None = None,
        caption_above: bool = True,
    ) -> None:
        data: dict[str, Any] = {"supports_streaming": "true"}
        if caption_html:
            data["caption"] = caption_html
            data["parse_mode"] = "HTML"
            if caption_above:
                data["show_caption_above_media"] = "true"
        try:
            with path.open("rb") as fh:
                self._call("sendVideo", data, files={"video": (filename, fh)})
        except RuntimeError as exc:
            log.warning("sendVideo failed (%s), falling back to sendDocument for %s", exc, filename)
            self._send_document_file(path, filename, caption_html=caption_html)

    def _send_document_file(
        self,
        path: Path,
        filename: str,
        caption_html: str | None = None,
    ) -> None:
        data: dict[str, Any] = {}
        if caption_html:
            data["caption"] = caption_html
            data["parse_mode"] = "HTML"
        with path.open("rb") as fh:
            self._call("sendDocument", data, files={"document": (filename, fh)})

    def send_attachment_result(
        self,
        att_res: PreparedAttachment,
        post_url: str,
        caption_html: str | None = None,
    ) -> None:
        if att_res.ok and att_res.path:
            file_caption = caption_html or f"📎 <code>{html.escape(att_res.filename)}</code> ({_fmt_size(att_res.size_bytes)})"
            if att_res.item.is_video or att_res.filename.lower().endswith((".mp4", ".mov", ".m4v")):
                self.send_video_file(att_res.path, att_res.filename, caption_html=file_caption, caption_above=True)
            else:
                self._send_document_file(att_res.path, att_res.filename, caption_html=file_caption)
            return

        # Large attachment (>50MB) or failed download -> send notice with original post link
        if caption_html:
            self.send_text_html(caption_html)

        size_str = _fmt_size(att_res.size_bytes or att_res.item.size_bytes, att_res.item.size_text)
        if att_res.skipped_too_large:
            notice = (
                f"📦 <b>超大附件已跳过（&gt;50 MB）</b>\n"
                f"文件：<code>{html.escape(att_res.filename)}</code>（{html.escape(size_str)}）\n"
                f'🔗 <a href="{html.escape(post_url, quote=True)}">前往原帖下载</a>'
            )
        else:
            notice = (
                f"⚠️ <b>附件暂无法直接下载</b>\n"
                f"文件：<code>{html.escape(att_res.filename)}</code>\n"
                f"原因：{html.escape(att_res.error[:120])}\n"
                f'🔗 <a href="{html.escape(post_url, quote=True)}">前往原帖查看</a>'
            )
        self.send_text_html(notice)

    def send_catalog_card(
        self,
        post: ParsedPost,
        archive_thread_id: int | None,
        first_msg_id: int | None,
    ) -> None:
        jump_url = (
            self.build_message_link(archive_thread_id, first_msg_id)
            if first_msg_id is not None
            else None
        )
        text_html, reply_markup = build_catalog_card(post, jump_url)
        prev_thread = self._active_thread_id
        self._active_thread_id = self.index_topic_id
        try:
            self._call(
                "sendMessage",
                {
                    "text": text_html,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                    "reply_markup": json.dumps(reply_markup, ensure_ascii=False),
                },
            )
        finally:
            self._active_thread_id = prev_thread

    def send_post(
        self,
        post: ParsedPost,
        prepared: PreparedPostMedia,
    ) -> int | None:
        """
        Forward a full post from pre-downloaded local media in exact interleaved order.
        When topic_mode is enabled:
          1. Sends full interleaved content into ONE fixed archive topic (creating it once if needed).
          2. Sends 1 ultra-clean catalog card with inline jump button into General (or index_topic_id).
        Returns the archive topic ID if topic_mode is enabled.
        """
        if not self.topic_mode:
            self._send_post_body(post, prepared)
            return None

        archive_tid = self.ensure_archive_topic()
        self._active_thread_id = archive_tid
        self._first_sent_msg_id = None
        try:
            self._send_post_body(post, prepared)
            first_msg_id = self._first_sent_msg_id
        finally:
            self._active_thread_id = None
            self._first_sent_msg_id = None

        self.send_catalog_card(post, archive_tid, first_msg_id)
        return archive_tid

    def _send_post_body(
        self,
        post: ParsedPost,
        prepared: PreparedPostMedia,
    ) -> None:
        header_html = build_header_html(post)
        header_sent = False

        blocks = post.blocks
        i = 0
        while i < len(blocks):
            blk = blocks[i]

            if isinstance(blk, TextBlock):
                prefix = header_html if not header_sent else ""
                candidate_html = (
                    f"{prefix}\n\n{html.escape(blk.text)}" if prefix else html.escape(blk.text)
                )
                next_blk = blocks[i + 1] if (i + 1) < len(blocks) else None

                # If followed immediately by an ImageGroupBlock and fits in Telegram's 1024-char caption,
                # pair them into a single bubble with caption displayed ABOVE the media!
                if isinstance(next_blk, ImageGroupBlock) and len(candidate_html) <= TG_MAX_CAPTION:
                    prepared_imgs = prepared.image_groups.get(i + 1, [])
                    self.send_image_group(prepared_imgs, caption_html=candidate_html, caption_above=True)
                    header_sent = True
                    i += 2
                    continue

                # If followed immediately by an inline video and fits in caption
                if isinstance(next_blk, AttachmentItem) and len(candidate_html) <= TG_MAX_CAPTION:
                    att_res = prepared.inline_attachments[i + 1]
                    self.send_attachment_result(att_res, post.url, caption_html=candidate_html)
                    header_sent = True
                    i += 2
                    continue

                # Otherwise send text standalone (automatically splits if >4096)
                self.send_plain_text(blk.text, prefix_html=prefix)
                header_sent = True
                i += 1
                continue

            if isinstance(blk, ImageGroupBlock):
                caption = header_html if not header_sent else None
                prepared_imgs = prepared.image_groups.get(i, [])
                self.send_image_group(prepared_imgs, caption_html=caption, caption_above=True)
                header_sent = True
                i += 1
                continue

            if isinstance(blk, AttachmentItem):
                caption = header_html if not header_sent else None
                att_res = prepared.inline_attachments[i]
                self.send_attachment_result(att_res, post.url, caption_html=caption)
                header_sent = True
                i += 1
                continue

            i += 1

        if not header_sent:
            self.send_text_html(header_html)

        # Send bottom attachment cards (outside #read_tpc)
        for att_res in prepared.card_attachments:
            self.send_attachment_result(att_res, post.url)
