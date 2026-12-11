"""Saved Find & replace rules: RuleBook logic, URL keywords, and the home-tab menu (add / edit / delete / toggle / run)."""
import asyncio
import json
import types

import pytest

pytest.importorskip("telethon")

from unified_services import bot_menus, find_replace as fr  # noqa: E402
from unified_services import fr_rules  # noqa: E402
from unified_services import runtime_config as rc  # noqa: E402
from unified_services.fr_rules import RuleBook  # noqa: E402
from unified_services.textreplace import apply_rules, parse_rules  # noqa: E402
from tests.test_find_replace_menu import Client, Ev, FakeBot, _data, data  # noqa: E402


def run(c):
    return asyncio.run(c)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def nosleep(_s):
        pass
    monkeypatch.setattr(asyncio, "sleep", nosleep)
    monkeypatch.setattr(fr.utils, "get_peer_id", lambda e: -(10 ** 12) - e.id)
    monkeypatch.setattr(fr.utils, "get_display_name", lambda e: e.title)

    async def nodb(*a, **k):
        return None
    monkeypatch.setattr(fr_rules.db, "set_setting", nodb, raising=False)
    monkeypatch.setattr(fr_rules.db, "get_setting", nodb, raising=False)


# ---------------------------------------------------------------- engine: URL keywords
def sub(raw, rule):
    return apply_rules(raw, [], parse_rules(rule))[0]


def test_url_keyword_matches_scheme_www_and_path():
    assert sub("join https://t.me/old now", "t.me/old => t.me/new") == "join https://t.me/new now"
    assert sub("http://www.t.me/old/55", "https://t.me/old => https://t.me/new") == "https://t.me/new/55"
    assert sub("go T.ME/OLD", "t.me/old => t.me/new") == "go t.me/new"


def test_url_keyword_never_touches_other_names():
    assert sub("https://t.me/older", "t.me/old => t.me/new") == "https://t.me/older"
    assert sub("at.me/old and t.me/old-x", "t.me/old => t.me/new") == "at.me/old and t.me/old-x"


def test_url_removal_takes_the_whole_link():
    assert sub("see https://t.me/old/55?x=1 ok", "t.me/old =>") == "see ok"
    assert sub("x t.me/old y", "t.me/old =>") == "x y"


def test_pipe_inside_a_keyword_is_not_a_separator():
    assert sub("a|b here", "a|b => c") == "c here"
    assert sub("foo here", "foo | bar") == "bar here"


# ---------------------------------------------------------------- RuleBook
def test_add_update_edit_delete_toggle():
    b = RuleBook()
    assert b.add("@a1 => @b1\n01631275156 =>") == (2, 0, [])
    assert b.add("@A1 => @b2") == (0, 1, [])                      # same keyword (any case) -> updated
    assert [i["new"] for i in b.items] == ["@b2", ""]
    assert not b.toggle(0) and b.active()[0].old == "01631275156"
    b.edit(1, "01631275156 => 0170")
    assert b.items[1]["new"] == "0170"
    with pytest.raises(ValueError):
        b.edit(1, "@a1 => x")                                      # clashes with rule #1
    with pytest.raises(ValueError):
        b.edit(1, "a => b\nc => d")
    assert b.delete(0)["old"] == "@a1" and len(b) == 1
    with pytest.raises(IndexError):
        b.delete(5)
    assert b.clear() == 1 and len(b) == 0


def test_bad_input_is_refused_and_changes_nothing():
    b = RuleBook()
    b.add("@a1 => @b1")
    for bad in ("x", "hello hello => hello hello", ""):
        with pytest.raises(ValueError):
            b.add(bad)
    with pytest.raises(ValueError):
        b.add("\n".join(f"kw{i} => n{i}" for i in range(40)))
    assert [i["old"] for i in b.items] == ["@a1"]


def test_growing_replacement_warns():
    _, _, warns = RuleBook().add("foo => foo bar")
    assert warns and "repeat" in warns[0]


