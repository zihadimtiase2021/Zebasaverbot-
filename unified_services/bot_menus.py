"""Button menus of the control bot: every live setting can be changed with taps, no commands needed.

Screens: Watermark (text, font, colours, position, size, switches, preview) · Settings (target channel, caption and
comment switches) · Translation (provider) · 🔎 Find & replace (saved chats / URLs, each with its own keyword list: add, edit, delete, on/off, run) · Forward routes (watch on/off, Forward all, progress, links, ban words, delete, add). Text input (watermark text, hex colour,
channel, route chats) is asked in chat: tap the button, then send the value (Cancel button on every prompt).

Several Telegram accounts: the Forward screens work on ONE account at a time (👤 Account button = pick it). When a new
route is added and more than one account is a member of both chats, you choose which account does the copying.
"""
from __future__ import annotations

import contextvars
import html
import logging
import re
import time
import zlib

from telethon import Button, errors, events

from unified_core.utils import short_error, url_rule
from unified_services import ui, watermark
from unified_services.runtime_config import NUMBERS, TOGGLES, wm_status
from unified_services.runtime_config import PLATFORMS, platform_key

log = logging.getLogger("zeba.menus")
B = Button.inline
MAIN = ui.main_row()
ON = ui.onoff

WM_SW = {"WM_ENABLED": "📥 Media sent to bot", "WM_ON_URL": "🔗 Downloaded links", "WM_ON_FWD": "🔁 Forwarded media"}
SET_SW = {"INCLUDE_SOURCE_LINK": "🔗 Source link", "COMMENTS_ENABLED": "💬 Repost comments",
          "INCLUDE_COMMENT_COUNT": "🔢 Comment count", "INCLUDE_ORIGINAL_CAPTION": "📝 Original caption",
          "TRANSLATE_ENABLED": "🌐 Bangla translation"}
STEP = {"WM_ANGLE": 15, "WM_SIZE": 1, "WM_MARGIN": 1, "WM_OPACITY": 10, "WM_BG_OPACITY": 10, "MAX_COMMENTS": 5}
COLORS = [("⚪ White", "FFFFFF"), ("⚫ Black", "000000"), ("🔴 Red", "EF4444"), ("🟡 Yellow", "FFD400"),
          ("🟢 Green", "22C55E"), ("🔵 Blue", "3B82F6"), ("🟣 Purple", "A855F7"), ("🟠 Orange", "F97316"),
          ("🩶 Gray", "808080")]
GRID = [["tl", "tc", "tr"], ["ml", "mc", "mr"], ["bl", "bc", "br"]]
ARROW = {"tl": "↖️", "tc": "⬆️", "tr": "↗️", "ml": "⬅️", "mc": "⏺", "mr": "➡️", "bl": "↙️", "bc": "⬇️", "br": "↘️"}
FONTS_PER_PAGE = 8


