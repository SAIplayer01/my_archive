from __future__ import annotations

import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class DownloadResult:
    ok: bool
    path: Path | None = None
    content_type: str = ""
    filename: str | None = None
    size_bytes: int = 0
    exceeded_limit: bool = False
    is_html_error: bool = False
    error: str = ""


def _parse_content_disposition(header: str | None) -> str | None:
    if not header:
        return None
    # RFC 5987 filename*=UTF-8''...
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\r\n]+)", header)
    if m:
        return urllib.parse.unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"([^"]+)"', header)
    if m:
        raw = m.group(1).strip()
        try:
            # Handle legacy Latin-1 encoded UTF-8 header values
            return raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return raw
    m = re.search(r"filename\s*=\s*([^;\r\n]+)", header)
    if m:
        return m.group(1).strip().strip('"')
    return None


class ForumHttpClient:
    """HTTP session that prefers curl_cffi (Chrome TLS fingerprint) and falls back to requests."""

    def __init__(
        self,
        timeout: int = 30,
        proxy: str | None = None,
        quiet_logs: bool = False,
    ) -> None:
        self.timeout = timeout
        self.proxy = proxy
        self.quiet_logs = quiet_logs
        self._proxies = {"http": proxy, "https": proxy} if proxy else None
        self._backend = "requests"
        self._session: Any = None

        try:
            from curl_cffi import requests as cffi_requests  # type: ignore

            self._session = cffi_requests.Session(impersonate="chrome")
            self._backend = "curl_cffi"
        except Exception:
            import requests

            self._session = requests.Session()
            self._session.headers.update(
                {
                    "User-Agent": DEFAULT_UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                }
            )
            self._backend = "requests"

        log.info("HTTP client initialized (backend=%s, proxy=%s)", self._backend, bool(proxy))

    def get_text(self, url: str, referer: str | None = None, retries: int = 3) -> str:
        headers: dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                resp = self._session.get(
                    url,
                    headers=headers or None,
                    proxies=self._proxies,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                raw: bytes = resp.content
                # Respect utf-8 first (confirmed in site meta), fallback to gbk/gb18030
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError:
                    return raw.decode("gb18030", errors="replace")
            except Exception as exc:
                last_err = exc
                if self.quiet_logs:
                    log.warning("HTTP GET failed (attempt %d/%d): %s", attempt, retries, type(exc).__name__)
                else:
                    log.warning("GET %s failed (attempt %d/%d): %s", url, attempt, retries, exc)
                if attempt < retries:
                    time.sleep(2 * attempt)
        if self.quiet_logs:
            raise RuntimeError(f"HTTP GET failed: {type(last_err).__name__ if last_err else 'unknown'}")
        raise RuntimeError(f"Failed to fetch {url}: {last_err}")

    def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        referer: str | None = None,
        max_bytes: int | None = None,
        reject_html: bool = True,
        retries: int = 3,
    ) -> DownloadResult:
        headers: dict[str, str] = {}
        if referer:
            headers["Referer"] = referer

        last_err = ""
        for attempt in range(1, retries + 1):
            resp = None
            try:
                resp = self._session.get(
                    url,
                    headers=headers or None,
                    proxies=self._proxies,
                    timeout=max(self.timeout, 60),
                    stream=True,
                )
                if resp.status_code >= 400:
                    last_err = f"HTTP {resp.status_code}"
                    if attempt < retries and resp.status_code >= 500:
                        time.sleep(2 * attempt)
                        continue
                    return DownloadResult(ok=False, error=last_err)

                content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                filename = _parse_content_disposition(resp.headers.get("Content-Disposition"))
                content_length_hdr = resp.headers.get("Content-Length")
                if max_bytes and content_length_hdr and content_length_hdr.isdigit():
                    declared = int(content_length_hdr)
                    if declared > max_bytes:
                        return DownloadResult(
                            ok=False,
                            content_type=content_type,
                            filename=filename,
                            size_bytes=declared,
                            exceeded_limit=True,
                            error=f"Content-Length {declared} exceeds limit {max_bytes}",
                        )

                if reject_html and content_type in ("text/html", "text/plain", "application/xhtml+xml"):
                    return DownloadResult(
                        ok=False,
                        content_type=content_type,
                        filename=filename,
                        is_html_error=True,
                        error=f"Server returned {content_type} instead of binary media",
                    )

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                total = 0
                first_chunk = b""
                with dest_path.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        if not first_chunk:
                            first_chunk = chunk[:512]
                            if reject_html and first_chunk.lstrip().lower().startswith(
                                (b"<!doctype html", b"<html", b"<script", b"<?xml")
                            ):
                                fh.close()
                                dest_path.unlink(missing_ok=True)
                                return DownloadResult(
                                    ok=False,
                                    content_type=content_type,
                                    filename=filename,
                                    is_html_error=True,
                                    error="Response body looks like HTML/XML error page",
                                )
                        total += len(chunk)
                        if max_bytes and total > max_bytes:
                            fh.close()
                            dest_path.unlink(missing_ok=True)
                            return DownloadResult(
                                ok=False,
                                content_type=content_type,
                                filename=filename,
                                size_bytes=total,
                                exceeded_limit=True,
                                error=f"Downloaded size exceeded limit {max_bytes}",
                            )
                        fh.write(chunk)

                if total == 0:
                    dest_path.unlink(missing_ok=True)
                    return DownloadResult(ok=False, error="Empty response body")

                return DownloadResult(
                    ok=True,
                    path=dest_path,
                    content_type=content_type,
                    filename=filename,
                    size_bytes=total,
                )
            except Exception as exc:
                last_err = str(exc)
                dest_path.unlink(missing_ok=True)
                if self.quiet_logs:
                    log.warning("Media download failed (attempt %d/%d): %s", attempt, retries, type(exc).__name__)
                else:
                    log.warning("Download %s failed (attempt %d/%d): %s", url, attempt, retries, exc)
                if attempt < retries:
                    time.sleep(2 * attempt)
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass

        return DownloadResult(ok=False, error=last_err)
