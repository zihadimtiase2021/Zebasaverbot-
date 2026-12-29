import asyncio

import pytest

from unified_core.utils import extract_urls, normalize_url, split_url_and_caption
from unified_services import generic
from unified_services.models import DownloadError


def test_any_site_only_when_asked():
    url = "https://example.org/watch?t=5"
    assert extract_urls(url) == []
    assert split_url_and_caption(url + " my text", any_site=True) == ([url], "my text")
    assert normalize_url(url) != normalize_url("https://example.org/watch?t=6")


def test_find_streams_in_scripts():
    page = r'<video src="/v/a.mp4"></video><script>x={"hls":"https:\/\/cdn.example.org\/m.m3u8?a=1\u0026b=2"}</script>'
    assert generic.find_streams(page, "https://example.org/p") == [
        "https://cdn.example.org/m.m3u8?a=1&b=2", "https://example.org/v/a.mp4"]


@pytest.mark.parametrize("url", ["http://127.0.0.1/a", "http://169.254.169.254/x", "http://10.0.0.1/", "file:///etc/passwd"])
def test_private_addresses_are_refused(url):
    with pytest.raises(DownloadError):
        asyncio.run(generic.check_public(url))


def test_quality_options_have_sizes_and_selectors():
    from unified_services.quality import build_options

    info = {"duration": 100, "formats": [
        {"format_id": "a", "vcodec": "none", "acodec": "aac", "tbr": 128},
        {"format_id": "360", "height": 360, "vcodec": "avc1", "acodec": "aac", "tbr": 800},
        {"format_id": "1080", "height": 1080, "vcodec": "avc1", "acodec": "none", "filesize": 50_000_000},
    ]}
    big, small = build_options(info)
    assert (big.label, big.size, big.fmt) == ("1080p", 51_600_000, "1080+ba/1080/b[height<=1080]")
    assert (small.label, small.size) == ("360p", 10_000_000)


def test_dl_shows_menu_then_q_queues_the_choice(monkeypatch):
    from types import SimpleNamespace as NS

    from unified_services import quality
    from unified_services import userbot_handlers as uh

    handlers, jobs, sent, deleted = [], [], [], []

    class Note:
        id = 50

        async def edit(self, text, **kw):
            sent.append(text)

    class Userbot:
        def on(self, _event):
            return lambda f: handlers.append(f) or f

        async def send_message(self, where, text, **kw):
            sent.append(text)
            return Note()

        async def delete_messages(self, chat, ids):
            deleted.extend(ids)

    async def probe(url):
        return "Clip", [quality.Option("720p", 9_000_000, "a"), quality.Option("360p", None, "b")]

    async def no(*a):
        return False

    async def nothing():
        pass

    for name in ("is_auto_chat", "is_dlauto_chat", "get_auto_global"):
        monkeypatch.setattr(uh.db, name, no)
    monkeypatch.setattr(quality, "probe", probe)
    app = NS(userbot=Userbot(), me_id=1, ignored_chats=set(), queue=NS(enqueue=lambda j: jobs.append(j) or True))
    uh.register_userbot_handlers(app)
    handle = handlers[0]

    def event(text):
        return NS(raw_text=text, chat_id=1, id=7, file=None, delete=nothing, edit=Note().edit,
                  message=NS(reply_to_msg_id=None, grouped_id=None, photo=None, video=None, document=None, media=None))

    async def run():
        await handle(event(".dl https://example.org/watch?v=1"))
        await asyncio.sleep(0.05)
        assert not jobs and "720p" in sent[-1] and ".q 1" in sent[-1]
        await handle(event(".q 9"))
        assert not jobs
        await handle(event(".q 2"))
        assert [(j.url, j.fmt, j.force) for j in jobs] == [("https://example.org/watch?v=1", "b", True)]
        assert deleted == [50, 7]

    asyncio.run(run())
