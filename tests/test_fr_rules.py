"""Saved Find & replace rules: RuleBook logic, URL keywords, and the home-tab menu (add / edit / delete / toggle / run)."""
import asyncio
import json
import types

import pytest

pytest.importorskip("telethon")

from unified_services import bot_menus, find_replace as fr  # noqa: E402
from unified_services import fr_rules  # noqa: E402
from unified_services import runtime_config as rc  # noqa: E402
from unified_services.fr_rules import RuleBook, RuleList  # noqa: E402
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


# ---------------------------------------------------------------- RuleList (the rules of ONE chat)
def test_add_update_edit_delete_toggle():
    b = RuleList()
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
    b = RuleList()
    b.add("@a1 => @b1")
    for bad in ("x", "hello hello => hello hello", ""):
        with pytest.raises(ValueError):
            b.add(bad)
    with pytest.raises(ValueError):
        b.add("\n".join(f"kw{i} => n{i}" for i in range(40)))
    assert [i["old"] for i in b.items] == ["@a1"]


def test_growing_replacement_warns():
    _, _, warns = RuleList().add("foo => foo bar")
    assert warns and "repeat" in warns[0]


# ---------------------------------------------------------------- RuleBook (many chats, each with its own rules)
def test_chat_key_is_the_same_for_every_spelling_of_a_chat():
    k = fr_rules.chat_key
    assert k("https://t.me/zdzim/1") == k("@Zdzim") == k("t.me/zdzim/13044") == k("https://t.me/s/zdzim") == "zdzim"
    assert k("https://t.me/c/2940625991/17") == "c/2940625991"


def test_parse_blocks_groups_rules_under_their_chat():
    blocks = fr_rules.parse_blocks("https://t.me/zdzim/1\n@a1 => @b1\n01631275156 =>\n@other\nx1 => y1\nhttps://t.me/third/9")
    assert blocks == [("https://t.me/zdzim/1", "@a1 => @b1\n01631275156 =>"), ("@other", "x1 => y1"),
                      ("https://t.me/third/9", "")]
    with pytest.raises(ValueError):
        fr_rules.parse_blocks("@a1 => @b1")                        # rules before any chat
    with pytest.raises(ValueError):
        fr_rules.parse_blocks("")
    assert not fr_rules.is_chat_line("@a1 => @b1") and fr_rules.is_chat_line("t.me/x/5")


def test_every_chat_keeps_its_own_rules():
    bk = RuleBook()
    assert bk.add_chat("https://t.me/zdzim/1") == (0, True)
    assert bk.add_chat("@other") == (1, True)
    assert bk.add_chat("https://t.me/ZDZIM/77", "Zdzim") == (0, False)         # same chat: not added twice, name filled in
    bk.chats[0].rules.add("@a1 => @b1")
    bk.chats[1].rules.add("@a1 => @c1\n01631275156 =>")
    assert [len(c.rules) for c in bk.chats] == [1, 2] and bk.chats[0].rules.items[0]["new"] == "@b1"
    assert bk.chats[0].name == "Zdzim" and bk.total_rules() == 3
    bk.chats[1].rules.set_all(False)
    assert [c.url for c in bk.runnable()] == ["https://t.me/zdzim/1"]
    bk.set_url(1, "@moved")
    with pytest.raises(ValueError):
        bk.set_url(1, "https://t.me/zdzim/5")                               # that chat is already #1
    assert bk.remove_chat(0).url.endswith("zdzim/1") and len(bk) == 1
    with pytest.raises(IndexError):
        bk.chat(5)
    with pytest.raises(ValueError):
        bk.add_chat("   ")
    for i in range(fr_rules.MAX_CHATS):
        try:
            bk.add_chat(f"@chat{i:03d}")
        except ValueError:
            break
    with pytest.raises(ValueError):
        bk.add_chat("@onetoomany")


class UB:
    """Saved Messages of a fake account: keeps every message that was sent."""
    def __init__(self):
        self.msgs, self.next = {}, 100

    async def send_message(self, chat, text, parse_mode=None):
        self.next += 1
        self.msgs[self.next] = text
        return types.SimpleNamespace(id=self.next)

    async def edit_message(self, chat, mid, text, parse_mode=None):
        self.msgs[mid] = text

    async def delete_messages(self, chat, ids):
        for i in ids:
            self.msgs.pop(i, None)

    async def iter_messages(self, chat, search=None, limit=None):
        for mid in sorted(self.msgs, reverse=True):
            yield types.SimpleNamespace(id=mid, out=True, raw_text=self.msgs[mid])


