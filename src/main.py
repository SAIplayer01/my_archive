from __future__ import annotations

import argparse
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .config import Config
from .http_client import ForumHttpClient
from .media import download_and_prepare_image, download_attachment, prepare_post_media
from .parser import (
    AttachmentItem,
    ImageGroupBlock,
    ParsedPost,
    TextBlock,
    ThreadSummary,
    parse_post,
    parse_rss,
    parse_thread_list,
)
from .state import StateStore
from .telegram import TelegramSender

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("phpwind-to-tg")


def fetch_board_threads(
    client: ForumHttpClient,
    cfg: Config,
    source: str = "auto",
) -> list[ThreadSummary]:
    if source in ("auto", "rss"):
        try:
            if not cfg.quiet_logs:
                log.info("Fetching RSS: %s", cfg.rss_url)
            xml_text = client.get_text(cfg.rss_url)
            items = parse_rss(xml_text, cfg.forum_base_url)
            if items:
                log.info("RSS returned %d items", len(items))
                return items
            log.warning("RSS parsed 0 items")
        except Exception as exc:
            log.warning("RSS fetch failed: %s", type(exc).__name__ if cfg.quiet_logs else exc)
            if source == "rss":
                raise

    if not cfg.quiet_logs:
        log.info("Fetching thread list fallback: %s", cfg.thread_list_url)
    html_text = client.get_text(cfg.thread_list_url)
    items = parse_thread_list(html_text, cfg.forum_base_url)
    log.info("List returned %d items", len(items))
    return items