def register_bot_menus(app, bot, is_admin, accounts=None) -> None:
    pending: dict[int, dict] = {}  # admin id -> what the next text message is for
    choices: dict[int, dict] = {}  # admin id -> new route waiting for "which account should copy it?"
    plans: dict[int, dict] = {}    # admin id -> bulk delete waiting for the confirmation {"plan", "client", "back"}
    sel: dict[int, int] = {}       # admin id -> user id of the account whose Forward screens are shown
    running: dict[int, dict] = {}  # admin id -> bulk delete that is running now {"stop": bool}
    rplans: dict[int, dict] = {}   # admin id -> find & replace waiting for the confirmation {"plans": [...], "client", "back", "ts"}
    rrunning: dict[int, dict] = {}  # admin id -> find & replace that is running now {"stop": bool}
    book_box: dict = {}            # {"book": RuleBook} - the saved find & replace rules (loaded on first use)
    PLAN_TTL = 600                 # seconds a bulk delete / find & replace confirmation stays valid
    app._menu_pending = pending    # find edit (edit_cmds) clears a half-finished prompt of the same admin
    who: contextvars.ContextVar[int] = contextvars.ContextVar("zeba_menu_admin", default=0)

    # ------------------------------------------------------------------ accounts (primary + extra userbots)
    def primary_label() -> str:
        user = getattr(accounts, "primary_username", "") if accounts is not None else ""
        name = getattr(accounts, "primary_name", "") if accounts is not None else ""
        return f"@{user}" if user else (name or "main account")

    def fw_accounts() -> list[tuple[int, str, object]]:
        """[(user id, label, app)] - the primary account first, then every extra account that is running."""
        rows = [(getattr(app, "me_id", 0), primary_label(), app)]
        if accounts is not None:
            rows += [(inst.me_id, inst.label, inst.app) for inst in accounts.instances.values()]
        return rows

    def fw_entry():
        """The account whose forwarding the current admin is looking at (the primary one by default)."""
        rows = fw_accounts()
        want = sel.get(who.get())
        return next((r for r in rows if r[0] == want), rows[0])

    def fw_app():
        return fw_entry()[2]

    def fwd():
        return fw_app().forwarder

    def rt():
        return app.runtime

    # ------------------------------------------------------------------ screens: each returns (text, buttons)
    def sw_rows(keys: dict, c) -> list:
        return [[B(f"{label}: {ON(getattr(c, k))}", f"m:t:{k}".encode())] for k, label in keys.items()]

    def num_row(key: str, label: str, c, unit: str = "") -> list:
        """Two rows: the full-width value label, then ➖ / ➕ side by side (step shown on the buttons)."""
        st = STEP[key]
        return [[B(f"{label}: {getattr(c, key)}{unit}", b"m:noop")],
                [B(f"➖ {st}", f"m:n:{key}:-".encode()), B(f"➕ {st}", f"m:n:{key}:+".encode())]]

    def s_wm():
        c = rt().cfg
        btn = [[B("✏️ Text", b"m:ask:WM_TEXT"), B("🔤 Font", b"m:fp:a:0")],
               [B("🎨 Text color", b"m:col:WM_TEXT_COLOR"), B("🟫 Box color", b"m:col:WM_BG_COLOR")],
               [B("📍 Position", b"m:pos"), B("📏 Size / rotate", b"m:look")],
               *sw_rows(WM_SW, c),
               [B("👁 Preview", b"m:prev"), B("🧹 Reset", b"m:wmreset")], MAIN]
        return wm_status(rt()) + "\n\n" + ui.hint("Tap a button to change it. The switches decide where the watermark is used."), btn

    def s_look():
        c = rt().cfg
        return (ui.head("📏", "Size, rotation & opacity") + "\n"
                + ui.hint("Size and margin are % of the picture width. Rotation: + turns the text counter-clockwise."),
                [*num_row("WM_SIZE", "📏 Size", c, "%"), *num_row("WM_ANGLE", "🔄 Rotate", c, "°"),
                 *num_row("WM_OPACITY", "💧 Text opacity", c, "%"), *num_row("WM_BG_OPACITY", "🟫 Box opacity", c, "%"),
                 *num_row("WM_MARGIN", "↔️ Margin", c, "%"),
                 [B("↺ Reset rotation", b"m:n:WM_ANGLE:0"), B("👁 Preview", b"m:prev")], ui.nav_row(b"m:wm")])

    def s_pos():
        cur = rt().cfg.WM_POSITION
        rows = [[B(("✅ " if p == cur else "") + ARROW[p], f"m:ps:{p}".encode()) for p in r] for r in GRID]
        return (ui.head("📍", "Where should the watermark go?", f"Now: <b>{watermark.POSITIONS.get(cur, cur)}</b>"),
                rows + [ui.nav_row(b"m:wm")])

    def s_color(key: str):
        cur = getattr(rt().cfg, key)
        title = "Text color" if key == "WM_TEXT_COLOR" else "Box (background) color"
        rows, row = [], []
        for label, hx in COLORS:
            row.append(B(label, f"m:cs:{key}:{hx}".encode()))
            if len(row) == 3:
                rows.append(row)
                row = []
        rows.append(row) if row else None
        extra = [B("✏️ Custom hex", f"m:ask:{key}".encode())]
        if key == "WM_BG_COLOR":
            extra.insert(0, B("🚫 No box", f"m:cs:{key}:none".encode()))
        return ui.head("🎨", title, f"Now: <b>{html.escape(cur)}</b>"), rows + [extra, ui.nav_row(b"m:wm")]

    def fonts_for(flt: str) -> list[str]:
        names = watermark.list_fonts(rt().cfg.DATA_DIR)
        if flt == "b":
            names = [n for n in names if "beng" in n.lower() or "bangla" in n.lower() or "lohit" in n.lower()]
        return names

    def s_fonts(flt: str, page: int):
        names = fonts_for(flt)
        pages = max(1, -(-len(names) // FONTS_PER_PAGE))
        page = max(0, min(page, pages - 1))
        chunk = names[page * FONTS_PER_PAGE:(page + 1) * FONTS_PER_PAGE]
        cur = rt().cfg.WM_FONT
        btns = [B(("✅ " if n == cur else "") + n[:28], f"m:fs:{flt}:{page * FONTS_PER_PAGE + i}".encode())
                for i, n in enumerate(chunk)]
        rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        nav = ui.pager_row(f"m:fp:{flt}:", page, pages)
        sw = B("🇧🇩 Bangla fonts", b"m:fp:b:0") if flt == "a" else B("🔤 All fonts", b"m:fp:a:0")
        msg = (ui.head("🔤", "Font", f"Now: <b>{html.escape(cur)}</b>") + "\n"
               + ui.hint("For Bangla text choose a Bengali font. Send a .ttf / .otf file here to add your own."))
        if not names:
            msg += "\n\n" + ui.hint("No fonts found" + (" (no Bengali font installed)." if flt == "b" else "."))
        return msg, rows + [nav, [sw], ui.nav_row(b"m:wm")]

    def s_settings():
        c = rt().cfg
        t = rt().target_info()
        txt = (ui.head("⚙️", "Settings") + "\n"
               f"🎯 Target channel: <b>{html.escape(str(t['title']))}</b> <code>{t['id']}</code>\n\n"
               + ui.hint("Changes apply to the next post and are saved."))
        return txt, [[B("🎯 Where posts go (channel / group / topic)", b"m:pl")], *sw_rows(SET_SW, c),
                     *num_row("MAX_COMMENTS", "💬 Max comments", c), MAIN]

    # ---- where posts go: one screen for the default, every platform and the URL rules
    picks: dict[int, dict] = {}  # admin id -> the destination being chosen
    PICK_PAGE = 8
    ICON = {"channel": "📢", "group": "👥", "forum": "🧵"}

    def s_targets():
        own, urls = rt().route_titles(), rt().url_route_titles()
        default = str(rt().target_info()["title"])
        lines = [f"⭐ <b>Default</b> → {html.escape(default)}"]
        lines += [f"• <b>{PLATFORMS[k]}</b> → {html.escape(v)}" for k, v in own.items()]
        lines += [f"🔗 <code>{html.escape(r)}</code> → {html.escape(v)}" for r, v in urls.items()]
        txt = (ui.head("🎯", "Where posts go") + "\n" + "\n".join(lines) + "\n\n"
               + ui.hint("Tap a platform to choose its channel or group. Everything else goes to Default."))
        keys = [B(("✅ " if k in own else "") + name, f"m:plp:{k}".encode()) for k, name in PLATFORMS.items()]
        rows = [[B("⭐ Change Default", b"m:tg")]] + [keys[i:i + 2] for i in range(0, len(keys), 2)]
        rows += [[B(f"✏️ {r}"[:60], f"m:urp:{i}".encode())] for i, r in enumerate(urls)]
        rows.append([B("➕ Rule for one page / user (URL)", b"m:ura")])
        return txt, rows + [ui.nav_row(b"m:set")]

    def pick_name(st: dict) -> str:
        if st["kind"] == "p":
            return PLATFORMS[st["key"]]
        return st["key"] if st["kind"] == "u" else "Default (target channel)"

    def s_pick(st: dict):
        chats, page = st["chats"], st["page"]
        rows = [[B(f"{ICON[ch['kind']]} {ch['name']}"[:60], f"m:dp:{i}".encode())]
                for i, ch in list(enumerate(chats))[page * PICK_PAGE:(page + 1) * PICK_PAGE]]
        nav = []
        if page:
            nav.append(B("⬅️ Previous", f"m:dpg:{page - 1}".encode()))
        if (page + 1) * PICK_PAGE < len(chats):
            nav.append(B("Next ➡️", f"m:dpg:{page + 1}".encode()))
        if nav:
            rows.append(nav)
        rows.append([B("⌨️ Type an ID / @username instead", b"m:did")])
        if st["kind"] != "d":
            rows.append([B("🗑 Remove (use Default)", b"m:dx")])
        txt = (ui.head("🎯", html.escape(pick_name(st))) + "\n"
               + ui.hint("Where should these posts go? 📢 channel · 👥 group · 🧵 group with topics"))
        if not chats:
            txt += "\n\n" + ui.hint("No chat list available, type the ID instead.")
        return txt, rows + [ui.nav_row(b"m:pl")]

    async def start_pick(event, kind: str, key: str = ""):
        st = picks[event.sender_id] = {"kind": kind, "key": key, "chats": await rt().list_chats(), "page": 0}
        return await put(event, s_pick(st))

    async def apply_pick(st: dict, dest) -> str:
        if st["kind"] == "d":
            return await rt().set_target(dest)
        setter = rt().set_route if st["kind"] == "p" else rt().set_url_route
        return await setter(st["key"], dest)

    async def s_translation():
        tr = app.pipeline.translator
        from unified_services.translator import MODES
        rows, row = [], []
        for m in MODES:
            row.append(B(("✅ " if tr.mode == m else "") + m, f"m:trm:{m}".encode()))
            if len(row) == 3:
                rows.append(row)
                row = []
        rows.append(row) if row else None
        txt = (ui.head("🌐", "Translation") + "\n" + html.escape(await tr.describe()) + "\n\n"
               + ui.hint("Pick a provider (auto = use the .env order)."))
        return txt, rows + [[B("🧪 Test providers", b"m:trt")], MAIN]

    def s_forward():
        fw = fwd()
        rows = []
        for i, r in enumerate(fw.routes, 1):
            job = fw._job_for(r)
            busy = job is not None and job["state"] == "running"
            rows.append([B(f"{'👁' if r['active'] else '⏸'} #{i} {r['src_name'][:11]}➜{r['dst_name'][:11]}",
                           f"m:rs:{i}".encode()),
                         B("⏹ Stop" if busy else "📥 All", f"m:{'fx' if busy else 'fl'}:{i}".encode()),
                         B("🗑", f"m:fd:{i}".encode())])
        head = fw._fmt_routes().split("\n\n")[0] if fw.routes else ui.head("🔁", "Forward routes", "No routes yet.")
        many = len(fw_accounts()) > 1
        if many:
            head = f"👤 <b>Account: {html.escape(fw_entry()[1])}</b>\n" + head
        txt = (head + "\n\n" + ui.hint("Tap a route for its settings (Start/Stop, Watch, ban words, serial numbers) · "
                                       "📥 All = copy the whole source, only what was not copied before · "
                                       "🗑 deletes the route."))
        extra = [[B(f"👁 Watch: {ON(getattr(fw, 'watch', True))}", b"m:fwt")]]
        if fw.routes:
            extra.append([B("📥 Forward all (every route)", b"m:fl:0"), B("📊 Progress", b"m:fg")])
        if len(fw.routes) > 1:
            from unified_services.forwarder import MIX_BATCH
            extra.append([B(f"🔀 Mixing: {ON(fw.mixing)}", b"m:fm")])
            txt += ("\n" + ui.hint(f"🔀 Mixing ON = Forward all over several routes sends {MIX_BATCH} messages per route "
                                    f"in turns (route 1: 1-{MIX_BATCH}, route 2: 1-{MIX_BATCH}, route 1: "
                                    f"{MIX_BATCH + 1}-{MIX_BATCH * 2} …). OFF = one route after the other."))
        who_row = [[B(f"👤 Account: {fw_entry()[1][:24]}  ▸ change", b"m:fac")]] if many else []
        return txt, who_row + rows + extra + [
            [B("➕ Add route", b"m:fa"), B("🗑 Bulk delete", b"m:bdl")],
            [B(f"🔗 Remove links: {ON(fw.strip_links)}", b"m:fk"), B(f"🚫 Ban words ({len(fw.bans)})", b"m:bn")],
            [B(f"🔁 Replace rules ({len(getattr(fw, 'replaces', []))})", b"m:rp")],
            MAIN]

    def s_progress():
        fw = fwd()
        rows = [[B(ui.L_REFRESH, b"m:fg")]]
        if getattr(fw, "routes", None):
            rows.append([B("🔄 Reset Progress", b"m:fr")])
        return fw._fmt_progress(), rows + [ui.nav_row(b"m:fw")]

    def reset_targets(i: int) -> list[dict]:
        """Route number i (1-based), or every route for 0. Raises IndexError when the number is stale."""
        fw = fwd()
        if i == 0:
            return list(fw.routes)
        if not 1 <= i <= len(fw.routes):
            raise IndexError("That route no longer exists.")
        return [fw.routes[i - 1]]

    def is_running(r: dict) -> bool:
        job = fwd()._job_for(r)
        return job is not None and job["state"] == "running"

    def s_reset_pick():
        """Reset Progress, step 1: which route (or all of them)."""
        fw = fwd()
        rows = [[B(f"{'⏳ ' if is_running(r) else ''}#{i} {r['src_name'][:11]}➜{r['dst_name'][:11]}",
                   f"m:frc:{i}".encode())] for i, r in enumerate(fw.routes, 1)]
        if len(fw.routes) > 1:
            rows.append([B("🔄 All routes", b"m:frc:0")])
        txt = (ui.head("🔄", "Reset Progress", "Which route should start fresh?") + "\n"
               + ui.hint("⏳ = Forward all is running there (stop it first)."))
        return txt, rows + [ui.nav_row(b"m:fg")]

    def s_reset_confirm(i: int):
        """Reset Progress, step 2: confirm - or, while a Forward all is running, ask to stop it first."""
        fw = fwd()
        targets = reset_targets(i)
        names = "\n".join(f"• {html.escape(r['src_name'])} ➜ {html.escape(r['dst_name'])}" for r in targets)
        running = [(n, r) for n, r in enumerate(fw.routes, 1) if r in targets and is_running(r)]
        if running:
            txt = (ui.head("⚠️", "Stop Forward all first") + "\n"
                   "A Forward all is still running for:\n"
                   + "\n".join(f"• {html.escape(r['src_name'])} ➜ {html.escape(r['dst_name'])}" for _n, r in running)
                   + "\n\n" + ui.hint("Stop it, then come back and reset."))
            return txt, [*[[B(f"⏹ Stop #{n}", f"m:fx:{n}".encode())] for n, _r in running], ui.nav_row(b"m:fg")]
        txt = (ui.head("🔄", "Reset progress?") + "\n" + names + "\n\n"
               "This clears the copied history (so nothing counts as “already copied”), the counters "
               "(copied, already copied, skipped, failed, looked at) and the last forwarded message ID.\n"
               + ui.hint("The next Forward all starts from the beginning. Serial numbers keep counting."))
        return txt, [ui.confirm_row("🔄 Yes, reset", f"m:fry:{i}", b"m:fg")]

    def s_accounts():
        """Which account's forwarding the Forward screens show / change."""
        cur = fw_entry()[0]
        rows = []
        for uid, label, a in fw_accounts():
            n = len(getattr(getattr(a, "forwarder", None), "routes", []) or [])
            rows.append([B(f"{'✅ ' if uid == cur else ''}{label[:26]} · {n} route(s)", f"m:fas:{uid}".encode())])
        txt = (ui.head("👤", "Choose the account") + "\n"
               + ui.hint("Every account has its own routes. The Forward screen shows and changes the routes of the "
                         "account you pick here — that account reads the source and posts to the destination."))
        return txt, rows + [ui.nav_row(b"m:fw")]

    def s_bans():
        fw = fwd()
        rows = [[B(f"{b[:30]}", b"m:noop"), B("🗑", f"m:bd:{i}".encode())] for i, b in enumerate(fw.bans)]
        txt = (ui.head("🚫", "Ban list") + "\n"
               + ui.hint("These words / links / @names are removed from every forwarded caption (the rest of the text stays)."))
        if not fw.bans:
            txt += "\n\n" + ui.hint("Nothing banned yet.")
        return txt, rows[:40] + [[B("➕ Add words / links", b"m:ask:BAN")], ui.nav_row(b"m:fw")]

    def s_replaces():
        fw = fwd()
        rules = getattr(fw, "replaces", [])
        rows = [[B(f"{x['old'][:14]} ➜ {(x['new'] or '∅')[:14]}", b"m:noop"), B("🗑", f"m:rpd:{i}".encode())]
                for i, x in enumerate(rules)]
        on = getattr(fw, "replace_on", True)
        txt = (ui.head("🔁", "Replace rules") + "\n"
               + ui.hint("Every forwarded text / caption is changed with these rules BEFORE it is sent "
                         "(bold / links stay). Rules run top to bottom. ∅ = the word is removed."))
        if not rules:
            txt += "\n\n" + ui.hint("No replace rules yet.")
        rows = rows[:40] + [[B("➕ Add rules", b"m:ask:RREP")],
                            [B(f"🔁 Global rules: {ON(on)}", b"m:rpt")]]
        if rules:
            rows.append([B("🧹 Clear all", b"m:rpc")])
        return txt, rows + [ui.nav_row(b"m:fw")]

    # ------------------------------------------------------------------ route settings (one route on its own)
    def route_at(i: int) -> dict:
        fw = fwd()
        if not 1 <= i <= len(fw.routes):
            raise IndexError("That route no longer exists.")
        return fw.routes[i - 1]

    def s_route(i: int):
        fw = fwd()
        r = route_at(i)
        job = fw._job_for(r)
        busy = job is not None and job["state"] == "running"
        bans = r.get("bans") or []
        lines = [ui.head("⚙️", f"Route #{i}", f"{html.escape(r['src_name'])} ➜ {html.escape(r['dst_name'])}"), ""]
        lines.append((f"⏳ <b>Forward</b>: running — {job['sent']} copied · 🔎 {job['scanned']} looked at" if busy else
                      "⏹ <b>Forward</b>: not running" + (f" (last: {html.escape(job['state'])})" if job else "")))
        lines.append(f"👁 <b>Watch</b>: {ON(r.get('active', True))}")
        if not getattr(fw, "watch", True):
            lines.append(ui.warn("Global Watch is OFF (Forward menu): nothing is copied live until it is ON."))
        lines.append(f"🚫 <b>Ban words</b>: {len(bans)} here · " + ("only this route's list" if r.get("ban_mode") == "only"
                                                                  else f"added to the global list ({len(fw.bans)})"))
        reps = r.get("replaces") or []
        lines.append(f"🔁 <b>Replace rules</b>: {len(reps)} here · " + ("only this route's list" if r.get("replace_mode") == "only"
                                                                      else f"after the global rules ({len(getattr(fw, 'replaces', []))})"))
        lines.append("🔢 <b>Serial numbers</b>: " + serial_line(r))
        lines += ["", ui.hint("These settings belong to this route only and are saved.")]
        rows = [[B("⏹ Stop Forward" if busy else "▶️ Start Forward", f"m:rsg:{i}".encode())],
                [B(f"👁 Watch: {ON(r.get('active', True))}", f"m:rsw:{i}".encode())],
                [B(f"🚫 Ban words ({len(bans)})", f"m:rsb:{i}".encode()),
                 B(f"🔢 Serial: {ON(r.get('serial_on', True))}", f"m:rsn:{i}".encode())],
                [B(f"🔁 Replace rules ({len(reps)})", f"m:rsr:{i}".encode())]]
        return "\n".join(lines), rows + [ui.nav_row(b"m:fw")]

    def serial_line(r: dict) -> str:
        from unified_services.forwarder import new_uid, rkey
        if not r.get("serial_on", True):
            return "OFF ❌ (copies are posted without an ID)"
        start = int(r.get("serial_start") or 0)
        if start <= 0:
            return "ON ✅ · global counter"
        last = getattr(fwd().ledger, "route_serial", {}).get(rkey(r))
        return f"ON ✅ · own counter, next <b>{new_uid(serial=(last + 1) if last else start)}</b>"

    def s_route_bans(i: int):
        fw = fwd()
        r = route_at(i)
        bans = r.get("bans") or []
        only = r.get("ban_mode") == "only"
        rows = [[B(f"{b[:30]}", b"m:noop"), B("🗑", f"m:rsbu:{i}:{k}".encode())] for k, b in enumerate(bans)]
        txt = (ui.head("🚫", f"Ban words — route #{i}") + "\n"
               + ui.hint("Removed from the captions copied by this route. “Combined” adds them to the global list "
                         f"({len(fw.bans)} word(s)); “Only this route” ignores the global list here."))
        if not bans:
            txt += "\n\n" + ui.hint("No ban words for this route yet.")
        rows = rows[:40] + [[B("➕ Add words / links", f"m:rsba:{i}".encode())]]
        if bans:
            rows.append([B("🧹 Clear all", f"m:rsbc:{i}".encode())])
        rows.append([B("🔒 Only this route's list ✅" if only else "➕ Combined with global ✅", f"m:rsbm:{i}".encode())])
        return txt, rows + [ui.nav_row(f"m:rs:{i}".encode())]

    def s_route_reps(i: int):
        fw = fwd()
        r = route_at(i)
        reps = r.get("replaces") or []
        only = r.get("replace_mode") == "only"
        rows = [[B(f"{x['old'][:14]} ➜ {(x['new'] or '∅')[:14]}", b"m:noop"), B("🗑", f"m:rsru:{i}:{k}".encode())]
                for k, x in enumerate(reps)]
        txt = (ui.head("🔁", f"Replace rules — route #{i}") + "\n"
               + ui.hint("Applied to the texts copied by this route BEFORE they are sent. “Combined” runs them after the "
                         f"global rules ({len(getattr(fw, 'replaces', []))} rule(s)); “Only this route” ignores the global rules here."))
        if not reps:
            txt += "\n\n" + ui.hint("No replace rules for this route yet.")
        rows = rows[:40] + [[B("➕ Add rules", f"m:rsra:{i}".encode())]]
        if reps:
            rows.append([B("🧹 Clear all", f"m:rsrc:{i}".encode())])
        rows.append([B("🔒 Only this route's rules ✅" if only else "➕ Combined with global ✅", f"m:rsrm:{i}".encode())])
        return txt, rows + [ui.nav_row(f"m:rs:{i}".encode())]

    def s_route_serial(i: int):
        r = route_at(i)
        own = int(r.get("serial_start") or 0) > 0
        txt = (ui.head("🔢", f"Serial numbers — route #{i}") + "\n" + serial_line(r) + "\n\n"
               + ui.hint("ON: every copy gets an ID number. A start number gives this route its own counter "
                         "(other routes keep the global one). OFF: copies are posted without an ID."))
        rows = [[B(f"🔢 Serial numbers: {ON(r.get('serial_on', True))}", f"m:rsnt:{i}".encode())],
                [B("✏️ Set start number", f"m:rsns:{i}".encode())]]
        if own:
            rows.append([B("↺ Use the global counter", f"m:rsnr:{i}".encode())])
        return txt, rows + [ui.nav_row(f"m:rs:{i}".encode())]

    def screen_for(back: bytes):
        """The screen a 'back' key stands for (plain screens, or a route screen like m:rsb:2)."""
        if back in SCREENS:
            return SCREENS[back]()
        if back.startswith(b"m:xc:"):                      # one chat of Find & replace (m:xc:<index>x<id>)
            got = chat_at(back.decode().split(":")[2])
            return s_chat(got[0]) if got else s_fr(0)
        kind, _, num = back.decode().rpartition(":")
        return {"m:rs": s_route, "m:rsb": s_route_bans, "m:rsr": s_route_reps, "m:rsn": s_route_serial}[kind](int(num))

    # ------------------------------------------------------------------ plumbing
    async def put(event, screen, edit: bool = True) -> None:
        text, buttons = await screen if hasattr(screen, "__await__") else screen
        if edit:
            try:
                await event.edit(text, buttons=buttons)
            except errors.MessageNotModifiedError:
                pass
        else:
            await event.respond(text, buttons=buttons)

    async def ask(event, kind: str, prompt: str, back: bytes, extra: dict | None = None) -> None:
        getattr(app, "editing", {}).pop(event.sender_id, None)   # a product edit in progress is dropped
        pending[event.sender_id] = {"kind": kind, "back": back, **(extra or {})}
        await event.edit(prompt + "\n\n" + ui.hint("Send it as a message now."), buttons=[ui.cancel_row()])

    # ------------------------------------------------------------------ 🔎 Find & replace: the saved rule list (home tab)
    FR_PER_PAGE = 6

    async def get_book():
        from unified_services.fr_rules import RuleBook
        if "book" not in book_box:
            bk = RuleBook(getattr(rt(), "userbot", None))
            await bk.load()
            book_box["book"] = bk
        return book_box["book"]

    def book():
        return book_box["book"]

    def rid(item: dict) -> str:
        """Short id of a rule: a tap on an old message cannot hit a different rule after the list changed."""
        return format(zlib.crc32(item["old"].lower().encode()) & 0xFFFF, "x")

    def rule_label(item: dict, width: int = 22) -> str:
        old = item["old"].replace("\n", " ")
        new = item["new"].replace("\n", " ")
        short = lambda t: t if len(t) <= width else t[:width - 1] + "…"       # noqa: E731
        return f"{short(old)} → {short(new) if new else '🗑'}"

    def cid(entry) -> str:
        """Short id of a chat: a tap on an old message cannot hit a different chat after the list changed."""
        return format(zlib.crc32(entry.key.encode()) & 0xFFFF, "x")

    def ck(ci: int) -> str:
        return f"{ci}x{cid(book().chats[ci])}"

    def chat_at(token: str):
        """'<index>x<id>' -> (index, ChatEntry), or None when the list changed since that screen was drawn."""
        try:
            n, _, c = token.partition("x")
            ci = int(n)
            entry = book().chats[ci]
        except (ValueError, IndexError, KeyError):
            return None
        return (ci, entry) if cid(entry) == c else None

    def s_fr(page: int = 0, note: str = ""):
        """Home of Find & replace: the list of chats (URLs). Every chat has its OWN rules."""
        bk = book()
        chats = bk.chats
        pages = max(1, -(-len(chats) // FR_PER_PAGE))
        page = max(0, min(page, pages - 1))
        span = range(page * FR_PER_PAGE, min(len(chats), (page + 1) * FR_PER_PAGE))
        lines = [ui.head("🔎", "Find &amp; replace", f"{len(chats)} chat(s) · {bk.total_rules()} rule(s)")]
        if note:
            lines.insert(0, note + "\n")
        rows = []
        if chats:
            lines.append("")
            for ci in span:
                e = chats[ci]
                on, tot = e.counts()
                rows.append([B(f"{'🔗' if e.url else '⚠️'} {e.label(24)} · {on}/{tot}", f"m:xc:{ck(ci)}".encode())])
                where = f"<code>{html.escape(e.url)}</code>" if e.url else "<i>no chat set yet - open it, tap 🔗 Change chat</i>"
                lines.append(f"{ci + 1}. <b>{html.escape(e.label(40))}</b> — <b>{on}</b>/{tot} rule(s) ON\n    {where}")
        else:
            lines += ["", ui.hint("No chat yet. Tap ➕ Add chat URL and send a t.me link (or several).")]
        lines += ["", ui.hint("Every chat has its OWN rules: tap a chat to add / edit its rules and run them there. "
                              "▶️ Run all goes through every chat that has rules ON (you confirm first). "
                              "The list is saved and survives restarts.")]
        if pages > 1:
            rows.append(ui.pager_row("m:xr:", page, pages))
        rows.append([B("➕ Add chat URL", b"m:xca"), B(f"▶️ Run all ({len(bk.runnable())})", b"m:xrga")])
        rows.append([B("✍️ One-time rules", b"m:frep")])
        rows.append(ui.nav_row())
        return "\n".join(lines), rows

    def s_chat(ci: int, page: int = 0, note: str = ""):
        """One chat: its own rule list (tap = ON / OFF, ✏️ edit, 🗑 delete) + run it."""
        e = book().chats[ci]
        items = e.rules.items
        k = ck(ci)
        pages = max(1, -(-len(items) // FR_PER_PAGE))
        page = max(0, min(page, pages - 1))
        span = range(page * FR_PER_PAGE, min(len(items), (page + 1) * FR_PER_PAGE))
        on = len(e.rules.active())
        lines = [ui.head("🔗", html.escape(e.label(40)), f"{len(items)} rule(s) · <b>{on}</b> ON")]
        if note:
            lines.insert(0, note + "\n")
        lines.append(f"<code>{html.escape(e.url)}</code>" if e.url else "<i>no chat set yet - tap 🔗 Change chat</i>")
        rows = []
        if items:
            lines.append("")
            for n in span:
                it = items[n]
                kk = f"{k}:{n}:{rid(it)}"
                rows.append([B(f"{'✅' if it.get('on', True) else '⏸'} {rule_label(it)}", f"m:xrt:{kk}:{page}".encode()),
                             B("✏️", f"m:xre:{kk}".encode()), B("🗑", f"m:xrd:{kk}:{page}".encode())])
                lines.append(f"{n + 1}. {'✅' if it.get('on', True) else '⏸'} <code>{html.escape(it['old'])}</code> → "
                             + (f"<code>{html.escape(it['new'])}</code>" if it["new"] else "<i>(removed)</i>"))
        else:
            lines += ["", ui.hint("No rules yet. Tap ➕ Add rules and send keywords, @names, numbers or URLs.")]
        lines += ["", ui.hint("These rules run ONLY in this chat. Tap a rule = ON / OFF · ✏️ edit · 🗑 delete. "
                              "▶️ Run replaces every ON rule in this chat (you confirm first).")]
        if pages > 1:
            rows.append(ui.pager_row(f"m:xc:{k}:", page, pages))
        rows.append([B("➕ Add rules", f"m:xra:{k}".encode()), B(f"▶️ Run ({on})", f"m:xrg:{k}".encode())])
        if items:
            rows.append([B("☑️ All ON", f"m:xrn:{k}".encode()), B("⏸ All OFF", f"m:xrf:{k}".encode()),
                         B("🧹 Clear", f"m:xrc:{k}".encode())])
        rows.append([B("🔗 Change chat", f"m:xcu:{k}".encode()), B("🗑 Remove chat", f"m:xcd:{k}".encode())])
        rows.append(ui.nav_row(b"m:xr", back_label="🔎 All chats"))
        return "\n".join(lines), rows

    def xc_add_prompt() -> str:
        return (ui.head("➕", "Add chat URL(s)", "Send one or more chats - each link, then <b>its own</b> rules below it:") + "\n"
                "<code>https://t.me/zdzim/1\n@old_name =&gt; @new_name\n01631275156 =&gt;</code>\n"
                "<code>https://t.me/otherchat/5\n@x =&gt; @y</code>\n\n"
                + ui.hint("The rules are optional - a link alone just adds the chat, you can add rules later. "
                          "Nothing after the arrow = remove it. A line that is only a link / @name is a chat."))

    def xr_add_prompt(entry=None) -> str:
        where = f" — {html.escape(entry.label(40))}" if entry is not None else ""
        return (ui.head("➕", f"Add rules{where}", "One rule per line (several lines at once are fine):") + "\n"
                "<code>@old_name =&gt; @new_name</code>\n"
                "<code>https://t.me/oldchannel =&gt; https://t.me/newchannel</code>\n"
                "<code>01631275156 =&gt;</code>  <i>(nothing after the arrow = remove it)</i>\n\n"
                + ui.hint("They are saved for this chat only. A keyword that is already in its list just gets the new "
                          "replacement. Capital / small letters do not matter."))

    def xc_url_prompt(entry) -> str:
        return (ui.head("🔗", "Change chat", f"Now: <code>{html.escape(entry.url) or '-'}</code>") + "\n"
                + ui.step(1, 1, "send the new <b>chat</b>: any message link of it (e.g. <code>https://t.me/zdzim/1</code>) "
                                "or its <code>@username</code>. The rules stay."))


    PROMPTS = {
        "WM_TEXT": ui.head("✏️", "Watermark text", "Send the text (e.g. <code>@mychannel</code>). Several lines are fine."),
        "WM_TEXT_COLOR": ui.head("🎨", "Text color", "Send a name (<code>white</code>) or hex (<code>#ffcc00</code>)."),
        "WM_BG_COLOR": ui.head("🎨", "Box color", "Send a name, hex, or <code>none</code> for no box."),
        "TARGET": ui.head("🎯", "Target channel", "Send the channel <code>@username</code>, <code>t.me</code> link "
                                                  "or <code>-100…</code> id."),
        "BAN": ui.head("🚫", "Ban words", "Send words, phrases, links or @names — separate several with a comma or a new line."),
        "RBAN": ui.head("🚫", "Ban words for this route", "Send words, phrases, links or @names — separate several "
                                                          "with a comma or a new line."),
        "RREP": ui.head("🔁", "Replace rules", "Send the rules, one per line:\n<code>@old_name =&gt; @new_name</code>\n<code>01631275156 =&gt;</code> (nothing after the arrow = remove it)"),
        "RRREP": ui.head("🔁", "Replace rules for this route", "Send the rules, one per line:\n<code>@old_name =&gt; @new_name</code>\n<code>01631275156 =&gt;</code> (nothing after the arrow = remove it)"),
        "RSER": ui.head("🔢", "Start number", "Send the number this route should count from, e.g. <code>1</code> "
                                              "or <code>250</code>."),
        "BD_START": ui.head("🗑", "Bulk delete") + "\n" + ui.step(1, 2, "send the link of the <b>first</b> (oldest) message "
                    "to delete, e.g. <code>https://t.me/c/2940625991/2236</code>"),
        "FR_CHAT": ui.head("🔎", "Find &amp; replace") + "\n" + ui.step(1, 2, "send the <b>chat</b> whose messages should be "
                    "changed: any message link of it (e.g. <code>https://t.me/zdzim/1</code>) or its <code>@username</code>.\n"
                    "The number in the link does not matter - <b>every</b> message of the chat is checked."),
        "XC_ADD": xc_add_prompt(),
        "FWD_SRC": ui.head("📤", "Add route") + "\n" + ui.step(1, 2, "send the <b>source</b> chat "
                    "(<code>@username</code>, link or id).\n"
                    "🧵 For one topic of a forum group add <code>/topic</code>, e.g. <code>-1001234567890/119</code>."),
    }
    BACKS = {"WM_TEXT": b"m:wm", "WM_TEXT_COLOR": b"m:wm", "WM_BG_COLOR": b"m:wm", "TARGET": b"m:set",
             "FWD_SRC": b"m:fw", "FWD_DST": b"m:fw", "BAN": b"m:bn", "RREP": b"m:rp",
             "BD_START": b"m:fw", "BD_END": b"m:fw", "FR_CHAT": b"m:xr", "FR_RULES": b"m:xr",
             "XC_ADD": b"m:xr"}

    def fr_rules_prompt() -> str:
        return (ui.head("🔎", "Find &amp; replace") + "\n" + ui.step(2, 2, "send the <b>rules</b>, one per line:") + "\n"
                "<code>@old_name =&gt; @new_name</code>\n"
                "<code>01631275156 =&gt;</code>  <i>(nothing after the arrow = remove it)</i>\n"
                "<code>@old replace with \"@new\"</code>  <i>(also works)</i>\n\n"
                + ui.hint("Rules run in this order · capital / small letters do not matter · a @name matches only the "
                          "whole name (and its t.me link) · a number only the whole number (spaces / dashes inside it and "
                          "Bangla digits are found too, a +88 country-code spelling needs its own rule).") + "\n"
                f"👤 Account: <b>{html.escape(fw_entry()[1])}</b> — it must be the one that posted the messages, "
                "or an admin who may edit them (change it in the Forward menu).")

    def multi_summary(plans: list, failed: list) -> str:
        lines = [ui.head("🔎", "Find &amp; replace", f"{len(plans)} chat(s) - each one with ITS OWN rules")]
        for n, pl in enumerate(plans, 1):
            size = f"about {pl.total} message(s)" if pl.total else "every message"
            lines.append(f"{n}. <b>{html.escape(pl.name)}</b> <code>{pl.chat_id}</code> · {size} · {len(pl.rules)} rule(s)")
        for e, why in failed:
            lines.append(ui.warn(f"{html.escape(e.label(30))}: {html.escape(why)} - skipped"))
        lines += ["", "Chats are done one after the other, oldest message first; only messages that contain one of "
                      "<b>that chat's</b> keywords are edited.",
                  "🔍 <b>Count only</b> shows what would change, without editing anything.",
                  "⚠️ <b>Replace now</b> edits the messages - the old text cannot be brought back."]
        return "\n".join(lines)

    async def xr_plan(event, entries: list, edit: bool = False) -> None:
        """Resolve the chat(s) with THEIR OWN ON rules and show the confirmation (Count only / Replace now)."""
        from unified_services import find_replace
        client = fwd().userbot
        bk = await get_book()
        plans, failed, renamed = [], [], False
        for e in entries:
            try:
                plan = await find_replace.make_plan(client, e.url, e.rules.active())
            except ValueError as exc:
                failed.append((e, str(exc)))
                continue
            plans.append(plan)
            if plan.name and plan.name != e.name:
                e.name, renamed = plan.name, True
        if not plans:
            raise ValueError(failed[0][1] if len(failed) == 1 else
                             "none of the chats could be opened: " + "; ".join(f"{e.label(20)}: {w}" for e, w in failed))
        if renamed:
            await bk.save()
        rplans[event.sender_id] = {"plans": plans, "client": client, "back": b"m:xr", "ts": time.time()}
        text = plans[0].summary() if len(plans) == 1 and not failed else multi_summary(plans, failed)
        buttons = [[B("🔍 Count only", b"m:frepc"), B("✏️ Replace now", b"m:frepy")], ui.cancel_row(b"m:frepx")]
        if edit:
            await event.edit(text, buttons=buttons)
        else:
            await event.respond(text, buttons=buttons)

    async def save_book(bk, snap: dict) -> None:
        """Save the rule store; when it would be too big nothing stays changed (the snapshot is put back)."""
        try:
            bk.check_size()
        except ValueError:
            bk._apply(snap)
            raise
        await bk.save()

    async def add_chats(event, text: str) -> None:
        """➕ Add chat URL(s): every link starts a chat, the lines below it are THAT chat's rules."""
        from unified_services import find_replace, fr_rules
        blocks = fr_rules.parse_blocks(text)
        bk = await get_book()
        client = getattr(fwd(), "userbot", None)
        snap = bk._payload()
        good, bad, last = [], [], -1
        for chat_text, rules_text in blocks:
            try:
                find_replace.parse_chat_link(chat_text)
                name = ""
                if client is not None:
                    name = find_replace.chat_name(await find_replace.resolve_chat(client, chat_text))
                known = bk.find(chat_text)
                scratch = fr_rules.RuleList([dict(i) for i in bk.chats[known].rules.items] if known >= 0 else [])
                added = updated = 0
                warns: list[str] = []
                if rules_text.strip():
                    added, updated, warns = scratch.add(rules_text)
                ci, created = bk.add_chat(chat_text, name)
                bk.chats[ci].rules = scratch
                last = ci
                line = (f"<b>{html.escape(bk.chats[ci].label(40))}</b> — " + ("added" if created else "already in the list")
                        + (f" · +{added} rule(s)" if added else "") + (f" · updated {updated}" if updated else ""))
                good.append(ui.ok(line) + "".join("\n" + ui.warn(html.escape(w)) for w in warns))
            except ValueError as exc:
                bad.append(ui.fail(f"<code>{html.escape(chat_text[:60])}</code>", str(exc)))
        if not good:
            raise ValueError("\n".join(re.sub(r"<[^>]+>", "", b) for b in bad))
        await save_book(bk, snap)
        msg = "\n".join(good + bad)
        if bad:
            msg += "\n" + ui.hint("Send the failed chat(s) again.")
        if len(good) == 1 and not bad and last >= 0:
            return await put(event, s_chat(last, note=msg), edit=False)
        await put(event, s_fr(0, note=msg), edit=False)

    async def home(event, back: bytes, note: str = "") -> None:
        """After a typed value: confirmation + the screen the person came from, as a new message."""
        if note:
            await event.respond(note)
        await put(event, screen_for(back), edit=False)

    async def frun(event, st: dict, dry: bool) -> None:
        """Find & replace: scan the chat(s) (and edit unless `dry`) with a live progress line and a Stop button."""
        from unified_services import find_replace
        uid = event.sender_id
        plans_ = st.get("plans") or [st["plan"]]
        multi = len(plans_) > 1
        run = rrunning[uid] = {"stop": False}
        stop_btn = [[B("⏹ Stop", b"m:freps")]]
        title = "Counting…" if dry else "Replacing…"
        last_edit = [0.0]
        cur = [0]

        def where(plan) -> str:
            return (f"chat {cur[0] + 1}/{len(plans_)} · " if multi else "") + f"<b>{html.escape(plan.name)}</b>"

        async def progress(res):
            plan = plans_[cur[0]]
            if time.time() - last_edit[0] < 3:      # editing on every message would earn a FloodWait
                return
            last_edit[0] = time.time()
            line = (f"{res.scanned}/{plan.total}" if plan.total else str(res.scanned)) + f" scanned · 🎯 {res.matched} found"
            if not dry:
                line += f" · ✏️ {res.edited} edited"
            await event.edit(ui.head("⏳", title, f"{where(plan)}\n<code>{ui.bar(res.scanned, plan.total or res.scanned)}</code>\n{line}"),
                             buttons=stop_btn)
        results: list = []
        try:
            # inside the try: if even this first edit fails, the "already running" lock must not stay behind
            await event.edit(ui.head("⏳", title, where(plans_[0])), buttons=stop_btn)
            for i, plan in enumerate(plans_):
                if run["stop"]:
                    break
                cur[0] = i
                if i:
                    last_edit[0] = time.time()
                    try:
                        await event.edit(ui.head("⏳", title, where(plan)), buttons=stop_btn)
                    except Exception as exc:
                        log.debug("find/replace: chat header not updated: %s", short_error(exc))
                results.append((plan, await find_replace.run(st["client"], plan, dry_run=dry, progress=progress,
                                                             should_stop=lambda: run["stop"])))
        finally:
            rrunning.pop(uid, None)
        rows = [ui.nav_row(b"m:xr", back_label="🔎 Find & replace")]
        matched = sum(r.matched for _p, r in results)
        if dry and matched:                         # the same plan can be started for real right away
            st["ts"] = time.time()
            rplans[uid] = st
            rows.insert(0, [B(f"✏️ Replace now ({matched})", b"m:frepy")])
        if not multi:
            text = results[0][1].text() if results else ui.info("Stopped before it started.")
        else:
            lines = [ui.head("🔍" if dry else "✅", "Count finished — nothing was changed" if dry
                             else "Find &amp; replace finished", f"{len(results)}/{len(plans_)} chat(s) done")]
            lines += [f"{n}. " + r.line(pl.name) for n, (pl, r) in enumerate(results, 1)]
            if len(results) < len(plans_):
                lines.append(ui.hint(f"stopped by you - {len(plans_) - len(results)} chat(s) were not touched"))
            lines.append(f"\n🎯 found: <b>{matched}</b>" + ("" if dry else f" · ✏️ edited: <b>{sum(r.edited for _p, r in results)}</b>"))
            text = "\n".join(lines)
            if len(text) > 3900:
                text = text[:3850].rsplit("\n", 1)[0] + "\n…"
        try:
            await event.edit(text, buttons=rows)
        except Exception as exc:                    # the result must reach the person even if the progress message is gone
            log.warning("find/replace: result could not replace the progress message: %s", short_error(exc))
            await event.respond(text, buttons=rows)

    app._wm_screen = s_wm  # used by /wm (plain) in control_bot
    SCREENS = {b"m:pl": s_targets, b"m:wm": s_wm, b"m:set": s_settings, b"m:fw": s_forward, b"m:bn": s_bans, b"m:rp": s_replaces, b"m:xr": s_fr}

    # ------------------------------------------------------------------ main-menu buttons
    @bot.on(events.CallbackQuery(data=lambda d: d.startswith(b"m:")))
    async def on_cb(event):
        if not is_admin(event.sender_id):
            return await event.answer("Unauthorized", alert=True)
        if rt() is None:
            return await event.answer("The bot is still starting - try again in a few seconds.", alert=True)
        who.set(event.sender_id)
        p = event.data.decode().split(":")
        a = p[1]
        c = rt().cfg
        try:
            if a == "noop":
                return await event.answer()
            if a == "wm":
                return await put(event, s_wm())
            if a == "set":
                return await put(event, s_settings())
            if a == "tr":
                return await put(event, await s_translation())
            if a == "fw":
                if getattr(fw_app(), "forwarder", None) is None:
                    return await event.answer("Forwarding is not running.", alert=True)
                return await put(event, s_forward())
            if a == "cancel":
                plans.pop(event.sender_id, None)
                rplans.pop(event.sender_id, None)
                ch = choices.pop(event.sender_id, None) or {}
                back = pending.pop(event.sender_id, {}).get("back") or ch.get("back", b"m:wm")
                return await put(event, screen_for(back))
            if a == "pos":
                return await put(event, s_pos())
            if a == "look":
                return await put(event, s_look())
            if a == "col":
                return await put(event, s_color(p[2]))
            if a == "ask":
                return await ask(event, p[2], PROMPTS[p[2]], BACKS[p[2]])
            if a == "pl":
                return await put(event, s_targets())
            if a == "plp":
                return await start_pick(event, "p", platform_key(p[2]))
            if a == "urp":
                rules = list(rt().url_route_titles())
                if int(p[2]) >= len(rules):
                    return await put(event, s_targets())
                return await start_pick(event, "u", rules[int(p[2])])
            if a == "ura":
                return await ask(event, "URLROUTE", ui.head("🔗", "Rule for one page / user",
                                 "Send only the link, e.g. <code>x.com/NASA</code> or <code>reddit.com/r/pics</code>. "
                                 "You choose the destination next."), b"m:pl")
            if a in ("dpg", "dp", "dt", "did", "dx"):
                st = picks.get(event.sender_id)
                if st is None:  # the bot restarted since the list was shown
                    return await put(event, s_targets())
                if a == "dpg":
                    st["page"] = int(p[2])
                    return await put(event, s_pick(st))
                if a == "did":
                    return await ask(event, "DEST", ui.head("⌨️", html.escape(pick_name(st)), "Send the "
                                     "<code>@username</code>, link or <code>-100…</code> id. For a topic: "
                                     "<code>id/topic</code>."), b"m:pl", {"pick": st})
                if a == "dp":
                    chat = st["chats"][int(p[2])]
                    st["chat"] = chat["id"]
                    if chat["kind"] == "forum" and st["kind"] != "d":
                        topics = await rt().list_topics(chat["id"])
                        rows = [[B(f"🧵 {title}"[:60], f"m:dt:{tid}".encode())] for tid, title in topics[:40]]
                        rows.insert(0, [B("💬 General (no topic)", b"m:dt:0")])
                        txt = ui.head("🧵", html.escape(chat["name"])) + "\n" + ui.hint("Which topic?")
                        if not topics:
                            txt += "\n" + ui.hint("Could not read the topics. Go back and type id/topic instead.")
                        return await put(event, (txt, rows + [ui.nav_row(b"m:pl")]))
                if a == "dx":
                    dest = None
                elif a == "dt" and int(p[2]):
                    dest = f"{st['chat']}/{p[2]}"
                else:
                    dest = str(st["chat"])
                try:
                    title = await apply_pick(st, dest)
                except ValueError as exc:
                    return await event.answer(str(exc)[:190], alert=True)
                picks.pop(event.sender_id, None)
                await event.answer(f"Saved: {title}"[:190])
                return await put(event, s_targets())
            if a == "ps":
                await rt().set_string("WM_POSITION", p[2])
                return await put(event, s_pos())
            if a == "cs":
                await rt().set_string(p[2], "#" + p[3] if p[3] != "none" else "none")
                return await put(event, s_color(p[2]))
            if a == "fp":
                return await put(event, s_fonts(p[2], int(p[3])))
            if a == "fs":
                names = fonts_for(p[2])
                await rt().set_string("WM_FONT", names[int(p[3])])
                await event.answer(f"Font: {names[int(p[3])]}")
                return await put(event, s_fonts(p[2], int(p[3]) // FONTS_PER_PAGE))
            if a == "fu":  # font that was just uploaded
                await rt().set_string("WM_FONT", ":".join(p[2:]))
                return await event.edit(ui.ok("Font selected."), buttons=[[B("💧 Watermark menu", b"m:wm")], MAIN])
            if a == "t":
                key = p[2]
                if key not in TOGGLES:
                    return await event.answer()
                if key.startswith("WM_") and not getattr(c, key) and not c.WM_TEXT:
                    return await event.answer("Set the watermark text first (✏️ Text).", alert=True)
                await rt().set_toggle(key, not getattr(c, key))
                return await put(event, s_wm() if key.startswith("WM_") else s_settings())
            if a == "n":
                key, sign = p[2], p[3]
                if key not in NUMBERS:
                    return await event.answer()
                new = 0 if sign == "0" else getattr(c, key) + (STEP[key] if sign == "+" else -STEP[key])
                await rt().set_number(key, new)
                return await put(event, s_look() if key.startswith("WM_") else s_settings())
            if a == "prev":
                from unified_services import wm_handlers
                await event.answer("Sending preview…")
                return await wm_handlers.send_preview(bot, event.chat_id)
            if a == "wmreset":
                return await event.edit(ui.head("🧹", "Reset watermark?", "This clears the watermark text and switches all "
                                                                      "watermark options off."),
                                        buttons=[ui.confirm_row("🧹 Yes, reset", b"m:wmreset2", b"m:wm")])
            if a == "wmreset2":
                await rt().set_string("WM_TEXT", "")
                for k in WM_SW:
                    await rt().set_toggle(k, False)
                await event.answer("Watermark reset")
                return await put(event, s_wm())
            if a == "tg":
                return await start_pick(event, "d")
            if a == "trm":
                await event.answer(await app.pipeline.translator.set_mode(p[2]))
                return await put(event, await s_translation())
            if a == "trt":
                await event.answer("Testing every provider…")
                res = await app.pipeline.translator.diagnose()
                return await event.edit(ui.head("🧪", "Translation test") + "\n" + html.escape(res)[:3800],
                                        buttons=[ui.nav_row(b"m:tr")])
            if a in ("fo", "fd"):
                i = int(p[2])
                fw = fwd()
                if not 1 <= i <= len(fw.routes):
                    return await put(event, s_forward())
                if a == "fd":
                    await fw._cmd_fwd(f"del {i}")
                else:
                    await fw._cmd_fwd(f"{'unwatch' if fw.routes[i - 1]['active'] else 'watch'} {i}")
                return await put(event, s_forward())
            if a == "fl":      # Forward all (0 = every route)
                i = int(p[2])
                fw = fwd()
                if i and not 1 <= i <= len(fw.routes):
                    return await put(event, s_forward())
                ans = fw.start_all([fw.routes[i - 1]] if i else list(fw.routes))
                await event.answer(ui.plain(ans), alert=True)
                return await put(event, s_forward())
            if a == "fx":      # stop a running Forward all
                i = int(p[2])
                fw = fwd()
                if 1 <= i <= len(fw.routes):
                    fw.stop_all([fw.routes[i - 1]])
                return await put(event, s_forward())
            if a == "fg":
                return await put(event, s_progress())
            if a == "fr":      # Reset Progress: pick the route (straight to the question when there is only one)
                fw = fwd()
                if not fw.routes:
                    return await put(event, s_progress())
                return await put(event, s_reset_confirm(1) if len(fw.routes) == 1 else s_reset_pick())
            if a == "frc":
                return await put(event, s_reset_confirm(int(p[2])))
            if a == "fry":     # Reset Progress: confirmed
                ans = await fwd().reset_progress(reset_targets(int(p[2])))
                await event.answer(ui.plain(ans))
                return await put(event, s_progress())
            if a == "fwt":     # Watch ON / OFF (auto-forward new messages); a quiet toast, the button shows the state
                fw = fwd()
                await event.answer(ui.plain(await fw.set_watch(not getattr(fw, "watch", True))))
                return await put(event, s_forward())
            if a == "rs":      # Route Settings
                return await put(event, s_route(int(p[2])))
            if a == "rsg":     # start / stop Forward for THIS route only (other routes are not touched)
                i = int(p[2])
                fw, r = fwd(), route_at(i)
                job = fw._job_for(r)
                if job is not None and job["state"] == "running":
                    fw.stop_all([r])
                    await event.answer("⏹ Stopping this route…")
                else:
                    await event.answer(ui.plain(fw.start_all([r])))
                return await put(event, s_route(i))
            if a == "rsw":     # Watch for this route
                i = int(p[2])
                r = route_at(i)
                await fwd()._cmd_fwd(f"{'unwatch' if r.get('active', True) else 'watch'} {i}")
                await event.answer(f"👁 Watch {'ON' if r.get('active', True) else 'OFF'} for this route")
                return await put(event, s_route(i))
            if a == "rsb":
                return await put(event, s_route_bans(int(p[2])))
            if a == "rsba":
                i = int(p[2])
                route_at(i)
                return await ask(event, "RBAN", PROMPTS["RBAN"], f"m:rsb:{i}".encode(), {"route": i})
            if a == "rsbu":    # remove one ban word
                i = int(p[2])
                await event.answer(ui.plain(await fwd().route_ban_remove(route_at(i), int(p[3]))))
                return await put(event, s_route_bans(i))
            if a == "rsbm":    # combine with the global list / only this route's list
                i = int(p[2])
                r = route_at(i)
                await event.answer(ui.plain(await fwd().set_ban_mode(r, "add" if r.get("ban_mode") == "only" else "only")))
                return await put(event, s_route_bans(i))
            if a == "rsbc":
                i = int(p[2])
                n = len(route_at(i).get("bans") or [])
                return await put(event, (ui.head("🧹", "Clear this route's ban words?", f"{n} word(s) will be removed."),
                                         [ui.confirm_row("🧹 Yes, clear", f"m:rsbcy:{i}", f"m:rsb:{i}")]))
            if a == "rsbcy":
                i = int(p[2])
                await event.answer(ui.plain(await fwd().route_ban_clear(route_at(i))))
                return await put(event, s_route_bans(i))
            if a == "rsr":
                return await put(event, s_route_reps(int(p[2])))
            if a == "rsra":
                i = int(p[2])
                route_at(i)
                return await ask(event, "RRREP", PROMPTS["RRREP"], f"m:rsr:{i}".encode(), {"route": i})
            if a == "rsru":    # remove one replace rule of the route
                i = int(p[2])
                await event.answer(ui.plain(await fwd().route_rep_remove(route_at(i), int(p[3]))))
                return await put(event, s_route_reps(i))
            if a == "rsrm":    # after the global rules / only this route's rules
                i = int(p[2])
                r = route_at(i)
                await event.answer(ui.plain(await fwd().set_replace_mode(r, "add" if r.get("replace_mode") == "only" else "only")))
                return await put(event, s_route_reps(i))
            if a == "rsrc":
                i = int(p[2])
                n = len(route_at(i).get("replaces") or [])
                return await put(event, (ui.head("🧹", "Clear this route's replace rules?", f"{n} rule(s) will be removed."),
                                         [ui.confirm_row("🧹 Yes, clear", f"m:rsrcy:{i}", f"m:rsr:{i}")]))
            if a == "rsrcy":
                i = int(p[2])
                await event.answer(ui.plain(await fwd().route_rep_clear(route_at(i))))
                return await put(event, s_route_reps(i))
            if a == "rsn":
                return await put(event, s_route_serial(int(p[2])))
            if a == "rsnt":    # serial numbers ON / OFF for this route
                i = int(p[2])
                r = route_at(i)
                await event.answer(ui.plain(await fwd().set_serial_on(r, not r.get("serial_on", True))))
                return await put(event, s_route_serial(i))
            if a == "rsns":
                i = int(p[2])
                route_at(i)
                return await ask(event, "RSER", PROMPTS["RSER"], f"m:rsn:{i}".encode(), {"route": i})
            if a == "rsnr":
                i = int(p[2])
                route_at(i)
                return await put(event, (ui.head("↺", "Use the global counter?", "This route stops counting on its own "
                                                                                "and continues with the global number."),
                                         [ui.confirm_row("↺ Yes, reset", f"m:rsnry:{i}", f"m:rsn:{i}")]))
            if a == "rsnry":
                i = int(p[2])
                await event.answer(ui.plain(await fwd().reset_serial(route_at(i))))
                return await put(event, s_route_serial(i))
            if a == "fm":      # Mixing ON / OFF
                fw = fwd()
                await event.answer(ui.plain(await fw.set_mixing(not fw.mixing)), alert=True)
                return await put(event, s_forward())
            if a == "bdl":     # Bulk delete: step 1
                plans.pop(event.sender_id, None)
                choices.pop(event.sender_id, None)
                return await ask(event, "BD_START", PROMPTS["BD_START"], b"m:fw")
            if a == "bds":     # Bulk delete: stop the running run
                run = running.get(event.sender_id)
                if run is None:
                    return await event.answer("No bulk delete is running.", alert=True)
                run["stop"] = True
                return await event.answer("Stopping after the current batch…")
            if a == "bdy":     # Bulk delete: confirmed
                from unified_services import bulk_delete
                st = plans.pop(event.sender_id, None)
                if st is None or time.time() - st.get("ts", 0) > PLAN_TTL:
                    return await event.answer("This confirmation expired - start the bulk delete again.", alert=True)
                if event.sender_id in running:
                    return await event.answer("A bulk delete is already running - stop it first.", alert=True)
                plan = st["plan"]
                run = running[event.sender_id] = {"stop": False}
                stop_btn = [[B("⏹ Stop", b"m:bds")]]
                await event.edit(ui.head("⏳", "Deleting…", f"{plan.total} id(s) in chunks of {bulk_delete.CHUNK}"),
                                 buttons=stop_btn)
                last_edit = [0.0]

                async def progress(res, event=event, plan=plan):
                    if time.time() - last_edit[0] < 3:      # editing on every chunk would earn a FloodWait
                        return
                    last_edit[0] = time.time()
                    checked = res.done_to - plan.start + 1
                    await event.edit(ui.head("⏳", "Deleting…", f"<code>{ui.bar(checked, plan.total)}</code>\n"
                                                                f"{checked}/{plan.total} checked · 🗑 {res.deleted} deleted"),
                                     buttons=stop_btn)
                try:
                    res = await bulk_delete.delete_range(st["client"], plan, progress,
                                                         should_stop=lambda: run["stop"])
                finally:
                    running.pop(event.sender_id, None)
                return await event.edit(res.text(), buttons=[ui.nav_row(b"m:fw", back_label="🔁 Forward menu")])
            if a == "xr":      # 🔎 Find & replace: the list of chats (every chat has its own rules)
                await get_book()
                for d in (plans, rplans, choices, pending):
                    d.pop(event.sender_id, None)
                return await put(event, s_fr(int(p[2]) if len(p) > 2 and p[2].isdigit() else 0))
            if a == "xca":     # ➕ add one or more chats (with their rules)
                await get_book()
                return await ask(event, "XC_ADD", PROMPTS["XC_ADD"], b"m:xr")
            if a == "xrga":    # ▶️ run every chat that has rules ON
                bk = await get_book()
                entries = bk.runnable()
                if not entries:
                    return await event.answer("No chat has a rule that is ON - add a chat and its rules first.", alert=True)
                if getattr(fwd(), "userbot", None) is None:
                    return await event.answer("The account is not running.", alert=True)
                if event.sender_id in rrunning:
                    return await event.answer("Find & replace is already running - stop it first.", alert=True)
                if len(entries) > 1:
                    await event.answer("Checking the chats…")
                return await xr_plan(event, entries, edit=True)
            if a in ("xc", "xrt", "xrd", "xre", "xra", "xrn", "xrf", "xrc", "xrcy", "xcu", "xcd", "xcdy", "xrg", "xrl"):
                bk = await get_book()
                got = chat_at(p[2]) if len(p) > 2 else None
                if got is None:                      # an old screen: the list changed (or the button is from an older version)
                    await event.answer("The list has changed - here is the current one.", alert=True)
                    return await put(event, s_fr(0))
                ci, entry = got
                k, rl, uid = p[2], entry.rules, event.sender_id
                back_chat = f"m:xc:{k}".encode()
                if a == "xc":                        # open one chat
                    for d in (plans, rplans, choices, pending):
                        d.pop(uid, None)
                    return await put(event, s_chat(ci, int(p[3]) if len(p) > 3 and p[3].isdigit() else 0))
                if a in ("xrt", "xrd", "xre"):       # toggle / delete / edit one rule: m:xrX:<chat>:<n>:<id>[:<page>]
                    n, key = int(p[3]), p[4]
                    page = int(p[5]) if len(p) > 5 and p[5].isdigit() else 0
                    if not 0 <= n < len(rl) or rid(rl.items[n]) != key:      # the list changed since this screen was drawn
                        await event.answer("The list has changed - here is the current one.", alert=True)
                        return await put(event, s_chat(ci, page))
                    if a == "xrt":
                        rl.toggle(n)
                        await bk.save()
                        return await put(event, s_chat(ci, page))
                    if a == "xrd":
                        gone = rl.delete(n)
                        await bk.save()
                        await event.answer(f"Deleted: {gone['old'][:40]}")
                        return await put(event, s_chat(ci, page))
                    it = rl.items[n]
                    txt = (ui.head("✏️", f"Edit rule #{n + 1} — {html.escape(entry.label(30))}") + "\nNow: <code>"
                           + html.escape(it["old"]) + " =&gt; " + html.escape(it["new"]) + "</code>\n\n"
                           + ui.step(1, 1, "send the new rule as one line, e.g. <code>@old =&gt; @new</code> "
                                           "(nothing after the arrow = remove it)."))
                    return await ask(event, "XR_EDIT", txt, back_chat, {"ck": k, "n": n, "rid": key})
                if a == "xra":                       # add rules to THIS chat
                    return await ask(event, "XR_ADD", xr_add_prompt(entry), back_chat, {"ck": k})
                if a in ("xrn", "xrf"):              # all ON / all OFF (this chat)
                    rl.set_all(a == "xrn")
                    await bk.save()
                    return await put(event, s_chat(ci))
                if a == "xrc":                       # clear this chat's rules: ask first
                    if not len(rl):
                        return await event.answer("The list is empty.", alert=True)
                    return await put(event, (ui.head("🧹", "Delete every rule of this chat?", f"{len(rl)} rule(s) will be removed.")
                                             + "\n" + ui.hint("The chat stays. This cannot be undone."),
                                             [ui.confirm_row("🧹 Yes, delete all", f"m:xrcy:{k}".encode(), back_chat)]))
                if a == "xrcy":
                    rl.clear()
                    await bk.save()
                    return await put(event, s_chat(ci, note=ui.ok("All rules of this chat deleted.")))
                if a == "xcu":                       # change the chat (URL), the rules stay
                    return await ask(event, "XC_URL", xc_url_prompt(entry), back_chat, {"ck": k})
                if a == "xcd":                       # remove the chat with its rules: ask first
                    return await put(event, (ui.head("🗑", "Remove this chat?", html.escape(entry.label(40)))
                                             + f"\n{len(rl)} rule(s) of it are removed too.\n" + ui.hint("This cannot be undone."),
                                             [ui.confirm_row("🗑 Yes, remove", f"m:xcdy:{k}".encode(), back_chat)]))
                if a == "xcdy":
                    gone = bk.remove_chat(ci)
                    await bk.save()
                    return await put(event, s_fr(0, ui.ok(f"Removed: <b>{html.escape(gone.label(40))}</b>")))
                # a == "xrg": ▶️ run the ON rules of THIS chat - no need to send the chat again
                if not entry.url:
                    return await event.answer("This chat has no link yet - tap 🔗 Change chat first.", alert=True)
                if not rl.active():
                    return await event.answer("No rule is ON - add a rule or switch one ON first.", alert=True)
                if getattr(fwd(), "userbot", None) is None:
                    return await event.answer("The account is not running.", alert=True)
                if uid in rrunning:
                    return await event.answer("Find & replace is already running - stop it first.", alert=True)
                return await xr_plan(event, [entry], edit=True)
            if a == "frep":    # Find & replace: step 1
                plans.pop(event.sender_id, None)
                rplans.pop(event.sender_id, None)
                choices.pop(event.sender_id, None)
                if getattr(fwd(), "userbot", None) is None:
                    return await event.answer("The account is not running.", alert=True)
                return await ask(event, "FR_CHAT", PROMPTS["FR_CHAT"], b"m:xr")
            if a in ("frepc", "frepy"):   # Find & replace: count only / replace now
                st = rplans.get(event.sender_id)
                if st is None or time.time() - st.get("ts", 0) > PLAN_TTL:
                    rplans.pop(event.sender_id, None)
                    return await event.answer("This confirmation expired - start Find & replace again.", alert=True)
                if event.sender_id in rrunning:
                    return await event.answer("Find & replace is already running - stop it first.", alert=True)
                if a == "frepy":
                    rplans.pop(event.sender_id, None)
                return await frun(event, st, dry=(a == "frepc"))
            if a == "frepx":    # Find & replace: cancelled on the confirmation screen -> back to the rule list
                rplans.pop(event.sender_id, None)
                await get_book()
                return await put(event, s_fr(0))
            if a == "freps":    # Find & replace: stop the running run
                run = rrunning.get(event.sender_id)
                if run is None:
                    return await event.answer("Nothing is running.", alert=True)
                run["stop"] = True
                return await event.answer("Stopping after the current message…")
            if a == "fk":
                fw = fwd()
                await fw._cmd_fwd("links off" if fw.strip_links else "links on")
                return await put(event, s_forward())
            if a == "rp":
                return await put(event, s_replaces())
            if a == "rpd":
                fw = fwd()
                if 0 <= int(p[2]) < len(fw.replaces):
                    await fw._cmd_fwd(f"unrep {int(p[2]) + 1}")
                return await put(event, s_replaces())
            if a == "rpt":
                fw = fwd()
                await event.answer(ui.plain(await fw.set_replace_on(not fw.replace_on)))
                return await put(event, s_replaces())
            if a == "rpc":
                return await put(event, (ui.head("🧹", "Clear all replace rules?", f"{len(fwd().replaces)} rule(s) will be removed."),
                                         [ui.confirm_row("🧹 Yes, clear", "m:rpcy", "m:rp")]))
            if a == "rpcy":
                await fwd()._cmd_fwd("unrep all")
                return await put(event, s_replaces())
            if a == "bn":
                return await put(event, s_bans())
            if a == "bd":
                fw = fwd()
                if 0 <= int(p[2]) < len(fw.bans):
                    await fw._cmd_fwd(f"unban {int(p[2]) + 1}")
                return await put(event, s_bans())
            if a == "fa":
                choices.pop(event.sender_id, None)
                return await ask(event, "FWD_SRC", PROMPTS["FWD_SRC"], b"m:fw")
            if a == "fac":     # pick the account whose forwarding is shown
                return await put(event, s_accounts())
            if a == "fas":
                if not any(r[0] == int(p[2]) for r in fw_accounts()):
                    await event.answer("That account is not running any more.", alert=True)
                    return await put(event, s_accounts())
                sel[event.sender_id] = int(p[2])
                return await put(event, s_forward())
            if a == "fcs":     # the account chosen for the new route
                ch = choices.pop(event.sender_id, None)
                if ch is None:
                    return await event.answer("This choice expired - add the route again (➕ Add route).", alert=True)
                entry = next((r for r in fw_accounts() if r[0] == int(p[2])), None)
                if entry is None:
                    return await event.answer("That account is not running any more.", alert=True)
                ans = await entry[2].forwarder._cmd_fwd(f"{ch['src']} {ch['dst']}")
                sel[event.sender_id] = entry[0]   # show that account's routes next
                return await home(event, b"m:fw", f"👤 <b>{html.escape(entry[1])}</b>\n" + ans)
        except (ValueError, KeyError, IndexError) as exc:
            return await event.answer(str(exc)[:190] or "Failed", alert=True)
        except Exception as exc:
            log.exception("menu action failed")
            return await event.answer(("Failed: " + short_error(exc))[:190], alert=True)

    async def choose_account(event, src: str, dst: str, back: bytes) -> None:
        """New route with several accounts running: find the accounts that are a member of BOTH chats (and may post
        in the destination). Two or more -> the admin chooses; exactly one -> it is used; none -> error + retry."""
        ok, bad = [], []
        for uid, label, a in fw_accounts():
            fw = getattr(a, "forwarder", None)
            if fw is None:
                bad.append((label, "forwarding is not running"))
                continue
            try:
                why = await fw.can_route(src, dst)
            except Exception as exc:
                why = short_error(exc)
            if why:
                bad.append((label, why))
            else:
                ok.append((uid, label, a))
        if not ok:
            lines = "\n".join(f"• {html.escape(lb)}: {html.escape(why)}" for lb, why in bad)
            raise ValueError("no account can make this route:\n" + lines)
        note = ""
        if bad:
            note = "\n\n<i>Not available:</i>\n" + "\n".join(
                f"• {html.escape(lb)}: {html.escape(why)}" for lb, why in bad)
        if len(ok) == 1:
            uid, label, a = ok[0]
            ans = await a.forwarder._cmd_fwd(f"{src} {dst}")
            sel[event.sender_id] = uid
            return await home(event, back, f"👤 <b>{html.escape(label)}</b> is the only account that can do this "
                                           f"route, so it is used.\n{ans}")
        choices[event.sender_id] = {"src": src, "dst": dst, "back": back}
        rows = [[B(f"👤 {label[:30]}", f"m:fcs:{uid}".encode())] for uid, label, _a in ok]
        await event.respond(ui.head("📤", "Add route") + "\n" + ui.step(3, 3, "more than one account is a member of both "
                            "chats.\nWhich account should read the source and post to the destination?") + note,
                            buttons=rows + [ui.cancel_row()])

    # ------------------------------------------------------------------ typed answers
    def plain_text(e) -> bool:
        """Text without a file. A t.me / web link makes Telegram attach a link PREVIEW (MessageMediaWebPage) - that is
        still a plain text message, otherwise a typed answer containing a link would be ignored."""
        media = getattr(e, "media", None)
        return media is None or type(media).__name__ == "MessageMediaWebPage"

    @bot.on(events.NewMessage(func=lambda e: e.is_private and plain_text(e) and bool(e.raw_text)
                              and not e.raw_text.startswith("/") and e.sender_id in pending))
    async def on_text(event):
        if not is_admin(event.sender_id) or rt() is None:
            return
        who.set(event.sender_id)
        st = pending.pop(event.sender_id)
        kind, back, val = st["kind"], st["back"], event.raw_text.strip()
        try:
            if kind in ("WM_TEXT", "WM_TEXT_COLOR", "WM_BG_COLOR"):
                res = await rt().set_string(kind, event.raw_text.strip() if kind == "WM_TEXT" else val)
                return await home(event, back, ui.ok(f"Saved: <b>{html.escape(res)}</b>"))
            if kind == "TARGET":
                title = await rt().set_target(val)
                return await home(event, back, ui.ok(f"Now posting to <b>{html.escape(title)}</b>"))
            if kind == "URLROUTE":
                rule = url_rule(val)
                st = picks[event.sender_id] = {"kind": "u", "key": rule, "chats": await rt().list_chats(), "page": 0}
                txt, rows = s_pick(st)
                return await event.respond(txt, buttons=rows, parse_mode="html")
            if kind == "DEST":
                title = await apply_pick(st["pick"], val)
                return await home(event, back, ui.ok(f"Saved: <b>{html.escape(title)}</b>"))
            if kind == "BAN":
                ans = await fwd()._cmd_fwd("ban " + event.raw_text)
                return await home(event, back, ans.split("\n")[0])
            if kind == "RREP":
                ans = await fwd()._cmd_fwd("rep " + event.raw_text)
                return await home(event, back, ans.split("\n")[0])
            if kind == "RRREP":
                return await home(event, back, await fwd().route_rep_add(route_at(st["route"]), event.raw_text))
            if kind == "RBAN":
                return await home(event, back, await fwd().route_ban_add(route_at(st["route"]), event.raw_text))
            if kind == "RSER":
                if not val.isdigit():
                    raise ValueError("send a whole number, e.g. 1 or 250")
                return await home(event, back, await fwd().set_serial_start(route_at(st["route"]), int(val)))
            if kind == "BD_START":
                from unified_core.tg import parse_message_link
                parse_message_link(val)                    # reject a bad link now, not after the second one
                pending[event.sender_id] = {"kind": "BD_END", "back": back, "start": val}
                return await event.respond(
                    ui.head("🗑", "Bulk delete") + "\n" + ui.step(2, 2, "now send the link of the <b>last</b> (newest) "
                    "message to delete, e.g. <code>https://t.me/c/2940625991/2255</code>"),
                    buttons=[ui.cancel_row()])
            if kind == "BD_END":
                from unified_services import bulk_delete
                client = fwd().userbot
                plan = await bulk_delete.make_plan(client, st["start"], val)
                plans[event.sender_id] = {"plan": plan, "client": client, "back": back, "ts": time.time()}
                return await event.respond(plan.summary(), buttons=[
                    ui.confirm_row(f"🗑 Yes, delete {plan.total}", b"m:bdy", b"m:cancel")])
            if kind == "XC_ADD":
                return await add_chats(event, event.raw_text)
            if kind in ("XR_ADD", "XR_EDIT", "XC_URL"):
                bk = await get_book()
                got = chat_at(st["ck"])
                if got is None:
                    return await put(event, s_fr(0, ui.warn("That chat changed meanwhile - nothing was changed.")), edit=False)
                ci, entry = got
                snap = bk._payload()
                if kind == "XR_ADD":
                    added, updated, warns = entry.rules.add(event.raw_text)
                    msg = ui.ok(f"Added <b>{added}</b> rule(s)" + (f" · updated <b>{updated}</b>" if updated else "")
                                + (" (nothing new - all of them were already in the list)" if not (added or updated) else ""))
                elif kind == "XR_EDIT":
                    n = st["n"]
                    if not 0 <= n < len(entry.rules) or rid(entry.rules.items[n]) != st["rid"]:
                        return await put(event, s_chat(ci, note=ui.warn("That rule changed meanwhile - nothing was edited.")),
                                         edit=False)
                    warns = entry.rules.edit(n, event.raw_text)
                    msg = ui.ok(f"Rule #{n + 1} saved: <code>{html.escape(entry.rules.items[n]['old'])}</code>")
                else:                                    # XC_URL
                    from unified_services import find_replace
                    find_replace.parse_chat_link(val)
                    name = ""
                    if getattr(fwd(), "userbot", None) is not None:
                        name = find_replace.chat_name(await find_replace.resolve_chat(fwd().userbot, val))
                    bk.set_url(ci, val, name)
                    warns = []
                    msg = ui.ok(f"Chat is now <b>{html.escape(entry.label(40))}</b>")
                await save_book(bk, snap)
                if warns:
                    msg += "\n" + "\n".join(ui.warn(html.escape(w)) for w in warns)
                return await put(event, s_chat(bk.chats.index(entry) if entry in bk.chats else ci, note=msg), edit=False)
            if kind == "FR_CHAT":
                from unified_services import find_replace
                await find_replace.resolve_chat(fwd().userbot, val)      # a bad / unknown chat is refused now
                pending[event.sender_id] = {"kind": "FR_RULES", "back": back, "chat": val}
                return await event.respond(fr_rules_prompt(), buttons=[ui.cancel_row()])
            if kind == "FR_RULES":
                from unified_services import find_replace
                rules = find_replace.parse_rules(event.raw_text)
                client = fwd().userbot
                plan = await find_replace.make_plan(client, st["chat"], rules)
                rplans[event.sender_id] = {"plan": plan, "client": client, "back": back, "ts": time.time()}
                return await event.respond(plan.summary(), buttons=[
                    [B("🔍 Count only", b"m:frepc"), B("✏️ Replace now", b"m:frepy")], ui.cancel_row(b"m:frepx")])
            if kind == "FWD_SRC":
                pending[event.sender_id] = {"kind": "FWD_DST", "back": back, "src": val}
                return await event.respond(ui.head("📥", "Add route") + "\n" + ui.step(2, 2, "send the <b>destination</b> chat.\n"
                                                                           "🧵 To post into one topic: <code>-1003617219724/119</code>"),
                                           buttons=[ui.cancel_row()])
            if kind == "FWD_DST":
                if len(fw_accounts()) > 1:
                    return await choose_account(event, st["src"], val, back)
                ans = await fwd()._cmd_fwd(f"{st['src']} {val}")
                return await home(event, back, ans)
        except ValueError as exc:
            pending[event.sender_id] = st  # let them try again
            return await event.respond(ui.fail(html.escape(str(exc)), "") + "\n" + ui.hint("Try again, or cancel."),
                                       buttons=[ui.cancel_row()])
        except Exception as exc:
            log.exception("typed answer failed")
            await event.respond(ui.fail("Failed", short_error(exc)), buttons=[ui.nav_row(back)])


def s_wm_entry(app):
    return app._wm_screen()
