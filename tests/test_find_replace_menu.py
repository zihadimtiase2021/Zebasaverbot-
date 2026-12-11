"""Find & replace in the control-bot menu: chat -> rules -> confirm (count only / replace now), errors and expiry."""
import asyncio
import time
import types

import pytest

pytest.importorskip("telethon")

from unified_services import bot_menus, find_replace as fr  # noqa: E402
from unified_services import runtime_config as rc  # noqa: E402

EXAMPLE = 'Keyword:\n1. @rk09444 replace with "@lovebirds25"\n2. 01631275156 replace with ""'


class FakeBot:
    def __init__(self):
        self.h = {}
        self.func = {}            # the event filter (func=...) of every handler

    def on(self, spec):
        # real telethon event builders (a stubbed telethon returns ("cb"|"nm", kwargs) tuples)
        key = spec[0] if isinstance(spec, tuple) else ("cb" if type(spec).__name__ == "CallbackQuery" else "nm")

        def deco(fn):
            self.h[key] = fn
            self.func[key] = getattr(spec, "func", None)
            return fn
        return deco


class Ev:
    def __init__(self, data=b"", text="", uid=1):
        self.data, self.raw_text, self.sender_id, self.chat_id, self.out = data, text, uid, uid, []

    async def edit(self, text, buttons=None):
        self.out.append(("edit", text, buttons))

    async def respond(self, text, buttons=None):
        self.out.append(("respond", text, buttons))

    async def answer(self, text="", alert=False):
        self.out.append(("answer", text, alert))


class Ent:
    def __init__(self, id, username=None, title="Zdzim"):
        self.id, self.username, self.title = id, username, title


class Client:
    def __init__(self, texts):
        self.texts, self.edits = texts, []

    async def get_entity(self, ref):
        if ref == "zdzim":
            return Ent(2940625991, "zdzim")
        raise ValueError(ref)

    async def get_dialogs(self):
        pass

    async def get_messages(self, chat, limit=0):
        return types.SimpleNamespace(total=len(self.texts))

    async def iter_messages(self, chat, reverse=False):
        for i, t in enumerate(self.texts, 1):
            yield types.SimpleNamespace(id=i, raw_text=t, entities=[], media=None)

    async def edit_message(self, chat, id, text=None, **kw):
        self.edits.append((id, text))


class FW:
    routes, bans, strip_links, mixing = [], [], False, False

    def __init__(self, client):
        self.userbot = client

    def _fmt_routes(self):
        return "routes"


def make(texts=("Order @rk09444 now call 01631275156", "nothing here", "@rk09444")):
    rt = rc.RuntimeConfig(None, types.SimpleNamespace(**{k: False for k in rc.TOGGLES}, **{k: 5 for k in rc.NUMBERS}))
    client = Client(list(texts))
    app = types.SimpleNamespace(runtime=rt, forwarder=FW(client), pipeline=None)
    bot = FakeBot()
    bot_menus.register_bot_menus(app, bot, lambda uid: uid == 1)
    make.bot = bot
    return client, bot.h["cb"], bot.h["nm"]


def run(c):
    return asyncio.run(c)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def nosleep(_s):
        pass
    monkeypatch.setattr(asyncio, "sleep", nosleep)
    monkeypatch.setattr(fr.utils, "get_peer_id", lambda e: -(10 ** 12) - e.id)
    monkeypatch.setattr(fr.utils, "get_display_name", lambda e: e.title)


def _data(btn):
    """callback data of a button: a (text, data) tuple with a stubbed telethon, a KeyboardButtonCallback with the real one"""
    return btn[1] if isinstance(btn, tuple) else getattr(btn, "data", None) or btn.type.data


def data(ev, i=0):
    return [_data(b) for row in ev.out[i][2] for b in row]


def start(cb, nm):
    run(cb(Ev(b"m:frep")))
    ev = Ev(text="https://t.me/zdzim/1")
    run(nm(ev))
    return ev


def test_find_replace_has_its_own_tab_not_a_forward_button():
    _, cb, _ = make()
    ev = Ev(b"m:fw")
    run(cb(ev))
    assert b"m:frep" not in data(ev)                    # it moved to the home tab
    ev = Ev(b"m:xr")
    run(cb(ev))
    assert b"m:xca" in data(ev) and b"m:frep" in data(ev)      # add chat URL / one-time rules


