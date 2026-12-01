"""Spec 023 task 32: terminals on the playground socket (plan.md "Contracts — WebSocket"). FR-5,
FR-8 to FR-11, FR-17, FR-21; AC-4, AC-5, AC-9, AC-10, AC-11, AC-19.

A real database, the real app and the real test machine.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import create_app
from app.playground import machine as machine_module
from app.playground import repo, service
from app.playground.machine import Machine, MachineDown
from app.playground.terminals import KIND_OUTPUT, KIND_SNAPSHOT, TERMINAL_RESET
from tests.integration.playground_app import (
    SESSIONS,
    Socket,
    joined,
    on_app_loop,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    machine,
    playground_config,
    playground_env,
)

ADA = signed_in("ada-sub", "admin", name="Ada")

MAX_INPUT = 64 * 1024


class View(Socket):
    """A participant's socket, and what a browser would show of each terminal."""

    def __init__(self, ws: Any, welcome: dict) -> None:
        super().__init__(ws)
        self.id: str = welcome["you"]["participant_id"]
        self.welcome = welcome
        self.seen: list[dict] = []
        self.shown: dict[int, bytes] = {}
        # Everything received, in order: kind, terminal, bytes.
        self.frames: list[tuple[int, int, bytes]] = []

    def _take(self) -> dict | None:
        frame = self.ws.receive()
        self.ws._raise_on_close(frame)  # noqa: SLF001
        if frame.get("bytes") is None:
            message: dict = json.loads(frame["text"])
            self.seen.append(message)
            return message
        kind, n, data = frame["bytes"][0], frame["bytes"][1], frame["bytes"][2:]
        self.frames.append((kind, n, data))
        if kind == KIND_SNAPSHOT:
            assert data.startswith(TERMINAL_RESET)
            self.shown[n] = b""
        self.shown[n] = self.shown.get(n, b"") + data
        return None

    def json(self) -> dict:
        while (message := self._take()) is None:
            pass
        return message

    def until(self, n: int, text: str) -> None:
        """Waits until `text` is shown, and forgets everything up to its end."""
        wanted = text.encode()
        while wanted not in self.shown.get(n, b""):
            self._take()
        self.shown[n] = self.shown[n].split(wanted, 1)[1]

    def output(self, n: int) -> bytes:
        return b"".join(data for kind, m, data in self.frames if (kind, m) == (KIND_OUTPUT, n))

    def of(self, kind: str) -> list[dict]:
        return [message for message in self.seen if message["type"] == kind]

    def type(self, n: int, text: str) -> None:
        self.send({"type": "input", "n": n, "data": text})

    def open_unused(self) -> int:
        self.settled()  # past what others opened
        self.send({"type": "open_terminal"})
        while (message := self.json())["type"] != "terminal_opened":
            assert message["type"] != "error", message
        n: int = message["n"]
        return n

    def open(self) -> int:
        """A terminal whose shell is ready and shows no prompt."""
        n = self.open_unused()
        # The quotes keep the echo of the command from matching.
        self.type(n, "PS1=; echo rea''dy\n")
        self.until(n, "ready\r\n")
        return n

    def refusal(self, message: dict) -> str:
        self.send(message)
        code: str = self.next("error")["code"]
        return code

    def settled(self) -> None:
        """Everything the server had to say so far has been read."""
        self.send({"type": "no_such_message"})
        self.next("error", code="forbidden")


@contextmanager
def _in(client: TestClient, invite: str, name: str | None = None, **how: Any) -> Iterator[View]:
    with joined(client, invite, name, **how) as (sock, welcome):
        yield View(sock.ws, welcome)


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    return db


