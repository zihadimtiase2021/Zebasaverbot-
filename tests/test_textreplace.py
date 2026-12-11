"""Find & replace rules: parsing, whole-handle / whole-number matching, formatting offsets, hidden links, emoji."""
import struct

import pytest

from unified_services import textreplace as tr
from unified_services.textreplace import Rule, apply_rules, parse_rules


# --- fake Telegram entities (only the class NAME and the fields matter) -----------------------------------------
class _Ent:
    def __init__(self, offset, length, url=None):
        self.offset, self.length = offset, length
        if url is not None:
            self.url = url

    def span(self):
        return self.offset, self.length


class MessageEntityBold(_Ent): ...
class MessageEntityMention(_Ent): ...
class MessageEntityTextUrl(_Ent): ...
class MessageEntityUrl(_Ent): ...


def run(text, rules, ents=None):
    return apply_rules(text, ents, rules if isinstance(rules, list) else parse_rules(rules))


EXAMPLE = '''Keyword:
1. @rk09444 replace with "@lovebirds25"
2. 01631275156 replace with ""'''


# --- parsing ----------------------------------------------------------------------------------------------------
def test_parse_the_example_from_the_request():
    assert parse_rules(EXAMPLE) == [Rule("@rk09444", "@lovebirds25"), Rule("01631275156", "")]


@pytest.mark.parametrize("line", ["@a1 => @b2", "@a1 -> @b2", "@a1 → @b2", "@a1 | @b2", "@a1 = @b2",
                                  '@a1 replace with "@b2"', "@a1 REPLACE WITH '@b2'", "@a1=>@b2", "@a1 → “@b2”"])
def test_parse_separators(line):
    assert parse_rules(line) == [Rule("@a1", "@b2")]


def test_parse_removal_forms():
    assert parse_rules("01631275156 =>") == [Rule("01631275156", "")]
    assert parse_rules("01631275156") == [Rule("01631275156", "")]
    assert parse_rules('"join now" => ""') == [Rule("join now", "")]
    assert parse_rules('" ab " => " cd "') == [Rule(" ab ", " cd ")]


def test_parse_errors():
    for bad in ("", "   \n  ", "Keyword:", "a => b", "@x1 => @x1"):
        with pytest.raises(ValueError):
            parse_rules(bad)
    with pytest.raises(ValueError, match="twice"):
        parse_rules("@aa => @b1\n@AA => @c1")
    assert parse_rules("@aa => @b1\n@AA => @b1") == [Rule("@aa", "@b1")]          # the same line twice is fine
    with pytest.raises(ValueError, match="too many"):
        parse_rules("\n".join(f"word{i} => x{i}" for i in range(tr.MAX_RULES + 1)))


# --- matching ---------------------------------------------------------------------------------------------------
def test_the_example_replaces_and_removes():
    text, ents, n = run("Order now @rk09444 or call 01631275156", EXAMPLE)
    assert text == "Order now @lovebirds25 or call" and n == 2


def test_nothing_found_returns_the_input_untouched():
    ents = [MessageEntityBold(0, 3)]
    text, out, n = run("hello world", "@rk09444 => @x1", ents)
    assert (text, n) == ("hello world", 0) and out is ents


def test_handle_matches_whole_handle_only_and_ignores_case():
    r = "@rk09444 => @lovebirds25"
    assert run("@rk094441 and mail@rk09444 and x@rk09444.com", r)[2] == 0
    assert run("(@RK09444)", r)[0] == "(@lovebirds25)"
    assert run("@rk09444, @rk09444.", r)[0] == "@lovebirds25, @lovebirds25."


def test_number_matches_whole_number_only():
    assert run("0163127515699 and 101631275156", "01631275156 =>")[2] == 0
    assert run("call 01631275156.", "01631275156 =>")[0] == "call."
    assert run("call 016-3127-5156", "01631275156 =>")[0] == "call"   # spaces / dashes inside the number are found too
    assert run("call +8801631275156", "01631275156 =>")[2] == 0       # a country-code spelling needs its own rule


def test_words_and_phrases_never_match_inside_a_word():
    assert run("cat concatenate Cat", "cat => dog")[0] == "dog concatenate dog"
    assert run("please join nowhere join now!", "join now => ")[0] == "please join nowhere!"
    assert run("buy $$$ now, $$$$", "$$$ => cash")[0] == "buy cash now, cash$"      # symbols: no boundary


def test_t_me_links_follow_the_handle():
    r = "@rk09444 => @lovebirds25"
    assert run("https://t.me/rk09444", r)[0] == "https://t.me/lovebirds25"
    assert run("(t.me/Rk09444?start=1) and tg://resolve?domain=rk09444", r)[0] == \
        "(t.me/lovebirds25?start=1) and tg://resolve?domain=lovebirds25"
    assert run("t.me/rk094441 and xt.me/rk09444", r)[2] == 0
    # a replacement that is not a handle leaves links alone (only the visible @name changes)
    assert run("@rk09444 t.me/rk09444", "@rk09444 => my channel")[0] == "my channel t.me/rk09444"


def test_removing_a_handle_removes_its_links_and_empty_lines():
    text = "Contact:\nhttps://t.me/rk09444/12?x=1\n@rk09444\nBye"
    assert run(text, "@rk09444 =>")[0] == "Contact:\nBye"
    assert run("write to @rk09444", "@rk09444 =>")[0] == "write to"
    assert run("@rk09444", "@rk09444 =>")[0] == ""


def test_rules_run_in_order():
    assert run("a1 b2", "a1 => b2\nb2 => c3")[0] == "c3 c3"


