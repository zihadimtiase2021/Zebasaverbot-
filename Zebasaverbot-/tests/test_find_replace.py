"""Find & replace over a chat: chat link parsing, scan + edit, dry run, refused edits, FloodWait, stop, result text."""
import asyncio
import types

import pytest

pytest.importorskip("telethon")

from telethon import errors  # noqa: E402

from unified_services import find_replace as fr  # noqa: E402
from unified_services.textreplace import Rule, parse_rules  # noqa: E402

RULES = parse_rules('@rk09444 replace with "@lovebirds25"\n01631275156 replace with ""')


class Ent:
    def __init__(self, id, username=None, title="Chat"):
        self.id, self.username, self.title = id, username, title


class Bold:
    def __init__(self, offset, length):
        self.offset, self.length = offset, length


Bold.__name__ = "MessageEntityBold"


class Media: ...


class WebPage: ...


WebPage.__name__ = "MessageMediaWebPage"


def msg(id, text="", ents=None, media=None, **kw):
    return types.SimpleNamespace(id=id, raw_text=text, entities=ents or [], media=media, **kw)


class Client:
    def __init__(self, messages, deny=(), flood_once=False, errors_for=None):
        self.messages, self.deny, self.flood_once = messages, set(deny), flood_once
        self.errors_for = errors_for or {}
        self.edits = []
        self.ents = {"zdzim": Ent(2940625991, "zdzim", "Zdzim"), -1002940625991: Ent(2940625991, None, "Zdzim")}

    async def get_entity(self, ref):
        if ref in self.ents:
            return self.ents[ref]
        raise ValueError(ref)

    async def get_dialogs(self):
        pass

    async def get_messages(self, chat, limit=0):
        return types.SimpleNamespace(total=len(self.messages))

    async def iter_messages(self, chat, reverse=False):
        assert reverse is True                      # oldest first
        for m in self.messages:
            yield m

    async def edit_message(self, chat, id, text=None, formatting_entities=None, parse_mode="x", link_preview=True):
        if self.flood_once:
            self.flood_once = False
            raise errors.FloodWaitError(request=None, capture=0)
        if id in self.deny:
            raise errors.MessageAuthorRequiredError(None)
        if id in self.errors_for:
            raise self.errors_for[id]
        self.edits.append(types.SimpleNamespace(id=id, text=text, ents=formatting_entities, parse_mode=parse_mode,
                                                preview=link_preview))


def run(c):
    return asyncio.run(c)


@pytest.fixture(autouse=True)
def fake_telethon_utils(monkeypatch):
    monkeypatch.setattr(fr.utils, "get_peer_id", lambda e: -(10 ** 12) - e.id)
    monkeypatch.setattr(fr.utils, "get_display_name", lambda e: e.title)


def plan(total=0):
    return fr.ReplacePlan(Ent(2940625991, "zdzim", "Zdzim"), -1002940625991, "Zdzim", RULES, total)


# ---------------------------------------------------------------------------------------------- chat link / plan
def test_chat_link_forms():
    assert fr.parse_chat_link("https://t.me/zdzim/1") == "zdzim"
    assert fr.parse_chat_link("t.me/zdzim") == "zdzim"
    assert fr.parse_chat_link("@zdzim") == "zdzim"
    assert fr.parse_chat_link("https://t.me/c/2940625991/77") == -1002940625991
    assert fr.parse_chat_link("-1002940625991") == -1002940625991
    for bad in ("", "hello there", "https://t.me/+abcdef"):
        with pytest.raises(ValueError):
            fr.parse_chat_link(bad)


def test_make_plan_counts_messages_and_summarises():
    cl = Client([msg(i) for i in range(1, 8)])
    p = run(fr.make_plan(cl, "https://t.me/zdzim/1", RULES))
    assert (p.name, p.chat_id, p.total) == ("Zdzim", -1002940625991, 7)
    s = p.summary()
    assert "@rk09444" in s and "@lovebirds25" in s and "(removed)" in s and "<b>7</b>" in s
    with pytest.raises(ValueError, match="not found"):
        run(fr.make_plan(cl, "https://t.me/nobodyhere/1", RULES))


