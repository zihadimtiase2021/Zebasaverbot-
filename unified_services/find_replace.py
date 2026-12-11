"""Find & replace in a chat: every message (text or media caption) that contains a keyword is edited in place.

    chat    https://t.me/zdzim/1                  (any message link of the chat, or @username - the number is ignored)
    rules   @rk09444 => @lovebirds25
            01631275156 =>                        (nothing after the arrow = remove it)

* The WHOLE chat is scanned, oldest message first; only messages that really contain a keyword are touched.
* Formatting (bold, links, spoilers ...) is kept, see :mod:`unified_services.textreplace` for the matching rules.
* Telegram only lets an account edit its OWN messages (or those of others when it is an admin with the edit right):
  messages it may not edit are counted, and a run where the first messages are all refused stops early with a hint.
* ``dry_run=True`` only counts and shows examples, nothing is edited. Nothing is edited before the caller has shown
  :meth:`ReplacePlan.summary` and the person confirmed.
* ``FloodWait`` is waited out (short) or ends the run cleanly (long); running it again is safe - fixed messages no longer
  contain the keyword.
"""
from __future__ import annotations

import asyncio
import html as _html
import logging
from dataclasses import dataclass, field

from telethon import errors, utils

from unified_core.tg import parse_chat_ref, parse_message_link, resolve_peer
from unified_core.utils import short_error
from unified_services.bulk_delete import _with_flood_wait
from unified_services.textreplace import Rule, apply_rules, parse_rules  # noqa: F401  (parse_rules re-exported)

log = logging.getLogger("zeba.findrep")

PAUSE = 0.7                 # seconds between two edits (editing faster earns a FloodWait)
DENIED_LIMIT = 25           # this many refused edits in a row, none done yet -> the account cannot edit here
PROGRESS_EVERY = 25         # scanned messages between two progress callbacks
EXAMPLES = 5


def _errs(*names: str) -> tuple:
    return tuple(getattr(errors, n) for n in names if hasattr(errors, n))


NOT_MODIFIED = _errs("MessageNotModifiedError")
DENIED = _errs("MessageAuthorRequiredError", "ChatAdminRequiredError", "ChatWriteForbiddenError",
               "UserNotParticipantError", "ChannelPrivateError", "ChatRestrictedError", "ChatForbiddenError")
TOO_OLD = _errs("MessageEditTimeExpiredError")
GONE = _errs("MessageIdInvalidError", "MessageNotFoundError")
TOO_LONG = _errs("MediaCaptionTooLongError", "MessageTooLongError")      # the new text does not fit (1024 / 4096)


def parse_chat_link(text: str) -> int | str:
    """A message link, ``@username``, a t.me link of the chat or a numeric id -> something ``get_entity`` accepts."""
    t = (text or "").strip().strip("\"'<>")
    try:
        return parse_message_link(t)[0]
    except ValueError:
        pass
    return parse_chat_ref(t)


def message_link(ent, chat_id: int, msg_id: int) -> str:
    user = getattr(ent, "username", None)
    if user:
        return f"https://t.me/{user}/{msg_id}"
    s = str(chat_id)
    return f"https://t.me/c/{s[4:]}/{msg_id}" if s.startswith("-100") else ""


def _show(rule: Rule) -> str:
    new = f"<code>{_html.escape(rule.new)}</code>" if rule.new else "<i>(removed)</i>"
    return f"• <code>{_html.escape(rule.old)}</code> → {new}"


@dataclass
class ReplacePlan:
    chat: object            # resolved entity
    chat_id: int
    name: str
    rules: list
    total: int = 0          # messages in the chat (best effort, 0 = unknown)

    def summary(self) -> str:
        size = f"about <b>{self.total}</b> message(s)" if self.total else "every message"
        return ("🔎 <b>Find &amp; replace</b>\n"
                f"Chat: <b>{_html.escape(self.name)}</b> <code>{self.chat_id}</code>\n"
                f"Scans {size}, oldest first; only messages that contain a keyword are edited.\n\n"
                "<b>Rules</b> (in this order)\n" + "\n".join(_show(r) for r in self.rules) + "\n\n"
                "🔍 <b>Count only</b> shows what would change, without editing anything.\n"
                "⚠️ <b>Replace now</b> edits the messages - the old text cannot be brought back.")


