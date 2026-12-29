"""Quality menu for `.dl <other website>`: list the available resolutions with their size before downloading."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import yt_dlp
from curl_cffi.requests import AsyncSession

from unified_core.config import settings
from unified_core.utils import esc, human_size, platform_of, short_error
from unified_services.downloader import _ytdlp_opts
from unified_services.generic import check_public, scan_page
from unified_services.models import DownloadError

log = logging.getLogger("zeba.quality")

MAX_OPTIONS = 8
# Sites where a link is usually a video offered in several sizes. Others (photos, albums, Telegram) download directly.
MENU_PLATFORMS = ("generic", "youtube", "xhamster", "facebook", "tiktok")


@dataclass
class Option:
    label: str
    size: int | None  # bytes, estimated
    fmt: str | None   # yt-dlp format selector (None = whatever the single file is)


def _size(f: dict, duration: float | None) -> int | None:
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 125 * duration  # kbit/s -> bytes
    return int(size) if size else None


def build_options(info: dict, duration: float | None = None) -> list[Option]:
    """One option per resolution, biggest first."""
    duration = info.get("duration") or duration
    formats = info.get("formats") or ([info] if info.get("url") else [])
    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"]
    best_audio = _size(max(audio, key=lambda f: f.get("tbr") or 0), duration) if audio else None

    by_height: dict[int, dict] = {}
    for f in formats:
        if f.get("vcodec") == "none" or not f.get("height") or not f.get("format_id"):
            continue
        rank = (str(f.get("vcodec") or "").startswith(("avc", "h264")), f.get("tbr") or 0)
        old = by_height.get(f["height"])
        if old is None or rank > old[0]:
            by_height[f["height"]] = (rank, f)

    out: list[Option] = []
    for height in sorted(by_height, reverse=True):
        f = by_height[height][1]
        fid, size = f["format_id"], _size(f, duration)
        silent = f.get("acodec") == "none"
        if silent and size and best_audio:
            size += best_audio
        selector = f"{fid}+ba/{fid}" if silent else fid
        out.append(Option(f"{height}p", size, f"{selector}/b[height<={height}]"))
    if not out and formats:
        out.append(Option("Original", _size(formats[-1], duration), None))
    return out[:MAX_OPTIONS]


async def _extract(url: str, referer: str | None = None) -> dict | None:
    with tempfile.TemporaryDirectory() as tmp:
        cookies = None
        if settings.cookies_path:
            cookies = Path(shutil.copy(settings.cookies_path, Path(tmp) / "cookies.txt"))
        opts = _ytdlp_opts(Path(tmp), 0, cookies, None)
        opts.pop("max_filesize")
        opts.update(playlist_items="1", extractor_args={"generic": {"impersonate": [""]}})
        if referer:
            opts["http_headers"] = {**opts["http_headers"], "Referer": referer}

        def run():
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                return ydl.sanitize_info(info) if info else None

        info = await asyncio.wait_for(asyncio.to_thread(run), 90)
    if info and "entries" in info:
        info = next((e for e in info["entries"] if e), None)
    return info


async def _measure(info: dict, referer: str) -> tuple[float | None, int | None]:
    """(duration of an HLS stream, size of a single direct file) - yt-dlp often reports neither."""
    formats = info.get("formats") or [info]
    url = formats[-1].get("url")
    if not url:
        return None, None
    try:
        await check_public(url)
        async with AsyncSession(impersonate="chrome", timeout=20) as session:
            headers = {"Referer": referer}
            if ".m3u8" in url:
                text = (await session.get(url, headers=headers)).text
                seconds = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))
                return seconds or None, None
            if len(formats) == 1:
                resp = await session.head(url, headers=headers)
                length = resp.headers.get("content-length", "")
                return None, int(length) if length.isdigit() else None
    except Exception as exc:
        log.info("size not measured for %s: %s", urljoin(url, "."), short_error(exc))
    return None, None


async def probe(url: str) -> tuple[str, list[Option]]:
    """(title, options) without downloading the video."""
    await check_public(url)
    error = "No downloadable video found on this page"
    try:
        info, referer = await _extract(url), url
    except Exception as exc:
        info, referer, error = None, url, short_error(exc)
    if not info and "DRM" not in error and platform_of(url) == "generic":
        for stream in (await scan_page(url))[:3]:
            try:
                await check_public(stream)
                info = await _extract(stream, referer=url)
            except Exception as exc:
                log.info("stream on the page failed: %s", short_error(exc))
                continue
            if info:
                break
    if not info:
        raise DownloadError(error)
    if info.get("is_live"):
        raise DownloadError("Live streams are not supported")

    duration, size = None, None
    if not info.get("duration") or not info.get("formats"):
        duration, size = await _measure(info, referer)
    options = build_options(info, duration)
    if not options:
        raise DownloadError("No downloadable video found on this page")
    if size and len(options) == 1 and not options[0].size:
        options[0].size = size
    title = info.get("title") or ""
    return title, options


def menu_text(title: str, url: str, options: list[Option]) -> str:
    rows = [f"<b>{n}.</b> {o.label}  —  {'~' + human_size(o.size) if o.size else 'size unknown'}"
            for n, o in enumerate(options, 1)]
    return (f"🎬 <b>{esc(title[:200]) or 'Video'}</b>\n<code>{esc(url)}</code>\n\n" + "\n".join(rows)
            + "\n\nReply <code>.q 1</code> (the number you want) · <code>.q cancel</code>")