def test_save_and_load_roundtrip_through_saved_messages():
    ub = UB()
    b = RuleBook(ub)
    b.add_chat("@zdzim", "Zdzim")
    b.chats[0].rules.add("@a1 => @b1\nশব্দ =>")
    b.chats[0].rules.toggle(1)
    b.add_chat("https://t.me/other/3")
    b.chats[1].rules.add("zz => yy")
    run(b.save())
    b.chats[1].rules.add("qq => rr")
    run(b.save())                                                   # second save edits the same message
    assert len(ub.msgs) == 1 and fr_rules.TAG in next(iter(ub.msgs.values()))
    c = RuleBook(ub)
    run(c.load())
    assert [(x.url, x.name) for x in c.chats] == [("@zdzim", "Zdzim"), ("https://t.me/other/3", "")]
    assert [(i["old"], i["new"], i["on"]) for i in c.chats[0].rules.items] == [("@a1", "@b1", True), ("শব্দ", "", False)]
    assert [(i["old"], i["new"]) for i in c.chats[1].rules.items] == [("zz", "yy"), ("qq", "rr")]


def test_a_big_store_is_split_over_several_messages_and_shrinks_again():
    ub = UB()
    b = RuleBook(ub)
    for n in range(12):
        b.add_chat(f"https://t.me/chat{n:02d}/1", f"Chat {n}")
        b.chats[n].rules.add("\n".join(f"{'k' * 60}{n:02d}{i:02d} => {'v' * 60}{i:02d}" for i in range(20)))
    run(b.save())
    assert len(ub.msgs) > 1 and all(len(t) < 4096 for t in ub.msgs.values())
    c = RuleBook(ub)
    run(c.load())
    assert len(c) == 12 and c.total_rules() == 240 and c.chats[7].rules.items[3]["old"].endswith("0703")
    for n in range(11, 1, -1):
        c.remove_chat(n)
    run(c.save())                                                   # fewer parts needed: the unused ones are deleted
    d = RuleBook(ub)
    run(d.load())
    assert len(d) == 2 and d.total_rules() == 40 and len(ub.msgs) == len(d.msg_ids)


def test_too_big_store_is_refused():
    b = RuleBook()
    for n in range(30):
        b.add_chat(f"@bigchat{n:02d}")
        b.chats[n].rules.add("\n".join(f"{'k' * 190}{n:02d}{i:02d} => {'v' * 190}" for i in range(30)))
    with pytest.raises(ValueError):
        b.check_size()
    with pytest.raises(ValueError):
        run(b.save())


def test_an_old_single_list_save_is_migrated_into_one_chat():
    ub = UB()
    old = {"v": 1, "rules": [["@a1", "@b1", 1], ["zz", "", 0]], "chat": "https://t.me/zdzim/1"}
    run(ub.send_message("me", f"x\n{fr_rules.TAG}\n" + json.dumps(old)))
    b = RuleBook(ub)
    run(b.load())
    assert len(b) == 1 and b.chats[0].url == "https://t.me/zdzim/1"
    assert [(i["old"], i["new"], i["on"]) for i in b.chats[0].rules.items] == [("@a1", "@b1", True), ("zz", "", False)]
    run(b.save())                                                   # and it is written back in the new format
    c = RuleBook(ub)
    run(c.load())
    assert c.chats[0].rules.items == b.chats[0].rules.items


# ---------------------------------------------------------------- menu
def make(texts=("Order @rk09444 now call 01631275156", "nothing here", "@rk09444 https://t.me/oldch/3")):
    rt = rc.RuntimeConfig(None, types.SimpleNamespace(**{k: False for k in rc.TOGGLES}, **{k: 5 for k in rc.NUMBERS}))
    client = Client(list(texts))
    fw = types.SimpleNamespace(routes=[], bans=[], strip_links=False, mixing=False, userbot=client,
                               _fmt_routes=lambda: "routes")
    app = types.SimpleNamespace(runtime=rt, forwarder=fw, pipeline=None)
    bot = FakeBot()
    bot_menus.register_bot_menus(app, bot, lambda uid: uid == 1)
    make.bot = bot
    return client, bot.h["cb"], bot.h["nm"]