def test_save_and_load_roundtrip_through_saved_messages():
    store = {}

    class UB:
        async def send_message(self, chat, text, parse_mode=None):
            store["m"] = text
            return types.SimpleNamespace(id=7)

        async def edit_message(self, chat, mid, text, parse_mode=None):
            store["m"] = text

        async def iter_messages(self, chat, search=None, limit=None):
            if "m" in store:
                yield types.SimpleNamespace(id=7, out=True, raw_text=store["m"])

    b = RuleBook(UB())
    b.add("@a1 => @b1\nশব্দ =>")
    b.toggle(1)
    b.last_chat = "@zdzim"
    run(b.save())
    b.add("zz => yy")
    run(b.save())                                                   # second save edits the same message
    assert fr_rules.TAG in store["m"]
    c = RuleBook(UB())
    run(c.load())
    assert [(i["old"], i["new"], i["on"]) for i in c.items] == [("@a1", "@b1", True), ("শব্দ", "", False), ("zz", "yy", True)]
    assert c.last_chat == "@zdzim"


def test_too_big_list_is_refused():
    b = RuleBook()
    big = "\n".join(f"{'k' * 190}{i:02d} => {'v' * 190}" for i in range(30))
    with pytest.raises(ValueError):
        b.add(big)
    assert len(b) == 0


# ---------------------------------------------------------------- menu
def make(texts=("Order @rk09444 now call 01631275156", "nothing here", "@rk09444 https://t.me/oldch/3")):
    rt = rc.RuntimeConfig(None, types.SimpleNamespace(**{k: False for k in rc.TOGGLES}, **{k: 5 for k in rc.NUMBERS}))
    client = Client(list(texts))
    fw = types.SimpleNamespace(routes=[], bans=[], strip_links=False, mixing=False, userbot=client,
                               _fmt_routes=lambda: "routes")
    app = types.SimpleNamespace(runtime=rt, forwarder=fw, pipeline=None)
    bot = FakeBot()
    bot_menus.register_bot_menus(app, bot, lambda uid: uid == 1)
    return client, bot.h["cb"], bot.h["nm"]


def labels(ev, i=-1):
    return [getattr(b, "text", None) or b[0] for row in ev.out[i][2] for b in row]


def add(cb, nm, text):
    run(cb(Ev(b"m:xra")))
    ev = Ev(text=text)
    run(nm(ev))
    return ev


def test_home_tab_add_edit_toggle_delete_and_clear():
    client, cb, nm = make()
    ev = Ev(b"m:xr")
    run(cb(ev))
    assert "0 saved rule" in ev.out[0][1] and b"m:xra" in data(ev)

    ev = add(cb, nm, "@rk09444 => @lovebirds25\n01631275156 =>\nhttps://t.me/oldch => https://t.me/newch")
    assert "Added <b>3</b>" in ev.out[0][1] and "3 saved rule" in ev.out[1][1]

    ev = Ev(b"m:xr")
    run(cb(ev))
    keys = [d for d in data(ev) if d.startswith(b"m:xrt:")]
    assert len(keys) == 3 and "1. ✅" in ev.out[0][1]

    ev2 = Ev(keys[1])                                              # tap = switch OFF
    run(cb(ev2))
    assert "<b>2</b> ON" in ev2.out[0][1] and "⏸" in ev2.out[0][1]

    ev3 = Ev(data(ev)[[d.startswith(b"m:xre:") for d in data(ev)].index(True)])     # edit rule 1
    run(cb(ev3))
    assert "Edit rule #1" in ev3.out[0][1]
    ev4 = Ev(text="@rk09444 => @edited")
    run(nm(ev4))
    assert "Rule #1 saved" in ev4.out[0][1] and "@edited" in ev4.out[1][1]

    ev5 = Ev(b"m:xr")
    run(cb(ev5))
    dele = [d for d in data(ev5) if d.startswith(b"m:xrd:")][2]                   # delete the third
    ev6 = Ev(dele)
    run(cb(ev6))
    assert "2 saved rule" in ev6.out[-1][1]

    ev7 = Ev(dele)                                                  # the same old button again: list changed -> refused
    run(cb(ev7))
    assert ev7.out[0][0] == "answer" and "changed" in ev7.out[0][1] and "2 saved rule" in ev7.out[1][1]

    ev8 = Ev(b"m:xrc")
    run(cb(ev8))
    assert b"m:xrcy" in data(ev8)
    ev9 = Ev(b"m:xrcy")
    run(cb(ev9))
    assert "0 saved rule" in ev9.out[0][1]


