from __future__ import annotations

import logging
import mimetypes
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from .http_client import DownloadResult, ForumHttpClient
from .parser import AttachmentItem, ImageGroupBlock, ParsedPost

log = logging.getLogger(__name__)

TG_MAX_PHOTO_BYTES = int(9.5 * 1024 * 1024)  # Telegram sendPhoto limit is 10 MB
TG_MAX_ANIMATION_BYTES = int(49.0 * 1024 * 1024)  # Telegram sendAnimation limit is 50 MB
TG_MAX_DIM_SUM = 9800  # Telegram requires width + height <= 10000
TG_MAX_ASPECT_RATIO = 10.0  # Extreme tall screenshots look bad or fail as photos -> sendDocument


@dataclass
class PreparedImage:
    path: Path
    send_as_document: bool = False
    send_as_animation: bool = False
    source_url: str = ""


@dataclass
class PreparedAttachment:
    ok: bool
    item: AttachmentItem
    path: Path | None = None
    filename: str = ""
    size_bytes: int = 0
    skipped_too_large: bool = False
    error: str = ""


def _safe_filename(name: str, fallback: str = "file.bin") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(". ")
    return cleaned[:120] or fallback


def _ext_from_url_or_mime(url: str, content_type: str, default: str = ".jpg") -> str:
    parsed = urllib.parse.urlparse(url)
    suffix = Path(parsed.path).suffix.lower()
    if suffix in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".mp4", ".mov", ".zip", ".rar", ".7z", ".pdf"):
        return suffix
    if content_type:
        guessed = mimetypes.guess_extension(content_type)
        if guessed:
            return ".jpg" if guessed == ".jpe" else guessed
    return default