def labels(ev, i=-1):
    return [getattr(b, "text", None) or b[0] for row in ev.out[i][2] for b in row]


def add_chat(cb, nm, text="https://t.me/zdzim/1"):
    run(cb(Ev(b"m:xca")))
    ev = Ev(text=text)
    run(nm(ev))
    return ev


def chat_key(cb, i=0):
    ev = Ev(b"m:xr")
    run(cb(ev))
    return [d for d in data(ev) if d.startswith(b"m:xc:")][i].decode().split(":")[2]


def add_rules(cb, nm, text, i=0):
    run(cb(Ev(f"m:xra:{chat_key(cb, i)}".encode())))
    ev = Ev(text=text)
    run(nm(ev))
    return ev


def screen(cb, data_):
    ev = Ev(data_)
    run(cb(ev))
    return ev


def test_typed_answer_with_a_link_preview_is_not_ignored():
    """Telegram attaches a link PREVIEW (MessageMediaWebPage) to a message with a public t.me link: that is still plain
    text. (It used to be dropped, so the bot did not answer when the chat link was sent.)"""
    make()
    func = make.bot.func["nm"]
    MessageMediaWebPage = type("MessageMediaWebPage", (), {})
    MessageMediaPhoto = type("MessageMediaPhoto", (), {})

    class E:
        is_private, raw_text, sender_id = True, "https://t.me/zdzim/1", 1

    for media, expect in ((None, True), (MessageMediaWebPage(), True), (MessageMediaPhoto(), False)):
        e = E()
        e.media = media
        assert bool(func(e)) is False                              # nothing is pending yet
    ev = Ev(b"m:xca")
    run(make.bot.h["cb"](ev))                                       # now the admin has a prompt open
    for media, expect in ((None, True), (MessageMediaWebPage(), True), (MessageMediaPhoto(), False)):
        e = E()
        e.media = media
        assert bool(func(e)) is expect


def test_home_starts_empty_and_a_chat_can_be_added_with_a_preview_link():
    client, cb, nm = make()
    ev = Ev(b"m:xr")
    run(cb(ev))
    assert "0 chat(s)" in ev.out[0][1] and b"m:xca" in data(ev) and b"m:xrga" in data(ev)
    ev = add_chat(cb, nm)
    assert "added" in ev.out[0][1] and "Zdzim" in ev.out[0][1] and "0 rule(s)" in ev.out[0][1]      # opens the chat
    assert any(d.startswith(b"m:xra:") for d in data(ev, 0)) and any(d.startswith(b"m:xrg:") for d in data(ev, 0))


def test_several_chats_in_one_message_each_with_its_own_rules():
    client, cb, nm = make()
    ev = add_chat(cb, nm, "https://t.me/zdzim/1\n@rk09444 => @lovebirds25\n01631275156 =>\n@zdzim\nzz => yy\n"
                          "https://t.me/nobodyhere/5\n@x1 => @y1")
    text = ev.out[0][1]
    assert "Zdzim" in text and "+2 rule(s)" in text and "already in the list" in text and "+1 rule(s)" in text
    assert "nobodyhere" in text and "not found" in text and "Send the failed" in text          # one bad chat: the rest is saved
    ev = Ev(b"m:xr")
    run(cb(ev))
    assert "1 chat(s)" in ev.out[0][1] and "3 rule(s)" in ev.out[0][1]


def test_second_chat_has_separate_rules():
    client, cb, nm = make()
    add_chat(cb, nm, "https://t.me/zdzim/1\n@rk09444 => @lovebirds25")
    client2 = client
    orig = client2.get_entity

    async def get_entity(ref):
        if ref == "second":
            return types.SimpleNamespace(id=555, username="second", title="Second")
        return await orig(ref)
    client2.get_entity = get_entity
    add_chat(cb, nm, "@second\n01631275156 =>")
    ev = Ev(b"m:xr")
    run(cb(ev))
    assert "2 chat(s)" in ev.out[0][1] and "Zdzim" in ev.out[0][1] and "Second" in ev.out[0][1]
    one = screen(cb, f"m:xc:{chat_key(cb, 0)}".encode())
    two = screen(cb, f"m:xc:{chat_key(cb, 1)}".encode())
    assert "@rk09444" in one.out[0][1] and "01631275156" not in one.out[0][1]
    assert "01631275156" in two.out[0][1] and "@rk09444" not in two.out[0][1]