def test_bad_rules_can_be_retried_and_changes_nothing():
    client, cb, nm = make()
    run(cb(Ev(b"m:xr")))
    run(cb(Ev(b"m:xra")))
    ev = Ev(text="a")
    run(nm(ev))
    assert "too short" in ev.out[0][1] and "Try again" in ev.out[0][1]
    ev = Ev(text="@x1 => @y1")                                      # still waiting: the retry works
    run(nm(ev))
    assert "Added <b>1</b>" in ev.out[0][1]


def test_run_saved_rules_count_then_replace_and_remembers_the_chat():
    client, cb, nm = make()
    add(cb, nm, "@rk09444 => @lovebirds25\n01631275156 =>\nhttps://t.me/oldch => https://t.me/newch")
    ev = Ev(b"m:xrg")
    run(cb(ev))
    assert "Run 3 rule" in ev.out[0][1] and "Same chat" not in "".join(labels(ev))
    ev = Ev(text="https://t.me/zdzim/1")
    run(nm(ev))
    assert "@lovebirds25" in ev.out[0][1] and b"m:frepc" in data(ev) and b"m:frepy" in data(ev)

    ev = Ev(b"m:frepc")
    run(cb(ev))
    assert "Count finished" in ev.out[-1][1] and "<b>2</b>" in ev.out[-1][1] and client.edits == []
    assert b"m:xr" in [_data(b) for row in ev.out[-1][2] for b in row]        # result goes back to the tab

    ev = Ev(b"m:frepy")
    run(cb(ev))
    assert client.edits == [(1, "Order @lovebirds25 now call"), (3, "@lovebirds25 https://t.me/newch/3")]

    ev = Ev(b"m:xrg")                                               # next time: one tap for the same chat
    run(cb(ev))
    assert any("Same chat" in t for t in labels(ev))
    ev = Ev(b"m:xrl")
    run(cb(ev))
    assert b"m:frepy" in data(ev)


def test_run_uses_only_the_rules_that_are_on_and_refuses_an_empty_list():
    client, cb, nm = make()
    ev = Ev(b"m:xrg")
    run(cb(ev))
    assert ev.out[0][0] == "answer" and ev.out[0][2]
    add(cb, nm, "@rk09444 => @lovebirds25\n01631275156 =>")
    keys = [d for d in data(_last(cb)) if d.startswith(b"m:xrt:")]
    run(cb(Ev(keys[0])))                                            # rule 1 OFF
    run(cb(Ev(b"m:xrg")))
    run(nm(Ev(text="@zdzim")))
    run(cb(Ev(b"m:frepy")))
    assert client.edits == [(1, "Order @rk09444 now call")]          # only the number was removed


def _last(cb):
    ev = Ev(b"m:xr")
    run(cb(ev))
    return ev


def test_rules_survive_a_restart_of_the_menu(monkeypatch):
    """A new menu instance (new process) reads the saved list back."""
    store = {}

    class UB(Client):
        async def send_message(self, chat, text, parse_mode=None):
            store["m"] = text
            return types.SimpleNamespace(id=9)

        async def edit_message(self, chat, mid, text=None, **kw):
            if mid == 9:
                store["m"] = text
            else:
                self.edits.append((mid, text))

        async def iter_messages(self, chat, search=None, limit=None, reverse=False):
            if search is not None:
                if "m" in store:
                    yield types.SimpleNamespace(id=9, out=True, raw_text=store["m"])
                return
            async for m in super().iter_messages(chat, reverse=reverse):
                yield m

    def boot():
        rt = rc.RuntimeConfig(UB(["x"]), types.SimpleNamespace(**{k: False for k in rc.TOGGLES}, **{k: 5 for k in rc.NUMBERS}))
        app = types.SimpleNamespace(runtime=rt, forwarder=types.SimpleNamespace(routes=[], bans=[], strip_links=False,
                                    mixing=False, userbot=rt.userbot, _fmt_routes=lambda: "r"), pipeline=None)
        bot = FakeBot()
        bot_menus.register_bot_menus(app, bot, lambda uid: uid == 1)
        return bot.h["cb"], bot.h["nm"]

    cb, nm = boot()
    add(cb, nm, "@keep1 => @kept1")
    cb2, _ = boot()
    ev = Ev(b"m:xr")
    run(cb2(ev))
    assert "@keep1" in ev.out[0][1] and "@kept1" in ev.out[0][1]
