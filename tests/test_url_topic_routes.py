import asyncio
from types import SimpleNamespace as NS

import pytest
from telethon import utils
from telethon.tl import types

from unified_core.utils import url_matches, url_rule
from unified_services import pipeline as pl
from unified_services import runtime_config as rc

MAIN = types.Channel(id=1, title="Main", photo=types.ChatPhotoEmpty(), date=None, broadcast=True)
FORUM = types.Channel(id=2, title="Forum", photo=types.ChatPhotoEmpty(), date=None, megagroup=True, forum=True)


def make():
    pipe = pl.Pipeline(None, MAIN, None, False, NS())
    rt = rc.RuntimeConfig(userbot=None, cfg=NS())
    rt.bind(NS(pipeline=pipe, ignored_chats={utils.get_peer_id(MAIN)}))

    async def save():
        pass

    async def lookup(raw):
        return FORUM if "2" in str(raw) or raw == "forum" else MAIN

    rt.save, rt._channel = save, lookup
    return rt, pipe


def test_url_matching():
    rule = url_rule("https://www.twitter.com/NASA/")
    assert rule == "x.com/nasa"
    assert url_matches("https://x.com/NASA/status/1", rule)
    assert not url_matches("https://x.com/nasa_fan/status/1", rule)
    assert not url_matches("https://notx.com/nasa", rule)
    with pytest.raises(ValueError):
        url_rule("reddit")


def test_platform_and_url_routes_with_topics():
    rt, pipe = make()
    fid = utils.get_peer_id(FORUM)

    async def run():
        assert "topic 5" in await rc.handle_command(rt, ".route reddit @forum/5")
        assert "topic 7" in await rc.handle_command(rt, ".route reddit.com/r/pics @forum/7")
        assert pipe.route_for("https://www.reddit.com/r/pics/comments/a") == (FORUM, 7)
        assert pipe.route_for("https://reddit.com/r/other") == (FORUM, 5)
        assert pipe.route_for("https://youtu.be/a") is None
        await rc.handle_command(rt, ".route reddit off")
        assert fid in rt.app.ignored_chats  # still used by the URL rule
        await rc.handle_command(rt, ".route reddit.com/r/pics off")
        assert fid not in rt.app.ignored_chats and pipe.url_targets == {} and rt.saved["ROUTE_TOPICS"] == {}
        with pytest.raises(ValueError):
            await rt.set_route("reddit", "@main/3")  # not a forum

    asyncio.run(run())


def test_restart_restores_topics(monkeypatch):
    rt, pipe = make()
    fid = utils.get_peer_id(FORUM)
    rt.saved = {"ROUTES": {"reddit": fid}, "ROUTE_TOPICS": {"reddit": 5}, "URL_ROUTES": {"x.com/nasa": [fid, 7]}}

    async def resolve(client, chat):
        return FORUM

    monkeypatch.setattr("unified_core.tg.resolve_peer", resolve)
    asyncio.run(rt.load_routes())
    assert pipe.route_for("https://redd.it/a") == (FORUM, 5)
    assert pipe.route_for("https://x.com/nasa/status/1") == (FORUM, 7)


def test_upload_goes_into_the_topic():
    sent = []

    async def send_file(dest, target, **kw):
        sent.append(kw.get("reply_to"))
        return NS(id=1)

    pipe = pl.Pipeline(NS(send_file=send_file), MAIN, None, False, NS())
    asyncio.run(pipe._upload([("a.jpg", "photo")], "c", FORUM, 5))
    asyncio.run(pipe._upload([("a.jpg", "photo")], "c", FORUM, 1))
    assert sent == [5, None]