# --- formatting entities ----------------------------------------------------------------------------------------
def test_entities_move_with_the_text():
    #           0         1         2
    #           0123456789012345678901234
    text = "Hi @rk09444 and link end"
    ents = [MessageEntityBold(3, 8), MessageEntityTextUrl(16, 4, "https://example.com"), MessageEntityBold(0, 2)]
    out_text, out, n = run(text, "@rk09444 => @lovebirds25", ents)
    assert out_text == "Hi @lovebirds25 and link end" and n == 1
    by_kind = {(type(e).__name__, e.offset): e for e in out}
    assert by_kind[("MessageEntityBold", 3)].length == 12                      # bold now covers the new name
    assert (by_kind[("MessageEntityTextUrl", 20)].length, by_kind[("MessageEntityTextUrl", 20)].url) == (4, "https://example.com")
    assert ("MessageEntityBold", 0) in by_kind and len(out) == 3
    assert [e.offset for e in ents] == [3, 16, 0]                               # the input entities are not modified


def test_entities_shrink_when_text_is_removed():
    text = "call 01631275156 now"
    ents = [MessageEntityBold(0, 4), MessageEntityBold(17, 3)]                 # "call" and "now"
    out_text, out, _ = run(text, "01631275156 =>", ents)
    assert out_text == "call now"
    assert sorted(e.span() for e in out) == [(0, 4), (5, 3)]


def test_mention_over_a_replaced_keyword_is_dropped():
    ents = [MessageEntityMention(0, 8)]
    out_text, out, _ = run("@rk09444 hi", "@rk09444 => @lovebirds25", ents)
    assert out_text == "@lovebirds25 hi" and out == []                         # Telegram re-detects the new mention


def test_hidden_link_address_is_rewritten_or_dropped():
    ents = [MessageEntityTextUrl(0, 10, "https://t.me/rk09444")]
    text, out, n = run("Contact me now", "@rk09444 => @lovebirds25", ents)
    assert text == "Contact me now" and n == 1 and out[0].url == "https://t.me/lovebirds25"
    assert ents[0].url == "https://t.me/rk09444"
    text, out, n = run("Contact me now", "@rk09444 =>", ents)
    assert text == "Contact me now" and n == 1 and out == []                   # the link goes, its words stay
    assert run("Contact me now", "@zzzz9 => @b2", ents)[2] == 0


def test_hidden_link_with_plain_keyword_and_space_in_replacement():
    ents = [MessageEntityTextUrl(0, 3, "https://wa.me/01631275156")]
    assert run("tap", "01631275156 => 01700000000", ents)[1][0].url == "https://wa.me/01700000000"
    assert run("tap", "01631275156 => my number", ents)[2] == 0                # not a valid address: left alone


# --- emoji / UTF-16 offsets -------------------------------------------------------------------------------------
def _add(text):
    return "".join("".join(chr(y) for y in struct.unpack("<HH", x.encode("utf-16le"))) if 0x10000 <= ord(x) <= 0x10FFFF
                   else x for x in text)


def _del(text):
    return text.encode("utf-16", "surrogatepass").decode("utf-16")


def test_emoji_before_the_keyword_keeps_offsets_right(monkeypatch):
    monkeypatch.setattr(tr, "_surrogates", lambda: (_add, _del))       # what telethon.helpers does
    tr._compile.cache_clear()
    try:
        text = "🔥 @rk09444 🔥 link"
        # UTF-16: 🔥(2) space(1) @rk09444(8) space(1) 🔥(2) space(1) -> "link" starts at 15
        ents = [MessageEntityBold(15, 4)]
        out_text, out, n = apply_rules(text, ents, parse_rules("@rk09444 => @lovebirds25"))
        assert out_text == "🔥 @lovebirds25 🔥 link" and n == 1
        assert out[0].span() == (19, 4)
        # UTF-16: 🔥(2) sp 🔥(2) sp = 6, number 6..17, sp, "end" at 18
        out_text, out, _ = apply_rules("🔥 🔥 01631275156 end", [MessageEntityBold(18, 3)], parse_rules("01631275156 =>"))
        assert out_text == "🔥 🔥 end" and out[0].span() == (6, 3)
        assert apply_rules("🔥 @rk09444", None, parse_rules("🔥 @rk09444 => ok"))[0] == "ok"   # emoji in a keyword
    finally:
        tr._compile.cache_clear()


# --- number spellings, Bangla digits, heading lines ---------------------------------------------------------------
@pytest.mark.parametrize("spelled", ["0163-127-5156", "01631 275156", "0163.127.5156", "০১৬৩১২৭৫১৫৬", "٠١٦٣١٢٧٥١٥٦"])
def test_phone_number_spellings_are_all_found(spelled):
    text, _, hits = run(f"call {spelled} now", "01631275156 => 01700000000")
    assert (text, hits) == ("call 01700000000 now", 1)


def test_bangla_digit_keyword_finds_the_latin_spelling_too():
    assert run("a 01631275156 b ০১৬৩১২৭৫১৫৬", "০১৬৩১২৭৫১৫৬ => N")[:3:2] == ("a N b N", 2)


def test_number_spellings_still_never_touch_a_longer_number():
    for text in ("01631275156199", "9901631275156", "0163 1275 1561", "0163\n1275156"):
        assert run(text, "01631275156 => N")[2] == 0, text


def test_short_numbers_stay_strict():
    assert run("12-3456 and 123456", "123456 => N")[:3:2] == ("12-3456 and N", 1)


def test_heading_lines_are_not_rules():
    for head in ("Keyword:", "Keywords", "Rules:", "rule :", "Find & replace:", "Replace:", "List:"):
        assert parse_rules(f"{head}\n@old1 => @new1") == [Rule("@old1", "@new1")], head
    assert parse_rules("Rules:\nContact:") == [Rule("Contact:", "")]       # only the heading words are skipped
