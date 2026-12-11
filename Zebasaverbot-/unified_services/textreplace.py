"""Find & replace inside message text - rules, parsing and a formatting-safe replace (no Telegram calls here).

Rule lines (one per line, numbering such as ``1.`` is ignored, a ``Keyword:`` heading line is ignored)::

    @old_name => @new_name              ->  replace
    01631275156 =>                      ->  nothing after the arrow = remove it (the line / spaces around it too)
    @old replace with "@new"            ->  "replace with" works as an arrow; quotes are optional
    01631275156 replace with ""         ->  empty quotes = remove it
    old words                           ->  a line without an arrow removes the keyword

Matching rules (so a replace never damages other text):
* case-insensitive;
* a ``@handle`` matches only the whole handle (``@rk09444`` does not touch ``@rk094441`` or ``mail@rk09444``) and, for a
  handle -> handle (or removal) rule, also ``t.me/rk09444`` / ``telegram.me/..`` / ``tg://resolve?domain=..`` links;
* a number matches only the whole number (``0163…`` is not found inside a longer digit string); a phone-like number
  (7+ digits) is also found with a space / dot / dash between digits (``0163-127-5156``) and in Bengali, Arabic or
  Devanagari digits - a country-code spelling (``+88…``) is a different number and needs its own rule;
* words and phrases never match in the middle of a word (``cat`` does not touch ``concatenate``, ``join now`` does not
  touch ``join nowhere``); symbols at the ends (``$$$``, ``#tag``) need no boundary;
* rules run in the order given, each one on the result of the previous one.

Formatting is kept: bold / italic / links / spoilers move with the text (offsets are UTF-16, like Telegram's). Hidden links
(text with an address behind it) whose address contains the keyword are rewritten too; when the rule removes the keyword
the link is dropped and its words stay. Mention / URL / hashtag entities touched by a replacement are dropped and
re-detected by Telegram itself in the edited message.
"""
from __future__ import annotations

import copy
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from unified_services.banwords import _TRAIL, _cut, _finish, _surrogates, _widen

MAX_RULES = 30
MIN_KEYWORD = 2

_SEP = re.compile(r"\s*(?:=>|->|→)\s*|\s+\|\s+|\s+=\s+|\s+replace(?:d)?\s+with\s+", re.IGNORECASE)
_NUMBERING = re.compile(r"^\s*\d{1,2}[.)]\s+")
# a heading line above the rules is not a rule: "Keyword:", "Keywords", "Rules:", "Find & replace:" ...
_HEADER = re.compile(r"(?i)(?:keywords?\s*:?|(?:rules?|replacements?|find\s*(?:&|and)\s*replace|find|replace|list)\s*:)")
_QUOTES = {'"': '"', "'": "'", "`": "`", "“": "”", "‘": "’", "«": "»"}
# entity kinds Telegram detects by itself in the edited text
_AUTO = {"MessageEntityMention", "MessageEntityHashtag", "MessageEntityCashtag", "MessageEntityBotCommand",
         "MessageEntityUrl", "MessageEntityEmail", "MessageEntityPhone"}
_DROP = object()


@dataclass(frozen=True)
class Rule:
    old: str
    new: str = ""

    @property
    def deletes(self) -> bool:
        return not self.new


# ---------------------------------------------------------------------------------------------- parsing
def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] in _QUOTES and s[-1] == _QUOTES[s[0]]:
        return s[1:-1]
    return s


def parse_rules(text: str) -> list[Rule]:
    """Rule lines -> [Rule]. Raises ValueError with a message that can be shown to the person."""
    rules: list[Rule] = []
    by_key: dict[str, Rule] = {}
    for raw in (text or "").splitlines():
        line = _NUMBERING.sub("", raw).strip()
        if not line or _HEADER.fullmatch(line):
            continue
        parts = _SEP.split(line, maxsplit=1)
        old = _unquote(parts[0])
        new = _unquote(parts[1]) if len(parts) > 1 else ""
        if len(old.strip()) < MIN_KEYWORD:
            raise ValueError(f"the keyword in «{line[:60]}» is too short (at least {MIN_KEYWORD} characters)")
        if old == new:
            raise ValueError(f"«{old[:60]}» is replaced with itself - nothing to do")
        prev = by_key.get(old.lower())
        if prev is not None:
            if prev.new != new:
                raise ValueError(f"the keyword «{old[:60]}» appears twice with different replacements")
            continue
        rule = Rule(old, new)
        by_key[old.lower()] = rule
        rules.append(rule)
    if not rules:
        raise ValueError("send at least one rule, one per line, e.g.  @old_name => @new_name")
    if len(rules) > MAX_RULES:
        raise ValueError(f"too many rules ({len(rules)}); the limit is {MAX_RULES}")
    return rules