# ---------------------------------------------------------------------------------------------- the run
def test_only_matching_messages_are_edited_with_their_formatting():
    msgs = [
        msg(1, "Order @rk09444 now", [Bold(0, 5)]),
        msg(2, "nothing to see"),
        msg(3, "call 01631275156", media=Media()),        # a media caption
        msg(4, "01631275156"),                            # would become empty text -> left alone
        msg(5, ""),                                       # service message / media without caption
        msg(6, "see t.me/rk09444", media=WebPage()),      # link preview stays
    ]
    cl = Client(msgs)
    res = run(fr.run(cl, plan(6), pause=0))
    assert [e.id for e in cl.edits] == [1, 3, 6]
    e1, e3, e6 = cl.edits
    assert e1.text == "Order @lovebirds25 now" and e1.parse_mode is None and e1.preview is False
    assert [(b.offset, b.length) for b in e1.ents] == [(0, 5)]
    assert e3.text == "call" and e6.text == "see t.me/lovebirds25" and e6.preview is True
    assert (res.scanned, res.matched, res.edited, res.empty, res.failed, res.denied) == (6, 4, 3, 1, 0, 0)
    assert res.replacements == 4 and not res.note


def test_a_media_caption_may_become_empty_but_text_may_not():
    cl = Client([msg(1, "01631275156", media=Media())])
    res = run(fr.run(cl, plan(), pause=0))
    assert cl.edits[0].text == "" and res.edited == 1 and res.empty == 0


def test_dry_run_edits_nothing_and_shows_examples():
    cl = Client([msg(i, f"x @rk09444 {i}") for i in range(1, 9)])
    res = run(fr.run(cl, plan(), dry_run=True, pause=0))
    assert cl.edits == [] and res.edited == 0 and res.matched == 8
    assert len(res.examples) == fr.EXAMPLES
    link, before, after = res.examples[0]
    assert link == "https://t.me/zdzim/1" and before == "x @rk09444 1" and after == "x @lovebirds25 1"
    txt = res.text()
    assert "Count finished" in txt and "nothing was changed" in txt and "<b>8</b>" in txt and "@lovebirds25" in txt


def test_refused_edits_are_counted_and_do_not_stop_the_run():
    cl = Client([msg(1, "@rk09444"), msg(2, "@rk09444"), msg(3, "@rk09444")], deny={2})
    res = run(fr.run(cl, plan(), pause=0))
    assert (res.edited, res.denied, res.failed) == (2, 1, 0) and not res.note
    assert "not allowed: 1" in res.text()


def test_account_that_may_edit_nothing_stops_early():
    cl = Client([msg(i, "@rk09444") for i in range(1, 100)], deny=set(range(1, 100)))
    res = run(fr.run(cl, plan(), pause=0))
    assert res.edited == 0 and res.denied == fr.DENIED_LIMIT and "not allowed to edit" in res.note
    assert res.scanned == fr.DENIED_LIMIT


def test_unchanged_too_old_and_unexpected_errors():
    kinds = {2: errors.MessageNotModifiedError(None), 3: errors.MessageEditTimeExpiredError(None), 4: RuntimeError("boom")}
    cl = Client([msg(i, "@rk09444") for i in range(1, 6)], errors_for=kinds)
    res = run(fr.run(cl, plan(), pause=0))
    assert (res.edited, res.too_old, res.failed, res.denied) == (2, 1, 1, 0) and "boom" in res.text()


def test_flood_wait_is_waited_out(monkeypatch):
    async def fast(_s):
        pass
    monkeypatch.setattr(asyncio, "sleep", fast)
    cl = Client([msg(1, "@rk09444"), msg(2, "@rk09444")], flood_once=True)
    res = run(fr.run(cl, plan(), pause=0))
    assert res.edited == 2 and res.flood_waits == 1 and not res.note