@pytest.fixture
async def client(
    database_url: str,
    conn: asyncpg.Connection,
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[TestClient]:
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    with TestClient(create_app(settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "ada-sub", "Ada")


def _post(client: TestClient, session: repo.PlaygroundSession, action: str, **body: Any) -> None:
    client.cookies.clear()
    url = f"{SESSIONS}/{session.invite_id}/{action}"
    answer = client.post(url, headers=ADA, json=body or None)
    assert answer.status_code == 200, answer.text


def _connect(client: TestClient, session: repo.PlaygroundSession, admin: View) -> None:
    _post(client, session, "connect", take_over=False)
    admin.next("machine", machine="up", connected=True)


def _allow(admin: View, who: View) -> None:
    admin.send({"type": "allow", "participant_id": who.id})
    for view in (admin, who):
        view.next("role", participant_id=who.id, role="typist")


async def _events(conn: asyncpg.Connection, count: int) -> list[tuple]:
    """Oldest first, once there are that many."""
    async with asyncio.timeout(5):
        while len(events := await repo.list_events(conn)) < count:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    return [(e.kind, e.actor_name, e.actor_account_id, e.detail) for e in reversed(events)]


async def _eventually(check: Callable[[], Any]) -> None:
    async with asyncio.timeout(10):
        while not await check():  # noqa: ASYNC110
            await asyncio.sleep(0.05)


async def _has(machine: Machine, test: str) -> bool:  # noqa: F811
    return (await machine.run(test, 10)).exit_code == 0


# --- AC-9, AC-11: everyone sees the output ------------------------------------------------------


async def test_ac9_a_typist_and_a_watcher_receive_the_same_bytes(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        _connect(client, session, ada)
        n = ada.open()
        assert n == 1
        ada.type(n, "seq 200; printf '\\033[31mgr\\303\\274n\\033[0m'; echo do''ne\n")
        ada.until(n, "done\r\n")
        wim.until(n, "done\r\n")
        assert ada.output(n) == wim.output(n)
        assert "grün".encode() in wim.output(n)
        assert wim.of("terminal_opened") == [
            {"type": "terminal_opened", "n": 1, "name": "Terminal 1"}
        ]
        assert wim.of("size") == [{"type": "size", "n": 1, "cols": 80, "rows": 24}]


async def test_whoever_was_there_before_the_connection_or_joins_in_the_middle_misses_nothing(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        n = ada.open()
        ada.send({"type": "resize", "n": n, "cols": 100, "rows": 30})
        ada.send({"type": "rename_terminal", "n": n, "name": " server "})
        renamed = ada.next("terminal_renamed")
        assert renamed == {"type": "terminal_renamed", "n": n, "name": "server"}
        ada.type(n, "echo ear''lier\n")
        ada.until(n, "earlier\r\n")
        with _in(client, session.invite_id, "Late") as late:
            assert late.welcome["terminals"] == [{"n": n, "name": "server", "open": True}]
            assert late.next("size") == {"type": "size", "n": n, "cols": 100, "rows": 30}
            late.until(n, "earlier\r\n")
            assert [kind for kind, _, _ in late.frames][0] == KIND_SNAPSHOT
            ada.type(n, "echo la''ter\n")
            late.until(n, "later\r\n")


async def test_ac11_after_a_reload_there_is_a_snapshot_and_the_counter_has_continued(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        with _in(client, session.invite_id, "Wim") as wim:
            n = ada.open()
            ada.type(n, "i=0; while sleep 0.05; do i=$((i+1)); echo tick-$i; done\n")
            wim.until(n, "tick-3\r\n")
            token = wim.welcome["you"]["rejoin_token"]
        ada.until(n, "tick-12\r\n")
        with _in(client, session.invite_id, rejoin=token) as again:
            assert again.id == wim.id
            again.until(n, "tick-2\r\n")  # what was before
            again.until(n, "tick-12\r\n")  # what came meanwhile
            assert again.frames[0][0] == KIND_SNAPSHOT
            again.until(n, "tick-14\r\n")


async def test_a_session_that_does_not_own_the_machine_gets_nothing(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    other = await repo.create_session(conn, "ada-sub", "Ada")
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, other.invite_id, headers=ADA) as elsewhere,
    ):
        _connect(client, session, ada)
        n = ada.open()
        assert elsewhere.refusal({"type": "open_terminal"}) == "not_connected"
        assert elsewhere.refusal({"type": "input", "n": n, "data": "x"}) == "not_connected"
        elsewhere.settled()
        assert elsewhere.frames == []
        assert elsewhere.of("terminal_opened") == []
        with _in(client, other.invite_id, "Late") as late:
            assert late.welcome["terminals"] == []


# --- AC-8: limit --------------------------------------------------------------------------------


async def test_ac8_a_fifth_terminal_is_refused(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        assert [ada.open_unused() for _ in range(4)] == [1, 2, 3, 4]
        assert ada.refusal({"type": "open_terminal"}) == "terminal_limit"


# --- AC-10: input, interrupt, size, who is typing -------------------------------------------------


async def test_ac10_an_interrupt_stops_the_program_and_a_resize_reaches_it(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        _connect(client, session, ada)
        n = ada.open()
        # An interrupt before the program is in the foreground is the shell's, which goes on.
        ada.type(n, "sh -c \"echo star''ted; exec sleep 100\"; echo not-''reached\n")
        ada.until(n, "started\r\n")
        ada.type(n, "\x03")
        ada.type(n, "echo interr''upted\n")
        ada.until(n, "interrupted\r\n")
        assert b"not-reached" not in ada.output(n)

        ada.send({"type": "resize", "n": n, "cols": 120, "rows": 40})
        assert wim.next("size", cols=120) == {"type": "size", "n": n, "cols": 120, "rows": 40}
        ada.type(n, "stty size\n")
        ada.until(n, "40 120\r\n")
        # A NUL is what Ctrl+Space sends; `text` elsewhere refuses it.
        ada.type(n, "stty -icanon -echo; head -c1 | od -An -tx1\n")
        ada.type(n, "\0")
        ada.until(n, "00\r\n")


async def test_ac10_everyone_sees_who_is_typing_at_most_once_a_second(
    client: TestClient, session: repo.PlaygroundSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(service, "monotonic", lambda: now)
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        _connect(client, session, ada)
        _allow(ada, gus)
        n = ada.open()

        def mark(who: View) -> dict:
            return {"type": "typing", "n": n, "participant_id": who.id}

        ada.type(n, "a")
        ada.type(n, "b")
        ada.settled()
        gus.type(n, "c")
        wim.next("typing", participant_id=gus.id)
        now += 0.9
        ada.type(n, "d")
        ada.settled()
        wim.settled()
        assert wim.of("typing") == [mark(ada), mark(gus)]
        now += 0.2
        ada.type(n, "e")
        assert wim.next("typing") == mark(ada)


# --- AC-4, AC-5: who may --------------------------------------------------------------------------


async def test_ac4_of_input_in_a_stream_nothing_after_the_withdrawal_arrives(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
    ):
        _connect(client, session, ada)
        _allow(ada, gus)
        n = gus.open()
        gus.type(n, "stty -echo; cat\n")
        for i in range(10):
            gus.type(n, f"before-{i}\n")
        gus.settled()  # read by the server
        gus.seen.clear()
        for i in range(10):
            gus.type(n, f"during-{i}\n")
            if i == 2:
                ada.send({"type": "withdraw", "participant_id": gus.id})
        gus.next("role", participant_id=gus.id, role="watcher")
        for i in range(10):
            gus.type(n, f"after-{i}\n")
        gus.send({"type": "chat_send", "client_id": "end", "text": "end"})
        gus.next("chat_message")

        ada.until(n, "before-9\r\n")
        ada.type(n, "the end\n")
        gus.until(n, "the end\r\n")
        refused = [m for m in gus.of("error") if m["code"] == "forbidden"]
        during = [i for i in range(10) if f"during-{i}\r\n".encode() in gus.output(n)]
        # Each was passed on or refused, and from the first refused on, all were.
        assert during == list(range(len(during)))
        assert len(refused) == (10 - len(during)) + 10
        assert b"after" not in gus.output(n)
        assert all(f"before-{i}\r\n".encode() in gus.output(n) for i in range(10))


async def test_ac5_a_watchers_messages_are_refused_and_nothing_reaches_the_machine(
    client: TestClient, session: repo.PlaygroundSession, conn: asyncpg.Connection
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        _connect(client, session, ada)
        n = ada.open()
        for message in (
            {"type": "open_terminal"},
            {"type": "input", "n": n, "data": "echo intr''uder\n"},
            {"type": "resize", "n": n, "cols": 120, "rows": 40},
            {"type": "close_terminal", "n": n},
            {"type": "rename_terminal", "n": n, "name": "mine"},
        ):
            assert wim.refusal(message) == "forbidden", message
        ada.type(n, "stty size; echo stil''l here\n")
        ada.until(n, "24 80\r\nstill here\r\n")
        assert b"intr" not in ada.output(n)
        ada.settled()
        assert [len(ada.of(k)) for k in ("terminal_opened", "terminal_closed")] == [1, 0]
        assert ada.of("terminal_renamed") == []
        with _in(client, session.invite_id, "Late") as late:
            assert late.welcome["terminals"] == [{"n": n, "name": "Terminal 1", "open": True}]
    assert len(await _events(conn, 2)) == 2


async def test_malformed_and_oversized_messages_are_invalid_and_leave_the_socket_open(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        n = ada.open()

        def size(cols: Any, rows: Any) -> dict:
            return {"type": "resize", "n": n, "cols": cols, "rows": rows}

        def named(name: Any) -> dict:
            return {"type": "rename_terminal", "n": n, "name": name}

        ada.seen.clear()
        refused = 0
        for message in (
            {"type": "input", "n": n, "data": "#" + "x" * MAX_INPUT},
            {"type": "input", "n": n, "data": "ü" * (MAX_INPUT // 2) + "x"},
            {"type": "input", "n": n, "data": "\ud800"},
            {"type": "input", "n": n, "data": 1},
            {"type": "input", "n": n},
            *({"type": "input", "n": bad, "data": "x"} for bad in (0, 5, "1", True, 1.0, None)),
            size(19, 24),
            size(301, 24),
            size(80, 4),
            size(80, 101),
            size("80", 24),
            size(80.0, 24),
            size(True, 24),
            {"type": "resize", "n": n},
            *(named(bad) for bad in ("", "  ", "x" * 41, "a\0b", "a\nb", "\ud800", 1, None)),
            {"type": "close_terminal"},
            {"type": "close_terminal", "n": [1]},
        ):
            assert ada.refusal(message) == "invalid", message
            refused += 1
        ada.ws.send_text("{")
        ada.next("error", code="invalid")
        ada.ws.send_bytes(b"\x00\x01ls\n")
        ada.next("error", code="invalid")

        # The limits themselves are fine, and so is a terminal that has closed meanwhile.
        for message in (size(20, 5), size(300, 100), named("x" * 40)):
            ada.send(message)
        ada.type(4, "x")
        ada.send({"type": "close_terminal", "n": 4})
        ada.next("terminal_renamed", name="x" * 40)
        ada.type(n, "stty raw -echo; head -c 65536 | wc -c; stty sane\n")
        ada.type(n, "x" * MAX_INPUT)
        ada.until(n, "65536")
        assert len(ada.of("error")) == refused + 2


# --- AC-19: closing -------------------------------------------------------------------------------


async def test_ac19_disconnecting_closes_all_terminals_and_opening_needs_a_new_connection(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Wim") as wim,
    ):
        assert ada.refusal({"type": "open_terminal"}) == "not_connected"
        _connect(client, session, ada)
        numbers = [ada.open(), ada.open()]
        ada.type(1, "sleep 4711\n")
        ada.until(1, "sleep 4711")
        assert await _has(machine, "pgrep -f 'sleep [4]711'")

        _post(client, session, "disconnect")
        for view in (ada, wim):
            closed = [view.next("terminal_closed") for _ in numbers]
            assert sorted((c["n"], c["reason"]) for c in closed) == [
                (1, "disconnected"),
                (2, "disconnected"),
            ]
        assert not await _has(machine, "pgrep -f 'sleep [4]711'")
        for message in (
            {"type": "open_terminal"},
            {"type": "input", "n": 1, "data": "x"},
            {"type": "resize", "n": 1, "cols": 80, "rows": 24},
            {"type": "close_terminal", "n": 1},
            {"type": "rename_terminal", "n": 1, "name": "x"},
        ):
            assert ada.refusal(message) == "not_connected", message
        with _in(client, session.invite_id, "Late") as late:
            assert late.welcome["terminals"] == []

        _connect(client, session, ada)
        n = ada.open()
        ada.type(n, "echo ag''ain\n")
        wim.until(n, "again\r\n")


async def test_closing_a_terminal_and_a_program_that_ends_are_told_apart(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        one, two = ada.open(), ada.open()
        ada.send({"type": "close_terminal", "n": one})
        ada.send({"type": "close_terminal", "n": one})
        assert ada.next("terminal_closed") == {
            "type": "terminal_closed",
            "n": 1,
            "reason": "closed",
        }
        ada.type(two, "exit\n")
        assert ada.next("terminal_closed") == {
            "type": "terminal_closed",
            "n": 2,
            "reason": "exited",
        }
        assert ada.open() == 1


async def test_whoever_is_removed_or_has_left_is_sent_nothing_more(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ada = stack.enter_context(_in(client, session.invite_id, headers=ADA))
        _connect(client, session, ada)
        n = ada.open()
        with _in(client, session.invite_id, "Gus") as gus:
            ada.send({"type": "remove", "participant_id": gus.id})
            assert gus.closed_with() == 4412
            ada.type(n, "echo sec''ret\n")
            ada.until(n, "secret\r\n")
        with _in(client, session.invite_id, "Wim"):
            pass
        ada.settled()

        def clients() -> int:
            manager = playground_of(client)._terminals.manager  # type: ignore[union-attr]  # noqa: SLF001
            return len(manager._clients)  # noqa: SLF001

        deadline = time.monotonic() + 5
        while on_app_loop(client, clients) != 1:
            assert time.monotonic() < deadline
        assert b"secret" not in b"".join(data for _, _, data in gus.frames)


# --- FR-21: the record ----------------------------------------------------------------------------


async def test_ac21_opening_and_closing_is_recorded_with_who_did_it_and_nothing_typed(
    client: TestClient, session: repo.PlaygroundSession, conn: asyncpg.Connection
) -> None:
    with (
        _in(client, session.invite_id, headers=ADA) as ada,
        _in(client, session.invite_id, "Gus") as gus,
    ):
        _connect(client, session, ada)
        _allow(ada, gus)
        one = gus.open()
        two = ada.open()
        gus.send({"type": "close_terminal", "n": two})
        ada.next("terminal_closed")
        ada.send({"type": "rename_terminal", "n": one, "name": "typed-marker"})
        gus.type(one, "echo typed-marker\n")
        ada.until(one, "typed-marker\r\n")
        gus.type(one, "exit\n")
        ada.next("terminal_closed")
        ada.open()
        _post(client, session, "disconnect")
    assert await _events(conn, 9) == [
        ("connected", "Ada", "ada-sub", {}),
        ("typing_allowed", "Ada", "ada-sub", {"participant": "Gus"}),
        ("terminal_opened", "Gus", None, {"terminal": 1}),
        ("terminal_opened", "Ada", "ada-sub", {"terminal": 2}),
        ("terminal_closed", "Gus", None, {"terminal": 2, "reason": "closed"}),
        ("terminal_closed", "System", None, {"terminal": 1, "reason": "exited"}),
        ("terminal_opened", "Ada", "ada-sub", {"terminal": 1}),
        ("terminal_closed", "Ada", "ada-sub", {"terminal": 1, "reason": "disconnected"}),
        ("disconnected", "Ada", "ada-sub", {}),
    ]


async def test_what_cannot_be_recorded_now_is_recorded_later(
    client: TestClient, session: repo.PlaygroundSession, conn: asyncpg.Connection
) -> None:
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        await conn.execute(
            "alter table playground_event add constraint refuse_all check (false) not valid"
        )
        try:
            n = ada.open()
        finally:
            await conn.execute("alter table playground_event drop constraint refuse_all")
        ada.send({"type": "close_terminal", "n": n})
        ada.next("terminal_closed")
        events = await _events(conn, 3)
    assert [kind for kind, *_ in events] == ["connected", "terminal_opened", "terminal_closed"]


# --- FR-17, FR-20: samples and the link -----------------------------------------------------------


async def test_the_samples_are_there_after_every_link_up_and_a_lost_link_closes_the_terminals(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_module, "RETRY_SECONDS", (0.3,))

    async def there() -> bool:
        return await _has(machine, "test -f ~/samples/web-app/Dockerfile")

    assert not await there()
    with _in(client, session.invite_id, headers=ADA) as ada:
        _connect(client, session, ada)
        await _eventually(there)
        n = ada.open()
        await machine.run("rm -rf ~/samples", 10)
        with pytest.raises(MachineDown):
            # sshd's process of this link
            on_app_loop(client, playground_of(client).machine.run, "kill -KILL $PPID; sleep 20", 10)
        assert ada.next("terminal_closed")["reason"] == "link_lost"
        ada.next("machine", machine="up", connected=True)
        await _eventually(there)
        assert ada.open() == n


async def test_the_connection_stands_when_the_samples_cannot_be_put_there(
    client: TestClient,
    session: repo.PlaygroundSession,
    machine: Machine,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    await machine.run('chmod a-w "$HOME"', 10)
    try:
        with _in(client, session.invite_id, headers=ADA) as ada:
            _connect(client, session, ada)

            async def failed() -> bool:
                return "playground: the samples" in caplog.text

            await _eventually(failed)
            n = ada.open()
            ada.type(n, "ls ~/samples || echo no sam''ples\n")
            ada.until(n, "no samples\r\n")
            assert playground_of(client).machine_status == "up"
    finally:
        await machine.run('chmod u+w "$HOME"', 10)