def test_chat_screen_add_edit_toggle_delete_and_clear():
    client, cb, nm = make()
    add_chat(cb, nm)
    ev = add_rules(cb, nm, "@rk09444 => @lovebirds25\n01631275156 =>\nhttps://t.me/oldch => https://t.me/newch")
    assert "Added <b>3</b>" in ev.out[0][1] and "3 rule(s)" in ev.out[0][1]       # note + the chat screen in one message

    k = chat_key(cb)
    ev = screen(cb, f"m:xc:{k}".encode())
    keys = [d for d in data(ev) if d.startswith(b"m:xrt:")]
    assert len(keys) == 3 and "1. ✅" in ev.out[0][1]
    ev2 = screen(cb, keys[1])                                      # tap = switch OFF
    assert "<b>2</b> ON" in ev2.out[0][1] and "⏸" in ev2.out[0][1]

    ev3 = screen(cb, [d for d in data(ev) if d.startswith(b"m:xre:")][0])        # edit rule 1
    assert "Edit rule #1" in ev3.out[0][1]
    ev4 = Ev(text="@rk09444 => @edited")
    run(nm(ev4))
    assert "Rule #1 saved" in ev4.out[0][1] and "@edited" in ev4.out[0][1]

    ev5 = screen(cb, f"m:xc:{k}".encode())
    dele = [d for d in data(ev5) if d.startswith(b"m:xrd:")][2]                  # delete the third
    ev6 = screen(cb, dele)
    assert "2 rule(s)" in ev6.out[-1][1]
    ev7 = screen(cb, dele)                                          # the same old button again: list changed -> refused
    assert ev7.out[0][0] == "answer" and "changed" in ev7.out[0][1] and "2 rule(s)" in ev7.out[1][1]

    ev8 = screen(cb, f"m:xrc:{k}".encode())
    assert f"m:xrcy:{k}".encode() in data(ev8)
    ev9 = screen(cb, f"m:xrcy:{k}".encode())
    assert "0 rule(s)" in ev9.out[0][1] and "Zdzim" in ev9.out[0][1]               # the chat stays


def test_bad_rules_can_be_retried_and_changes_nothing():
    client, cb, nm = make()
    add_chat(cb, nm)
    run(cb(Ev(f"m:xra:{chat_key(cb)}".encode())))
    ev = Ev(text="a")
    run(nm(ev))
    assert "too short" in ev.out[0][1] and "Try again" in ev.out[0][1]
    ev = Ev(text="@x1 => @y1")                                      # still waiting: the retry works
    run(nm(ev))
    assert "Added <b>1</b>" in ev.out[0][1]


def test_a_bad_chat_can_be_retried():
    client, cb, nm = make()
    run(cb(Ev(b"m:xca")))
    ev = Ev(text="https://t.me/nobodyhere/1")
    run(nm(ev))
    assert "not found" in ev.out[0][1] and "Try again" in ev.out[0][1]
    ev = Ev(text="@rk09444 => @new1")                              # rules without a chat
    run(nm(ev))
    assert "chat link first" in ev.out[0][1] and "Try again" in ev.out[0][1]
    ev = Ev(text="https://t.me/zdzim/1")
    run(nm(ev))
    assert "added" in ev.out[0][1]


def test_run_a_chat_directly_count_then_replace():
    client, cb, nm = make()
    add_chat(cb, nm, "https://t.me/zdzim/1\n@rk09444 => @lovebirds25\n01631275156 =>\nhttps://t.me/oldch => https://t.me/newch")
    ev = screen(cb, f"m:xrg:{chat_key(cb)}".encode())              # no question about the chat - it is saved already
    assert "@lovebirds25" in ev.out[0][1] and "Zdzim" in ev.out[0][1]
    assert b"m:frepc" in data(ev) and b"m:frepy" in data(ev)

    ev = Ev(b"m:frepc")
    run(cb(ev))
    assert "Count finished" in ev.out[-1][1] and "<b>2</b>" in ev.out[-1][1] and client.edits == []
    assert b"m:xr" in [_data(b) for row in ev.out[-1][2] for b in row]        # result goes back to the tab

    ev = Ev(b"m:frepy")
    run(cb(ev))
    assert client.edits == [(1, "Order @lovebirds25 now call"), (3, "@lovebirds25 https://t.me/newch/3")]