def test_long_flood_wait_ends_the_run_cleanly():
    class Long(Client):
        async def edit_message(self, *a, **k):
            raise errors.FloodWaitError(request=None, capture=5000)
    res = run(fr.run(Long([msg(1, "@rk09444"), msg(2, "@rk09444")]), plan(), pause=0))
    assert res.edited == 0 and "wait 5000s" in res.note and "run it again" in res.note


def test_stop_between_messages_keeps_what_was_edited():
    cl = Client([msg(i, "@rk09444") for i in range(1, 10)])
    calls = {"n": 0}

    def should_stop():
        calls["n"] += 1
        return calls["n"] > 3

    res = run(fr.run(cl, plan(), pause=0, should_stop=should_stop))
    assert [e.id for e in cl.edits] == [1, 2, 3] and "stopped by you" in res.note and res.scanned == 3


def test_progress_is_reported():
    cl = Client([msg(i, "@rk09444" if i % 2 else "-") for i in range(1, 7)])
    seen = []

    async def progress(r):
        seen.append((r.scanned, r.edited))

    run(fr.run(cl, plan(), pause=0, progress=progress))
    assert seen and seen[-1][1] == 3


def test_result_text_is_html_safe():
    r = fr.ReplaceResult(total=3, dry_run=True, scanned=3, matched=1, replacements=1,
                         examples=[("", "<b>a</b> @x", "<i>b</i>")])
    txt = r.text()
    assert "&lt;b&gt;a&lt;/b&gt;" in txt and "<b>a</b>" not in txt.replace("<b>Count finished</b>", "")
    assert Rule("a1", "").deletes


# ---------------------------------------------------------------------------------------------- other people's messages
def test_group_messages_of_others_are_skipped_without_a_request_and_do_not_stop_the_run():
    """In a group only own messages can be edited: no request (so no pause / FloodWait) is wasted on the others, and
    thirty of them in a row must not end the run before the own ones are reached."""
    others = [msg(i, "Order @rk09444", out=False, sender_id=777) for i in range(1, 31)]
    own = [msg(31, "Order @rk09444 now", out=True, sender_id=1), msg(32, "x @rk09444", out=True, sender_id=1)]
    cl = Client(others + own)
    res = run(fr.run(cl, plan(32), pause=0))
    assert [e.id for e in cl.edits] == [31, 32]
    assert (res.matched, res.edited, res.denied, res.note) == (32, 2, 30, "")


def test_dry_run_already_tells_how_many_cannot_be_edited():
    cl = Client([msg(1, "@rk09444", out=False, sender_id=777), msg(2, "@rk09444", out=True, sender_id=1)])
    res = run(fr.run(cl, plan(2), dry_run=True, pause=0))
    assert (res.matched, res.denied, cl.edits) == (2, 1, []) and "not allowed: 1" in res.text()


def test_channels_and_unknown_authors_are_always_tried():
    chan = types.SimpleNamespace(**{**vars(Ent(2940625991, "zdzim", "Zdzim")), "broadcast": True})
    pl = fr.ReplacePlan(chan, -1002940625991, "Zdzim", RULES, 2)
    cl = Client([msg(1, "@rk09444", out=False, sender_id=777), msg(2, "@rk09444 x")])
    res = run(fr.run(cl, pl, pause=0))
    assert [e.id for e in cl.edits] == [1, 2] and res.denied == 0
    # a group's anonymous admin posts as the chat itself -> tried as well
    cl = Client([msg(1, "@rk09444 x", out=False, sender_id=-1002940625991)])
    run(fr.run(cl, plan(1), pause=0))
    assert [e.id for e in cl.edits] == [1]


def test_nothing_editable_at_all_ends_with_the_hint():
    cl = Client([msg(i, "@rk09444 x", out=False, sender_id=777) for i in range(1, 4)])
    res = run(fr.run(cl, plan(3), pause=0))
    assert cl.edits == [] and res.edited == 0 and "Pick the account" in res.note