def test_full_flow_count_then_replace():
    client, cb, nm = make()
    ev = Ev(b"m:frep")
    run(cb(ev))
    assert "Find" in ev.out[0][1] and "Step 1/2" in ev.out[0][1]
    ev = Ev(text="https://t.me/zdzim/1")
    run(nm(ev))
    assert "Step 2/2" in ev.out[0][1] and "@new_name" in ev.out[0][1]
    ev = Ev(text=EXAMPLE)
    run(nm(ev))
    assert "@rk09444" in ev.out[0][1] and "@lovebirds25" in ev.out[0][1] and "Zdzim" in ev.out[0][1]
    assert b"m:frepc" in data(ev) and b"m:frepy" in data(ev)

    ev = Ev(b"m:frepc")                                             # count only
    run(cb(ev))
    last = ev.out[-1]
    assert "Count finished" in last[1] and "<b>2</b>" in last[1] and client.edits == []
    assert b"m:frepy" in [_data(b) for row in last[2] for b in row]     # can be started for real from here

    ev = Ev(b"m:frepy")                                             # replace now
    run(cb(ev))
    assert client.edits == [(1, "Order @lovebirds25 now call"), (3, "@lovebirds25")]
    assert "finished" in ev.out[-1][1] and "edited: <b>2</b>" in ev.out[-1][1]

    ev = Ev(b"m:frepy")                                             # the confirmation is used up
    run(cb(ev))
    assert ev.out[0][0] == "answer" and "expired" in ev.out[0][1] and ev.out[0][2]


def test_bad_chat_and_bad_rules_can_be_retried():
    client, cb, nm = make()
    run(cb(Ev(b"m:frep")))
    ev = Ev(text="https://t.me/nobodyhere/1")
    run(nm(ev))
    assert "not found" in ev.out[0][1] and "Try again" in ev.out[0][1]
    ev = Ev(text="hello there")
    run(nm(ev))
    assert "Try again" in ev.out[0][1]
    ev = Ev(text="@zdzim")                                         # the third try is fine
    run(nm(ev))
    assert "Step 2/2" in ev.out[0][1]
    ev = Ev(text="a")                                              # keyword too short
    run(nm(ev))
    assert "too short" in ev.out[0][1] and "Try again" in ev.out[0][1]
    ev = Ev(text="@rk09444 => @new1")
    run(nm(ev))
    assert b"m:frepy" in data(ev) and client.edits == []


def test_cancel_drops_the_plan_and_stale_plans_expire(monkeypatch):
    client, cb, nm = make()
    start(cb, nm)
    run(nm(Ev(text="@rk09444 => @new1")))
    ev = Ev(b"m:frepx")                                           # Cancel on the confirmation screen
    run(cb(ev))
    assert "chat(s)" in ev.out[0][1]                  # back on the Find & replace tab
    ev = Ev(b"m:frepy")
    run(cb(ev))
    assert "expired" in ev.out[0][1] and client.edits == []

    start(cb, nm)
    run(nm(Ev(text="@rk09444 => @new1")))
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + bot_menus.__dict__.get("PLAN_TTL", 600) + 700)
    ev = Ev(b"m:frepc")
    run(cb(ev))
    assert "expired" in ev.out[0][1] and client.edits == []


def test_non_admin_is_refused_and_stop_without_run_is_harmless():
    _, cb, nm = make()
    ev = Ev(b"m:frep", uid=2)
    run(cb(ev))
    assert ev.out[0][1] == "Unauthorized"
    ev = Ev(b"m:freps")
    run(cb(ev))
    assert "Nothing is running" in ev.out[0][1]


def test_a_failed_first_edit_does_not_leave_the_run_locked():
    """If Telegram refuses the very first 'Replacing...' edit, the next try must not say 'already running'."""
    client, cb, nm = make()
    start(cb, nm)
    run(nm(Ev(text="@rk09444 => @new1")))

    class Broken(Ev):
        async def edit(self, text, buttons=None):
            raise RuntimeError("telegram said no")

    run(cb(Broken(b"m:frepc")))               # the menu logs the failure and answers; it must not keep the lock
    ev = Ev(b"m:frepc")                       # the plan is still there (count only keeps it) and nothing is locked
    run(cb(ev))
    assert all("already running" not in str(o[1]) for o in ev.out)
    assert "Count finished" in ev.out[-1][1]


def test_result_is_sent_as_a_new_message_when_the_progress_message_cannot_be_edited():
    client, cb, nm = make()
    start(cb, nm)
    run(nm(Ev(text="@rk09444 => @new1")))

    class FlakyFinalEdit(Ev):
        async def edit(self, text, buttons=None):
            if "Count finished" in text:
                raise RuntimeError("message not found")
            await super().edit(text, buttons)

    ev = FlakyFinalEdit(b"m:frepc")
    run(cb(ev))
    assert ev.out[-1][0] == "respond" and "Count finished" in ev.out[-1][1]
