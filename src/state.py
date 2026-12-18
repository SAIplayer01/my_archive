from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path


class StateStore:
    """Tracks processed thread IDs in a lightweight JSON file committed to Git."""

    def __init__(self, path: Path, max_seen: int = 1000) -> None:
        self.path = path
        self.max_seen = max_seen
        self.exists_on_disk = path.is_file()
        self.max_tid: int = 0
        self.seen_tids: set[int] = set()
        self.failed: dict[str, int] = {}
        self.archive_topic_id: int | None = None
        self.updated_at: str = ""
        if self.exists_on_disk:
            self._load()

    def _load(self) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.max_tid = int(data.get("max_tid", 0))
        self.seen_tids = {int(t) for t in data.get("seen_tids", [])}
        self.failed = {str(k): int(v) for k, v in data.get("failed", {}).items()}
        raw_archive_tid = data.get("archive_topic_id")
        self.archive_topic_id = int(raw_archive_tid) if raw_archive_tid is not None else None
        self.updated_at = str(data.get("updated_at", ""))

    def is_seen(self, tid: int) -> bool:
        if tid in self.seen_tids:
            return True
        # If seen_tids is full, also treat IDs older than the oldest tracked ID as seen
        if len(self.seen_tids) >= self.max_seen and self.seen_tids:
            if tid < min(self.seen_tids):
                return True
        return False

    def mark_seen(self, tid: int) -> None:
        self.seen_tids.add(tid)
        if tid > self.max_tid:
            self.max_tid = tid
        self.failed.pop(str(tid), None)

    def mark_failed(self, tid: int) -> int:
        key = str(tid)
        count = self.failed.get(key, 0) + 1
        self.failed[key] = count
        return count

    def fail_count(self, tid: int) -> int:
        return self.failed.get(str(tid), 0)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        trimmed = sorted(self.seen_tids)[-self.max_seen :]
        self.seen_tids = set(trimmed)
        self.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = {
            "max_tid": self.max_tid,
            "seen_tids": trimmed,
            "failed": self.failed,
            "archive_topic_id": self.archive_topic_id,
            "updated_at": self.updated_at,
        }
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.path)
        self.exists_on_disk = True