def print_dry_run_summary(
    post: ParsedPost,
    client: ForumHttpClient | None = None,
    download_test: bool = False,
    max_attachment_bytes: int = 49 * 1024 * 1024,
) -> None:
    print("=" * 72)
    print(f"TID:      {post.tid}")
    print(f"Title:    {post.title}")
    print(f"Author:   {post.author} | Category: {post.category} | Time: {post.published_at}")
    print(f"URL:      {post.url}")
    print(f"Blocks:   {len(post.blocks)} interleaved blocks | Bottom attachments: {len(post.attachments)}")
    print("-" * 72)

    img_total = 0
    for idx, blk in enumerate(post.blocks, 1):
        if isinstance(blk, TextBlock):
            preview = blk.text.replace("\n", " / ")
            if len(preview) > 90:
                preview = preview[:90] + "..."
            print(f"  [{idx:02d}] TEXT ({len(blk.text)} chars): {preview}")
        elif isinstance(blk, ImageGroupBlock):
            img_total += len(blk.urls)
            print(f"  [{idx:02d}] IMAGES ({len(blk.urls)}): {blk.urls[0]}" + (f" (+{len(blk.urls)-1} more)" if len(blk.urls) > 1 else ""))
        elif isinstance(blk, AttachmentItem):
            print(f"  [{idx:02d}] INLINE VIDEO (aid={blk.aid}): {blk.download_url}")

    for idx, att in enumerate(post.attachments, 1):
        print(f"  [ATT {idx}] {att.filename} ({att.size_text or att.size_bytes}) -> {att.download_url}")

    print(f"Summary: total images = {img_total}, inline/card attachments = {sum(isinstance(b, AttachmentItem) for b in post.blocks) + len(post.attachments)}")

    if download_test and client:
        with tempfile.TemporaryDirectory(prefix=f"pw_test_{post.tid}_") as tmp:
            work_dir = Path(tmp)
            print("--- Running media download test ---")
            first_img = next((u for b in post.blocks if isinstance(b, ImageGroupBlock) for u in b.urls), None)
            if first_img:
                res = download_and_prepare_image(client, first_img, work_dir, 1, post.url)
                print(f"  Sample image test: {'OK -> ' + str(res.path.name) if res else 'FAILED'}")
            all_atts = [b for b in post.blocks if isinstance(b, AttachmentItem)] + post.attachments
            for i, att in enumerate(all_atts, 1):
                ares = download_attachment(client, att, work_dir, i, post.url, max_attachment_bytes)
                status = (
                    f"OK ({ares.filename}, {ares.size_bytes} bytes)"
                    if ares.ok
                    else f"{'SKIPPED (>limit)' if ares.skipped_too_large else 'FAILED'}: {ares.error}"
                )
                print(f"  Attachment {i} (aid={att.aid}): {status}")
    print("=" * 72)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Sync forum posts to Telegram.")
    p.add_argument("--tid", type=int, help="Fetch and process a single specific thread ID.")
    p.add_argument("--limit", type=int, help="Maximum number of posts to process in this run.")
    p.add_argument("--dry-run", action="store_true", help="Parse and print plan without sending to Telegram or saving state.")
    p.add_argument("--download-test", action="store_true", help="With --dry-run, also verify downloading media/attachments.")
    p.add_argument("--bootstrap-only", action="store_true", help="Mark current board threads as seen without sending.")
    p.add_argument("--no-state", action="store_true", help="Do not read or write state.json (handy for repeated local tests).")
    p.add_argument("--source", choices=("auto", "rss", "list"), default="auto", help="Board discovery source.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = Config.from_env()

    if not cfg.forum_base_url or cfg.forum_fid <= 0:
        log.error("Missing FORUM_BASE_URL or FORUM_FID. Set them in .env or repository Secrets.")
        return 2

    need_tg = not args.dry_run and not args.bootstrap_only
    if need_tg and (not cfg.tg_bot_token or not cfg.tg_chat_id):
        log.error("Missing TG_BOT_TOKEN or TG_CHAT_ID. Set them in .env or environment variables (or use --dry-run).")
        return 2

    client = ForumHttpClient(timeout=cfg.request_timeout, proxy=cfg.proxy, quiet_logs=cfg.quiet_logs)
    state = None if (args.no_state or args.dry_run) else StateStore(cfg.state_file, max_seen=cfg.max_seen_tids)

    # Resolve single fixed archive topic ID: env var > state.json (even in --no-state if file exists)
    archive_topic_id = cfg.tg_archive_topic_id
    if archive_topic_id is None:
        if state is not None:
            archive_topic_id = state.archive_topic_id
        elif cfg.state_file.is_file():
            archive_topic_id = StateStore(cfg.state_file, max_seen=cfg.max_seen_tids).archive_topic_id

    sender = (
        TelegramSender(
            cfg.tg_bot_token,
            cfg.tg_chat_id,
            topic_mode=cfg.tg_topic_mode,
            archive_topic_id=archive_topic_id,
            archive_topic_name=cfg.tg_archive_topic_name,
            index_topic_id=cfg.tg_index_topic_id,
            delay=cfg.tg_delay,
            proxy=cfg.proxy,
        )
        if need_tg
        else None
    )

    # Mode 1: Single specific TID
    if args.tid:
        url = cfg.post_url(args.tid)
        if not cfg.quiet_logs:
            log.info("Fetching single post: %s", url)
        html_text = client.get_text(url, referer=cfg.thread_list_url)
        post = parse_post(html_text, args.tid, cfg.forum_base_url)
        if args.dry_run:
            if cfg.quiet_logs:
                log.info("Dry-run parsed single item OK (blocks=%d, attachments=%d)", len(post.blocks), len(post.attachments))
            else:
                print_dry_run_summary(post, client, args.download_test, cfg.max_attachment_bytes)
            return 0
        assert sender is not None
        work_dir = Path(tempfile.mkdtemp(prefix=f"pw_{post.tid}_"))
        try:
            prepared = prepare_post_media(post, client, work_dir, cfg.max_attachment_bytes)
            created_tid = sender.send_post(post, prepared)
            if state is not None:
                if created_tid is not None:
                    state.archive_topic_id = created_tid
                state.mark_seen(post.tid)
                state.save()
            elif created_tid is not None and archive_topic_id is None and not cfg.quiet_logs:
                log.info(
                    "Tip: add TG_ARCHIVE_TOPIC_ID=%d to .env so future --no-state tests reuse the same archive topic.",
                    created_tid,
                )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
        log.info("Done forwarding single item." if cfg.quiet_logs else f"Done forwarding tid={post.tid}")
        return 0

    # Mode 2: Board sync
    threads = fetch_board_threads(client, cfg, source=args.source)
    if not threads:
        log.warning("No threads discovered; exiting.")
        return 0

    # Bootstrap-only mode: record all current tids and exit
    if args.bootstrap_only:
        if state is None:
            state = StateStore(cfg.state_file, max_seen=cfg.max_seen_tids)
        for t in threads:
            state.mark_seen(t.tid)
        state.save()
        log.info("Bootstrapped %d threads into %s without sending.", len(threads), cfg.state_file)
        return 0

    # Select unseen threads
    is_first_run = state is not None and not state.exists_on_disk
    if state is None:
        candidates = sorted(threads, key=lambda t: t.tid)
        limit = args.limit if args.limit is not None else cfg.first_run_limit
        # On dry-run / no-state, take the LATEST N posts (sorted oldest->newest among those N)
        to_process = candidates[-limit:] if limit > 0 else []
    elif is_first_run:
        candidates = sorted(threads, key=lambda t: t.tid)
        limit = args.limit if args.limit is not None else cfg.first_run_limit
        if limit <= 0:
            for t in candidates:
                state.mark_seen(t.tid)
            state.save()
            log.info("First run (FIRST_RUN_LIMIT=0): marked %d threads as seen.", len(candidates))
            return 0
        # Mark older threads as seen so future runs don't spam them; send only the latest `limit` threads
        older = candidates[:-limit]
        for t in older:
            state.mark_seen(t.tid)
        to_process = candidates[-limit:]
        log.info("First run: skipping %d older threads, processing latest %d.", len(older), len(to_process))
    else:
        unseen = [t for t in threads if not state.is_seen(t.tid) and state.fail_count(t.tid) < 3]
        unseen.sort(key=lambda t: t.tid)
        limit = args.limit if args.limit is not None else cfg.max_posts_per_run
        to_process = unseen[:limit]
        log.info("Found %d unseen threads; processing %d in this run.", len(unseen), len(to_process))

    if not to_process:
        if state is not None and not state.exists_on_disk:
            state.save()
        log.info("Nothing new to forward.")
        return 0

    failures = 0
    for idx, summary in enumerate(to_process, 1):
        if cfg.quiet_logs:
            log.info("[%d/%d] Processing item...", idx, len(to_process))
        else:
            log.info("[%d/%d] Processing tid=%d: %s", idx, len(to_process), summary.tid, summary.title)
        work_dir = Path(tempfile.mkdtemp(prefix=f"pw_{summary.tid}_"))
        try:
            html_text = client.get_text(summary.url, referer=cfg.thread_list_url)
            post = parse_post(html_text, summary.tid, cfg.forum_base_url)

            if args.dry_run:
                if cfg.quiet_logs:
                    log.info(
                        "[%d/%d] Dry-run parsed OK (blocks=%d, attachments=%d)",
                        idx,
                        len(to_process),
                        len(post.blocks),
                        len(post.attachments),
                    )
                else:
                    print_dry_run_summary(post, client, args.download_test, cfg.max_attachment_bytes)
            else:
                assert sender is not None
                prepared = prepare_post_media(post, client, work_dir, cfg.max_attachment_bytes)
                created_tid = sender.send_post(post, prepared)
                if state is not None:
                    if created_tid is not None:
                        state.archive_topic_id = created_tid
                    state.mark_seen(summary.tid)
                    state.save()
                if cfg.quiet_logs:
                    log.info("[%d/%d] Forwarded successfully.", idx, len(to_process))
                else:
                    log.info("Successfully forwarded tid=%d", summary.tid)
        except Exception as exc:
            failures += 1
            if cfg.quiet_logs:
                log.error("[%d/%d] Failed processing item: %s", idx, len(to_process), type(exc).__name__)
            else:
                log.exception("Failed processing tid=%d: %s", summary.tid, exc)
            if state is not None:
                cnt = state.mark_failed(summary.tid)
                state.save()
                if cfg.quiet_logs:
                    log.warning("[%d/%d] Recorded failure #%d", idx, len(to_process), cnt)
                else:
                    log.warning("Recorded failure #%d for tid=%d", cnt, summary.tid)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            if idx < len(to_process) and cfg.request_delay > 0:
                time.sleep(cfg.request_delay)

    return 1 if (failures > 0 and failures == len(to_process)) else 0


if __name__ == "__main__":
    sys.exit(main())
