"""Spec 023: which `Origin` the app accepts (AC-5, "an `Origin` the app doesn't accept")."""

import pytest
from starlette.applications import Starlette
from starlette.requests import HTTPConnection

from app.auth.origin import is_same_origin
from app.config import Settings

PUBLIC = "https://hub.example.ts.net/collab"


def _connection(
    headers: list[tuple[str, str]], *, public: str | None = None, scheme: str = "http"
) -> HTTPConnection:
    app = Starlette()
    app.state.settings = Settings(
        oidc_issuer="http://unused",
        oidc_client_id="unused",
        oidc_client_secret="unused",  # noqa: S106
        session_cookie_key="unused",
        database_url="unused",
        runner_url="http://unused",
        public_base_url=public,
    )
    return HTTPConnection(
        {
            "type": "websocket" if scheme.startswith("ws") else "http",
            "app": app,
            "scheme": scheme,
            "path": "/",
            "query_string": b"",
            "server": ("127.0.0.1", 8000),
            "headers": [(k.lower().encode(), v.encode("latin-1")) for k, v in headers],
        }
    )


HOST = ("host", "localhost:8000")


@pytest.mark.parametrize(
    ("origin", "scheme", "accepted"),
    [
        ("http://localhost:8000", "http", True),
        ("http://localhost:8000", "ws", True),
        ("https://localhost:8000", "wss", True),
        ("https://localhost:8000", "ws", False),
        ("http://localhost:8001", "ws", False),
        ("http://localhost", "ws", False),
        ("http://evil.example", "ws", False),
        ("http://localhost:8000.evil.example", "ws", False),
        ("http://localhost:8000/", "ws", False),
        ("null", "ws", False),
        ("null", "http", False),
        ("", "ws", False),
        ("http://", "ws", False),
        ("http://[", "ws", False),
    ],
)
def test_without_a_public_address_the_requests_own_one_counts(
    origin: str, scheme: str, accepted: bool
) -> None:
    conn = _connection([HOST, ("origin", origin)], scheme=scheme)
    assert is_same_origin(conn) is accepted


@pytest.mark.parametrize(
    ("origin", "accepted"),
    [
        ("https://hub.example.ts.net", True),
        # The request's own address, as the proxy passes it, no longer counts.
        ("http://localhost:8000", False),
        ("http://hub.example.ts.net", False),
        ("https://hub.example.ts.net:8443", False),
        ("https://hub.example.ts.net.evil.example", False),
        ("null", False),
    ],
)
def test_the_public_address_is_the_only_one_accepted(origin: str, accepted: bool) -> None:
    assert is_same_origin(_connection([HOST, ("origin", origin)], public=PUBLIC)) is accepted


@pytest.mark.parametrize(
    ("public", "origin"),
    [
        ("https://Hub.Example:443/collab", "https://hub.example"),
        ("http://hub.example:80", "http://hub.example"),
        ("http://hub.example:8080/", "http://hub.example:8080"),
        ("http://[::1]:8080", "http://[::1]:8080"),
    ],
)
def test_a_public_address_is_compared_as_a_browser_writes_it(public: str, origin: str) -> None:
    assert is_same_origin(_connection([HOST, ("origin", origin)], public=public))


@pytest.mark.parametrize("public", [None, PUBLIC])
def test_two_origins_are_refused(public: str | None) -> None:
    own = ("origin", "https://hub.example.ts.net" if public else "http://localhost:8000")
    assert not is_same_origin(_connection([HOST, own, own], public=public))


def test_no_host_means_no_own_address() -> None:
    assert not is_same_origin(_connection([("origin", "http://localhost:8000")]))


def test_a_client_that_is_no_browser_sends_no_origin() -> None:
    assert is_same_origin(_connection([HOST]))
    assert is_same_origin(_connection([HOST], scheme="ws"))


@pytest.mark.parametrize(
    ("site", "accepted"),
    [("same-origin", True), ("same-site", False), ("cross-site", False), ("none", False)],
)
def test_a_browser_that_leaves_the_origin_out_is_judged_by_where_it_says_it_comes_from(
    site: str, accepted: bool
) -> None:
    assert is_same_origin(_connection([HOST, ("sec-fetch-site", site)])) is accepted
