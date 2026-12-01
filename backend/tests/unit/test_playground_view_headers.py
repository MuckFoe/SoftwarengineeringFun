"""View headers, CSP and redirects (spec 023 plan, Pages 1, 2, 5, 6; AC-16, AC-27). Pure."""

import pytest

from app.playground.view_headers import (
    csp,
    preflight_headers,
    request_headers,
    response_headers,
    rewrite_location,
    security_headers,
    view_prefix,
)

TOKEN = "Abc-123_xyz"
PREFIX = f"https://hub.example/collab/api/playground/view/{TOKEN}/"
PORT = 8080


def _lower(headers: list[tuple[str, str]]) -> dict[str, str]:
    names = [name.lower() for name, _ in headers]
    assert len(names) == len(set(names)), f"duplicate header in {names}"
    return {name.lower(): value for name, value in headers}


def _directives(policy: str) -> dict[str, list[str]]:
    parts = [part.split() for part in policy.split(";")]
    assert len({p[0] for p in parts}) == len(parts)  # a repeated directive would be ignored
    return {p[0]: p[1:] for p in parts}


# --- prefix ---


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://hub.example/collab", PREFIX),
        ("https://hub.example/collab/", PREFIX),
        ("https://hub.example", f"https://hub.example/api/playground/view/{TOKEN}/"),
        ("http://127.0.0.1:8000", f"http://127.0.0.1:8000/api/playground/view/{TOKEN}/"),
    ],
)
def test_prefix_is_built_from_the_public_base_url(base: str, expected: str) -> None:
    assert view_prefix(base, TOKEN) == expected


@pytest.mark.parametrize("token", ["", "a b", "a;b", "a,b", "a/b", "..", "a'b", "a%2fb", "a\n"])
def test_a_token_that_could_change_the_policy_or_path_is_rejected(token: str) -> None:
    with pytest.raises(ValueError):
        view_prefix("https://hub.example", token)


# --- CSP ---


def test_csp_is_the_planned_one() -> None:
    d = _directives(csp(PREFIX))
    assert d == {
        "sandbox": ["allow-scripts", "allow-forms"],
        "default-src": [PREFIX, "'unsafe-inline'", "'unsafe-eval'", "data:", "blob:"],
        "connect-src": [PREFIX, PREFIX.replace("https:", "wss:")],
        "form-action": [PREFIX],
        "frame-src": [PREFIX],
        "object-src": ["'none'"],
        "base-uri": ["'none'"],
    }


def test_csp_uses_ws_for_a_plain_http_base() -> None:
    prefix = view_prefix("http://127.0.0.1:8000", TOKEN)
    assert _directives(csp(prefix))["connect-src"] == [
        prefix,
        f"ws://127.0.0.1:8000/api/playground/view/{TOKEN}/",
    ]


def test_csp_without_a_valid_token_allows_no_source_at_all() -> None:
    d = _directives(csp(None))
    assert d.pop("sandbox") == ["allow-scripts", "allow-forms"]
    assert {"default-src", "form-action", "frame-src", "object-src", "base-uri"} <= set(d)
    assert all(sources == ["'none'"] for sources in d.values())


@pytest.mark.parametrize(
    "prefix",
    [
        "https://hub.example/x; sandbox allow-same-origin/",
        "https://hub.example/a,b/",
        "https://hub.example/no-slash-at-the-end",
        "/api/playground/view/t/",
        "https://hub.example/a/\r\nSet-Cookie: a=b/",
        "https://hub.example/a/\n",
    ],
)
def test_csp_refuses_a_prefix_that_could_add_to_the_policy(prefix: str) -> None:
    with pytest.raises(ValueError):
        csp(prefix)


# --- to the container (AC-27) ---

SENT = [
    ("Accept", "text/html"),
    ("Accept-Language", "de"),
    ("Content-Type", "text/plain"),
    ("Content-Length", "3"),
    ("Range", "bytes=0-1"),
    ("If-None-Match", '"a"'),
    ("If-Modified-Since", "Mon, 01 Jan 2024 00:00:00 GMT"),
    ("User-Agent", "Browser"),
]


def test_listed_request_headers_are_forwarded() -> None:
    got = _lower(request_headers(SENT, PORT))
    assert got == {
        **{name.lower(): value for name, value in SENT},
        "accept-encoding": "identity",
        "host": "localhost:8080",
    }


@pytest.mark.parametrize(
    "name",
    [
        "Cookie",
        "Authorization",
        "Proxy-Authorization",
        "Referer",
        "Forwarded",
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-User",
        "X-Real-IP",
        "X-Auth-Request-Access-Token",
        "X-CSRF-Token",
        "Connection",
        "Upgrade",
        "Transfer-Encoding",
        "Sec-Fetch-Site",
        "Sec-WebSocket-Key",
        "Acceptance",
        "Anything-Else",
    ],
)
@pytest.mark.parametrize("change", [str, str.lower, str.upper])
def test_unlisted_request_headers_are_never_forwarded(name: str, change) -> None:
    got = request_headers([(change(name), "marker")], PORT)
    assert _lower(got) == {"accept-encoding": "identity", "host": "localhost:8080"}