def test_run_uses_only_the_rules_that_are_on_and_refuses_an_empty_chat():
    client, cb, nm = make()
    ev = Ev(b"m:xrga")
    run(cb(ev))
    assert ev.out[0][0] == "answer" and ev.out[0][2]                # nothing to run yet
    add_chat(cb, nm)
    ev = screen(cb, f"m:xrg:{chat_key(cb)}".encode())
    assert ev.out[0][0] == "answer" and "No rule is ON" in ev.out[0][1]
    add_rules(cb, nm, "@rk09444 => @lovebirds25\n01631275156 =>")
    k = chat_key(cb)
    keys = [d for d in data(screen(cb, f"m:xc:{k}".encode())) if d.startswith(b"m:xrt:")]
    run(cb(Ev(keys[0])))                                            # rule 1 OFF
    run(cb(Ev(f"m:xrg:{k}".encode())))
    run(cb(Ev(b"m:frepy")))
    assert client.edits == [(1, "Order @rk09444 now call")]          # only the number was removed


class Multi(Client):
    """Two chats with different messages."""
    CHATS = {"zdzim": (1, "Zdzim", ["call 01631275156 now", "@rk09444 hi", "nothing"]),
             "second": (2, "Second", ["@rk09444 stays here", "call 01631275156 stays"])}

    def __init__(self):
        super().__init__([])
        self.log = []

    async def get_entity(self, ref):
        if ref in self.CHATS:
            i, title, _ = self.CHATS[ref]
            return types.SimpleNamespace(id=i, username=ref, title=title)
        raise ValueError(ref)

    async def get_messages(self, chat, limit=0):
        return types.SimpleNamespace(total=len(self.CHATS[chat.username][2]))

    async def iter_messages(self, chat, reverse=False):
        for n, t in enumerate(self.CHATS[chat.username][2], 1):
            yield types.SimpleNamespace(id=n, raw_text=t, entities=[], media=None)

    async def edit_message(self, chat, id, text=None, **kw):
        self.edits.append((chat.username, id, text))


def make_multi():
    rt = rc.RuntimeConfig(None, types.SimpleNamespace(**{k: False for k in rc.TOGGLES}, **{k: 5 for k in rc.NUMBERS}))
    client = Multi()
    fw = types.SimpleNamespace(routes=[], bans=[], strip_links=False, mixing=False, userbot=client, _fmt_routes=lambda: "r")
    app = types.SimpleNamespace(runtime=rt, forwarder=fw, pipeline=None)
    bot = FakeBot()
    bot_menus.register_bot_menus(app, bot, lambda uid: uid == 1)
    return client, bot.h["cb"], bot.h["nm"]


def test_run_all_applies_every_chat_only_its_own_rules():
    client, cb, nm = make_multi()
    add_chat(cb, nm, "https://t.me/zdzim/1\n@rk09444 => @lovebirds25\nhttps://t.me/second/9\n01631275156 =>")
    ev = Ev(b"m:xrga")
    run(cb(ev))
    plan = ev.out[-1][1]
    assert "2 chat(s)" in plan and "Zdzim" in plan and "Second" in plan and "1 rule(s)" in plan
    ev = Ev(b"m:frepc")
    run(cb(ev))
    assert "Count finished" in ev.out[-1][1] and "2/2 chat(s)" in ev.out[-1][1] and client.edits == []
    assert any(d == b"m:frepy" for d in [_data(b) for row in ev.out[-1][2] for b in row])      # replace from the result
    ev = Ev(b"m:frepy")
    run(cb(ev))
    assert client.edits == [("zdzim", 2, "@lovebirds25 hi"), ("second", 2, "call stays")]       # zdzim's rule never ran in second
    assert "finished" in ev.out[-1][1] and "edited: <b>2</b>" in ev.out[-1][1]
    assert "Zdzim" in ev.out[-1][1] and "Second" in ev.out[-1][1]


