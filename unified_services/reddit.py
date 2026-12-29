"""Reddit posts: share (/s/) links, images, GIFs, galleries and videos.

Reddit usually answers the post's JSON only to a logged-in browser, so the `reddit_session` cookie is used
(REDDIT_SESSION, or a cookies.txt). Videos are handed back to yt-dlp, which merges the separate audio stream.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests import AsyncSession

from unified_core.config import settings
from unified_core.utils import URL_REGEX, ffmpeg_location, short_error
from unified_services.models import Comment, DownloadError, MediaItem, PostData

log = logging.getLogger("zeba.reddit")

LOGIN_HINT = (
    "Reddit refused the request (login needed, or this server's IP is blocked). "
    "Set REDDIT_SESSION to the reddit_session cookie of a logged-in browser."
)
_POST_ID = re.compile(r"/(?:comments|gallery)/([a-z0-9]+)", re.IGNORECASE)
_IMAGE_HOSTS = {"i.redd.it", "preview.redd.it", "external-preview.redd.it", "i.imgur.com"}
_FILE_EXT = re.compile(r"\.(jpg|jpeg|png|webp|gif|mp4)$", re.IGNORECASE)


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _is_reddit(url: str) -> bool:
    """Only these hosts may ever receive the login cookie."""
    host = _host(url)
    return any(host == d or host.endswith("." + d) for d in ("reddit.com", "redd.it"))


def post_id(url: str) -> str | None:
    host = _host(url)
    if host == "redd.it":
        return urlsplit(url).path.strip("/").split("/")[0] or None
    if host == "reddit.com" or host.endswith(".reddit.com"):
        m = _POST_ID.search(urlsplit(url).path)
        return m.group(1) if m else None
    return None


# ---------------------------------------------------------------- cookies
def _session_value() -> str:
    """REDDIT_SESSION may hold just the value, `reddit_session=...`, or a whole pasted cookies.txt."""
    raw = settings.REDDIT_SESSION.strip().strip("'\"")
    m = re.search(r"reddit_session(?:\s|=|\\t)+([A-Za-z0-9_.%-]{20,})", raw)
    return m.group(1) if m else raw


def _refused(step: str, status: int, cookies: dict[str, str]) -> DownloadError:
    """Say what was refused and what was sent, never the cookie itself."""
    value = cookies.get("reddit_session", "")
    if not value:
        state = "NOT SET"
    elif not value.startswith("eyJ"):
        state = "set, but it does not look like a reddit_session value"
    else:
        state = "set"
    return DownloadError(f"{LOGIN_HINT} [{step}: HTTP {status}, reddit_session {state}]")


def _reddit_cookie_lines(path: Path) -> list[list[str]]:
    rows = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.removeprefix("#HttpOnly_").split("\t")
        domain = parts[0].lstrip(".").lower()
        if len(parts) != 7 or (parts[4].isdigit() and 0 < int(parts[4]) < time.time()):
            continue  # like a browser, never send an expired cookie (token_v2 only lasts a day)
        if domain == "reddit.com" or domain.endswith(".reddit.com"):
            rows.append(parts)
    return rows


def build_cookies(workdir: Path) -> tuple[dict[str, str], Path | None]:
    """(cookies for our own requests, private cookies.txt for yt-dlp)."""
    lines = ["# Netscape HTTP Cookie File"]
    jar: dict[str, str] = {}
    src = settings.cookies_path
    if src:
        try:
            lines = src.read_text(encoding="utf-8", errors="ignore").splitlines() or lines
            jar = {row[5]: row[6] for row in _reddit_cookie_lines(src)}
        except OSError as exc:
            log.warning("cookies file %s unusable: %s", src, exc)
    session = _session_value()
    if session:
        jar["reddit_session"] = session
        lines.append("\t".join([".reddit.com", "TRUE", "/", "TRUE", "2147483647", "reddit_session", session]))
    if not src and not session:
        return jar, None
    out = workdir / "reddit_cookies.txt"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return jar, out


# ---------------------------------------------------------------- network
async def _resolve(session, url: str, cookies: dict[str, str] | None = None) -> str:
    """Follow share / short link redirects, never leaving Reddit."""
    for _ in range(5):
        if post_id(url):
            return url
        resp = await session.get(url, allow_redirects=False)
        location = resp.headers.get("location")
        if resp.status_code not in (301, 302, 303, 307, 308) or not location:
            if resp.status_code in (401, 403, 429):
                raise _refused("share link", resp.status_code, cookies or {})
            break
        url = urljoin(url, location)
        if "/login" in urlsplit(url).path:
            raise _refused("share link sent to login", resp.status_code, cookies or {})
        if not _is_reddit(url):
            break
    if post_id(url):
        return url
    raise DownloadError("Could not open this Reddit link (deleted post, or not a post link)")


async def _get_listing(url: str, cookies: dict[str, str]) -> list:
    try:
        async with AsyncSession(impersonate="chrome", cookies=cookies, timeout=30) as session:
            pid = post_id(await _resolve(session, url, cookies))
            resp = await session.get(
                f"https://www.reddit.com/comments/{pid}/.json",
                params={"raw_json": "1", "limit": str(max(settings.MAX_COMMENTS, 1) * 2)},
            )
    except DownloadError:
        raise
    except Exception as exc:
        raise DownloadError(f"Reddit is unreachable: {short_error(exc)}") from exc
    if resp.status_code == 404:
        raise DownloadError("Reddit post not found")
    try:
        data = resp.json()
    except ValueError:
        raise _refused("post data", resp.status_code, cookies) from None
    if not isinstance(data, list):
        raise _refused("post data", resp.status_code, cookies)
    return data


# ---------------------------------------------------------------- parsing
def _meta_candidates(media_id: str, item: dict) -> tuple[str, list[str]] | None:
    """(kind, urls to try in order) for one `media_metadata` entry."""
    source = item.get("s") or {}
    ext = (item.get("m") or "").rpartition("/")[2].replace("jpeg", "jpg")
    original = f"https://i.redd.it/{media_id}.{ext}" if ext else None
    if item.get("e") == "AnimatedImage":
        if source.get("mp4"):
            return "video", [u for u in (source["mp4"], source.get("gif"), original) if u]
        kind, urls = "photo", [source.get("gif"), original]
    elif item.get("e") == "Image":
        kind, urls = "photo", [original, source.get("u")]
    else:
        return None
    urls = [u for u in urls if u]
    return (kind, urls) if urls else None


def media_urls(post: dict) -> list[tuple[str, list[str]]]:
    """Gallery, single image, GIF or images inside a text post. Reddit videos are not listed here."""
    meta = post.get("media_metadata") or {}
    gallery = [e.get("media_id") for e in (post.get("gallery_data") or {}).get("items") or []]
    if gallery:
        found = [_meta_candidates(i, meta.get(i) or {}) for i in gallery]
        return [f for f in found if f]

    url = post.get("url_overridden_by_dest") or post.get("url") or ""
    path = urlsplit(url).path.lower()
    if _host(url) in _IMAGE_HOSTS and _FILE_EXT.search(path):
        preview = ((post.get("preview") or {}).get("images") or [{}])[0]
        still = (preview.get("source") or {}).get("url")
        mp4 = (((preview.get("variants") or {}).get("mp4") or {}).get("source") or {}).get("url")
        if path.endswith(".gif"):
            return [("video", [mp4, url])] if mp4 else [("photo", [url])]
        if path.endswith(".mp4"):
            return [("video", [url])]
        return [("photo", [u for u in (url, still) if u])]

    found = [_meta_candidates(i, m) for i, m in meta.items()]  # images embedded in a text post
    return [f for f in found if f]


def _has_reddit_video(post: dict) -> bool:
    if any((post.get(k) or {}).get("reddit_video") for k in ("secure_media", "media")):
        return True
    return any(m.get("e") == "RedditVideo" for m in (post.get("media_metadata") or {}).values())


def _external_url(post: dict) -> str | None:
    """A link post pointing at a site we already download from (never an arbitrary address)."""
    url = post.get("url_overridden_by_dest") or ""
    host = _host(url)
    if urlsplit(url).scheme not in ("http", "https") or _is_reddit(url):
        return None
    if URL_REGEX.match(url) or host in ("redgifs.com", "www.redgifs.com", "imgur.com", "i.imgur.com"):
        return url
    return None


def _fill_text(listing: list, post: dict, data: PostData) -> None:
    if not data.caption:
        data.caption = "\n\n".join(t for t in (post.get("title"), post.get("selftext")) if t and t.strip())
    data.total_comments = data.total_comments or post.get("num_comments") or 0
    if not settings.comments_on or len(listing) < 2:
        return
    for child in listing[1]["data"]["children"]:
        c = child.get("data") or {}
        body, author = (c.get("body") or "").strip(), c.get("author") or ""
        if child.get("kind") != "t1" or body in ("", "[deleted]", "[removed]") or author == "AutoModerator":
            continue
        data.comments.append(Comment(body, author))
        if len(data.comments) >= settings.MAX_COMMENTS:
            break


_CONTENT_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
                "video/mp4": ".mp4"}


async def _download_one(session, url: str, stem: Path, max_bytes: int) -> Path:
    """Stream one file, naming it after what the server really sent."""
    # without this Accept header i.redd.it answers a browser with an HTML viewer page instead of the image
    resp = await session.get(url, stream=True, headers={"Accept": "image/webp,image/*,video/*,*/*;q=0.8"})
    dest = None
    try:
        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        ext = _CONTENT_EXT.get(ctype)
        if resp.status_code != 200 or not ext:
            raise DownloadError(f"{_host(url)} answered HTTP {resp.status_code} ({ctype or 'no type'})")
        dest = stem.with_name(stem.name + ext)
        size = 0
        with open(dest, "wb") as fh:
            async for chunk in resp.aiter_content():
                size += len(chunk)
                if size > max_bytes:
                    raise DownloadError("File exceeds the upload size limit")
                fh.write(chunk)
        if not size:
            raise DownloadError("Empty file received")
        return dest
    except BaseException:
        if dest is not None:
            dest.unlink(missing_ok=True)
        raise
    finally:
        await resp.aclose()


async def _gif_to_mp4(path: Path) -> Path:
    """Telegram albums cannot hold a .gif file, an mp4 works. Keeps the gif if ffmpeg fails."""
    ffmpeg = ffmpeg_location() or shutil.which("ffmpeg")  # None = the system one is on PATH
    out = path.with_suffix(".mp4")
    if not ffmpeg:
        return path
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-y", "-loglevel", "error", "-i", str(path), "-movflags", "faststart",
        "-pix_fmt", "yuv420p", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", str(out))
    try:
        await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
    if proc.returncode or not out.is_file() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        return path
    path.unlink(missing_ok=True)
    return out


async def _download(items: list[tuple[str, list[str]]], workdir: Path, max_bytes: int, data: PostData) -> None:
    """All files or a clear failure: a post with missing pictures must not be reported as done."""
    sem = asyncio.Semaphore(4)

    async def one(session, idx: int, urls: list[str]) -> MediaItem:
        last = "no address"
        async with sem:
            for url in urls:
                for attempt in range(2):
                    try:
                        path = await _download_one(session, url, workdir / f"rd_{idx}", max_bytes)
                        if path.suffix == ".gif":
                            path = await _gif_to_mp4(path)
                        return MediaItem(path, "video" if path.suffix in (".mp4", ".gif") else "photo")
                    except Exception as exc:
                        last = short_error(exc)
                        log.warning("reddit media %s failed: %s", url, last)
                        if not attempt:
                            await asyncio.sleep(1)
        raise DownloadError(last)

    async with AsyncSession(impersonate="chrome", timeout=120) as session:
        results = await asyncio.gather(*(one(session, i, u) for i, (_, u) in enumerate(items)),
                                       return_exceptions=True)
    failed = [r for r in results if isinstance(r, BaseException)]
    if failed:
        raise DownloadError(f"{len(failed)} of {len(items)} files failed: {short_error(failed[0])}")
    data.media.extend(results)


async def fetch_reddit(url: str, workdir: Path, data: PostData, max_bytes: int) -> tuple[str | None, Path | None]:
    """Fill `data`; returns (url still to be downloaded by yt-dlp or None, cookies.txt for it)."""
    # a bare image link needs no post lookup
    if _host(url) in _IMAGE_HOSTS:
        await _download([("photo", [url])], workdir, max_bytes, data)
        return None, None

    cookies, cookie_file = build_cookies(workdir)
    listing = await _get_listing(url, cookies)
    try:
        post = listing[0]["data"]["children"][0]["data"]
    except (LookupError, TypeError):
        raise DownloadError("Reddit post not found") from None
    _fill_text(listing, post, data)

    source = post
    parents = post.get("crosspost_parent_list") or []
    if parents and not media_urls(post) and not _has_reddit_video(post):
        source = parents[0]

    items = media_urls(source)
    if items:
        await _download(items, workdir, max_bytes, data)
        return None, cookie_file
    if _has_reddit_video(source):
        return urljoin("https://www.reddit.com", source.get("permalink") or post.get("permalink") or ""), cookie_file
    external = _external_url(source)
    if external:
        return external, cookie_file
    raise DownloadError("This Reddit post has no downloadable media")