def test_host_origin_and_encoding_are_replaced() -> None:
    got = _lower(
        request_headers(
            [
                ("host", "hub.example"),
                ("origin", "https://hub.example"),
                ("accept-encoding", "gzip, br"),
            ],
            PORT,
        )
    )
    assert got == {
        "host": "localhost:8080",
        "origin": "http://localhost:8080",
        "accept-encoding": "identity",
    }


def test_an_opaque_origin_is_replaced_and_a_missing_one_is_not_invented() -> None:
    assert _lower(request_headers([("Origin", "null")], PORT))["origin"] == "http://localhost:8080"
    assert "origin" not in _lower(request_headers([], PORT))


def test_header_values_with_line_breaks_are_dropped() -> None:
    sent = [("Accept", "a\r\nCookie: x"), ("User-Agent", "a\nb"), ("Content-Type", "a\0b")]
    assert _lower(request_headers(sent, PORT)) == {
        "accept-encoding": "identity",
        "host": "localhost:8080",
    }
    assert "content-type" not in _lower(
        response_headers([("Content-Type", "a\r\nSet-Cookie: x=y")], PORT, PREFIX, path="/")
    )


# --- from the container (AC-27) ---

ADDED = {
    "content-security-policy": csp(PREFIX),
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "permissions-policy": "clipboard-write=(), clipboard-read=()",
    "access-control-allow-origin": "*",
}


def test_listed_response_headers_come_back_with_the_added_ones() -> None:
    upstream = [
        ("content-type", "text/html"),
        ("Content-Length", "5"),
        ("Content-Range", "bytes 0-4/9"),
        ("Accept-Ranges", "bytes"),
        ("Content-Language", "de"),
        ("ETag", '"a"'),
        ("Last-Modified", "Mon, 01 Jan 2024 00:00:00 GMT"),
    ]
    got = _lower(response_headers(upstream, PORT, PREFIX, path="/"))
    assert got == {**{name.lower(): value for name, value in upstream}, **ADDED}


@pytest.mark.parametrize(
    "name",
    [
        "Set-Cookie",
        "Set-Cookie2",
        "Clear-Site-Data",
        "Refresh",
        "Service-Worker-Allowed",
        "Link",
        "Content-Security-Policy",
        "Content-Security-Policy-Report-Only",
        "Cache-Control",
        "X-Content-Type-Options",
        "Referrer-Policy",
        "Access-Control-Allow-Origin",
        "Access-Control-Allow-Credentials",
        "Content-Disposition",
        "Content-Location",
        "Content-Encoding",
        "Transfer-Encoding",
        "Connection",
        "Strict-Transport-Security",
        "Report-To",
        "NEL",
        "SourceMap",
        "WWW-Authenticate",
        "Alt-Svc",
        "Origin-Agent-Cluster",
        "Anything-Else",
    ],
)
@pytest.mark.parametrize("change", [str, str.lower, str.upper])
def test_unlisted_response_headers_never_come_back(name: str, change) -> None:
    got = response_headers([(change(name), "marker")], PORT, PREFIX, path="/")
    assert _lower(got) == ADDED


def test_a_repeated_response_header_is_sent_once() -> None:
    upstream = [("Content-Length", "5"), ("content-length", "6")]
    assert _lower(response_headers(upstream, PORT, PREFIX, path="/"))["content-length"] == "5"


def test_a_redirect_is_rewritten_and_a_refused_one_is_left_out() -> None:
    got = _lower(response_headers([("location", "next")], PORT, PREFIX, path="/a/b"))
    assert got["location"] == f"{PREFIX}a/next"
    refused = response_headers([("Location", "https://evil.example/")], PORT, PREFIX, path="/")
    assert _lower(refused) == ADDED


@pytest.mark.parametrize("prefix", [PREFIX, None])
def test_every_kind_of_result_carries_the_isolation_headers(prefix: str | None) -> None:
    results = [security_headers(prefix), preflight_headers(prefix)]
    if prefix is not None:
        results.append(response_headers([], PORT, prefix, path="/"))
    for result in results:
        got = _lower(result)
        assert {name: got[name] for name in ADDED} == {
            **ADDED,
            "content-security-policy": csp(prefix),
        }
        assert got["content-security-policy"].startswith("sandbox allow-scripts allow-forms;")
        assert "allow-same-origin" not in got["content-security-policy"]
        assert "access-control-allow-credentials" not in got


