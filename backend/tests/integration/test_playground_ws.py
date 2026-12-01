"""Spec 023 task 20: the playground socket `/api/playground/sessions/{invite}/ws` and the
chat routes (plan.md "Contracts"). FR-2, FR-4, FR-24; AC-2, AC-4 (retired link), AC-5 (part).

A real database and the real app, nothing mocked. Sign-in goes through the test Keycloak
once; the other signed-in tests carry a session cookie signed with the app's own key.
"""

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import asyncpg
import itsdangerous
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.main as app_main
from app import clock
from app import db as app_db
from app.chat.rules import MAX_CHAT_CHARS
from app.config import Settings
from app.main import create_app
from app.playground import repo, socket
from app.playground.service import Playground
from tests.fakes.fake_giphy import CAT_IDS, GONE_ID, R_RATED_ID, FakeGiphy
from tests.integration.keycloak_fixtures import (  # noqa: F401  (pytest fixtures)
    Keycloak,
    cookie_header,
    keycloak,
    login_as,
    signed_in_jar,
)

COOKIE_KEY = "test-session-cookie-key"  # noqa: S105  (placeholder, not a real secret)
SESSIONS = "/api/playground/sessions"
EVIL = {"origin": "https://evil.example"}


def _settings(
    database_url: str, *, kc: Keycloak | None = None, giphy_url: str = "http://unused", **more: Any
) -> Settings:
    return Settings(
        oidc_issuer=kc.issuer if kc else "http://unused",
        oidc_client_id=kc.client_id if kc else "unused",
        oidc_client_secret=kc.client_secret if kc else "unused",
        session_cookie_key=COOKIE_KEY,
        database_url=database_url,
        runner_url="http://unused",
        giphy_api_key="test-giphy-key",
        giphy_base_url=giphy_url,
        **more,
    )


@pytest.fixture(autouse=True)
def unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOST", "PORT", "USER", "KEY", "HOST_KEY"):
        monkeypatch.delenv(f"PLAYGROUND_SSH_{name}", raising=False)


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def client(
    database_url: str, conn: asyncpg.Connection, fake_giphy: FakeGiphy
) -> AsyncIterator[TestClient]:
    settings = _settings(database_url, giphy_url=fake_giphy.base_url)
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.fixture
async def kc_client(
    keycloak: Keycloak,  # noqa: F811
    database_url: str,
    conn: asyncpg.Connection,
) -> AsyncIterator[TestClient]:
    with TestClient(create_app(_settings(database_url, kc=keycloak))) as test_client:
        yield test_client


@pytest.fixture
async def session(conn: asyncpg.Connection) -> repo.PlaygroundSession:
    return await repo.create_session(conn, "admin-sub", "Ada")


def _playground(client: TestClient) -> Playground:
    app = client.app
    assert isinstance(app, FastAPI)
    playground: Playground = app.state.playground
    return playground


def _role(client: TestClient, session_id: uuid.UUID, participant_id: str | uuid.UUID) -> str:
    """Asked on the app's own event loop: an ended sign-in is announced to everyone."""
    assert client.portal is not None
    pid = uuid.UUID(str(participant_id))
    return client.portal.call(_playground(client).role, session_id, pid)


def _signed_in(
    sub: str, *roles: str, name: str | None = None, lasting: float = 3600
) -> dict[str, str]:
    """The cookie the app sets after sign-in (`auth.oidc.session_claims`)."""
    claims = {
        "sub": sub,
        "name": name or sub,
        "roles": list(roles),
        "exp": int(time.time() + lasting),
    }
    data = base64.b64encode(json.dumps(claims).encode())
    cookie = itsdangerous.TimestampSigner(COOKIE_KEY).sign(data).decode()
    return {"cookie": f"collab_session={cookie}"}


ADMIN = ("admin-sub", "admin")


def _url(invite: str, name: str | None = None, rejoin: str | None = None) -> str:
    query = []
    if name is not None:
        query.append(f"name={quote(name)}")
    if rejoin is not None:
        query.append(f"rejoin={quote(rejoin)}")
    return f"{SESSIONS}/{invite}/ws" + (f"?{'&'.join(query)}" if query else "")


