"""Spec 023 task 13: playground session REST, create, read, list and status (plan.md
"Contracts — HTTP"). FR-1, FR-20, FR-21, FR-24.

AC-1 only an admin starts a session; AC-20 the app starts and works without a (complete)
playground configuration; AC-21 (part) `session_created`. Real Postgres; role tests use the
test Keycloak.
"""

import logging
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.config import Settings
from app.main import create_app
from app.playground import repo
from tests.integration.keycloak_fixtures import (  # noqa: F401  (pytest fixtures)
    Keycloak,
    keycloak,
    login_as,
)

COOKIE_KEY = "test-session-cookie-key"  # noqa: S105  (placeholder, not a real secret)
SESSIONS = "/api/playground/sessions"
SETTINGS = ("HOST", "PORT", "USER", "KEY", "HOST_KEY")
FORBIDDEN = {"error": "missing_role", "role": "admin"}


def _settings(database_url: str, kc: Keycloak | None = None) -> Settings:
    return Settings(
        oidc_issuer=kc.issuer if kc else "http://unused",
        oidc_client_id=kc.client_id if kc else "unused",
        oidc_client_secret=kc.client_secret if kc else "unused",
        session_cookie_key=COOKIE_KEY,
        database_url=database_url,
        runner_url="http://unused",
    )


@pytest.fixture(autouse=True)
def unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SETTINGS:
        monkeypatch.delenv(f"PLAYGROUND_SSH_{name}", raising=False)


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@pytest.fixture
async def client(database_url: str, conn: asyncpg.Connection) -> AsyncIterator[TestClient]:
    """Signed out; no Keycloak needed."""
    with TestClient(create_app(_settings(database_url))) as test_client:
        yield test_client


@pytest.fixture
async def kc_client(
    keycloak: Keycloak,  # noqa: F811
    database_url: str,
    conn: asyncpg.Connection,
) -> AsyncIterator[TestClient]:
    with TestClient(create_app(_settings(database_url, keycloak))) as test_client:
        yield test_client


async def _stored(conn: asyncpg.Connection) -> int:
    return await conn.fetchval(
        """select (select count(*) from playground_session)
                + (select count(*) from playground_invite)
                + (select count(*) from playground_event)"""
    )


# --- AC-1: who starts a session ---------------------------------------------------------------


async def test_ac1_an_admin_gets_a_session_with_an_invite_link(
    kc_client: TestClient,
    conn: asyncpg.Connection,
    login_as,  # noqa: F811
) -> None:
    login_as(kc_client, "admin1")
    created = kc_client.post(SESSIONS)

    assert created.status_code == 201
    assert set(created.json()) == {"invite_id"}
    invite = created.json()["invite_id"]
    lookup = await repo.get_session_by_invite(conn, invite)
    assert lookup is not None and not lookup.retired
    session = lookup.session
    me = kc_client.get("/api/me").json()
    assert session.host_name == me["name"]
    assert session.host_account_id

    # AC-21: who and when.
    (event,) = await repo.list_events(conn)
    assert (event.kind, event.session_id, event.detail) == ("session_created", session.id, {})
    assert (event.actor_name, event.actor_account_id) == (me["name"], session.host_account_id)
    assert event.at >= session.created_at

    state = kc_client.get(f"{SESSIONS}/{invite}")
    assert state.status_code == 200
    assert state.json() == {
        "title": "Docker playground",
        "host_name": me["name"],
        "stale": False,
        "can_reactivate": False,
        "connected": False,
    }
    listed = kc_client.get(SESSIONS)
    assert listed.status_code == 200
    assert listed.json() == [
        {
            "invite_id": invite,
            "title": "Docker playground",
            "host_name": me["name"],
            "last_active_at": session.last_active_at.isoformat().replace("+00:00", "Z"),
            "live": False,
            "participants": 0,
            "stale": False,
            "connected": False,
        }
    ]


@pytest.mark.parametrize("user", ["editor1", "plain1", "decoy1"])
async def test_ac1_other_accounts_are_refused_and_nothing_is_stored(
    kc_client: TestClient,
    conn: asyncpg.Connection,
    login_as,  # noqa: F811
    user: str,
) -> None:
    login_as(kc_client, user)
    await _refused_everywhere(kc_client, conn)


async def test_ac1_a_guest_is_refused_and_nothing_is_stored(
    client: TestClient, conn: asyncpg.Connection
) -> None:
    await _refused_everywhere(client, conn)


async def _refused_everywhere(client: TestClient, conn: asyncpg.Connection) -> None:
    for method, path in (
        ("POST", SESSIONS),
        ("GET", SESSIONS),
        ("GET", "/api/playground/status"),
    ):
        response = client.request(method, path)
        assert response.status_code == 403, (method, path)
        assert response.json() == FORBIDDEN
    assert await _stored(conn) == 0


async def test_a_session_whose_event_cannot_be_recorded_is_not_created(
    kc_client: TestClient,
    conn: asyncpg.Connection,
    login_as,  # noqa: F811
) -> None:
    login_as(kc_client, "admin1")
    await conn.execute(
        "alter table playground_event add constraint refuse_all check (false) not valid"
    )
    try:
        with pytest.raises(asyncpg.CheckViolationError):
            kc_client.post(SESSIONS)
    finally:
        await conn.execute("alter table playground_event drop constraint refuse_all")
    assert await _stored(conn) == 0


