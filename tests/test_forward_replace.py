"""Replace rules run on every copied text BEFORE it is forwarded (global rules + per-route rules)."""
import asyncio
import re

import pytest

pytest.importorskip("telethon")
pytest.importorskip("pydantic_settings")
pytest.importorskip("aiosqlite")

from tests.test_forwarder import Client, Ent, Ev, Msg, Pipe, Store  # noqa: E402


def _setup(monkeypatch, tmp_path):
    from unified_core.config import settings
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "FWD_DELAY", 0)


def test_replace_before_forward(monkeypatch, tmp_path):
    from unified_core.database import db
    from unified_services import forwarder as F
    _setup(monkeypatch, tmp_path)

    async def go():
        await db.connect(":memory:")
        try:
            cl, st = Client(), Store()
            src, dst = Ent(-1001, "Src", True), Ent(-1002, "Dst", True)
            fw = F.Forwarder(cl, Pipe(), me_id=1, store=st)
            fw.routes = [F.route_defaults({"src": src.id, "dst": dst.id, "src_name": "Src", "dst_name": "Dst"})]

            ans = await fw.handle_command(Ev(src), ".fwd rep @old_name => @new_name\n01631275156 =>")
            assert "+2" in ans
            assert st.saved["FWD_REPLACE"] == [{"old": "@old_name", "new": "@new_name"}, {"old": "01631275156", "new": ""}]

            routes = fw._routes_for(-1001)
            await fw._copy(F.Item(-1001, routes, [Msg(1, "join @old_name call 01631275156 now")]))
            text = cl.sent[-1][2]
            assert "@new_name" in text and "@old_name" not in text and "01631275156" not in text

            # switched OFF: the text goes out untouched
            await fw.handle_command(Ev(src), ".fwd reps off")
            await fw._copy(F.Item(-1001, routes, [Msg(2, "again @old_name")]))
            assert "@old_name" in cl.sent[-1][2]
            await fw.handle_command(Ev(src), ".fwd reps on")

            # per-route rule, combined with the global ones
            r = fw.routes[0]
            await fw.route_rep_add(r, "again => twice")
            await fw._copy(F.Item(-1001, routes, [Msg(3, "again @old_name")]))
            assert "twice @new_name" in cl.sent[-1][2]

            # "only this route": the global rules are ignored
            await fw.set_replace_mode(r, "only")
            await fw._copy(F.Item(-1001, routes, [Msg(4, "again @old_name")]))
            assert "twice @old_name" in cl.sent[-1][2]
            await fw.set_replace_mode(r, "add")

            # remove / list
            assert "@new_name" in await fw.handle_command(Ev(src), ".fwd reps")
            await fw.handle_command(Ev(src), ".fwd unrep 1")
            assert len(fw.replaces) == 1
            await fw.handle_command(Ev(src), ".fwd unrep all")
            assert fw.replaces == []
        finally:
            await db.close()

    asyncio.run(go())


def test_replace_persists_and_bad_rule(monkeypatch, tmp_path):
    from unified_core.database import db
    from unified_services import forwarder as F
    _setup(monkeypatch, tmp_path)

    async def go():
        await db.connect(":memory:")
        try:
            st = Store()
            fw = F.Forwarder(Client(), Pipe(), me_id=1, store=st)
            await fw.handle_command(Ev(Ent(-1, "x")), ".fwd rep cat => dog")
            assert "❌" in await fw.handle_command(Ev(Ent(-1, "x")), ".fwd rep a => b")     # keyword too short
            fw2 = F.Forwarder(Client(), Pipe(), me_id=1, store=st)
            await fw2.load()
            assert fw2.replaces == [{"old": "cat", "new": "dog"}] and fw2.replace_on is True
            # routes saved by older versions get the new fields
            d = F.route_defaults({"src": 1, "dst": 2})
            assert d["replaces"] == [] and d["replace_mode"] == "add"
        finally:
            await db.close()

    asyncio.run(go())
