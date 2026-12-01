"""The real app with its playground, for backend tests (spec 023): signing in, joining over the
socket, and reaching into the app on its own event loop. Nothing is mocked; the machine
is in `playground_fixtures`.
"""

import base64
import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

import itsdangerous
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.playground.service import Playground

COOKIE_KEY = "test-session-cookie-key"  # noqa: S105  (placeholder, not a real secret)
SESSIONS = "/api/playground/sessions"


def settings(database_url: str) -> Settings:
    return Settings(
        oidc_issuer="http://unused",
        oidc_client_id="unused",
        oidc_client_secret="unused",  # noqa: S106
        session_cookie_key=COOKIE_KEY,
        database_url=database_url,
        runner_url="http://unused",
    )


def signed_in(sub: str, *roles: str, name: str | None = None) -> dict[str, str]:
    """The cookie the app sets after sign-in (`auth.oidc.session_claims`)."""
    claims = {"sub": sub, "name": name or sub, "roles": list(roles), "exp": int(time.time()) + 3600}
    data = base64.b64encode(json.dumps(claims).encode())
    cookie = itsdangerous.TimestampSigner(COOKIE_KEY).sign(data).decode()
    return {"cookie": f"collab_session={cookie}"}


def playground_of(client: TestClient) -> Playground:
    app = client.app
    assert isinstance(app, FastAPI)
    playground: Playground = app.state.playground
    return playground


def on_app_loop(client: TestClient, call: Callable[..., Any], *args: Any) -> Any:
    assert client.portal is not None
    return client.portal.call(call, *args)


class Socket:
    def __init__(self, ws: Any) -> None:
        self.ws = ws

    def json(self) -> dict:
        frame: dict = self.ws.receive_json()
        return frame

    def next(self, kind: str, **fields: Any) -> dict:
        """The next message of that type and those values."""
        while True:
            message = self.json()
            if message["type"] == kind and fields.items() <= message.items():
                return message

    def send(self, message: dict) -> None:
        self.ws.send_json(message)

    def closed_with(self) -> int:
        with pytest.raises(WebSocketDisconnect) as info:
            while True:
                self.json()
        return info.value.code


@contextmanager
def joined(
    client: TestClient,
    invite: str,
    name: str | None = None,
    *,
    rejoin: str | None = None,
    headers: dict[str, str] | None = None,
) -> Iterator[tuple[Socket, dict]]:
    query = [
        f"{key}={quote(value)}"
        for key, value in (("name", name), ("rejoin", rejoin))
        if value is not None
    ]
    url = f"{SESSIONS}/{invite}/ws" + (f"?{'&'.join(query)}" if query else "")
    with client.websocket_connect(url, headers=headers or {}) as ws:
        sock = Socket(ws)
        welcome = sock.json()
        assert welcome["type"] == "welcome", welcome
        yield sock, welcome
