import asyncio

import pytest

from unified_core.utils import extract_urls, platform_of
from unified_services import reddit
from unified_services.models import DownloadError, PostData

SHARE = "https://www.reddit.com/r/PakistanFashionAdvice/s/PB9JcD5AwW"
FULL = "https://www.reddit.com/r/PakistanFashionAdvice/comments/abc123/title/"


def test_reddit_links_are_accepted():
    for u in (SHARE, FULL, "https://redd.it/abc123", "https://v.redd.it/xyz", "https://old.reddit.com/r/a/comments/abc/"):
        assert extract_urls(u) == [u]
        assert platform_of(u) == "reddit"
    assert extract_urls("https://reddit.com.evil.org/r/a") == []


class _Resp:
    def __init__(self, status, location=None):
        self.status_code, self.headers = status, {"location": location} if location else {}


class _Session:
    def __init__(self, resp):
        self.resp, self.asked = resp, []

    async def get(self, url, **kw):
        self.asked.append(url)
        return self.resp


def test_share_link_is_resolved():
    s = _Session(_Resp(301, FULL))
    assert reddit.post_id(asyncio.run(reddit._resolve(s, SHARE))) == "abc123"


def test_redirect_never_leaves_reddit():
    s = _Session(_Resp(302, "https://evil.example/x"))
    with pytest.raises(DownloadError):
        asyncio.run(reddit._resolve(s, SHARE))
    assert s.asked == [SHARE]


def test_blocked_share_link_asks_for_login():
    with pytest.raises(DownloadError, match="REDDIT_SESSION"):
        asyncio.run(reddit._resolve(_Session(_Resp(403)), SHARE))


def test_gallery_keeps_post_order():
    post = {
        "gallery_data": {"items": [{"media_id": "b"}, {"media_id": "a"}]},
        "media_metadata": {
            "a": {"e": "Image", "s": {"u": "https://preview.redd.it/a.jpg?s=1"}},
            "b": {"e": "AnimatedImage", "s": {"mp4": "https://preview.redd.it/b.gif?format=mp4"}},
        },
    }
    assert [k for k, _ in reddit.media_urls(post)] == ["video", "photo"]


def test_session_cookie_is_added(tmp_path, monkeypatch):
    monkeypatch.setattr(reddit.settings, "REDDIT_SESSION", "tok")
    monkeypatch.setattr(reddit.settings, "COOKIES_FILE", "")
    jar, path = reddit.build_cookies(tmp_path)
    assert jar["reddit_session"] == "tok" and "reddit_session\ttok" in path.read_text()


def test_image_post_downloads_and_fills_text(tmp_path, monkeypatch):
    async def listing(url, cookies):
        post = {"title": "Which one?", "num_comments": 2, "url": "https://i.redd.it/x.jpg"}
        comment = {"kind": "t1", "data": {"body": "The blue one", "author": "u1"}}
        return [{"data": {"children": [{"data": post}]}}, {"data": {"children": [comment]}}]

    async def fake_download(session, url, stem, max_bytes):
        path = stem.with_suffix(".jpg")
        path.write_bytes(b"img")
        return path

    monkeypatch.setattr(reddit, "_get_listing", listing)
    monkeypatch.setattr(reddit, "_download_one", fake_download)
    data = PostData(source_url=SHARE, platform="reddit")
    delegate, _ = asyncio.run(reddit.fetch_reddit(SHARE, tmp_path, data, 1000))
    assert delegate is None
    assert [m.kind for m in data.media] == ["photo"]
    assert data.caption == "Which one?" and data.comments[0].text == "The blue one"


def test_expired_cookies_are_not_sent(tmp_path):
    src = tmp_path / "c.txt"
    src.write_text(".reddit.com\tTRUE\t/\tTRUE\t1\ttoken_v2\told\n"
                   "#HttpOnly_.reddit.com\tTRUE\t/\tTRUE\t0\treddit_session\tfake\n")
    assert [r[5] for r in reddit._reddit_cookie_lines(src)] == ["reddit_session"]


def test_refusal_reports_cookie_state_without_the_value():
    for cookies, state in (({}, "NOT SET"), ({"reddit_session": "eyJsecret"}, "reddit_session set]")):
        msg = str(reddit._refused("post data", 403, cookies))
        assert state in msg and "HTTP 403" in msg and "eyJsecret" not in msg


@pytest.mark.parametrize("sep", ["\t", "    ", "\\t"])
def test_session_is_taken_from_a_pasted_cookie_file(monkeypatch, sep):
    value = "eyJ" + "a" * 30 + ".b-c_d.e"
    head = "# Netscape HTTP Cookie File\n"
    other = sep.join([".reddit.com", "TRUE", "/", "TRUE", "1", "csv", "2"])
    row = sep.join(["#HttpOnly_.reddit.com", "TRUE", "/", "TRUE", "9999999999", "reddit_session", value])
    for raw in (head + other + "\n" + row + "\n", value, f"reddit_session={value};", f'"{value}"'):
        monkeypatch.setattr(reddit.settings, "REDDIT_SESSION", raw)
        assert reddit._session_value() == value


def test_real_download_album_gif_fallback_and_html(tmp_path):
    """Against a local server: type decides the file name, bad address falls back, gif becomes mp4."""
    import io
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from PIL import Image

    def picture(fmt):
        buf = io.BytesIO()
        frames = [Image.new("RGB", (31, 21), c) for c in ("red", "blue")]
        frames[0].save(buf, fmt, **({"save_all": True, "append_images": frames[1:]} if fmt == "GIF" else {}))
        return buf.getvalue()

    files = {"/a.jpg": ("image/jpeg", picture("JPEG")), "/b.gif": ("image/gif", picture("GIF")),
             "/page.jpg": ("text/html", b"<html>")}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ctype, body = files[self.path]
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        data = PostData(source_url=SHARE, platform="reddit")
        items = [("photo", [base + "/page.jpg", base + "/a.jpg"]), ("photo", [base + "/b.gif"])]
        asyncio.run(reddit._download(items, tmp_path, 10**6, data))
        assert [(m.path.suffix, m.kind) for m in data.media] == [(".jpg", "photo"), (".mp4", "video")]
        with pytest.raises(DownloadError, match="1 of 1 files failed"):
            asyncio.run(reddit._download([("photo", [base + "/page.jpg"])], tmp_path, 10**6, data))
    finally:
        server.shutdown()