# ---------------------------------------------------------------------------------------------- matching
MIN_FLEX_DIGITS = 7                         # a phone-like number: spelling variants are matched too
_DIGIT_BASES = (0x30, 0x660, 0x6F0, 0x966, 0x9E6)      # latin, arabic-indic, persian, devanagari, bengali digits
_NUM_SEP = r"[ \t\u00a0.\-]?"                          # at most one space / dot / dash between two digits


def _flex_number(old: str) -> str:
    """Regex for a phone-like number in any common spelling: ``01631275156`` also finds ``0163-127-5156``,
    ``01631 275156`` and ``০১৬৩১২৭৫১৫৬``. It still must not sit inside a longer digit string."""
    parts = ["".join(chr(b + unicodedata.digit(d)) for b in _DIGIT_BASES) for d in old]
    return r"(?<!\d)" + _NUM_SEP.join(f"[{p}]" for p in parts) + r"(?!\d)"


def _edges(old: str) -> tuple[str, str]:
    """Regex look-behind / look-ahead that keep a keyword from matching inside a longer word / handle / number."""
    if re.fullmatch(r"\d+", old):              # a phone number: not inside a longer digit string
        return r"(?<!\d)", r"(?!\d)"
    first, last = old[0], old[-1]
    pre = r"(?<!\w)" if first == "@" or re.fullmatch(r"\w", first) else ""
    post = r"(?!\w)" if re.fullmatch(r"\w", last) else ""
    return pre, post


_LINK_HEAD = r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/"
# a URL / domain keyword: ``https://t.me/old``, ``t.me/old``, ``www.shop.com/a``, ``shop.com``
_URL_KEY = re.compile(r"(?:https?://)?(?:www\.)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?#:]\S*)?", re.IGNORECASE)


def is_url_keyword(old: str) -> bool:
    return bool(_URL_KEY.fullmatch(old.strip())) and not old.startswith("@")


def _url_pattern(old: str, delete: bool) -> str:
    """``https://t.me/old`` finds ``http://t.me/old``, ``https://www.t.me/old/`` ... ; a keyword written without the
    scheme leaves the scheme of the text alone. Never inside another domain / longer name (``t.me/older``, ``at.me/old``).
    When the URL is removed, everything that follows it (``/123``, ``?x=1``) goes too."""
    m = re.match(r"(?i)(https?://)?(www\.)?(.*)", old.strip())
    scheme, core = bool(m.group(1)), m.group(3).rstrip("/")
    tail = r"(?![\w-])" + (r"(?:[/?#]\S*)?" if delete else "")
    return r"(?<![\w.@-])" + (r"(?:https?://)?" if (scheme or delete) else "") + r"(?:www\.)?" + re.escape(core) + tail



def _trim(s: str, a: int, e: int) -> int:
    while e > a and s[e - 1] in _TRAIL:
        e -= 1
    return e


