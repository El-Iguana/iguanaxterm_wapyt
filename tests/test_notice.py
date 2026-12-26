"""The Admin's notice (#104): who may post it, how long it lasts, who is sent it."""
from __future__ import annotations

import asyncio
import time

import pytest

from _asgi import Closed, WebSocket, ws_refusal_code
from _world import svc, world  # noqa: F401  (fixture)


@pytest.fixture()
def notice(world, monkeypatch):
    from services import notice

    monkeypatch.setattr(notice, "REFRESH", 0.05)
    notice._forget()
    yield notice
    notice._forget()


def service_for(user_id: int, role: str):
    from services.notice_service import NoticeService

    return svc(NoticeService, user_id, role)


def test_post_replace_clear(notice):
    assert notice.current() is None
    at = int(time.time()) + 600
    first = notice.post("  Updating\n to 2.8 ", at)
    assert (first["message"], first["at"]) == ("Updating to 2.8", at)
    again = notice.post("Updating to 2.8", at)
    assert again["id"] != first["id"], "a new notice shows to people who hid the last one"
    assert notice.clear() and notice.current() is None
    assert not notice.clear()


@pytest.mark.parametrize("message, ahead, field", [
    ("", None, "message"), ("x" * 301, None, "message"),
    ("late", -120, "at"), ("far", 400 * 86400, "at"),
])
def test_what_is_refused(notice, message, ahead, field):
    at = 0 if ahead is None else int(time.time()) + ahead
    result = service_for(1, "admin").post(message, at)
    assert not result["ok"] and list(result["errors"]) == [field]
    assert notice.current() is None


def test_only_admins_by_the_database_not_the_session(notice, world):
    _db, ids = world
    # pam's session claims admin; the database says Power User.
    for who, claimed in (("pam", "admin"), ("ula", "user")):
        target = service_for(ids[who], claimed)
        assert not target.post("hello")["ok"]
        assert not target.clear()["ok"]
        assert not target.get()["ok"]
    assert notice.current() is None


def test_the_policy_names_admin():
    from services.auth import policy_hook

    assert policy_hook({"user_id": 1, "role": "admin"}, {"min_role": "admin"})
    assert not policy_hook({"user_id": 2, "role": "power"}, {"min_role": "admin"})


def test_it_expires_after_its_time_with_some_grace(notice):
    at = int(time.time()) + 60
    notice.post("", at)
    assert notice.current(at + notice.GRACE - 1)
    assert notice.current(at + notice.GRACE + 1) is None


def test_a_restart_drops_the_notice_that_announced_it(notice):
    now = time.time()
    notice.post("soon", int(now) + 120)
    notice.clear_after_restart()
    assert notice.current(), "a crash before the planned restart must not hide the warning"
    notice.clear_after_restart(now + 121)
    assert notice.current() is None
    notice.post("tonight", int(now) + 6 * 3600)
    notice.clear_after_restart()
    assert notice.current()["message"] == "tonight"
    notice.post("no time given")
    notice.clear_after_restart()
    assert notice.current()["message"] == "no time given"


def test_a_late_restarts_text_can_still_be_changed(notice, world):
    """The page sends the time back in whole minutes, by then in the past."""
    db, _ids = world
    at = int(time.time()) - 185
    with db.get_db() as conn:
        conn.execute("INSERT INTO notice (id, stamp, message, at) VALUES (1, 1, 'Updating', ?)", (at,))
    result = service_for(1, "admin").post("Running late", at - at % 60)
    assert result["ok"] and notice.current()["message"] == "Running late"
    assert "at" in service_for(1, "admin").post("other", at - 600)["errors"]


def test_the_dialog_counts_connections_and_people(notice, world, monkeypatch):
    from services import live
    from services.pool import transfer_pool

    _db, ids = world
    tokens = [live.register(ids[who], ids["pam-ssh"], "terminal", lambda _r: None)
              for who in ("pam", "pam", "ula")]
    try:
        state = service_for(1, "admin").get()
        assert (state["connections"], state["people"]) == (3, 2)
        # vic only has an upload running.
        monkeypatch.setattr(transfer_pool, "keys", lambda: [(ids["vic"], ids["pete-ssh"])])
        state = service_for(1, "admin").get()
        assert (state["connections"], state["people"]) == (4, 3)
    finally:
        for token in tokens:
            live.unregister(token)


