"""Headers, CSP and redirects of the browser view (spec 023 plan, Pages 1, 2, 5, 6).
FR-16, NFR-3. Pure, stdlib only.

Container pages share the hub's hostname with the app and the sign-in, so every response of
the view carries a sandboxing CSP (opaque origin) limited to the page's own prefix. Headers
are allow-listed in both directions: no sign-in data reaches a container (AC-27), and nothing
a container sends can set a cookie, weaken the CSP or redirect elsewhere (AC-16).
"""

import re
from collections.abc import Iterable
from urllib.parse import quote, unquote

Headers = Iterable[tuple[str, str]]

_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
# What can be written into a CSP source without ending it: no space, quote, `;` or `,`.
_PREFIX = re.compile(r"https?://[A-Za-z0-9.:\[\]-]+/(?:[A-Za-z0-9._~-]+/)+")

_SANDBOX = "sandbox allow-scripts allow-forms"

_REQUEST_EXACT = frozenset({"accept", "range", "user-agent"})
_REQUEST_FAMILIES = ("accept-", "content-", "if-")
_RESPONSE = frozenset(
    {
        "content-type",
        "content-length",
        "content-range",
        "accept-ranges",
        "content-language",
        "etag",
        "last-modified",
    }
)
_METHODS = "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS"

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
# The container's own address, under the names an application would give it.
_OWN_ORIGIN = re.compile(
    r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?(?=[/?#]|\Z)", re.IGNORECASE
)
_PATH_END = re.compile(r"[?#]")
_MAX_DECODES = 5


def view_prefix(public_base_url: str, token: str) -> str:
    """The absolute address below which one page lives, ending in `/`."""
    if not _TOKEN.fullmatch(token):
        raise ValueError("not a view token")
    return f"{public_base_url.rstrip('/')}/api/playground/view/{token}/"


def csp(prefix: str | None) -> str:
    """The view's policy. Without a prefix (no valid token) nothing may be loaded at all."""
    if prefix is None:
        own = sources = connect = "'none'"
    else:
        if not _PREFIX.fullmatch(prefix):
            raise ValueError("not a view prefix")
        own = prefix
        sources = f"{prefix} 'unsafe-inline' 'unsafe-eval' data: blob:"
        connect = f"{prefix} ws{prefix.removeprefix('http')}"  # http: -> ws:, https: -> wss:
    return (
        f"{_SANDBOX}; default-src {sources}; connect-src {connect}; form-action {own}; "
        f"frame-src {own}; object-src 'none'; base-uri 'none'"
    )


def security_headers(prefix: str | None) -> list[tuple[str, str]]:
    """What every view response carries; on its own, the headers of an error page."""
    return [
        ("Content-Security-Policy", csp(prefix)),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        # Opened by its own address a page is not in the panel's frame: no clipboard there either.
        ("Permissions-Policy", "clipboard-write=(), clipboard-read=()"),
        # Module scripts and fetch of an opaque origin need it; credentials stay disallowed.
        ("Access-Control-Allow-Origin", "*"),
    ]


def preflight_headers(prefix: str | None) -> list[tuple[str, str]]:
    return [
        *security_headers(prefix),
        ("Access-Control-Allow-Methods", _METHODS),
        ("Access-Control-Allow-Headers", "*"),
    ]


def request_headers(incoming: Headers, port: int) -> list[tuple[str, str]]:
    """The headers sent to the container that publishes `port`."""
    out = [("Host", f"localhost:{port}"), ("Accept-Encoding", "identity")]
    has_origin = False
    for name, value in incoming:
        key = name.lower()
        if key == "origin":
            has_origin = True
        elif key == "accept-encoding" or _CONTROL.search(value):
            continue
        elif key in _REQUEST_EXACT or key.startswith(_REQUEST_FAMILIES):
            out.append((name, value))
    if has_origin:
        out.append(("Origin", f"http://localhost:{port}"))
    return out


def response_headers(
    upstream: Headers, port: int, prefix: str, *, path: str
) -> list[tuple[str, str]]:
    """The headers sent to the browser for the container's answer to `path`.

    A refused `Location` is left out; the proxy asks `rewrite_location` to answer with a 502.
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, value in upstream:
        key = name.lower()
        if key in seen:
            continue
        if key == "location":
            location = rewrite_location(value, port, prefix, path=path)
            if location is not None:
                seen.add(key)
                out.append((name, location))
        elif key in _RESPONSE and not _CONTROL.search(value):
            seen.add(key)
            out.append((name, value))
    return [*out, *security_headers(prefix)]


def rewrite_location(location: str, port: int, prefix: str, *, path: str) -> str | None:
    """Where a redirect answering `path` leads below the prefix; None if it leads elsewhere."""
    if _CONTROL.search(location) or "\\" in location:
        return None
    location = location.strip(" ")
    if not location or location.startswith("//"):
        return None
    current = "/" + _path_of(path).lstrip("/")
    if _SCHEME.match(location):
        own = _OWN_ORIGIN.match(location)
        if own is None or int(own[1] or 80) != port:
            return None
        location = location[own.end() :]
        current = "/"

    target = _path_of(location)
    tail = location[len(target) :]
    if not target:
        target = current
        if tail.startswith("#"):  # only a fragment: the query stays as well
            query = path.partition("#")[0].partition("?")
            tail = query[1] + query[2] + tail
    elif not target.startswith("/"):
        target = current.rpartition("/")[0] + "/" + target

    resolved = _resolve_dots(target)
    if _hides_dots(resolved):
        return None
    return prefix + quote(resolved[1:] + tail, safe="%/:?#[]@!$&'()*+,;=-._~")


def _path_of(reference: str) -> str:
    return _PATH_END.split(reference, maxsplit=1)[0]


def _resolve_dots(path: str) -> str:
    """`.` and `..` resolved as a browser does (encoded dots count), never above the root."""
    out: list[str] = []
    segments = path.split("/")[1:]
    for i, segment in enumerate(segments):
        dots = re.sub("%2e", ".", segment, flags=re.IGNORECASE)
        if dots not in (".", ".."):
            out.append(segment)
            continue
        if dots == ".." and out:
            out.pop()
        if i == len(segments) - 1:
            out.append("")
    return "/" + "/".join(out)


def _hides_dots(path: str) -> bool:
    """Whether decoding, however often a server in between does it, brings up a `..` segment."""
    for _ in range(_MAX_DECODES):
        if ".." in re.split(r"[/\\]", path):
            return True
        decoded = unquote(path)
        if decoded == path:
            return False
        path = decoded
    return True