class _Compiled:
    def __init__(self, rule: Rule) -> None:
        add, _ = _surrogates()
        self.old, self.new = add(rule.old), add(rule.new)
        self.delete = rule.deletes
        pre, post = _edges(self.old)
        if re.fullmatch(r"\d+", self.old) and self.old.isdecimal() and len(self.old) >= MIN_FLEX_DIGITS:
            self.text_pat = re.compile(_flex_number(self.old))
        elif is_url_keyword(self.old):
            self.text_pat = re.compile(_url_pattern(self.old, self.delete), re.IGNORECASE)
        else:
            self.text_pat = re.compile(pre + re.escape(self.old) + post, re.IGNORECASE)
        self.is_url = is_url_keyword(self.old) and not re.fullmatch(r"\d+", self.old)
        self.link_pat = None
        if re.fullmatch(r"@\w+", self.old) and (self.delete or re.fullmatch(r"@\w+", self.new)):
            name = re.escape(self.old[1:])
            if self.delete:   # the whole link goes (with its path / query)
                self.link_pat = re.compile(r"(?<![\w@])" + _LINK_HEAD + name + r"(?!\w)(?:[/?#]\S*)?", re.IGNORECASE)
            else:             # only the name changes, scheme / host / query stay
                self.link_pat = re.compile(r"(?<![\w@])(" + _LINK_HEAD + r"|tg://resolve\?domain=)" + name + r"(?!\w)",
                                           re.IGNORECASE)

    # -- visible text
    def find_spans(self, s: str) -> list[tuple[int, int, str]]:
        spans = [(m.start(), _trim(s, m.start(), m.end()) if (self.is_url and self.delete) else m.end(), self.new)
                 for m in self.text_pat.finditer(s)]
        if self.link_pat is not None:
            for m in self.link_pat.finditer(s):
                if self.delete:
                    spans.append((m.start(), _trim(s, m.start(), m.end()), ""))
                else:
                    spans.append((m.start(), m.end(), m.group(1) + self.new[1:]))
        spans.sort(key=lambda x: (x[0], -x[1]))
        out: list[tuple[int, int, str]] = []
        last = 0
        for a, e, r in spans:
            if e > a and a >= last:
                out.append((a, e, r))
                last = e
        return out

    # -- the address behind a hidden link
    def rewrite_url(self, url: str):
        """New address, ``None`` when it does not contain the keyword, or ``_DROP`` (remove the link)."""
        add, dele = _surrogates()
        cur = add(url)
        pats = []
        if self.link_pat is not None:
            pats.append((self.link_pat, lambda m: m.group(1) + self.new[1:]))
        if not re.search(r"\s", self.new):       # a space cannot go into an address
            pats.append((self.text_pat, lambda m: self.new))
        hit = False
        for pat, repl in pats:
            if not pat.search(cur):
                continue
            if self.delete:
                return _DROP
            hit = True
            cur = pat.sub(repl, cur)
        out = dele(cur)
        return out if hit and out != url else None

    def apply(self, s: str, ents: list):
        n = 0
        ents = list(ents)
        for i, en in enumerate(ents):
            url = getattr(en, "url", None)
            if not url:
                continue
            res = self.rewrite_url(url)
            if res is None:
                continue
            n += 1
            if res is _DROP:
                ents[i] = None
            else:
                c = copy.copy(en)
                c.url = res
                ents[i] = c
        ents = [e for e in ents if e is not None]
        spans = self.find_spans(s)
        if spans:
            n += len(spans)
            if self.delete:
                s, ents = _finish(s, ents, _widen(s, [[a, e] for a, e, _ in spans]))
            else:
                s, ents = _replace(s, ents, spans)
        return s, ents, n


@lru_cache(maxsize=256)
def _compile(rule: Rule) -> _Compiled:
    return _Compiled(rule)


def _replace(s: str, ents: list, spans: list[tuple[int, int, str]]):
    """Put the replacement text in every span and move the formatting entities along."""
    out, pos = [], 0
    for a, e, r in spans:
        out.append(s[pos:a])
        out.append(r)
        pos = e
    out.append(s[pos:])

    def mapped(x: int, is_end: bool) -> int:
        shift = 0
        for a, e, r in spans:
            if e <= x:
                shift += len(r) - (e - a)
            elif a < x:                       # x falls inside a replaced span
                return a + shift + (len(r) if is_end else 0)
            else:
                break
        return x + shift

    new_ents = []
    for en in ents:
        s0, e0 = en.offset, en.offset + en.length
        touched = any(a < e0 and s0 < e for a, e, _ in spans)
        if touched and type(en).__name__ in _AUTO:
            continue                          # Telegram detects mentions / links in the new text itself
        if any(a <= s0 and e0 <= e and (s0, e0) != (a, e) for a, e, _ in spans):
            continue                          # a fragment of the keyword: nothing sensible is left of it
        ns, ne = mapped(s0, False), mapped(e0, True)
        if ne <= ns:
            continue
        c = copy.copy(en)
        c.offset, c.length = ns, ne - ns
        new_ents.append(c)
    return "".join(out), new_ents


def apply_rules(raw: str, ents, rules: list[Rule]):
    """Return ``(text, entities, hits)``. ``hits`` = replacements made (0 -> text and entities are returned untouched)."""
    if not raw or not rules:
        return raw, ents, 0
    add, dele = _surrogates()
    s = add(raw)
    cur = list(ents or [])
    hits = 0
    for rule in rules:
        s, cur, n = _compile(rule).apply(s, cur)
        hits += n
    if not hits:
        return raw, ents, 0
    return dele(s), cur, hits