def _has_gif_magic(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(6)
        return head in (b"GIF87a", b"GIF89a")
    except OSError:
        return False


def _is_animated_gif(path: Path) -> bool:
    if not _has_gif_magic(path):
        return False
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as img:
            return bool(getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1)
    except Exception:
        # If Pillow cannot inspect or isn't installed, treat any valid GIF as animated
        return True


def download_and_prepare_image(
    client: ForumHttpClient,
    url: str,
    work_dir: Path,
    index: int,
    referer: str,
) -> PreparedImage | None:
    ext = _ext_from_url_or_mime(url, "", ".img")
    raw_path = work_dir / f"img_{index:03d}{ext}"

    # External image hosts sometimes reject forum referer; try without referer first if external, fallback with referer
    res = client.download_file(url, raw_path, referer=None, max_bytes=TG_MAX_ANIMATION_BYTES)
    if not res.ok:
        res = client.download_file(url, raw_path, referer=referer, max_bytes=TG_MAX_ANIMATION_BYTES)
    if not res.ok or not res.path:
        if client.quiet_logs:
            log.warning("Failed to download image #%d", index)
        else:
            log.warning("Failed to download image %s: %s", url, res.error)
        return None

    final_ext = _ext_from_url_or_mime(url, res.content_type, ".jpg")
    if raw_path.suffix == ".img" and final_ext != ".img":
        renamed = raw_path.with_suffix(final_ext)
        raw_path.replace(renamed)
        raw_path = renamed

    # Detect animated GIFs by extension, MIME, OR magic bytes (GIF87a/GIF89a)
    if final_ext == ".gif" or res.content_type == "image/gif" or _has_gif_magic(raw_path):
        if raw_path.suffix.lower() != ".gif":
            gif_path = raw_path.with_suffix(".gif")
            raw_path.replace(gif_path)
            raw_path = gif_path
        if _is_animated_gif(raw_path):
            return PreparedImage(
                path=raw_path,
                send_as_animation=True,
                send_as_document=False,
                source_url=url,
            )

    return _normalize_image_for_telegram(raw_path, url)


def _normalize_image_for_telegram(path: Path, source_url: str) -> PreparedImage:
    try:
        from PIL import Image, ImageOps  # type: ignore
    except ImportError:
        return PreparedImage(
            path=path,
            send_as_document=(path.stat().st_size > TG_MAX_PHOTO_BYTES),
            source_url=source_url,
        )

    try:
        with Image.open(path) as img:
            # Handle animated WebP / APNG by preserving animation as GIF for Telegram sendAnimation
            if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
                gif_path = path.with_suffix(".anim.gif")
                try:
                    img.save(gif_path, format="GIF", save_all=True, loop=0)
                    if gif_path.stat().st_size <= TG_MAX_ANIMATION_BYTES:
                        return PreparedImage(path=gif_path, send_as_animation=True, source_url=source_url)
                except Exception as exc:
                    log.warning("Failed converting animated %s to GIF: %s", path.name, exc)
                return PreparedImage(path=path, send_as_document=True, source_url=source_url)

            img = ImageOps.exif_transpose(img)
            w, h = img.size
            if w <= 0 or h <= 0:
                return PreparedImage(path=path, send_as_document=True, source_url=source_url)

            ratio = max(w / h, h / w)
            if ratio > TG_MAX_ASPECT_RATIO:
                # Very tall/wide image -> send as document to keep crispness & avoid Telegram rejection
                return PreparedImage(path=path, send_as_document=True, source_url=source_url)

            needs_resize = (w + h) > TG_MAX_DIM_SUM
            needs_convert = path.suffix.lower() not in (".jpg", ".jpeg", ".png")
            needs_compress = path.stat().st_size > TG_MAX_PHOTO_BYTES

            if not (needs_resize or needs_convert or needs_compress):
                return PreparedImage(path=path, send_as_document=False, source_url=source_url)

            if needs_resize:
                scale = TG_MAX_DIM_SUM / float(w + h)
                new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
                img = img.resize(new_size, Image.Resampling.LANCZOS)

            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")

            out_path = path.with_suffix(".tg.jpg")
            for quality in (90, 82, 72, 60):
                img.save(out_path, format="JPEG", quality=quality, optimize=True)
                if out_path.stat().st_size <= TG_MAX_PHOTO_BYTES:
                    return PreparedImage(path=out_path, send_as_document=False, source_url=source_url)

            return PreparedImage(path=out_path, send_as_document=True, source_url=source_url)
    except Exception as exc:
        log.warning("Pillow inspect/normalize failed for %s: %s", path.name, exc)
        return PreparedImage(
            path=path,
            send_as_document=(path.stat().st_size > TG_MAX_PHOTO_BYTES),
            source_url=source_url,
        )


def download_attachment(
    client: ForumHttpClient,
    item: AttachmentItem,
    work_dir: Path,
    index: int,
    referer: str,
    max_bytes: int,
) -> PreparedAttachment:
    # Fast skip if HTML metadata already declares size > limit
    if item.size_bytes and item.size_bytes > max_bytes:
        return PreparedAttachment(
            ok=False,
            item=item,
            filename=item.filename,
            size_bytes=item.size_bytes,
            skipped_too_large=True,
            error=f"Declared size {item.size_bytes} exceeds limit {max_bytes}",
        )

    tmp_path = work_dir / f"att_{index:02d}_{_safe_filename(item.filename)}"
    res: DownloadResult = client.download_file(
        item.download_url,
        tmp_path,
        referer=referer,
        max_bytes=max_bytes,
        reject_html=True,
    )

    if res.exceeded_limit:
        return PreparedAttachment(
            ok=False,
            item=item,
            filename=res.filename or item.filename,
            size_bytes=res.size_bytes,
            skipped_too_large=True,
            error=res.error,
        )

    if not res.ok or not res.path:
        return PreparedAttachment(
            ok=False,
            item=item,
            filename=item.filename,
            error=res.error,
        )

    real_name = _safe_filename(res.filename or item.filename)
    # Ensure sensible extension if server gave Content-Type
    if not Path(real_name).suffix and res.content_type:
        real_name += _ext_from_url_or_mime("", res.content_type, ".mp4" if item.is_video else ".bin")

    final_path = work_dir / f"att_{index:02d}_{real_name}"
    if final_path != res.path:
        res.path.replace(final_path)

    return PreparedAttachment(
        ok=True,
        item=item,
        path=final_path,
        filename=real_name,
        size_bytes=res.size_bytes,
    )


@dataclass
class PreparedPostMedia:
    """All downloaded & normalized local media for a single post before sending to Telegram."""

    image_groups: dict[int, list[PreparedImage]] = field(default_factory=dict)
    inline_attachments: dict[int, PreparedAttachment] = field(default_factory=dict)
    card_attachments: list[PreparedAttachment] = field(default_factory=list)


def prepare_post_media(
    post: ParsedPost,
    client: ForumHttpClient,
    work_dir: Path,
    max_attachment_bytes: int,
) -> PreparedPostMedia:
    """
    Download all attachments and images for a single post to work_dir BEFORE sending anything.
    Attachments are downloaded first so fresh page time/sign tokens never expire during slow image pulls.
    """
    prepared = PreparedPostMedia()
    att_counter = 0
    att_ok = 0

    # 1. Download inline video attachments first (freshest time/sign)
    for block_idx, blk in enumerate(post.blocks):
        if isinstance(blk, AttachmentItem):
            att_counter += 1
            res = download_attachment(client, blk, work_dir, att_counter, post.url, max_attachment_bytes)
            prepared.inline_attachments[block_idx] = res
            if res.ok:
                att_ok += 1

    # 2. Download bottom attachment cards next (freshest time/sign)
    for att in post.attachments:
        att_counter += 1
        res = download_attachment(client, att, work_dir, att_counter, post.url, max_attachment_bytes)
        prepared.card_attachments.append(res)
        if res.ok:
            att_ok += 1

    # 3. Download & normalize all images in document order
    img_counter = 0
    img_ok = 0
    for block_idx, blk in enumerate(post.blocks):
        if isinstance(blk, ImageGroupBlock):
            imgs: list[PreparedImage] = []
            for img_url in blk.urls:
                img_counter += 1
                p = download_and_prepare_image(client, img_url, work_dir, img_counter, post.url)
                if p:
                    imgs.append(p)
                    img_ok += 1
            prepared.image_groups[block_idx] = imgs

    if client.quiet_logs:
        log.info("Prepared media: %d/%d images, %d/%d attachments ready", img_ok, img_counter, att_ok, att_counter)
    else:
        log.info(
            "Prepared media for tid=%d: %d/%d images, %d/%d attachments ready",
            post.tid,
            img_ok,
            img_counter,
            att_ok,
            att_counter,
        )
    return prepared
