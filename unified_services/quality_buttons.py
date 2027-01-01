"""Quality menu as buttons. Telegram lets only bots attach buttons, so the control bot provides them:
in its own chat it sends the menu itself; anywhere else your account posts it through the bot's inline mode
(enable once: @BotFather -> /setinline)."""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass

from telethon import Button, events

from unified_core.utils import NOTIFY_MARK, esc, human_size
from unified_services.pipeline import Job
from unified_services.quality import Option

log = logging.getLogger("zeba.quality")

TTL = 1800  # seconds a menu stays answerable


@dataclass
class Menu:
    app: object
    url: str
    title: str
    options: list[Option]
    caption: str | None
    dest: int | None
    at: float
    where: int = 0
    message_id: int = 0  # set when your account posted it (inline mode)


MENUS: dict[str, Menu] = {}


def text_of(menu: Menu) -> str:
    return (NOTIFY_MARK + f"🎬 <b>{esc(menu.title[:200]) or 'Video'}</b>\n<code>{esc(menu.url)}</code>\n\n"
            "Choose a quality:")


def buttons_of(token: str, menu: Menu) -> list:
    rows = [[Button.inline(f"{o.label}  ·  {'~' + human_size(o.size) if o.size else 'size unknown'}",
                           f"q:{token}:{n}".encode())] for n, o in enumerate(menu.options)]
    return rows + [[Button.inline("✖️ Cancel", f"q:{token}:x".encode())]]


def _alive(token: str) -> Menu | None:
    now = time.monotonic()
    for key in [k for k, m in MENUS.items() if now - m.at > TTL]:
        del MENUS[key]
    return MENUS.get(token)


async def send(app, where: int, bot_chat: int | None, menu: Menu) -> None:
    """Post the menu with buttons into chat `where`. Raises if buttons are not possible there."""
    token = secrets.token_hex(8)
    menu.where = where
    MENUS[token] = menu
    try:
        if where == bot_chat:
            await app.control_bot.send_message(app.me_id, text_of(menu), buttons=buttons_of(token, menu),
                                               parse_mode="html", link_preview=False)
        else:
            bot = await app.control_bot.get_me()
            results = await app.userbot.inline_query(bot.username, f"q:{token}")
            menu.message_id = (await results[0].click(where)).id
    except Exception:
        MENUS.pop(token, None)
        raise


def register_quality_buttons(bot) -> None:
    @bot.on(events.InlineQuery(pattern=r"^q:([0-9a-f]+)$"))
    async def inline_menu(event):
        token = event.pattern_match.group(1)
        menu = _alive(token)
        if menu is None or event.sender_id != menu.app.me_id:  # only the account that asked
            return await event.answer([], cache_time=0, private=True)
        article = await event.builder.article("Choose a quality", text=text_of(menu), parse_mode="html",
                                              buttons=buttons_of(token, menu), link_preview=False)
        await event.answer([article], cache_time=0, private=True)

    @bot.on(events.CallbackQuery(pattern=rb"^q:([0-9a-f]+):(\d+|x)$"))
    async def chosen(event):
        token = event.pattern_match.group(1).decode()
        pick = event.pattern_match.group(2).decode()
        menu = _alive(token)
        if menu is None:
            return await event.answer("This menu has expired. Send the link again.", alert=True)
        if event.sender_id != menu.app.me_id:
            return await event.answer("This menu is not yours.", alert=True)
        if pick == "x":
            done = "Cancelled"
        else:
            if int(pick) >= len(menu.options):
                return await event.answer("Unknown choice")
            option = menu.options[int(pick)]
            if not menu.app.queue.enqueue(Job(url=menu.url, force=True, custom_caption=menu.caption,
                                              dest_chat=menu.dest, fmt=option.fmt)):
                return await event.answer("This link is already downloading.", alert=True)
            done = f"Downloading {option.label}…"
        MENUS.pop(token, None)
        await event.answer(done)
        try:
            if menu.message_id:
                await menu.app.userbot.delete_messages(menu.where, [menu.message_id])
            else:
                await event.delete()
        except Exception as exc:
            log.info("quality menu not removed: %s", exc)
