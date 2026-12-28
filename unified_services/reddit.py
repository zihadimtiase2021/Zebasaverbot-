"""Reddit posts: share (/s/) links, images, GIFs, galleries and videos.

Reddit usually answers the post's JSON only to a logged-in browser, so the `reddit_session` cookie is used
(REDDIT_SESSION, or a cookies.txt). Videos are handed back to yt-dlp, which merges the separate audio stream.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests import AsyncSession

from unified_core.config import settings
from unified_core.utils import URL_REGEX, short_error
from unified_services.http_dl import download_file, make_client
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
def media_urls(post: dict) -> list[tuple[str, str]]:
    """Directly downloadable (kind, url) pairs: gallery, single image or GIF. Videos are not listed here."""
    meta = post.get("media_metadata") or {}
    gallery = (post.get("gallery_data") or {}).get("items") or []
    out: list[tuple[str, str]] = []
    for entry in gallery:
        item = meta.get(entry.get("media_id")) or {}
        source = item.get("s") or {}
        if item.get("e") == "AnimatedImage":
            if source.get("mp4"):
                out.append(("video", source["mp4"]))
            elif source.get("gif"):
                out.append(("photo", source["gif"]))
        elif item.get("e") == "Image" and source.get("u"):
            out.append(("photo", source["u"]))
    if out:
        return out

    url = post.get("url_overridden_by_dest") or post.get("url") or ""
    if _host(url) in _IMAGE_HOSTS and _FILE_EXT.search(urlsplit(url).path):
        images = (post.get("preview") or {}).get("images") or [{}]
        mp4 = (((images[0].get("variants") or {}).get("mp4") or {}).get("source") or {}).get("url")
        if url.lower().split("?")[0].endswith(".gif") and mp4:
            return [("video", mp4)]
        return [("video" if urlsplit(url).path.lower().endswith(".mp4") else "photo", url)]
    return []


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


async def _download(items: list[tuple[str, str]], workdir: Path, max_bytes: int, data: PostData) -> None:
    sem = asyncio.Semaphore(4)

    async def one(idx: int, kind: str, url: str) -> MediaItem | None:
        m = _FILE_EXT.search(urlsplit(url).path)
        dest = workdir / f"rd_{idx}{m.group(0).lower() if m else ('.mp4' if kind == 'video' else '.jpg')}"
        async with sem:
            try:
                await download_file(client, url, dest, max_bytes)
                return MediaItem(dest, kind)
            except DownloadError as exc:
                log.warning("skip media %s: %s", url, exc)
                return None

    async with make_client() as client:
        results = await asyncio.gather(*(one(i, k, u) for i, (k, u) in enumerate(items)))
    data.media.extend(r for r in results if r)


async def fetch_reddit(url: str, workdir: Path, data: PostData, max_bytes: int) -> tuple[str | None, Path | None]:
    """Fill `data`; returns (url still to be downloaded by yt-dlp or None, cookies.txt for it)."""
    # a bare image link needs no post lookup
    if _host(url) in _IMAGE_HOSTS:
        await _download([("photo", url)], workdir, max_bytes, data)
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