def test_run_all_skips_chats_without_rules_on_and_reports_unreachable_ones():
    client, cb, nm = make_multi()
    add_chat(cb, nm, "https://t.me/zdzim/1\n@rk09444 => @lovebirds25\nhttps://t.me/second/9\n01631275156 =>")
    run(cb(Ev(f"m:xrf:{chat_key(cb, 1)}".encode())))                # chat 2: all OFF
    ev = Ev(b"m:xrga")
    run(cb(ev))
    assert "Zdzim" in ev.out[-1][1] and "Second" not in ev.out[-1][1]
    # a chat that disappeared meanwhile is reported and skipped, the others still run
    run(cb(Ev(f"m:xrn:{chat_key(cb, 1)}".encode())))
    del Multi.CHATS["second"]
    try:
        ev = Ev(b"m:xrga")
        run(cb(ev))
    finally:
        Multi.CHATS["second"] = (2, "Second", ["@rk09444 stays here", "call 01631275156 stays"])
    assert "skipped" in ev.out[-1][1] and "Zdzim" in ev.out[-1][1]


def test_change_and_remove_a_chat():
    client, cb, nm = make_multi()
    add_chat(cb, nm, "https://t.me/zdzim/1\n@rk09444 => @lovebirds25")
    k = chat_key(cb)
    run(cb(Ev(f"m:xcu:{k}".encode())))
    ev = Ev(text="https://t.me/second/4")
    run(nm(ev))
    assert "Second" in ev.out[0][1] and "@rk09444" in ev.out[0][1]  # the rules stayed
    ev = screen(cb, f"m:xc:{k}".encode())                           # the old buttons belong to the old chat id
    assert ev.out[0][0] == "answer" and "changed" in ev.out[0][1]
    k = chat_key(cb)
    ev = screen(cb, f"m:xcd:{k}".encode())
    assert f"m:xcdy:{k}".encode() in data(ev)
    ev = screen(cb, f"m:xcdy:{k}".encode())
    assert "0 chat(s)" in ev.out[0][1] and "Removed" in ev.out[0][1]


def test_old_buttons_of_the_single_list_version_do_not_crash():
    client, cb, nm = make()
    for old in (b"m:xrg", b"m:xrl", b"m:xrt:0:abcd:0", b"m:xra", b"m:xrc"):
        ev = Ev(old)
        run(cb(ev))
        assert ev.out[0][0] in ("answer", "edit", "respond")


def test_rules_survive_a_restart_of_the_menu(monkeypatch):
    """A new menu instance (new process) reads the saved chats and their rules back."""
    ub = UB()

    class Acc(Client):
        send_message, edit_message, delete_messages, iter_messages_saved = (ub.send_message, ub.edit_message,
                                                                            ub.delete_messages, ub.iter_messages)

        async def iter_messages(self, chat, search=None, limit=None, reverse=False):
            if search is not None:
                async for m in ub.iter_messages(chat, search, limit):
                    yield m
                return
            async for m in super().iter_messages(chat, reverse=reverse):
                yield m

    def boot():
        rt = rc.RuntimeConfig(Acc(["x"]), types.SimpleNamespace(**{k: False for k in rc.TOGGLES}, **{k: 5 for k in rc.NUMBERS}))
        app = types.SimpleNamespace(runtime=rt, forwarder=types.SimpleNamespace(routes=[], bans=[], strip_links=False,
                                    mixing=False, userbot=rt.userbot, _fmt_routes=lambda: "r"), pipeline=None)
        bot = FakeBot()
        bot_menus.register_bot_menus(app, bot, lambda uid: uid == 1)
        return bot.h["cb"], bot.h["nm"]

    cb, nm = boot()
    add_chat(cb, nm, "https://t.me/zdzim/1\n@keep1 => @kept1")
    cb2, _ = boot()
    ev = Ev(b"m:xr")
    run(cb2(ev))
    assert "Zdzim" in ev.out[0][1] and "1 rule(s)" in ev.out[0][1]
    ev = screen(cb2, f"m:xc:{chat_key(cb2)}".encode())
    assert "@keep1" in ev.out[0][1] and "@kept1" in ev.out[0][1]
