"""Any other website (`.dl <url>`): find the video stream (HLS / DASH / mp4) behind a normal page."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests import AsyncSession

from unified_core.utils import short_error
from unified_services.models import DownloadError

log = logging.getLogger("zeba.generic")

_STREAM = re.compile(r"""["'(=]\s*((?:https?:)?//[^\s"'<>()]+?\.(?:m3u8|mpd|mp4|webm)(?:\?[^\s"'<>()]*)?|"""
                     r"""/[^\s"'<>()/][^\s"'<>()]*?\.(?:m3u8|mpd|mp4|webm)(?:\?[^\s"'<>()]*)?)""", re.IGNORECASE)
_MAX_PAGE = 5 * 1024 * 1024


async def check_public(url: str) -> None:
    """Never let a link reach the server's own network (localhost, private ranges, cloud metadata)."""
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise DownloadError("Only http(s) links can be downloaded")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(p.hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        raise DownloadError("Website not found") from None
    if not all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos):
        raise DownloadError("This address is not a public website")


def find_streams(page: str, base: str) -> list[str]:
    """Video addresses written in the page or its scripts, best kind first."""
    page = page.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    found = dict.fromkeys(urljoin(base, m) for m in _STREAM.findall(page))
    order = (".m3u8", ".mpd", ".mp4", ".webm")
    return sorted(found, key=lambda u: order.index("." + urlsplit(u).path.rsplit(".", 1)[-1].lower()))


async def scan_page(url: str) -> list[str]:
    try:
        async with AsyncSession(impersonate="chrome", timeout=30) as session:
            for _ in range(5):  # redirects by hand, so every hop is checked
                await check_public(url)
                resp = await session.get(url, allow_redirects=False, stream=True)
                try:
                    location = resp.headers.get("location")
                    if resp.status_code in (301, 302, 303, 307, 308) and location:
                        url = urljoin(url, location)
                        continue
                    body = bytearray()
                    async for chunk in resp.aiter_content():
                        body += chunk
                        if len(body) > _MAX_PAGE:
                            break
                    return find_streams(body.decode("utf-8", "ignore"), url)
                finally:
                    await resp.aclose()
    except DownloadError:
        raise
    except Exception as exc:
        log.info("page scan failed: %s", short_error(exc))
    return []