class _Socket:
    def __init__(self, ws: Any) -> None:
        self.ws = ws

    def json(self) -> dict:
        frame: dict = self.ws.receive_json()
        return frame

    def next(self) -> dict:
        """The next frame that isn't presence."""
        while True:
            frame = self.json()
            if frame["type"] != "presence":
                return frame

    def send(self, message: dict) -> None:
        self.ws.send_json(message)

    def presence_of(self, count: int) -> list[dict]:
        while True:
            frame = self.json()
            assert frame["type"] == "presence", frame
            if len(frame["participants"]) == count:
                participants: list[dict] = frame["participants"]
                return participants

    def closed_with(self) -> int:
        with pytest.raises(WebSocketDisconnect) as info:
            while True:
                self.json()
        return info.value.code


@contextmanager
def _joined(
    client: TestClient,
    invite: str,
    name: str | None = None,
    *,
    rejoin: str | None = None,
    headers: dict[str, str] | None = None,
) -> Iterator[tuple[_Socket, dict]]:
    with client.websocket_connect(_url(invite, name, rejoin), headers=headers or {}) as ws:
        sock = _Socket(ws)
        welcome = sock.json()
        assert welcome["type"] == "welcome", welcome
        yield sock, welcome


def _refused(
    client: TestClient,
    invite: str,
    name: str | None = None,
    *,
    rejoin: str | None = None,
    headers: dict[str, str] | None = None,
) -> int:
    with client.websocket_connect(_url(invite, name, rejoin), headers=headers or {}) as ws:
        return _Socket(ws).closed_with()


async def _participants(conn: asyncpg.Connection) -> int:
    count: int = await conn.fetchval("select count(*) from playground_participant")
    return count


# --- AC-2: joining, the cap, roles --------------------------------------------------------------