@dataclass
class ReplaceResult:
    total: int = 0
    dry_run: bool = False
    scanned: int = 0
    matched: int = 0            # messages that contain a keyword
    replacements: int = 0       # keyword hits in them
    edited: int = 0
    denied: int = 0             # the account may not edit them
    too_old: int = 0            # Telegram's edit time limit
    empty: int = 0              # a text-only message would end up empty (left as it is)
    too_long: int = 0           # the new text would be longer than Telegram allows (left as it is)
    failed: int = 0
    flood_waits: int = 0
    note: str = ""
    examples: list = field(default_factory=list)     # (link, before, after) - dry run only
    errors: list = field(default_factory=list)

    def line(self, name: str = "") -> str:
        """One short line for a multi-chat report."""
        head = f"<b>{_html.escape(name)}</b>: " if name else ""
        if self.dry_run:
            out = f"📨 {self.scanned} scanned · 🎯 {self.matched} to edit · 🔁 {self.replacements}"
        else:
            icon = "⚠️" if (self.failed or self.denied or self.note) else "✅"
            out = f"{icon} 📨 {self.scanned} scanned · 🎯 {self.matched} found · ✏️ {self.edited} edited"
        extra = []
        if self.denied:
            extra.append(f"🔒 {self.denied}")
        if self.too_old:
            extra.append(f"🕰 {self.too_old}")
        if self.empty:
            extra.append(f"⏭ {self.empty}")
        if self.too_long:
            extra.append(f"📏 {self.too_long}")
        if self.failed:
            extra.append(f"❌ {self.failed}")
        if extra:
            out += " · " + " ".join(extra)
        if self.note:
            out += f"\n   <i>{_html.escape(self.note[:160])}</i>"
        return head + out

    def text(self) -> str:
        if self.dry_run:
            out = (f"🔍 <b>Count finished</b> — nothing was changed\n📨 scanned: <b>{self.scanned}</b> · "
                   f"🎯 messages to edit: <b>{self.matched}</b> · 🔁 replacements: {self.replacements}")
        else:
            icon = "⚠️" if (self.failed or self.denied or self.note) else "✅"
            out = (f"{icon} <b>Find &amp; replace finished</b>\n📨 scanned: {self.scanned} · 🎯 found: {self.matched}"
                   f" · ✏️ edited: <b>{self.edited}</b>")
        extra = []
        if self.denied:
            extra.append(f"🔒 not allowed: {self.denied}")
        if self.too_old:
            extra.append(f"🕰 too old to edit: {self.too_old}")
        if self.empty:
            extra.append(f"⏭ would be empty: {self.empty}")
        if self.too_long:
            extra.append(f"📏 too long after replace: {self.too_long}")
        if self.failed:
            extra.append(f"❌ failed: {self.failed}")
        if self.flood_waits:
            extra.append(f"⏳ flood waits: {self.flood_waits}")
        if extra:
            out += "\n" + " · ".join(extra)
        if self.note:
            out += f"\n<i>{_html.escape(self.note)}</i>"
        if self.errors:
            out += "\n<i>" + _html.escape("; ".join(dict.fromkeys(self.errors[:3]))[:300]) + "</i>"
        for link, before, after in self.examples:
            head = f'<a href="{_html.escape(link)}">message</a>' if link else "message"
            out += f"\n\n{head}\n<code>{_html.escape(before[:150])}</code>\n→ <code>{_html.escape(after[:150])}</code>"
        return out


async def _count(client, chat) -> int:
    try:
        res = await client.get_messages(chat, limit=0)
        return int(getattr(res, "total", 0) or 0)
    except Exception:
        return 0


async def resolve_chat(client, chat_text: str):
    """The chat entity for a link / @username. Raises ValueError with a message that can be shown to the person."""
    ref = parse_chat_link(chat_text)
    try:
        return await resolve_peer(client, ref)
    except RuntimeError as exc:
        raise ValueError("that chat was not found - this account must be a member of it") from exc


def chat_name(ent) -> str:
    try:
        return utils.get_display_name(ent) or "chat"
    except Exception:
        return "chat"


async def make_plan(client, chat_text: str, rules: list) -> ReplacePlan:
    """Resolve the chat and bundle it with the rules. Raises ValueError with a message that can be shown."""
    ent = await resolve_chat(client, chat_text)
    return ReplacePlan(ent, utils.get_peer_id(ent), chat_name(ent), list(rules), await _count(client, ent))


def _foreign(plan: ReplacePlan, msg) -> bool:
    """True for a message this account certainly cannot edit: someone else posted it in a group / private chat.
    (In a channel an admin may edit other admins' posts, so channels are always tried; an unknown author is tried too.)"""
    if getattr(plan.chat, "broadcast", False) or getattr(msg, "out", None) is not False:
        return False
    sender = getattr(msg, "sender_id", None)
    return sender is not None and sender != plan.chat_id      # a group's anonymous admin posts as the chat itself