def test_preflight_allows_what_a_page_at_its_own_address_could_send() -> None:
    got = _lower(preflight_headers(PREFIX))
    methods = {m.strip() for m in got["access-control-allow-methods"].split(",")}
    assert methods == {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
    assert got["access-control-allow-headers"] == "*"


# --- redirects (AC-16) ---


@pytest.mark.parametrize(
    ("location", "path", "expected"),
    [
        ("/", "/", ""),
        ("/login", "/a/b", "login"),
        ("/login?next=/a&x=1#top", "/", "login?next=/a&x=1#top"),
        ("next", "/a/b", "a/next"),
        ("next", "/a/b/", "a/b/next"),
        ("next", "/a/b?c=/d/e", "a/next"),
        ("./next", "/a/b", "a/next"),
        ("../next", "/a/b/c", "a/next"),
        ("?page=2", "/a/b?page=1", "a/b?page=2"),
        ("#top", "/a/b?x=1", "a/b?x=1#top"),
        ("http://localhost:8080", "/a", ""),
        ("http://localhost:8080/x", "/a", "x"),
        ("http://localhost:8080?x=1", "/a", "?x=1"),
        ("HTTP://LocalHost:8080/x", "/a", "x"),
        ("http://127.0.0.1:8080/x", "/a", "x"),
        ("http://[::1]:8080/x", "/a", "x"),
        ("/a%2Fb", "/", "a%2Fb"),
        ("/ä b", "/", "%C3%A4%20b"),
        ("/100%", "/", "100%"),
        ("/user@host/a:b", "/", "user@host/a:b"),
        ("/go?to=https://x.example/../y", "/", "go?to=https://x.example/../y"),
        # `..` ends at the container's own root, as in a browser
        ("..", "/a", ""),
        ("../../../../api/auth/me", "/a/b", "api/auth/me"),
        ("/../../api", "/", "api"),
        ("/%2e%2e/%2E%2E/api", "/", "api"),
        ("/a/.%2e/%2e./api", "/", "api"),
        ("/a/%2e/b", "/", "a/b"),
        ("/a/..", "/", ""),
        ("/a/.", "/", "a/"),
        # an empty first segment stays below the prefix, it is not another host
        ("/.//evil.example/", "/", "/evil.example/"),
    ],
)
def test_relative_and_same_port_locations_keep_the_prefix(
    location: str, path: str, expected: str
) -> None:
    assert rewrite_location(location, PORT, PREFIX, path=path) == PREFIX + expected


def test_port_80_may_be_left_out() -> None:
    assert rewrite_location("http://localhost/x", 80, PREFIX, path="/") == PREFIX + "x"
    assert rewrite_location("http://localhost/x", PORT, PREFIX, path="/") is None


@pytest.mark.parametrize(
    "location",
    [
        "",
        " ",
        "https://evil.example/",
        "http://evil.example:8080/",
        "http://192.168.178.1/",
        "https://hub.example/collab/api/auth/me",
        "https://localhost:8080/",
        "http://localhost:22/",
        "http://localhost:80800/",
        "http://localhost:08080.evil.example/",
        "http://localhost.evil.example:8080/",
        "http://localhost:8080.evil.example/",
        "http://localhost:/x",
        "//evil.example/",
        " //evil.example/",
        "//localhost:8080/",
        "///evil.example/",
        "\\\\evil.example/",
        "/\\evil.example/",
        "\\/evil.example/",
        "/a\\..\\..\\b",
        "http:\\\\localhost:8080/",
        "http://localhost:8080\\@evil.example/",
        "http://localhost:8080@evil.example/",
        "http://user:pw@localhost:8080/",
        "http://@localhost:8080/",
        "http:evil.example",
        "http:/evil.example",
        "http:///evil.example",
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,x",
        "blob:https://hub.example/x",
        "file:///etc/passwd",
        "ws://localhost:8080/",
        "mailto:a@b.example",
        "/a\r\nSet-Cookie: a=b",
        "/a\nb",
        "/a\tb",
        "/\t/evil.example",
        "\x01//evil.example",
        "/a\x00b",
        "/a\x7fb",
        "/a\x85b",
        # dots hidden behind encoded separators or encoded twice, which a server may decode
        "/a/..%2f..%2f..%2fapi",
        "/..%2Fapi",
        "/%2e%2e%2fapi",
        "/%2e%2e%5capi",
        "/%252e%252e/api",
        "/%252e%252e%252fapi",
        "/a%2f..",
        "/a%0d%0ab/..%2f",
        "/%2525252525252525252525252e%2e/x",
        "http://localhost:8080/..%2fapi",
    ],
)
def test_other_locations_are_refused(location: str) -> None:
    assert rewrite_location(location, PORT, PREFIX, path="/a/b") is None


def test_a_hidden_dot_in_the_current_path_is_not_carried_over() -> None:
    assert rewrite_location("x", PORT, PREFIX, path="/..%2f..%2fapi/y") is None