async def test_the_cookie_that_authorises_is_not_sent_by_other_sites(
    kc_client: TestClient,
) -> None:
    """The app's protection against cross-site requests (spec 001): a SameSite=Lax cookie."""
    response = kc_client.get("/api/auth/login", follow_redirects=False)
    assert "samesite=lax" in response.headers["set-cookie"].lower()


# --- reading ----------------------------------------------------------------------------------


def test_an_unknown_invite_is_404(client: TestClient) -> None:
    response = client.get(f"{SESSIONS}/nope")
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}


async def test_a_deleted_sessions_invites_are_410(
    client: TestClient, conn: asyncpg.Connection
) -> None:
    session = await repo.create_session(conn, "admin-sub", "Ada")
    await repo.replace_invite(conn, session.id)
    invites = await repo.list_invites(conn, session.id)
    # As deletion leaves it: rows purged, every invite tombstoned.
    for invite in invites:
        await conn.execute(
            """insert into deleted_session (kind, invite_id, deleted_by)
               values ('playground', $1, 'admin')""",
            invite,
        )
    await conn.execute("delete from playground_invite where session_id = $1", session.id)
    await conn.execute("delete from playground_session where id = $1", session.id)

    assert len(invites) == 2
    for invite in invites:
        response = client.get(f"{SESSIONS}/{invite}")
        assert response.status_code == 410
        assert response.json() == {"error": "session_deleted"}


async def test_a_retired_invite_still_answers_the_metadata_read_without_the_new_one(
    client: TestClient, conn: asyncpg.Connection
) -> None:
    session = await repo.create_session(conn, "admin-sub", "Ada")
    current = await repo.replace_invite(conn, session.id)

    retired = client.get(f"{SESSIONS}/{session.invite_id}")

    assert retired.status_code == 200
    assert retired.json() == {
        "title": "Docker playground",
        "host_name": "Ada",
        "stale": False,
        "can_reactivate": False,
        "connected": False,
    }
    assert retired.json() == client.get(f"{SESSIONS}/{current}").json()


async def test_only_an_admin_may_reactivate_a_stale_session(
    kc_client: TestClient,
    conn: asyncpg.Connection,
    login_as,  # noqa: F811
) -> None:
    session = await repo.create_session(conn, "admin-sub", "Ada")
    await conn.execute("update playground_session set stale_at = now() where id = $1", session.id)
    path = f"{SESSIONS}/{session.invite_id}"

    guest = kc_client.get(path).json()
    assert (guest["stale"], guest["can_reactivate"]) == (True, False)

    login_as(kc_client, "admin1")
    admin = kc_client.get(path).json()
    assert (admin["stale"], admin["can_reactivate"]) == (True, True)
    assert [row["stale"] for row in kc_client.get(SESSIONS).json()] == [True]


async def test_the_list_is_every_session_most_recent_first_with_its_current_invite(
    kc_client: TestClient,
    conn: asyncpg.Connection,
    login_as,  # noqa: F811
) -> None:
    older = await repo.create_session(conn, "someone-else", "Ben")
    newer = await repo.create_session(conn, "admin-sub", "Ada")
    current = await repo.replace_invite(conn, older.id)

    login_as(kc_client, "admin1")
    rows = kc_client.get(SESSIONS).json()

    assert [(r["invite_id"], r["host_name"]) for r in rows] == [
        (newer.invite_id, "Ada"),
        (current, "Ben"),
    ]


# --- AC-20: not configured --------------------------------------------------------------------


def test_ac20_the_app_starts_unconfigured_and_unrelated_routes_work(client: TestClient) -> None:
    assert client.get("/api/me").json() == {"signed_in": False, "roles": []}
    assert client.get("/api/problems").status_code == 200
    assert client.get("/api/present/presentations").json() == []
    assert client.app.state.playground.config.configured is False  # type: ignore[attr-defined]


async def test_ac20_status_says_not_configured_and_a_session_can_still_be_started(
    kc_client: TestClient,
    login_as,  # noqa: F811
) -> None:
    login_as(kc_client, "admin1")
    status = kc_client.get("/api/playground/status")
    assert status.status_code == 200
    assert status.json() == {"configured": False, "machine": "down", "owner": None}
    assert kc_client.post(SESSIONS).status_code == 201


async def test_ac20_a_malformed_setting_does_not_stop_the_app_and_its_value_stays_out_of_the_log(
    database_url: str,
    conn: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = f"marker-{uuid.uuid4().hex}"
    for name in SETTINGS:
        monkeypatch.setenv(f"PLAYGROUND_SSH_{name}", f"{marker} malformed")

    with (
        caplog.at_level(logging.DEBUG),
        TestClient(create_app(_settings(database_url))) as client,
    ):
        assert client.get("/api/me").status_code == 200
        assert client.app.state.playground.config.configured is False  # type: ignore[attr-defined]

    assert "PLAYGROUND_SSH_KEY is malformed" in caplog.text
    assert marker not in caplog.text