def _has_media(msg) -> bool:
    media = getattr(msg, "media", None)
    return media is not None and type(media).__name__ != "MessageMediaWebPage"


async def _edit(client, plan: ReplacePlan, msg, text: str, ents: list, result: ReplaceResult) -> str:
    """One edit -> 'ok' | 'same' | 'denied' | 'old' | 'gone' | 'long' | 'failed'."""
    keep_preview = type(getattr(msg, "media", None)).__name__ == "MessageMediaWebPage"
    try:
        await _with_flood_wait(lambda: client.edit_message(
            plan.chat, msg.id, text=text, formatting_entities=ents, parse_mode=None, link_preview=keep_preview), result)
        return "ok"
    except NOT_MODIFIED:
        return "same"
    except DENIED:
        return "denied"
    except TOO_OLD:
        return "old"
    except GONE:
        return "gone"
    except TOO_LONG:
        return "long"
    except errors.FloodWaitError:
        raise
    except Exception as exc:
        log.warning("find/replace: message %s not edited: %s", getattr(msg, "id", "?"), short_error(exc))
        if len(result.errors) < 20:
            result.errors.append(short_error(exc))
        return "failed"


async def run(client, plan: ReplacePlan, *, dry_run: bool = False, progress=None, pause: float = PAUSE,
              should_stop=None) -> ReplaceResult:
    """Scan the chat and edit (or, with ``dry_run``, only count) every message that contains a keyword.
    ``progress(result)`` is awaited now and then; ``should_stop()`` is asked before every message - True ends the
    run cleanly (what was edited stays edited)."""
    res = ReplaceResult(total=plan.total, dry_run=dry_run)
    denied_in_a_row = 0
    try:
        async for msg in client.iter_messages(plan.chat, reverse=True):
            if should_stop is not None and should_stop():
                res.note = f"stopped by you after {res.scanned} message(s) - the rest was not touched"
                break
            res.scanned += 1
            touched = False
            raw = getattr(msg, "raw_text", None) or getattr(msg, "message", None) or ""
            if raw:
                text, ents, hits = apply_rules(raw, getattr(msg, "entities", None), plan.rules)
                if hits:
                    res.matched += 1
                    res.replacements += hits
                    if not text.strip() and not _has_media(msg):
                        res.empty += 1                  # Telegram cannot make a text message empty
                    elif dry_run:
                        if _foreign(plan, msg):
                            res.denied += 1                 # shown before anything is edited
                        if len(res.examples) < EXAMPLES:
                            res.examples.append((message_link(plan.chat, plan.chat_id, msg.id), raw, text))
                    elif _foreign(plan, msg):
                        res.denied += 1                     # no request, no pause: Telegram would refuse it anyway
                    else:
                        outcome = await _edit(client, plan, msg, text, list(ents or []), res)
                        touched = True
                        if outcome == "ok":
                            res.edited += 1
                            denied_in_a_row = 0
                        elif outcome == "denied":
                            res.denied += 1
                            denied_in_a_row += 1
                        elif outcome == "old":
                            res.too_old += 1
                        elif outcome == "long":
                            res.too_long += 1
                        elif outcome == "failed":
                            res.failed += 1
                        if outcome == "denied" and not res.edited and denied_in_a_row >= DENIED_LIMIT:
                            res.note = ("stopped: this account is not allowed to edit these messages (someone else posted "
                                        "them and it has no admin 'Edit messages' right). Pick the account that posted "
                                        "them (👤 Account in the Forward menu) and try again.")
                            break
                        if pause:
                            await asyncio.sleep(pause)
            if progress is not None and (touched or res.scanned % PROGRESS_EVERY == 0):
                try:
                    await progress(res)
                except Exception as exc:
                    log.debug("find/replace progress callback failed: %s", exc)
        if res.denied and not res.edited and not res.note and not dry_run:
            res.note = (f"nothing was edited: this account may not edit those {res.denied} message(s) (someone else posted "
                        "them and it has no admin 'Edit messages' right). Pick the account that posted them "
                        "(👤 Account in the Forward menu) and try again.")
    except errors.FloodWaitError as exc:
        res.note = (f"stopped: Telegram asks to wait {getattr(exc, 'seconds', '?')}s - run it again later "
                    "(messages that were fixed are not touched again)")
    except Exception as exc:
        log.exception("find/replace run failed")
        res.errors.append(short_error(exc))
        res.note = f"stopped by an error after {res.scanned} message(s): {short_error(exc)}"
    return res