# ── the socket ────────────────────────────────────────────────────────────────


def application(user):
    """The notice router, with the session pytincture's middleware would set."""
    from fastapi import FastAPI

    from services.notice import router

    app = FastAPI()
    app.include_router(router)

    async def with_session(scope, receive, send):
        scope["session"] = {"user": user} if user else {}
        await app(scope, receive, send)

    return with_session


def test_the_socket_needs_a_login_and_our_origin(notice):
    assert ws_refusal_code(application(None), "/ws/notice") == 4401

    async def foreign():
        headers = {"origin": "https://evil.example", "host": "127.0.0.1"}
        async with WebSocket(application({"user_id": 1}), "/ws/notice", headers):
            pass

    with pytest.raises(Closed) as refused:
        asyncio.run(foreign())
    assert refused.value.code == 4403


def test_everyone_is_sent_the_notice_and_each_change(notice, world):
    _db, ids = world
    notice.post("already up")

    async def go():
        async with WebSocket(application({"user_id": ids["ula"]}), "/ws/notice") as ws:
            assert (await ws.receive())["notice"]["message"] == "already up"
            notice.post("changed")
            assert (await ws.receive())["notice"]["message"] == "changed"
            with pytest.raises(TimeoutError):
                await ws.receive(timeout=0.3)   # nothing new, nothing sent
            notice.clear()
            assert (await ws.receive())["notice"] is None

    asyncio.run(go())


def test_a_change_from_another_process_arrives(notice, world):
    """manage.py writes the row without this process's cache knowing."""
    db, _ids = world

    async def go():
        async with WebSocket(application({"user_id": 1}), "/ws/notice") as ws:
            assert (await ws.receive())["notice"] is None
            with db.get_db() as conn:
                conn.execute("INSERT INTO notice (id, stamp, message) VALUES (1, 5, 'from the host')")
            assert (await ws.receive())["notice"]["message"] == "from the host"

    asyncio.run(go())


def test_a_deleted_account_is_dropped(notice, world):
    from services.user_service import UserService

    _db, ids = world

    async def go():
        async with WebSocket(application({"user_id": ids["ula"]}), "/ws/notice") as ws:
            await ws.receive()
            svc(UserService, 1, "admin").delete(ids["ula"])
            with pytest.raises(Closed) as closed:
                await ws.receive()
            assert closed.value.code == 4401

    asyncio.run(go())
    assert ws_refusal_code(application({"user_id": ids["ula"]}), "/ws/notice") == 4401


def test_the_page_is_told_when_to_take_it_down(notice):
    at = int(time.time()) + 60
    notice.post("", at)

    async def go():
        async with WebSocket(application({"user_id": 1}), "/ws/notice") as ws:
            left = (await ws.receive())["left"]
            assert abs(left - 60 - notice.GRACE) < 5
            notice.post("no time")
            assert (await ws.receive())["left"] is None

    asyncio.run(go())


def test_leaving_ends_the_socket(notice):
    async def go():
        ws = WebSocket(application({"user_id": 1}), "/ws/notice")
        async with ws:
            await ws.receive()
        assert ws.task.done() and not ws.task.cancelled() and ws.task.exception() is None

    asyncio.run(go())


# ── manage.py ─────────────────────────────────────────────────────────────────


def test_the_command_line(notice, capsys):
    import manage

    assert manage.notice("Updating", 30, False) == 0
    assert capsys.readouterr().out.strip() == "Notice: restart in 30 min - Updating"
    assert abs(notice.current()["at"] - time.time() - 1800) < 5
    assert manage.notice("Now", 0, False) == 0
    assert "restart due - Now" in capsys.readouterr().out
    assert manage.notice("", -5, False) == 1
    assert "passed" in capsys.readouterr().err
    assert manage.notice("", None, True) == 0 and notice.current() is None
