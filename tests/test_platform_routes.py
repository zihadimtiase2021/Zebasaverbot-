import asyncio
from types import SimpleNamespace as NS

import pytest
from telethon import utils
from telethon.tl import types

from unified_services import runtime_config as rc
from unified_services.pipeline import platform_of


def channel(n, title):
    return types.Channel(id=n, title=title, photo=types.ChatPhotoEmpty(), date=None, broadcast=True)


MAIN, REDDIT = channel(1, "Main"), channel(2, "Reddit dump")


def make():
    pipe = NS(target=MAIN, comment_chat=None, platform_targets={})
    rt = rc.RuntimeConfig(userbot=None, cfg=NS())
    rt.bind(NS(pipeline=pipe, ignored_chats={utils.get_peer_id(MAIN)}))

    async def save():
        pass

    async def lookup(raw):
        return {"@r": REDDIT, "@main": MAIN}[raw]

    rt.save, rt._channel = save, lookup
    return rt, pipe


def test_set_and_remove_a_platform_channel():
    rt, pipe = make()
    rid, mid = utils.get_peer_id(REDDIT), utils.get_peer_id(MAIN)

    async def run():
        answer = await rc.handle_command(rt, ".route reddit @r")
        assert "Reddit dump" in answer and pipe.platform_targets == {"reddit": REDDIT}
        assert rt.saved["ROUTES"] == {"reddit": rid} and rid in rt.app.ignored_chats
        assert "Reddit dump" in await rc.handle_command(rt, ".route")
        await rc.handle_command(rt, ".route reddit off")
        assert pipe.platform_targets == {} and rt.saved["ROUTES"] == {} and rt.app.ignored_chats == {mid}
        await rt.set_route("x", "@main")  # alias; removing it must not un-ignore the main channel
        await rt.set_route("twitter", None)
        assert rt.app.ignored_chats == {mid}
        with pytest.raises(ValueError):
            await rt.set_route("myspace", "@r")

    asyncio.run(run())


def test_every_platform_name_matches_the_link_detector():
    for url, key in (("https://x.com/a/status/1", "twitter"), ("https://redd.it/a", "reddit"),
                     ("https://xhamster.com/videos/a", "xhamster"), ("https://youtu.be/a", "youtube"),
                     ("https://example.org/v", "generic")):
        assert platform_of(url) == key and key in rc.PLATFORMS


@pytest.mark.parametrize("url,dest,expected", [
    ("https://redd.it/abc", None, REDDIT),
    ("https://youtu.be/abc", None, MAIN),
    ("https://redd.it/abc", -500, -500),  # a .dlauto chat still gets its own post
])
def test_upload_goes_to_the_platform_channel(monkeypatch, tmp_path, url, dest, expected):
    from unified_services import pipeline as pl
    from unified_services.models import MediaItem, PostData

    async def fetch(u, workdir, userbot, max_bytes, **kw):
        f = workdir / "a.jpg"
        f.write_bytes(b"x")
        return PostData(source_url=u, platform="t", media=[MediaItem(f, "photo")])

    async def translate(text):
        return None

    async def nothing(*a, **kw):
        pass

    monkeypatch.setattr(pl, "fetch_post", fetch)
    monkeypatch.setattr(pl.db, "claim", nothing, raising=False)
    pipe = pl.Pipeline(None, MAIN, None, False, NS(translate=translate))
    pipe.platform_targets["reddit"] = REDDIT
    sent = []

    async def upload(files, caption, target):
        sent.append(target)
        return [NS(id=9)]

    pipe._upload, pipe._finish = upload, nothing
    result = asyncio.run(pipe._execute(pl.Job(url=url, dest_chat=dest), tmp_path, "k"))
    assert sent == [expected] and result.status == "done"
    assert result.link == ("" if dest else f"https://t.me/c/{expected.id}/9")