async def test_ac2_a_guest_is_a_watcher_and_is_welcomed(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _joined(client, session.invite_id, " Ben ") as (ben, welcome):
        you = welcome["you"]
        assert welcome == {
            "type": "welcome",
            "you": {
                "participant_id": you["participant_id"],
                "rejoin_token": you["rejoin_token"],
                "name": "Ben",
                "role": "watcher",
            },
            "host": {"name": "Ada"},
            "participants": [
                {
                    "id": you["participant_id"],
                    "name": "Ben",
                    "color": 0,
                    "signed_in": False,
                    "role": "watcher",
                }
            ],
            "connected": False,
            "machine": "down",
            "terminals": [],
            "pages": [],
            "ports": [],
            "chat": [],
            "invite_id": session.invite_id,
        }
        assert len(you["rejoin_token"]) >= 32
        assert ben.presence_of(1) == welcome["participants"]


async def test_ac2_fifth_is_a_watcher_and_the_sixth_is_refused_as_full(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        for i in range(4):
            stack.enter_context(_joined(client, session.invite_id, f"P{i}"))
        fifth, welcome = stack.enter_context(_joined(client, session.invite_id, "Fifth"))
        assert welcome["you"]["role"] == "watcher"
        assert [p["color"] for p in welcome["participants"]] == [0, 1, 2, 3, 4]
        assert {p["role"] for p in fifth.presence_of(5)} == {"watcher"}

        assert _refused(client, session.invite_id, "Sixth") == 4403
        # An admin takes a seat like anyone else.
        assert _refused(client, session.invite_id, headers=_signed_in(*ADMIN)) == 4403
        assert await _participants(conn) == 5

        # Reconnecting needs no seat.
        token = welcome["you"]["rejoin_token"]
        stack.enter_context(_joined(client, session.invite_id, "Fifth", rejoin=token))
        assert fifth.closed_with() == 4409


async def test_ac2_an_admin_signed_in_through_keycloak_is_admin_and_others_are_not(
    kc_client: TestClient,
    session: repo.PlaygroundSession,
    signed_in_jar,  # noqa: F811
) -> None:
    admin = cookie_header(signed_in_jar(kc_client, "admin1"))
    editor = cookie_header(signed_in_jar(kc_client, "editor1"))
    with ExitStack() as stack:
        _, a = stack.enter_context(_joined(kc_client, session.invite_id, headers=admin))
        _, e = stack.enter_context(_joined(kc_client, session.invite_id, headers=editor))
        assert (a["you"]["name"], a["you"]["role"]) == ("admin1", "admin")
        assert (e["you"]["name"], e["you"]["role"]) == ("editor1", "watcher")
        assert [(p["role"], p["signed_in"]) for p in e["participants"]] == [
            ("admin", True),
            ("watcher", True),
        ]


async def test_a_guest_gets_no_role_by_name_by_query_or_by_message(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        admin, _ = stack.enter_context(
            _joined(client, session.invite_id, headers=_signed_in(*ADMIN, name="Ada"))
        )
        url = _url(session.invite_id, "Ada") + "&role=admin&sub=admin-sub"
        ws = stack.enter_context(client.websocket_connect(url))
        guest = _Socket(ws)
        welcome = guest.json()
        assert (welcome["you"]["name"], welcome["you"]["role"]) == ("Ada", "watcher")
        me = welcome["you"]["participant_id"]

        for message in (
            {"type": "role", "participant_id": me, "role": "admin"},
            {"type": "allow", "participant_id": me},
            {"type": "welcome", "you": {"role": "admin"}},
            {"type": "presence", "participants": []},
            {"type": "open_terminal", "role": "admin"},
        ):
            guest.send(message)
            assert guest.next() == {"type": "error", "code": "forbidden"}, message
        # Nothing of it reached the admin, and the guest is still a watcher.
        guest.send({"type": "chat_send", "client_id": "s", "text": "hi", "role": "admin"})
        assert admin.next()["type"] == "chat_message"
        assert _role(client, session.id, me) == "watcher"


async def test_the_admin_role_ends_with_the_sign_in(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    """Task 28: "ends admin rights on the next check, as elsewhere in the app"."""
    with ExitStack() as stack:
        ana, _ = stack.enter_context(_joined(client, session.invite_id, "Ana"))
        ada, welcome = stack.enter_context(
            _joined(client, session.invite_id, headers=_signed_in(*ADMIN, lasting=600))
        )
        me = uuid.UUID(welcome["you"]["participant_id"])
        ana.presence_of(2)
        with clock.frozen(clock.now() + timedelta(seconds=601)):
            assert _role(client, session.id, me) == "watcher"
            ada.send({"type": "chat_send", "client_id": "s", "text": "hi"})
            assert {p["role"] for p in ana.presence_of(2)} == {"watcher"}
            assert ana.next()["type"] == "chat_message"
            # The cookie is no longer a sign-in either.
            assert _refused(client, session.invite_id, headers=_signed_in(*ADMIN, lasting=600)) == (
                4422
            )


async def test_access_is_told_when_admins_come_and_go(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    playground = _playground(client)
    with ExitStack() as stack:
        ben, welcome = stack.enter_context(_joined(client, session.invite_id, "Ben"))
        ben_id = uuid.UUID(welcome["you"]["participant_id"])
        with _joined(client, session.invite_id, headers=_signed_in(*ADMIN)):
            ben.presence_of(2)
            playground.live(session.id).access.allow(str(ben_id))
            later = clock.now() + timedelta(minutes=11)
            with clock.frozen(later):  # while an admin is here nothing lapses (FR-7)
                assert _role(client, session.id, ben_id) == "typist"
        assert [p["role"] for p in ben.presence_of(1)] == ["typist"]
        with clock.frozen(later + timedelta(minutes=11)):
            assert _role(client, session.id, ben_id) == "watcher"


async def test_an_admins_token_without_the_sign_in_gives_no_admin_role(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        first, admin = stack.enter_context(
            _joined(client, session.invite_id, headers=_signed_in(*ADMIN))
        )
        token = admin["you"]["rejoin_token"]
        _, welcome = stack.enter_context(_joined(client, session.invite_id, rejoin=token))
        assert first.closed_with() == 4409
        assert welcome["you"]["participant_id"] == admin["you"]["participant_id"]
        assert welcome["you"]["role"] == "watcher"


async def test_a_permission_stays_while_its_holder_reconnects(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    playground = _playground(client)
    with _joined(client, session.invite_id, "Ben") as (_, welcome):
        you = welcome["you"]
        playground.live(session.id).access.allow(you["participant_id"])
    with _joined(client, session.invite_id, "Ben", rejoin=you["rejoin_token"]) as (_, again):
        assert again["you"]["role"] == "typist"


async def test_a_permission_counts_in_its_session_only(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    other = await repo.create_session(conn, "admin-sub", "Ada")
    account = _signed_in("ben-sub")
    with ExitStack() as stack:
        _, here = stack.enter_context(_joined(client, session.invite_id, headers=account))
        _playground(client).live(session.id).access.allow(here["you"]["participant_id"])
        _, there = stack.enter_context(_joined(client, other.invite_id, headers=account))
        assert there["you"]["role"] == "watcher"


# --- joining again ------------------------------------------------------------------------------


async def test_a_token_rejoins_as_the_same_participant_and_replaces_the_older_socket(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ana, _ = stack.enter_context(_joined(client, session.invite_id, "Ana"))
        old, first = stack.enter_context(_joined(client, session.invite_id, "Ben"))
        ana.presence_of(2)
        token = first["you"]["rejoin_token"]
        new, second = stack.enter_context(
            _joined(client, session.invite_id, "Someone else", rejoin=token)
        )
        assert second["you"] == first["you"]
        assert second["participants"] == first["participants"]
        assert old.closed_with() == 4409
        new.presence_of(2)
        # What the replaced socket still sends is not acted on.
        old.send({"type": "chat_send", "client_id": "old", "text": "late"})
        new.send({"type": "chat_send", "client_id": "new", "text": "hi"})
        assert ana.next()["client_id"] == "new"
    assert await _participants(conn) == 2


async def test_an_account_is_one_participant_and_its_token_rotates(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    headers = _signed_in("ben-sub", name="Ben")
    with ExitStack() as stack:
        laptop, first = stack.enter_context(_joined(client, session.invite_id, headers=headers))
        _, second = stack.enter_context(
            _joined(client, session.invite_id, "admin", headers=headers)
        )
        assert second["you"]["participant_id"] == first["you"]["participant_id"]
        assert second["you"]["name"] == "Ben"
        assert second["you"]["rejoin_token"] != first["you"]["rejoin_token"]
        assert laptop.closed_with() == 4409
    assert await _participants(conn) == 1


async def test_a_colour_taken_meanwhile_is_replaced_by_a_free_one(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _joined(client, session.invite_id, "Ana") as (_, first):
        token = first["you"]["rejoin_token"]
    with ExitStack() as stack:
        stack.enter_context(_joined(client, session.invite_id, "Ben"))
        _, again = stack.enter_context(_joined(client, session.invite_id, "Ana", rejoin=token))
        assert [(p["name"], p["color"]) for p in again["participants"]] == [("Ben", 0), ("Ana", 1)]


async def test_leaving_tells_the_others_and_frees_the_seat(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    assert _playground(client).present_count(session.id) == 0
    with _joined(client, session.invite_id, "Ana") as (ana, _):
        with _joined(client, session.invite_id, "Ben"):
            ana.presence_of(2)
            assert _playground(client).present_count(session.id) == 2
        assert [p["name"] for p in ana.presence_of(1)] == ["Ana"]
        assert _playground(client).present_count(session.id) == 1


async def test_a_long_account_name_is_cut_to_what_fits(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    headers = _signed_in("long-sub", name="n" * 60)
    with _joined(client, session.invite_id, headers=headers) as (_, welcome):
        assert welcome["you"]["name"] == "n" * 30


# --- close codes, retired links (AC-4) ----------------------------------------------------------


async def test_close_codes(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    assert _refused(client, "unknown", "Ben") == 4404
    for bad in (None, "  ", "x" * 31, "a\x00b"):
        assert _refused(client, session.invite_id, bad) == 4422
    assert await _participants(conn) == 0

    await conn.execute("update playground_session set stale_at = now() where id = $1", session.id)
    assert _refused(client, session.invite_id, "Ben") == 4410
    assert _refused(client, session.invite_id, headers=_signed_in(*ADMIN)) == 4410

    await conn.execute(
        """insert into deleted_session (kind, invite_id, deleted_by)
           values ('playground', 'gone', 'admin')"""
    )
    assert _refused(client, "gone", "Ben") == 4411


async def test_ac4_a_retired_link_refuses_newcomers_and_admits_present_participants(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    ben = _signed_in("ben-sub", name="Ben")
    old = session.invite_id
    with ExitStack() as stack:
        ana, first = stack.enter_context(_joined(client, old, "Ana"))
        _, bens = stack.enter_context(_joined(client, old, headers=ben))
        new = await repo.replace_invite(conn, session.id)

        # Newcomers, signed in or not, admin or not.
        assert _refused(client, old, "Cem") == 4404
        assert _refused(client, old, "Ana", rejoin="wrong") == 4404
        assert _refused(client, old, headers=_signed_in("dora-sub")) == 4404
        assert _refused(client, old, headers=_signed_in(*ADMIN)) == 4404
        assert await _participants(conn) == 2

        # Those who were in: by token and by account.
        token = first["you"]["rejoin_token"]
        _, again = stack.enter_context(_joined(client, old, "Ana", rejoin=token))
        assert again["you"]["participant_id"] == first["you"]["participant_id"]
        assert again["invite_id"] == new
        _, again = stack.enter_context(_joined(client, old, headers=ben))
        assert again["you"]["participant_id"] == bens["you"]["participant_id"]

        stack.enter_context(_joined(client, new, "Cem"))


async def test_ac4_once_removed_the_retired_link_is_closed_too(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    ben = _signed_in("ben-sub", name="Ben")
    with _joined(client, session.invite_id, "Ana") as (_, first):
        ana = first["you"]
    with _joined(client, session.invite_id, headers=ben) as (_, second):
        pass
    for you in (ana, second["you"]):
        await repo.remove_participant(conn, session.id, uuid.UUID(you["participant_id"]))
    new = await repo.replace_invite(conn, session.id)

    assert _refused(client, session.invite_id, "Ana", rejoin=ana["rejoin_token"]) == 4404
    assert _refused(client, session.invite_id, headers=ben) == 4404
    # The current link takes them as anyone else: the guest as a new participant.
    with _joined(client, new, "Ana", rejoin=ana["rejoin_token"]) as (_, again):
        assert again["you"]["participant_id"] != ana["participant_id"]
    with _joined(client, new, headers=ben) as (_, again):
        assert again["you"]["role"] == "watcher"


async def test_a_token_of_another_session_is_nothing(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    other = await repo.create_session(conn, "admin-sub", "Ada")
    with _joined(client, other.invite_id, "Ana") as (_, welcome):
        token = welcome["you"]["rejoin_token"]
    assert _refused(client, session.invite_id, rejoin=token) == 4422
    await repo.replace_invite(conn, session.id)
    assert _refused(client, session.invite_id, "Ana", rejoin=token) == 4404


async def test_joins_at_the_same_moment_share_the_seats(
    database_url: str, client: TestClient, session: repo.PlaygroundSession
) -> None:
    """Seven joins overlap on the server; five get in."""
    playground = _playground(client)
    portal = client.portal
    assert portal is not None

    async def join(i: int) -> str:
        async with asyncio.timeout(10):
            async with client.app.state.pool.acquire() as c:  # type: ignore[attr-defined]
                try:
                    await playground.join(
                        c, session.invite_id, _Dead(), account=None, name=f"P{i}", rejoin=""
                    )
                except Exception as refused:
                    return getattr(refused, "code", repr(refused))
                return "in"

    async def all_of_them() -> list[str]:
        return await asyncio.gather(*(join(i) for i in range(7)))

    assert sorted(portal.call(all_of_them)) == ["full", "full", *["in"] * 5]


class _Dead:
    async def send_text(self, data: str) -> None: ...
    async def send_bytes(self, data: bytes) -> None: ...
    async def close(self, code: int = 1000) -> None: ...


# --- messages -----------------------------------------------------------------------------------


async def test_every_message_names_the_role_it_needs() -> None:
    assert {kind: message.needs for kind, message in socket.MESSAGES.items()} == {
        "chat_send": "watcher",
        "chat_send_gif": "watcher",
        "gif_search": "watcher",
        "open_terminal": "typist",
        "close_terminal": "typist",
        "rename_terminal": "typist",
        "input": "typist",
        "resize": "typist",
        "open_page": "typist",
        "page_path": "typist",
        "close_page": "typist",
        "allow": "admin",
        "withdraw": "admin",
        "remove": "admin",
    }


async def test_the_gate_stands_before_every_handler(
    client: TestClient, session: repo.PlaygroundSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What tasks 28, 32 and 34 add is refused by role without a check of its own."""
    acted: list[tuple[str, str]] = []

    async def act(ctx: socket.Context, payload: dict) -> None:
        acted.append((payload["type"], str(ctx.connection.participant_id)))
        ctx.send({"type": "done"})

    monkeypatch.setitem(socket.MESSAGES, "x_typist", socket.Message("typist", act))
    monkeypatch.setitem(socket.MESSAGES, "x_admin", socket.Message("admin", act))
    with ExitStack() as stack:
        ada, a = stack.enter_context(_joined(client, session.invite_id, headers=_signed_in(*ADMIN)))
        ben, b = stack.enter_context(_joined(client, session.invite_id, "Ben"))
        ada_id, ben_id = a["you"]["participant_id"], b["you"]["participant_id"]
        access = _playground(client).live(session.id).access

        def outcomes(who: _Socket) -> list[str]:
            result = []
            for kind in ("x_typist", "x_admin"):
                who.send({"type": kind})
                frame = who.next()
                result.append(frame.get("code") or frame["type"])
            return result

        assert outcomes(ben) == ["forbidden", "forbidden"]
        assert acted == []
        access.allow(ben_id)
        assert outcomes(ben) == ["done", "forbidden"]
        access.withdraw(ben_id)
        assert outcomes(ben) == ["forbidden", "forbidden"]
        assert outcomes(ada) == ["done", "done"]
        assert acted == [("x_typist", ben_id), ("x_typist", ada_id), ("x_admin", ada_id)]


async def test_malformed_and_oversized_messages_are_invalid_and_the_socket_stays(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    invalid = {"type": "error", "code": "invalid"}
    with _joined(client, session.invite_id, "Ben") as (ben, _):
        for text in (
            "",
            "not json",
            "[]",
            "5",
            "{}",
            '{"type": 5}',
            '{"type": ["chat_send"]}',
            "[" * 100_000,
            json.dumps({"type": "chat_send", "client_id": "c", "text": "x" * 600_000}),
        ):
            ben.ws.send_text(text)
            assert ben.next() == invalid, text[:40]
        ben.ws.send_bytes(b"\x00\x01ls\n")
        assert ben.next() == invalid
        for message in (
            {"type": "chat_send", "client_id": 5, "text": "hi"},
            {"type": "chat_send", "client_id": "c", "text": "a\x00b"},
            {"type": "chat_send", "client_id": "c", "text": "\ud800"},
            {"type": "chat_send_gif", "client_id": "c", "gif_id": None},
            {"type": "gif_search", "request_id": "r", "q": 3},
        ):
            ben.ws.send_text(json.dumps(message))
            assert ben.next() == invalid, message
        ben.send({"type": "chat_send", "client_id": "ok", "text": "fine"})
        assert ben.next()["client_id"] == "ok"
    assert await conn.fetchval("select count(*) from playground_chat_message") == 1


async def test_a_dead_client_does_not_stop_the_others(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    """Sending goes through each client's own queue, so a broadcast waits for nobody."""
    live = _playground(client).live(session.id)
    with ExitStack() as stack:
        ana, _ = stack.enter_context(_joined(client, session.invite_id, "Ana"))
        _, b = stack.enter_context(_joined(client, session.invite_id, "Ben"))
        ana.presence_of(2)
        ben = live.connections[uuid.UUID(b["you"]["participant_id"])]
        stuck = asyncio.Event()

        async def never(_: str) -> None:
            await stuck.wait()

        ben.websocket.send_text = never  # type: ignore[attr-defined]
        for i in range(3):
            ana.send({"type": "chat_send", "client_id": str(i), "text": "hi"})
            assert ana.next()["client_id"] == str(i)


# --- chat (FR-24) -------------------------------------------------------------------------------


async def test_chat_reaches_everyone_persists_and_reloads(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    await conn.execute("update playground_session set last_active_at = now() - interval '9 days'")
    with ExitStack() as stack:
        ana, a = stack.enter_context(_joined(client, session.invite_id, "Ana"))
        ben, _ = stack.enter_context(
            _joined(client, session.invite_id, headers=_signed_in("ben-sub", name="Ben"))
        )
        ana.send({"type": "chat_send", "client_id": "c1", "text": " hi "})
        frame = ana.next()
        assert ben.next() == frame
        message = frame["message"]
        assert frame == {"type": "chat_message", "message": message, "client_id": "c1"}
        assert message == {
            "id": message["id"],
            "sender_name": "Ana",
            "sent_at": message["sent_at"],
            "kind": "text",
            "participant_id": a["you"]["participant_id"],
            "signed_in": False,
            "text": " hi ",
        }
        _, late = stack.enter_context(_joined(client, session.invite_id, "Cem"))
        assert late["chat"] == [message]

    active = await conn.fetchval("select last_active_at from playground_session")
    assert clock.now() - active < timedelta(minutes=1)
    assert client.get(f"{SESSIONS}/{session.invite_id}/chat").json() == {
        "messages": [message],
        "read_only": False,
    }
    # A new process reads it from the database.
    with TestClient(create_app(client.app.state.settings)) as restarted:  # type: ignore[attr-defined]
        with _joined(restarted, session.invite_id, "Dora") as (_, welcome):
            assert welcome["chat"] == [message]


async def test_chat_refusals_go_to_the_sender_only(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ana, _ = stack.enter_context(_joined(client, session.invite_id, "Ana"))
        ben, _ = stack.enter_context(_joined(client, session.invite_id, "Ben"))
        ben.send({"type": "chat_send", "client_id": "e", "text": "  "})
        assert ben.next() == {"type": "error", "code": "chat_empty", "client_id": "e"}
        ben.send({"type": "chat_send", "client_id": "l", "text": "x" * (MAX_CHAT_CHARS + 1)})
        assert ben.next() == {
            "type": "error",
            "code": "chat_too_long",
            "client_id": "l",
            "limit": MAX_CHAT_CHARS,
        }
        ben.send({"type": "chat_send", "client_id": "s", "text": "sentinel"})
        assert ana.next()["client_id"] == "s"
        assert ben.next()["client_id"] == "s"

        await conn.execute("update playground_session set stale_at = now()")
        ben.send({"type": "chat_send", "client_id": "t", "text": "hi"})
        assert ben.next() == {"type": "error", "code": "session_stale", "client_id": "t"}
        ben.send({"type": "chat_send_gif", "client_id": "g", "gif_id": "cat-1"})
        assert ben.next() == {"type": "error", "code": "session_stale", "client_id": "g"}
    assert await conn.fetchval("select count(*) from playground_chat_message") == 1


async def test_gifs_are_searched_for_the_sender_and_posted_to_everyone(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with ExitStack() as stack:
        ana, _ = stack.enter_context(_joined(client, session.invite_id, "Ana"))
        ben, _ = stack.enter_context(_joined(client, session.invite_id, "Ben"))
        ben.send({"type": "gif_search", "request_id": "r1", "q": "cat"})
        found = ben.next()
        assert (found["type"], found["request_id"]) == ("gif_results", "r1")
        assert {r["id"] for r in found["results"]} == set(CAT_IDS) - {R_RATED_ID}
        ben.send({"type": "chat_send_gif", "client_id": "bad", "gif_id": GONE_ID})
        assert ben.next()["client_id"] == "bad"

        ben.send({"type": "chat_send_gif", "client_id": "g", "gif_id": "cat-1"})
        posted = ana.next()  # nothing of the search or the refusal came before it
        assert posted == ben.next()
        assert posted["message"]["gif"]["id"] == "cat-1"
    assert client.get(f"{SESSIONS}/{session.invite_id}/chat").json()["messages"] == [
        posted["message"]
    ]


async def test_the_chat_is_read_only_once_stale_and_unknown_is_404(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    assert client.get(f"{SESSIONS}/nope/chat").status_code == 404
    await conn.execute("update playground_session set stale_at = now()")
    assert client.get(f"{SESSIONS}/{session.invite_id}/chat").json() == {
        "messages": [],
        "read_only": True,
    }


async def test_ac4_a_retired_link_shows_the_chat_to_participants_and_admins_only(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    ben = _signed_in("ben-sub")
    with _joined(client, session.invite_id, "Ana") as (_, welcome):
        token = {"X-Rejoin-Token": welcome["you"]["rejoin_token"]}
    with _joined(client, session.invite_id, headers=ben):
        pass
    await repo.replace_invite(conn, session.id)
    path = f"{SESSIONS}/{session.invite_id}/chat"
    for headers, status in (
        ({}, 404),
        ({"X-Rejoin-Token": "wrong"}, 404),
        (_signed_in("cem-sub"), 404),
        (token, 200),
        (ben, 200),
        (_signed_in(*ADMIN), 200),
    ):
        assert client.get(path, headers=headers).status_code == status, headers


async def test_only_an_admin_removes_a_message_and_everyone_is_told(
    client: TestClient, session: repo.PlaygroundSession
) -> None:
    with _joined(client, session.invite_id, "Ana") as (ana, _):
        ana.send({"type": "chat_send", "client_id": "c", "text": "oops"})
        message_id = ana.next()["message"]["id"]
        path = f"{SESSIONS}/{session.invite_id}/chat/{message_id}"

        assert client.delete(path).status_code == 403
        assert client.delete(path, headers=_signed_in("ben-sub", "editor")).status_code == 403
        assert client.delete(path, headers=_signed_in(*ADMIN)).status_code == 204
        assert ana.next() == {"type": "chat_removed", "id": message_id}
        assert client.delete(path, headers=_signed_in(*ADMIN)).status_code == 404
    assert client.get(f"{SESSIONS}/{session.invite_id}/chat").json()["messages"] == []
    unknown = f"{SESSIONS}/nope/chat/1"
    assert client.delete(unknown, headers=_signed_in(*ADMIN)).status_code == 404


async def test_shutdown_waits_for_gif_calls(
    database_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    drained: list[str] = []

    async def drain() -> None:
        drained.append("drained")

    monkeypatch.setattr(app_main, "drain_playground_gif_tasks", drain)
    with TestClient(create_app(_settings(database_url))):
        assert drained == []
    assert drained == ["drained"]


# --- cross-site requests (AC-5) -----------------------------------------------------------------


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://testserver:81"])
async def test_ac5_another_origin_cannot_open_the_socket(
    client: TestClient,
    conn: asyncpg.Connection,
    session: repo.PlaygroundSession,
    origin: str,
) -> None:
    headers = {**_signed_in(*ADMIN), "origin": origin}
    with pytest.raises(WebSocketDisconnect):  # before it is accepted
        with client.websocket_connect(_url(session.invite_id), headers=headers):
            pass
    assert await _participants(conn) == 0


async def test_ac5_the_apps_own_origin_opens_the_socket(
    client: TestClient, database_url: str, session: repo.PlaygroundSession
) -> None:
    with _joined(client, session.invite_id, "Ben", headers={"origin": "http://testserver"}):
        pass
    settings = _settings(
        database_url, public_base_url="https://hub.example/collab", base_path="/collab"
    )
    with TestClient(create_app(settings)) as hub:
        with _joined(hub, session.invite_id, "Ben", headers={"origin": "https://hub.example"}):
            pass
        with pytest.raises(WebSocketDisconnect):
            with hub.websocket_connect(
                _url(session.invite_id, "Ben"), headers={"origin": "http://testserver"}
            ):
                pass


async def test_ac5_state_changing_routes_refuse_another_origin(
    client: TestClient, conn: asyncpg.Connection, session: repo.PlaygroundSession
) -> None:
    with _joined(client, session.invite_id, "Ana") as (ana, _):
        ana.send({"type": "chat_send", "client_id": "c", "text": "stay"})
        message_id = ana.next()["message"]["id"]
    admin = _signed_in(*ADMIN)
    chat = f"{SESSIONS}/{session.invite_id}/chat"
    for origin in (EVIL, {"origin": "null"}, {"sec-fetch-site": "cross-site"}):
        for method, path in (("POST", SESSIONS), ("DELETE", f"{chat}/{message_id}")):
            response = client.request(method, path, headers={**admin, **origin})
            assert (response.status_code, response.json()) == (403, {"code": "cross_site"})
        # Reading changes nothing, and no other site can read the answer.
        assert client.get(chat, headers={**admin, **origin}).status_code == 200
    assert len(client.get(chat).json()["messages"]) == 1
    assert len(await repo.list_sessions(conn)) == 1

    own = {**admin, "origin": "http://testserver"}
    assert client.post(SESSIONS, headers=own).status_code == 201
    assert client.delete(f"{chat}/{message_id}", headers=own).status_code == 204


def test_ac5_every_state_changing_playground_route_has_the_check(client: TestClient) -> None:
    """A route added later is covered without doing anything; `/view` (task 34) is exempt."""
    app = client.app
    assert isinstance(app, FastAPI)
    checked = 0
    for path, operations in app.openapi()["paths"].items():
        if not path.startswith("/api/playground/") or path.startswith("/api/playground/view/"):
            continue
        for method in operations:
            if method in ("get", "head", "options"):
                continue
            url = path.replace("{message_id}", "1").replace("{invite}", "x")
            response = client.request(method, url, headers={**_signed_in(*ADMIN), **EVIL})
            assert response.json() == {"code": "cross_site"}, (method, path)
            checked += 1
    assert checked >= 2
