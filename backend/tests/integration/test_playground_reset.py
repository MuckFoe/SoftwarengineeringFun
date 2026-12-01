"""Spec 023 task 35: resetting the machine and restoring the samples (plan.md "Reset", "Contracts
— HTTP"). FR-17, FR-18, FR-21; AC-5, AC-17, AC-18.

A real database, the real app and the real test machine. A reset removes the base images, which
every other machine test needs: `images` loads them again.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import create_app
from app.playground import repo, service
from app.playground.machine import Machine
from tests.integration.playground_app import (
    SESSIONS,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    clean,
    machine,
    playground_config,
    playground_env,
)
from tests.integration.test_playground_machine import _container, _docker
from tests.integration.test_playground_samples import expected, listing, sh
from tests.integration.test_playground_ws_terminals import (
    View,
    _allow,
    _connect,
    _in,
)

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
PAT = signed_in("pat-sub", "editor", name="Pat")
EVIL = {"origin": "https://evil.example"}

NOTHING = {"containers": 0, "images": 0, "volumes": 0, "networks": 0}
COUNTS = """
docker ps -aq | wc -l; docker image ls -aq | wc -l; docker volume ls -q | wc -l
docker network ls -q --filter type=custom | wc -l
"""
WEB = (
    "docker run -d --name {name} -p 8080:8000 python:3.12-alpine python -m http.server 8000"
    " > /dev/null"
)


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def images(machine: Machine) -> AsyncIterator[None]:  # noqa: F811
    """Whatever the test does, the base images are there and nothing else is left running."""
    yield
    await sh(machine, "playground-load-images > /dev/null")
    await clean(machine)


@pytest.fixture
async def client(
    database_url: str,
    conn: asyncpg.Connection,
    images: None,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[TestClient]:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ada-sub", "Ada")


@pytest.fixture
async def other(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ben-sub", "Ben")


def _post(
    client: TestClient, session: repo.PlaygroundSession, action: str, headers: dict[str, str]
) -> httpx.Response:
    client.cookies.clear()
    return client.post(f"{SESSIONS}/{session.invite_id}/{action}", headers=headers)


def _reset(
    client: TestClient, session: repo.PlaygroundSession, headers: dict[str, str] = ADA
) -> httpx.Response:
    return _post(client, session, "reset", headers)


def _restore(
    client: TestClient, session: repo.PlaygroundSession, headers: dict[str, str]
) -> httpx.Response:
    return _post(client, session, "samples/restore", headers)


def _token(view: View) -> dict[str, str]:
    return {"x-rejoin-token": view.welcome["you"]["rejoin_token"]}


async def _connected(
    client: TestClient,
    session: repo.PlaygroundSession,
    admin: View,
    machine: Machine,  # noqa: F811
) -> None:
    """With the samples in place."""
    _connect(client, session, admin)
    async with asyncio.timeout(15):
        while (await machine.run("test -d ~/samples", 10)).exit_code != 0:  # noqa: ASYNC110
            await asyncio.sleep(0.05)


async def _edit(machine: Machine) -> None:  # noqa: F811
    await sh(machine, "echo mine >> samples/web-app/server.py && rm -r samples/messages")
    assert await listing(machine) != expected()


async def _kinds(conn: asyncpg.Connection) -> list[str]:
    return [e.kind for e in reversed(await repo.list_events(conn))]


# --- AC-18: everything is gone --------------------------------------------------------------------


@pytest.mark.slow
async def test_ac18_reset_removes_everything_and_restores_the_samples(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    await sh(
        machine,
        "docker network create mine > /dev/null; docker volume create used > /dev/null;"
        " docker volume create unused > /dev/null;"
        " docker run -d --name running --restart always --network mine -v used:/v -v /anon"
        " python:3.12-alpine sleep 600 > /dev/null;"
        " docker run --name stopped python:3.12-alpine true;"
        " mkdir build && printf 'FROM python:3.12-alpine\\nRUN echo built > /f\\n'"
        " > build/Dockerfile; docker build -q -t built:1 build > /dev/null < /dev/null;"
        " docker tag built:1 built:2; rm -r build;"
        " docker run -d --name of-it built:1 sleep 600 > /dev/null",
    )
    assert "\t0B" not in await sh(machine, "docker builder du | grep ^Total")
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        await _connected(client, session, ada, machine)
        await _edit(machine)
        terminals = [ada.open(), ada.open_unused()]

        answer = _reset(client, session)

        assert (answer.status_code, answer.json()) == (200, {"left": NOTHING})
        assert (await sh(machine, COUNTS)).split() == ["0"] * 4
        assert (await sh(machine, "docker builder du | grep ^Total")).split() == ["Total:", "0B"]
        assert await listing(machine) == expected()
        for view in (ada, wim):
            for _ in terminals:
                view.next("terminal_closed", reason="reset")
            view.settled()
            assert {m["n"] for m in view.of("terminal_closed")} == set(terminals)
            assert view.of("machine")[-1]["connected"] is True
        # It goes on as before, and whatever closes later is nobody's doing.
        n = ada.open_unused()
        ada.type(n, "exit\n")
        ada.next("terminal_closed", n=n, reason="exited")

    async with asyncio.timeout(5):
        while len(await repo.list_events(conn)) < 8:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    events = list(reversed(await repo.list_events(conn)))
    [reset] = [e for e in events if e.kind == "reset"]
    assert (reset.actor_name, reset.actor_account_id, reset.detail) == ("Ada", "ada-sub", {})
    closed = [(e.actor_name, e.detail["reason"]) for e in events if e.kind == "terminal_closed"]
    assert closed == [("Ada", "reset"), ("Ada", "reset"), (service.NOBODY, "exited")]


@pytest.mark.slow
async def test_ac18_an_empty_machine_can_be_reset(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        await _connected(client, session, ada, machine)
        for _ in range(2):
            answer = _reset(client, session)
            assert (answer.status_code, answer.json()) == (200, {"left": NOTHING})
        await sh(machine, "rm -r samples")
        assert _reset(client, session).status_code == 200
        assert await listing(machine) == expected()


@contextmanager
def _busy_volume(container: str) -> Iterator[None]:
    """A volume that cannot be removed: something is mounted in it."""
    path = "/var/lib/docker/volumes/stuck/_data"

    def as_root(*command: str) -> None:
        asyncio.run(_docker("exec", "-u", "root", container, *command))

    with ThreadPoolExecutor(1) as pool:
        pool.submit(as_root, "mount", "-t", "tmpfs", "none", path).result()
        try:
            yield
        finally:
            pool.submit(as_root, "umount", path).result()


@pytest.mark.slow
async def test_ac18_what_is_left_over_is_reported_and_the_rest_is_gone(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    await sh(machine, "docker volume create stuck; docker volume create z; docker network create n")
    await sh(machine, WEB.format(name="web"))
    with (
        _busy_volume(await _container()),
        _in(client, session.invite_id, headers=ADA) as ada,
    ):
        await _connected(client, session, ada, machine)
        answer = _reset(client, session)
        assert (answer.status_code, answer.json()) == (200, {"left": NOTHING | {"volumes": 1}})
        assert await sh(machine, "docker volume ls -q") == "stuck\n"
        assert await listing(machine) == expected()


# --- while it runs --------------------------------------------------------------------------------


@contextmanager
def _held_at_the_samples(client: TestClient) -> Iterator[None]:
    """Whoever restores the samples waits at that point."""
    lock = playground_of(client).samples._lock  # noqa: SLF001
    on_app_loop(client, lock.acquire)
    try:
        yield
    finally:

        async def release() -> None:
            lock.release()

        on_app_loop(client, release)


async def _at_the_samples(client: TestClient) -> None:
    """Until someone waits there: the script of their reset has then counted what is left."""
    lock = playground_of(client).samples._lock  # noqa: SLF001
    async with asyncio.timeout(30):
        while not lock._waiters:  # noqa: ASYNC110, SLF001
            await asyncio.sleep(0.02)


async def _gone(machine: Machine) -> None:  # noqa: F811
    async with asyncio.timeout(30):
        while (await sh(machine, COUNTS)).split() != ["0"] * 4:  # noqa: ASYNC110
            await asyncio.sleep(0.05)


@pytest.mark.slow
async def test_ac18_terminals_and_pages_close_and_none_opens_until_it_is_done(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    await sh(machine, WEB.format(name="web"))
    page = {"type": "open_page", "port": 8080, "path": "/"}
    with (
        ThreadPoolExecutor() as pool,
        _in(client, session.invite_id, headers=ADA) as ada,
    ):
        await _connected(client, session, ada, machine)
        n = ada.open()
        ada.send(page)
        ada.next("page_ready", port=8080)
        with _held_at_the_samples(client):
            reset = pool.submit(_reset, client, session)
            await _gone(machine)
            ada.next("terminal_closed", n=n, reason="reset")
            ada.settled()
            assert ada.of("page_revoked") == [{"type": "page_revoked", "port": 8080}]
            assert ada.of("pages")[-1]["pages"] == []

            await sh(machine, f"playground-load-images; {WEB.format(name='again')}")
            ada.next("ports", ports=[{"port": 8080, "container": "again"}])
            assert ada.refusal({"type": "open_terminal"}) == "not_connected"
            assert ada.refusal(page) == "not_connected"
            assert not reset.done()
        assert reset.result(30).json() == {"left": NOTHING}
        ada.open_unused()
        ada.send(page)
        ada.next("page_ready", port=8080)


@pytest.mark.slow
async def test_a_second_reset_waits_for_the_first(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        ThreadPoolExecutor() as pool,
        _in(client, session.invite_id, headers=ADA) as ada,
    ):
        await _connected(client, session, ada, machine)
        with _held_at_the_samples(client):
            first = pool.submit(_reset, client, session)
            await _gone(machine)
            await _at_the_samples(client)
            second = pool.submit(_reset, client, session)
            await sh(machine, "docker volume create meanwhile")
            await asyncio.sleep(1)
            assert await sh(machine, "docker volume ls -q") == "meanwhile\n"
            assert (await _kinds(conn)).count("reset") == 1
        for reset in (first, second):
            assert reset.result(30).json() == {"left": NOTHING}
        assert (await sh(machine, COUNTS)).split() == ["0"] * 4
        assert (await _kinds(conn)).count("reset") == 2


@pytest.mark.slow
async def test_whoever_lost_the_machine_meanwhile_does_not_reset_it(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        ThreadPoolExecutor() as pool,
        _in(client, session.invite_id, headers=ADA) as ada,
    ):
        await _connected(client, session, ada, machine)
        waiting: list[Future[httpx.Response]] = []
        with _held_at_the_samples(client):
            waiting.append(pool.submit(_reset, client, session))
            await _gone(machine)
            waiting.append(pool.submit(_post, client, session, "disconnect", ADA))
            await asyncio.sleep(0.3)
            waiting.append(pool.submit(_reset, client, session))
            await asyncio.sleep(0.3)
        assert [answer.result(30).status_code for answer in waiting] == [200, 200, 409]
        assert (await _kinds(conn)).count("reset") == 1


# --- who may, and when ----------------------------------------------------------------------------


async def test_ac5_nobody_but_an_admin_in_the_session_resets(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    await sh(machine, WEB.format(name="web"))
    before = await sh(machine, COUNTS)
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
        _in(client, session.invite_id, "Wim") as wim,
        _in(client, session.invite_id, headers=PAT) as pat,
        _in(client, other.invite_id, headers=BEN),
    ):
        await _connected(client, session, ada, machine)
        await _edit(machine)
        edited = await listing(machine)
        for typist in (gus, pat):
            _allow(ada, typist)
        n = ada.open()
        events = await _kinds(conn)

        who = [{}, _token(gus), _token(wim), PAT, BEN, ADA | EVIL, _token(ada)]
        refused = [_reset(client, session, headers) for headers in who]

        assert [answer.status_code for answer in refused] == [403] * len(refused)
        # Ada is an admin, but not in that one, which is not connected either.
        assert _reset(client, other).status_code == 403
        ada.type(n, "echo sti''ll\n")
        ada.until(n, "still\r\n")
        assert await sh(machine, COUNTS) == before
        assert await listing(machine) == edited
        assert set(await _kinds(conn)) - set(events) <= {"terminal_opened"}


async def test_reset_and_restore_need_the_machine(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        joined(client, other.invite_id, headers=BEN),
    ):
        for ask in (_reset, _restore):
            answer = ask(client, session, ADA)
            assert (answer.status_code, answer.json()) == (409, {"code": "not_connected"})
        await _connected(client, session, ada, machine)
        await _edit(machine)
        edited = await listing(machine)
        for ask in (_reset, _restore):
            answer = ask(client, other, BEN)
            assert (answer.status_code, answer.json()) == (409, {"code": "not_connected"})
        assert _post(client, session, "disconnect", ADA).status_code == 200
        for ask in (_reset, _restore):
            assert ask(client, session, ADA).status_code == 409
        assert await listing(machine) == edited
        assert "reset" not in await _kinds(conn)


async def test_sessions_that_are_stale_unknown_or_deleted(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with joined(client, session.invite_id, headers=ADA):
        await conn.execute(
            "update playground_session set stale_at = now() where id = $1", session.id
        )
        for ask in (_reset, _restore):
            answer = ask(client, session, ADA)
            assert (answer.status_code, answer.json()) == (409, {"code": "session_stale"})
    await conn.execute("truncate playground_session cascade")
    for ask in (_reset, _restore):
        assert ask(client, session, ADA).status_code == 404
    await conn.execute(
        "insert into deleted_session (kind, invite_id, deleted_by)"
        " values ('playground', $1, 'host')",
        session.invite_id,
    )
    for ask in (_reset, _restore):
        assert ask(client, session, ADA).status_code == 410


# --- AC-17: restoring the samples -----------------------------------------------------------------


async def test_ac17_typists_restore_the_samples(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
        _in(client, session.invite_id, headers=PAT) as pat,
    ):
        await _connected(client, session, ada, machine)
        for typist in (gus, pat):
            _allow(ada, typist)
        for headers in (_token(gus), PAT, ADA):
            await _edit(machine)
            assert _restore(client, session, headers).status_code == 200
            assert await listing(machine) == expected()


async def test_ac5_nobody_else_restores_them(
    client: TestClient,
    session: repo.PlaygroundSession,
    other: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
        _in(client, session.invite_id, "Wim") as wim,
        _in(client, session.invite_id, headers=PAT),
        _in(client, other.invite_id, headers=BEN) as ben,
        _in(client, other.invite_id, "Ola") as ola,
    ):
        await _connected(client, session, ada, machine)
        _allow(ada, gus)
        _allow(ben, ola)
        await _edit(machine)
        edited = await listing(machine)

        who: list[dict[str, str]] = [
            {},
            {"x-rejoin-token": "unknown"},
            _token(wim),
            PAT,
            BEN,
            _token(ola),
            _token(gus) | EVIL,
            # Signed in, they are who the sign-in says.
            PAT | _token(gus),
        ]
        refused = [_restore(client, session, headers) for headers in who]
        url = f"{SESSIONS}/{session.invite_id}/samples/restore"
        token = gus.welcome["you"]["rejoin_token"]
        refused.append(client.post(url, params={"rejoin": token}))

        ada.send({"type": "withdraw", "participant_id": gus.id})
        gus.next("role", role="watcher")
        refused.append(_restore(client, session, _token(gus)))
        _allow(ada, gus)
        ada.send({"type": "remove", "participant_id": gus.id})
        assert gus.closed_with() == 4412
        refused.append(_restore(client, session, _token(gus)))

        assert [answer.status_code for answer in refused] == [403] * len(refused)
        assert await listing(machine) == edited


async def test_a_typist_who_left_does_not_restore_them(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        await _connected(client, session, ada, machine)
        with _in(client, session.invite_id, "Gus") as gus:
            _allow(ada, gus)
            token = _token(gus)
        ada.next("presence", participants=[ada.welcome["participants"][0]])
        assert _restore(client, session, token).status_code == 403


async def test_a_restore_that_waited_is_refused_if_the_permission_ended_meanwhile(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        ThreadPoolExecutor() as pool,
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
    ):
        await _connected(client, session, ada, machine)
        _allow(ada, gus)
        await _edit(machine)
        edited = await listing(machine)
        with _held_at_the_samples(client):
            waiting = pool.submit(_restore, client, session, _token(gus))
            await asyncio.sleep(0.3)
            ada.send({"type": "withdraw", "participant_id": gus.id})
            gus.next("role", role="watcher")
        assert waiting.result(20).status_code == 403
        assert await listing(machine) == edited


async def test_a_restore_that_fails_says_so(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        await _connected(client, session, ada, machine)
        await sh(machine, "chmod u-w ~")
        try:
            answer = _restore(client, session, ADA)
        finally:
            await sh(machine, "chmod u+w ~")
        assert (answer.status_code, answer.json()) == (502, {"code": "machine_failed"})
        assert await listing(machine) == expected()


@pytest.mark.slow
async def test_a_reset_that_docker_does_not_answer_says_so(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counted as a reset all the same: some of it may have happened."""
    monkeypatch.setattr(service, "RESET_SECONDS", 1)
    container = await _container()

    async def signal(name: str) -> Any:
        return await _docker("exec", "-u", "root", container, "pkill", f"-{name}", "-x", "dockerd")

    with _in(client, session.invite_id, headers=ADA) as ada:
        await _connected(client, session, ada, machine)
        await signal("STOP")
        try:
            answer = await asyncio.to_thread(_reset, client, session)
        finally:
            await signal("CONT")
        assert (answer.status_code, answer.json()) == (502, {"code": "machine_failed"})
        assert (await _kinds(conn))[-1] == "reset"
        ada.open_unused()  # nothing is in the way any more
