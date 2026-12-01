"""Refusing other sites' requests (spec 023 plan, Contracts; FR-5, AC-5).

The session cookie is SameSite=Lax, but a socket handshake needs no cookie to join as a guest,
and SameSite counts every port of a host as the same site. So the `Origin` a browser sends must
be the app's own: `PUBLIC_BASE_URL`'s, or, without one, the address the request was made to.
`null` (a sandboxed page, such as a container's) is never the app's own.
"""

from urllib.parse import urlsplit

from fastapi import HTTPException, status
from starlette.requests import HTTPConnection

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_PORT = {"http": 80, "https": 443}
_HTTP_SCHEME = {"ws": "http", "wss": "https"}


def _serialised(url: str) -> str | None:
    """The origin of `url` as a browser writes it, None if it has none."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORT or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORT[parts.scheme]:
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{port}"


def _own_origin(conn: HTTPConnection) -> str | None:
    public: str | None = conn.app.state.settings.public_base_url
    if public:
        return _serialised(public)
    scheme = conn.scope["scheme"]
    return _serialised(f"{_HTTP_SCHEME.get(scheme, scheme)}://{conn.headers.get('host', '')}")


def is_same_origin(conn: HTTPConnection) -> bool:
    """Whether the app's own pages, or no browser at all, made this socket handshake or
    state-changing request.

    Browsers send `Origin` with every socket handshake and every request that isn't GET or
    HEAD. Without it this is another program, which no other site can steer and which holds
    nobody's cookies; should a browser leave it out all the same, its `Sec-Fetch-Site` (which
    a page cannot set or drop) decides.
    """
    origins = conn.headers.getlist("origin")
    if not origins:
        return conn.headers.get("sec-fetch-site", "same-origin") == "same-origin"
    return len(origins) == 1 and origins[0] == _own_origin(conn)


def refuse_cross_site(conn: HTTPConnection) -> None:
    """Router dependency: 403 `{code: "cross_site"}` for a state-changing request of another
    site. A route that only reads is left alone: the other site cannot see the answer."""
    if conn.scope.get("method") not in _SAFE_METHODS and not is_same_origin(conn):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail={"code": "cross_site"})
