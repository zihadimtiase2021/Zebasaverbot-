"""The "Where posts go" screen: pick a platform, then tap a chat and a topic."""
import asyncio
from types import SimpleNamespace as NS

from unified_services.bot_menus import register_bot_menus


class Bot:
    def __init__(self):
        self.h = {}

    def on(self, builder):
        return lambda fn: self.h.setdefault(fn.__name__, fn)


class Ev:
    sender_id, is_private, media = 1, True, None

    def __init__(self, data=b"", text=""):
        self.data, self.raw_text, self.out = data, text, []

    async def edit(self, text, buttons=None, **kw):
        self.out.append((text, buttons))

    respond = reply = edit

    async def answer(self, *a, **kw):
        pass


def test_choose_destinations_by_tapping():
    saved = []

    async def list_chats():
        return [{"id": -1002, "name": "Forum", "kind": "forum"}]

    async def list_topics(chat):
        return [(5, "Videos")]

    async def set_route(platform, dest):
        saved.append((platform, dest))
        return "Forum"

    async def set_url_route(rule, dest):
        saved.append((rule, dest))
        return "Forum"

    rt = NS(cfg=NS(), list_chats=list_chats, list_topics=list_topics, set_route=set_route,
            set_url_route=set_url_route, route_titles=lambda: {}, url_route_titles=lambda: {},
            target_info=lambda: {"id": 1, "title": "Main"})
    bot = Bot()
    register_bot_menus(NS(runtime=rt), bot, lambda uid: True)
    cb, typed = bot.h["on_cb"], bot.h["on_text"]

    async def run():
        for data in (b"m:pl", b"m:plp:reddit", b"m:dp:0", b"m:dt:5", b"m:plp:youtube", b"m:dx", b"m:ura"):
            ev = Ev(data)
            await cb(ev)
            assert ev.out or data == b"m:dx"
        ev = Ev(text="https://x.com/NASA")
        await typed(ev)
        assert "x.com/nasa" in ev.out[-1][0]
        await cb(Ev(b"m:dp:0"))
        await cb(Ev(b"m:dt:0"))

    asyncio.run(run())
    assert saved == [("reddit", "-1002/5"), ("youtube", None), ("x.com/nasa", "-1002")]
