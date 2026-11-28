"""Token logos for the dashboard, fetched server-side and cached in memory.

The page's CSP only allows images from its own origin, so the dashboard asks this server for
/api/token-image?mint=... and the server fetches the logo DexScreener listed for that token.
Only URLs the agent itself saw in DexScreener data are fetched, and only from DexScreener's own
image hosts over HTTPS, so the endpoint can't be pointed at arbitrary addresses. Responses are
capped in size and must really be a PNG, JPEG, GIF or WebP (checked by their first bytes; SVG,
which can carry scripts, is refused). Failures are remembered for a while so a missing logo
isn't fetched again on every refresh.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

ALLOWED_HOST_SUFFIXES = (".dexscreener.com",)
MAX_BYTES = 512 * 1024
FAIL_TTL_S = 15 * 60


def allowed_image_url(url: object) -> str:
    """The URL if it's an HTTPS link on a DexScreener image host, else ""."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urlparse(url)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.username or parts.password:
        return ""
    if not any(host.endswith(sfx) for sfx in ALLOWED_HOST_SUFFIXES):
        return ""
    return url


def sniff_image(data: bytes) -> str | None:
    """Content type from the file's first bytes, for the raster formats we serve."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class TokenImages:
    def __init__(self, client: httpx.Client | None = None, max_items: int = 300) -> None:
        # No redirects: a redirect could leave the allowed hosts.
        self.client = client or httpx.Client(timeout=5.0, follow_redirects=False,
                                             headers={"Accept": "image/png,image/jpeg,image/webp,image/gif"})
        self.max_items = max_items
        self._cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._failed: dict[str, float] = {}
        self._lock = threading.Lock()

    def get(self, url: str) -> tuple[bytes, str] | None:
        """(bytes, content type) for an allowed image URL, or None if it can't be served."""
        url = allowed_image_url(url)
        if not url:
            return None
        with self._lock:
            hit = self._cache.get(url)
            if hit is not None:
                self._cache.move_to_end(url)
                return hit
            failed_at = self._failed.get(url)
            if failed_at is not None and time.monotonic() - failed_at < FAIL_TTL_S:
                return None
        got = self._fetch(url)
        with self._lock:
            if got is None:
                self._failed[url] = time.monotonic()
                if len(self._failed) > 4 * self.max_items:
                    self._failed.clear()
                return None
            self._cache[url] = got
            while len(self._cache) > self.max_items:
                self._cache.popitem(last=False)
        return got

    def _fetch(self, url: str) -> tuple[bytes, str] | None:
        try:
            with self.client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return None
                declared = resp.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > MAX_BYTES:
                    return None
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        return None
        except httpx.HTTPError as exc:
            log.debug("Token image fetch failed for %s: %s", url, exc)
            return None
        data = bytes(buf)
        ctype = sniff_image(data)
        return (data, ctype) if ctype else None
