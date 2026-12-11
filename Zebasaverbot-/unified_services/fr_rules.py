"""Saved Find & Replace rules: the keyword / URL list that can be added to, edited and deleted at any time.

Every entry is ``{"old": "@old", "new": "@new", "on": True}``; ``new == ""`` means "remove it".  Entries switched
OFF stay in the list but are skipped when a run starts.  The list is kept

* in ONE small message in the Saved Messages of the primary account (tag ``#zeba_frrules``) - it survives a redeploy
  on a host without a disk, and does not fill the shared runtime-settings message, and
* in the database (fallback / second copy).

Pure list logic (no Telegram calls) lives in :class:`RuleBook`; only :meth:`RuleBook.load` / :meth:`RuleBook.save`
touch Telegram and the database.
"""
from __future__ import annotations

import asyncio
import json
import logging

from unified_core.database import db
from unified_core.utils import NOTIFY_MARK
from unified_services.textreplace import MAX_RULES, MIN_KEYWORD, Rule, apply_rules, parse_rules

log = logging.getLogger("zeba.frrules")

TAG = "#zeba_frrules"
DB_KEY = "fr_rules"
MAX_CHARS = 3900            # one Saved Messages message holds 4096 characters
MAX_LEN = 200               # characters of one keyword / replacement


class RuleBook:
    def __init__(self, userbot=None) -> None:
        self.userbot = userbot
        self.items: list[dict] = []
        self.last_chat: str = ""            # the chat of the last run (one tap to use it again)
        self.msg_id: int | None = None
        self._lock = asyncio.Lock()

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

    # ------------------------------------------------------------------ changes (pure, caller saves)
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
            raise ValueError(f"too many saved rules ({len(staged)}); the limit is {MAX_RULES} - delete some first")
        _check_size(staged)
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
        _check_size(staged)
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

    # ------------------------------------------------------------------ persistence
    def _payload(self) -> dict:
        return {"v": 1, "rules": [[i["old"], i["new"], 1 if i.get("on", True) else 0] for i in self.items],
                "chat": self.last_chat}

    def _apply(self, data) -> bool:
        if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
            return False
        items = []
        for row in data["rules"]:
            if (isinstance(row, (list, tuple)) and len(row) >= 2 and isinstance(row[0], str)
                    and isinstance(row[1], str) and len(row[0].strip()) >= MIN_KEYWORD):
                items.append({"old": row[0], "new": row[1], "on": bool(row[2]) if len(row) > 2 else True})
        self.items = items[:MAX_RULES]
        self.last_chat = data["chat"] if isinstance(data.get("chat"), str) else ""
        return True

    async def load(self) -> None:
        """Saved Messages first (it survives a redeploy), then the database."""
        if self.userbot is not None:
            try:
                async for m in self.userbot.iter_messages("me", search=TAG, limit=10):
                    text = getattr(m, "raw_text", None) or getattr(m, "message", "") or ""
                    if getattr(m, "out", True) and TAG in text:
                        a, b = text.find("{"), text.rfind("}")
                        if a >= 0 and b > a and self._apply(json.loads(text[a:b + 1])):
                            self.msg_id = m.id
                            log.info("Find & replace: %d saved rule(s) loaded", len(self.items))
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
        """Write both copies. Raises ValueError when the list does not fit into one message."""
        text = (f"{NOTIFY_MARK}\U0001F50E Zeba find & replace rules (please do not delete)\n{TAG}\n"
                + json.dumps(self._payload(), ensure_ascii=False, separators=(",", ":")))
        if len(text) > MAX_CHARS:
            raise ValueError("the saved rules are too big for one Saved Messages message - delete some rules")
        async with self._lock:
            try:
                await db.set_setting(DB_KEY, json.dumps(self._payload(), ensure_ascii=False))
            except Exception as exc:
                log.debug("could not save find & replace rules to the database: %s", exc)
            if self.userbot is None:
                return
            try:
                if self.msg_id:
                    try:
                        await self.userbot.edit_message("me", self.msg_id, text, parse_mode=None)
                        return
                    except Exception as exc:
                        if "not modified" in str(exc).lower():
                            return
                        log.info("find & replace rules message could not be edited (%s) - sending a new one", exc)
                        self.msg_id = None
                m = await self.userbot.send_message("me", text, parse_mode=None)
                self.msg_id = m.id
            except Exception as exc:
                log.warning("could not save the find & replace rules to Saved Messages: %s", exc)


def _check_size(items: list[dict]) -> None:
    for i in items:
        if len(i["old"]) > MAX_LEN or len(i["new"]) > MAX_LEN:
            raise ValueError(f"a keyword / replacement can be at most {MAX_LEN} characters")
    probe = json.dumps({"v": 1, "rules": [[i["old"], i["new"], 1] for i in items], "chat": ""},
                       ensure_ascii=False, separators=(",", ":"))
    if len(probe) > MAX_CHARS - 200:
        raise ValueError("the saved rules would be too big - delete some rules first")


def _warn(rule: Rule) -> str:
    """A replacement that contains its own keyword grows every time the rule runs."""
    if rule.new and apply_rules(rule.new, None, [rule])[2]:
        return (f"«{rule.old[:40]}» is part of its own replacement - running this rule twice on a message "
                "would repeat the text")
    return ""
