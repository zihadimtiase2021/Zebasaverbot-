"""Saved Find & Replace rules: one rule list PER CHAT (URL) - add, edit, delete and switch them at any time.

The store (:class:`RuleBook`) holds any number of chats; every chat has its own :class:`RuleList`::

    https://t.me/zdzim/1      ->  @rk09444 => @lovebirds25      (these rules run ONLY in that chat)
    https://t.me/other/5      ->  01631275156 =>

Every rule is ``{"old": "@old", "new": "@new", "on": True}``; ``new == ""`` means "remove it".  Rules switched OFF
stay in the list but are skipped when a run starts.  The whole store is kept

* in a few small messages in the Saved Messages of the primary account (tag ``#zeba_frrules``, split into parts when
  it is longer than one message) - it survives a redeploy on a host without a disk, and
* in the database (fallback / second copy).

Pure list logic (no Telegram calls) lives in :class:`RuleList` / :class:`RuleBook`; only :meth:`RuleBook.load` /
:meth:`RuleBook.save` touch Telegram and the database.  An older single-list save (v1) is migrated on load.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from unified_core.database import db
from unified_core.utils import NOTIFY_MARK
from unified_services.textreplace import MAX_RULES, MIN_KEYWORD, Rule, apply_rules, parse_rules

log = logging.getLogger("zeba.frrules")

TAG = "#zeba_frrules"
DB_KEY = "fr_rules"
CHUNK = 3300                # characters of the saved JSON per Saved Messages message (one holds 4096)
MAX_PARTS = 12              # at most this many Saved Messages messages
MAX_TOTAL = CHUNK * MAX_PARTS - 400
MAX_LEN = 200               # characters of one keyword / replacement
MAX_CHATS = 30              # chats (URLs) in the list

_PART = re.compile(re.escape(TAG) + r"[ \t]+(\d+)/(\d+)[ \t]*\n")
_TME = re.compile(r"(?i)^(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(.+)$")
_CHAT_LINE = re.compile(r"(?i)^(?:(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/\S+|@\w{3,})$")
_NUMBERING = re.compile(r"^\s*\d{1,2}[.)]\s+")


# ---------------------------------------------------------------------------------------------- chat helpers
def chat_key(text: str) -> str:
    """The identity of a chat: every message link / @username / t.me link of the same chat gives the same key."""
    t = (text or "").strip().strip("\"'<>").rstrip("/")
    m = _TME.match(t)
    if m:
        parts = m.group(1).split("?")[0].strip("/").split("/")
        if parts[0] == "c" and len(parts) >= 2:
            return "c/" + parts[1]
        if parts[0] == "s" and len(parts) >= 2:          # t.me/s/name = the public web preview of a channel
            parts = parts[1:]
        return parts[0].lower()
    return t.lstrip("@").lower()


def is_chat_line(line: str) -> bool:
    """A line that is only a t.me link or an @username (no arrow) names a chat, it is not a rule."""
    s = _NUMBERING.sub("", line or "").strip().strip("\"'<>")
    return bool(_CHAT_LINE.fullmatch(s)) and not re.search(r"=>|->|→|\s", s)


def parse_blocks(text: str) -> list[tuple[str, str]]:
    """``https://t.me/a/1`` / ``@a`` lines start a chat; the lines below it are ITS rules (until the next chat line).
    Returns [(chat text, rules text)] - rules text may be empty (a chat without rules yet).
    Raises ValueError (shown to the person) when the text has no chat or rules come before the first chat."""
    blocks: list[tuple[str, list[str]]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if is_chat_line(line):
            blocks.append((_NUMBERING.sub("", line).strip().strip("\"'<>"), []))
        elif blocks:
            blocks[-1][1].append(raw)
        elif parse_rules_quiet(raw):
            raise ValueError("send the chat link first (e.g. https://t.me/zdzim/1), then its rules below it")
    if not blocks:
        raise ValueError("send at least one chat link or @username, e.g.  https://t.me/zdzim/1")
    return [(chat, "\n".join(lines)) for chat, lines in blocks]


def parse_rules_quiet(text: str) -> bool:
    return any(ln.strip() for ln in (text or "").splitlines())


# ---------------------------------------------------------------------------------------------- one chat's rules
class RuleList:
    """The rules of ONE chat. Pure list logic - the caller saves the book afterwards."""

    def __init__(self, items: list[dict] | None = None) -> None:
        self.items: list[dict] = items if items is not None else []

    # ------------------------------------------------------------------ queries
    def __len__(self) -> int:
        return len(self.items)

    def active(self) -> list[Rule]:
        return [Rule(i["old"], i["new"]) for i in self.items if i.get("on", True)]

    def index_of(self, old: str) -> int:
        low = old.lower()
        return next((n for n, i in enumerate(self.items) if i["old"].lower() == low), -1)

    def get(self, n: int) -> dict:
        if not 0 <= n < len(self.items):
            raise IndexError("That rule no longer exists.")
        return self.items[n]

    # ------------------------------------------------------------------ changes
    def add(self, text: str) -> tuple[int, int, list[str]]:
        """Add rule lines. A keyword that is already in the list gets the new replacement.
        Returns (added, updated, warnings). Raises ValueError with a message that can be shown."""
        rules = parse_rules(text)
        added = updated = 0
        warnings: list[str] = []
        staged = [dict(i) for i in self.items]
        for r in rules:
            warn = _warn(r)
            if warn:
                warnings.append(warn)
            hit = next((i for i in staged if i["old"].lower() == r.old.lower()), None)
            if hit is not None:
                if hit["new"] != r.new:
                    hit["new"] = r.new
                    updated += 1
                continue
            staged.append({"old": r.old, "new": r.new, "on": True})
            added += 1
        if len(staged) > MAX_RULES:
            raise ValueError(f"too many rules for one chat ({len(staged)}); the limit is {MAX_RULES} - delete some first")
        _check_len(staged)
        self.items = staged
        return added, updated, warnings

    def edit(self, n: int, text: str) -> list[str]:
        """Replace rule n with the single rule written in ``text``. Raises ValueError (shown to the person)."""
        self.get(n)
        rules = parse_rules(text)
        if len(rules) != 1:
            raise ValueError("send exactly one rule, e.g.  @old => @new")
        r = rules[0]
        clash = self.index_of(r.old)
        if clash not in (-1, n):
            raise ValueError(f"«{r.old[:60]}» is already rule #{clash + 1} - edit or delete that one instead")
        staged = [dict(i) for i in self.items]
        staged[n] = {"old": r.old, "new": r.new, "on": staged[n].get("on", True)}
        _check_len(staged)
        self.items = staged
        warn = _warn(r)
        return [warn] if warn else []

    def delete(self, n: int) -> dict:
        self.get(n)
        return self.items.pop(n)

    def toggle(self, n: int) -> bool:
        item = self.get(n)
        item["on"] = not item.get("on", True)
        return item["on"]

    def set_all(self, on: bool) -> None:
        for i in self.items:
            i["on"] = on

    def clear(self) -> int:
        n = len(self.items)
        self.items = []
        return n


class ChatEntry:
    """A chat (its URL as the person typed it) and the rules that run in it - and only in it."""

    def __init__(self, url: str = "", name: str = "", rules: RuleList | None = None) -> None:
        self.url = url
        self.name = name
        self.rules = rules if rules is not None else RuleList()

    @property
    def key(self) -> str:
        return chat_key(self.url)

    def label(self, width: int = 26) -> str:
        text = self.name or (("@" + self.key) if self.key and not self.key.startswith(("c/", "-")) and
                             not self.key.isdigit() else self.key) or "no chat set"
        return text if len(text) <= width else text[:width - 1] + "…"

    def counts(self) -> tuple[int, int]:
        return len(self.rules.active()), len(self.rules)


# ---------------------------------------------------------------------------------------------- the store
class RuleBook:
    def __init__(self, userbot=None) -> None:
        self.userbot = userbot
        self.chats: list[ChatEntry] = []
        self.msg_ids: list[int] = []
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ queries
    def __len__(self) -> int:
        return len(self.chats)

    def total_rules(self) -> int:
        return sum(len(c.rules) for c in self.chats)

    def chat(self, ci: int) -> ChatEntry:
        if not 0 <= ci < len(self.chats):
            raise IndexError("That chat no longer exists.")
        return self.chats[ci]

    def find(self, url: str) -> int:
        key = chat_key(url)
        return next((n for n, c in enumerate(self.chats) if key and c.key == key), -1)

    def runnable(self) -> list[ChatEntry]:
        """Chats that have a URL and at least one rule that is ON."""
        return [c for c in self.chats if c.url and c.rules.active()]

    # ------------------------------------------------------------------ changes (pure, caller saves)
    def add_chat(self, url: str, name: str = "") -> tuple[int, bool]:
        """Add a chat (-> (index, created)); a chat that is already in the list is not added twice."""
        url = (url or "").strip()
        if not chat_key(url):
            raise ValueError("send a t.me link or an @username of the chat")
        if len(url) > MAX_LEN:
            raise ValueError(f"a chat link can be at most {MAX_LEN} characters")
        n = self.find(url)
        if n >= 0:
            if name and not self.chats[n].name:
                self.chats[n].name = name
            return n, False
        if len(self.chats) >= MAX_CHATS:
            raise ValueError(f"too many chats ({len(self.chats)}); the limit is {MAX_CHATS} - remove one first")
        self.chats.append(ChatEntry(url, name))
        return len(self.chats) - 1, True

    def set_url(self, ci: int, url: str, name: str = "") -> None:
        entry = self.chat(ci)
        url = (url or "").strip()
        if not chat_key(url):
            raise ValueError("send a t.me link or an @username of the chat")
        if len(url) > MAX_LEN:
            raise ValueError(f"a chat link can be at most {MAX_LEN} characters")
        clash = self.find(url)
        if clash not in (-1, ci):
            raise ValueError(f"that chat is already in the list (#{clash + 1}) - add the rules there instead")
        entry.url, entry.name = url, name

    def remove_chat(self, ci: int) -> ChatEntry:
        self.chat(ci)
        return self.chats.pop(ci)

    def clear(self) -> int:
        n = len(self.chats)
        self.chats = []
        return n

    # ------------------------------------------------------------------ persistence
    def _payload(self) -> dict:
        return {"v": 2, "chats": [{"chat": c.url, "name": c.name,
                                   "rules": [[i["old"], i["new"], 1 if i.get("on", True) else 0] for i in c.rules.items]}
                                  for c in self.chats]}

    def _dump(self) -> str:
        return json.dumps(self._payload(), ensure_ascii=False, separators=(",", ":"))

    def check_size(self) -> None:
        if len(self._dump()) > MAX_TOTAL:
            raise ValueError("the saved rules would be too big - remove some chats or rules first")

    @staticmethod
    def _rules_from(rows) -> list[dict]:
        items = []
        for row in rows if isinstance(rows, list) else []:
            if (isinstance(row, (list, tuple)) and len(row) >= 2 and isinstance(row[0], str)
                    and isinstance(row[1], str) and len(row[0].strip()) >= MIN_KEYWORD):
                items.append({"old": row[0], "new": row[1], "on": bool(row[2]) if len(row) > 2 else True})
        return items[:MAX_RULES]

    def _apply(self, data) -> bool:
        if not isinstance(data, dict):
            return False
        chats: list[ChatEntry] = []
        if isinstance(data.get("chats"), list):                             # v2
            for c in data["chats"]:
                if isinstance(c, dict) and isinstance(c.get("chat"), str):
                    chats.append(ChatEntry(c["chat"], c["name"] if isinstance(c.get("name"), str) else "",
                                           RuleList(self._rules_from(c.get("rules")))))
        elif isinstance(data.get("rules"), list):                           # v1: ONE list + the chat of the last run
            items = self._rules_from(data["rules"])
            last = data["chat"] if isinstance(data.get("chat"), str) else ""
            if items or last:
                chats.append(ChatEntry(last, "", RuleList(items)))
        else:
            return False
        self.chats = chats[:MAX_CHATS]
        return True

    async def load(self) -> None:
        """Saved Messages first (it survives a redeploy), then the database."""
        if self.userbot is not None:
            try:
                found: dict[int, tuple[int, str]] = {}          # part number -> (message id, text), newest wins
                total = 0
                async for m in self.userbot.iter_messages("me", search=TAG, limit=60):
                    text = getattr(m, "raw_text", None) or getattr(m, "message", "") or ""
                    if not getattr(m, "out", True) or TAG not in text:
                        continue
                    pm = _PART.search(text)
                    if pm:
                        i, n = int(pm.group(1)), int(pm.group(2))
                        if total and n != total:
                            continue                           # a leftover of an older, differently split save
                        total = total or n
                        found.setdefault(i, (m.id, text[pm.end():]))
                    elif not found:                            # v1: one message, JSON right after the tag line
                        a, b = text.find("{"), text.rfind("}")
                        if a >= 0 and b > a and self._apply(json.loads(text[a:b + 1])):
                            self.msg_ids = [m.id]
                            log.info("Find & replace: %d saved chat(s) loaded (old format)", len(self.chats))
                            return
                if total and all(i in found for i in range(1, total + 1)):
                    raw = "".join(found[i][1] for i in range(1, total + 1))
                    if self._apply(json.loads(raw)):
                        self.msg_ids = [found[i][0] for i in range(1, total + 1)]
                        log.info("Find & replace: %d saved chat(s) loaded", len(self.chats))
                        return
            except Exception as exc:
                log.warning("could not read the saved find & replace rules: %s", exc)
        try:
            raw = await db.get_setting(DB_KEY)
            if raw:
                self._apply(json.loads(raw))
        except Exception as exc:
            log.debug("could not read find & replace rules from the database: %s", exc)

    async def save(self) -> None:
        """Write both copies. Raises ValueError when the store does not fit into the Saved Messages parts."""
        dump = self._dump()
        if len(dump) > MAX_TOTAL:
            raise ValueError("the saved rules are too big - remove some chats or rules")
        parts = [dump[i:i + CHUNK] for i in range(0, len(dump), CHUNK)] or [dump]
        async with self._lock:
            try:
                await db.set_setting(DB_KEY, dump)
            except Exception as exc:
                log.debug("could not save find & replace rules to the database: %s", exc)
            if self.userbot is None:
                return
            try:
                ids: list[int] = []
                for n, chunk in enumerate(parts, 1):
                    text = (f"{NOTIFY_MARK}\U0001F50E Zeba find & replace rules (please do not delete)\n"
                            f"{TAG} {n}/{len(parts)}\n{chunk}")
                    old = self.msg_ids[n - 1] if n <= len(self.msg_ids) else None
                    if old:
                        try:
                            await self.userbot.edit_message("me", old, text, parse_mode=None)
                            ids.append(old)
                            continue
                        except Exception as exc:
                            if "not modified" in str(exc).lower():
                                ids.append(old)
                                continue
                            log.info("find & replace rules message could not be edited (%s) - sending a new one", exc)
                    m = await self.userbot.send_message("me", text, parse_mode=None)
                    ids.append(m.id)
                extra = self.msg_ids[len(parts):]               # the store got shorter: remove the unused parts
                self.msg_ids = ids
                if extra:
                    try:
                        await self.userbot.delete_messages("me", extra)
                    except Exception as exc:
                        log.debug("could not remove unused find & replace parts: %s", exc)
            except Exception as exc:
                log.warning("could not save the find & replace rules to Saved Messages: %s", exc)


def _check_len(items: list[dict]) -> None:
    for i in items:
        if len(i["old"]) > MAX_LEN or len(i["new"]) > MAX_LEN:
            raise ValueError(f"a keyword / replacement can be at most {MAX_LEN} characters")


def _warn(rule: Rule) -> str:
    """A replacement that contains its own keyword grows every time the rule runs."""
    if rule.new and apply_rules(rule.new, None, [rule])[2]:
        return (f"«{rule.old[:40]}» is part of its own replacement - running this rule twice on a message "
                "would repeat the text")
    return ""
