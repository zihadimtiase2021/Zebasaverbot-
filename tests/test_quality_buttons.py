import asyncio
import re
import time
from types import SimpleNamespace as NS

import pytest

from unified_services import quality_buttons as qb
from unified_services.quality import Option


class Bot:
    def __init__(self):
        self.handlers, self.sent = [], []

    def on(self, builder):
        return lambda f: self.handlers.append(f) or f

    async def send_message(self, chat, text, **kw):
        self.sent.append((chat, kw["buttons"]))

    async def get_me(self):
        return NS(username="ctl_bot")


def setup(inline_ok=True):
    bot, jobs, deleted, asked = Bot(), [], [], []

    async def click(where):
        return NS(id=77)

    async def inline_query(name, query):
        if not inline_ok:
            raise RuntimeError("BotInlineDisabled")
        asked.append(query)
        return [NS(click=click)]

    async def delete_messages(chat, ids):
        deleted.append((chat, ids))

    app = NS(me_id=1, control_bot=bot, queue=NS(enqueue=lambda j: jobs.append(j) or True),
             userbot=NS(inline_query=inline_query, delete_messages=delete_messages))
    qb.register_quality_buttons(bot)
    menu = qb.Menu(app, "https://example.org/v", "Clip", [Option("720p", 10, "a"), Option("360p", None, "b")],
                   None, None, time.monotonic())
    return app, bot, menu, jobs, deleted, asked


def press(data, sender=1):
    answers = []

    async def answer(text=None, **kw):
        answers.append(text)

    async def delete():
        answers.append("deleted")

    return NS(sender_id=sender, answer=answer, delete=delete,
              pattern_match=re.match(rb"^q:([0-9a-f]+):(\d+|x)$", data)), answers


@pytest.mark.parametrize("where", [999, -100, 1])
def test_button_press_downloads_the_choice(where):
    app, bot, menu, jobs, deleted, asked = setup()

    async def run():
        await qb.send(app, where, 999, menu)
        token = next(t for t, m in qb.MENUS.items() if m is menu)
        assert (bot.sent and not asked) if where == 999 else (asked == [f"q:{token}"] and not bot.sent)
        stranger, said = press(f"q:{token}:1".encode(), sender=5)
        await bot.handlers[1](stranger)
        assert not jobs and "not yours" in said[0]
        event, said = press(f"q:{token}:1".encode())
        await bot.handlers[1](event)
        assert [(j.fmt, j.force) for j in jobs] == [("b", True)] and token not in qb.MENUS
        assert deleted == ([] if where == 999 else [(where, [77])])

    asyncio.run(run())


def test_inline_disabled_is_reported_to_the_caller():
    app, bot, menu, *_ = setup(inline_ok=False)
    with pytest.raises(RuntimeError):
        asyncio.run(qb.send(app, -100, 999, menu))
    assert menu not in qb.MENUS.values()
