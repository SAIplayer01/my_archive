from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(dotenv_path: Path | None = None) -> None:
    """Lightweight .env loader (does not overwrite existing environment variables)."""
    path = dotenv_path or Path(".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class Config:
    forum_base_url: str = ""
    forum_fid: int = 0
    tg_bot_token: str = ""
    tg_chat_id: str = ""
    tg_topic_mode: bool = False
    tg_archive_topic_id: int | None = None
    tg_archive_topic_name: str = "📦 正文存档"
    tg_index_topic_id: int | None = None
    state_file: Path = Path("data/state.json")
    max_posts_per_run: int = 5
    first_run_limit: int = 2
    max_attachment_mb: float = 49.0
    max_seen_tids: int = 1000
    request_timeout: int = 30
    request_delay: float = 1.5
    tg_delay: float = 2.0
    quiet_logs: bool = False
    proxy: str | None = None

    @property
    def max_attachment_bytes(self) -> int:
        return int(self.max_attachment_mb * 1024 * 1024)

    @property
    def rss_url(self) -> str:
        return f"{self.forum_base_url.rstrip('/')}/rss.php?fid={self.forum_fid}"

    @property
    def thread_list_url(self) -> str:
        return f"{self.forum_base_url.rstrip('/')}/thread.php?fid={self.forum_fid}"

    def post_url(self, tid: int) -> str:
        return f"{self.forum_base_url.rstrip('/')}/read.php?tid={tid}"

    @classmethod
    def from_env(cls) -> Config:
        load_dotenv()
        base = os.getenv("FORUM_BASE_URL", "").strip()
        if base and not base.endswith("/"):
            base += "/"
        fid_raw = os.getenv("FORUM_FID", "").strip()
        proxy = (
            os.getenv("HTTPS_PROXY")
            or os.getenv("https_proxy")
            or os.getenv("HTTP_PROXY")
            or os.getenv("http_proxy")
            or None
        )
        topic_mode_raw = os.getenv("TG_TOPIC_MODE", "false").strip().lower()
        quiet_logs_raw = os.getenv("QUIET_LOGS", "false").strip().lower()
        archive_tid_raw = os.getenv("TG_ARCHIVE_TOPIC_ID", "").strip()
        index_tid_raw = os.getenv("TG_INDEX_TOPIC_ID", "").strip()
        return cls(
            forum_base_url=base,
            forum_fid=int(fid_raw) if fid_raw.isdigit() else 0,
            tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
            tg_chat_id=os.getenv("TG_CHAT_ID", "").strip(),
            tg_topic_mode=topic_mode_raw in ("1", "true", "yes", "on"),
            tg_archive_topic_id=int(archive_tid_raw) if archive_tid_raw else None,
            tg_archive_topic_name=os.getenv("TG_ARCHIVE_TOPIC_NAME", "📦 正文存档").strip() or "📦 正文存档",
            tg_index_topic_id=int(index_tid_raw) if index_tid_raw else None,
            state_file=Path(os.getenv("STATE_FILE", "data/state.json")),
            max_posts_per_run=int(os.getenv("MAX_POSTS_PER_RUN", "5")),
            first_run_limit=int(os.getenv("FIRST_RUN_LIMIT", "2")),
            max_attachment_mb=float(os.getenv("MAX_ATTACHMENT_MB", "49")),
            max_seen_tids=int(os.getenv("MAX_SEEN_TIDS", "1000")),
            request_timeout=int(os.getenv("REQUEST_TIMEOUT", "30")),
            request_delay=float(os.getenv("REQUEST_DELAY", "1.5")),
            tg_delay=float(os.getenv("TG_DELAY", "2.0")),
            quiet_logs=quiet_logs_raw in ("1", "true", "yes", "on"),
            proxy=proxy,
        )
