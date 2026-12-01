"""Spec 023 task 7: HTML and CSS rewriting and the injected script (AC-13, AC-14)."""

import json
import shutil
import subprocess
import time

import pytest

from app.playground.view_rewrite import (
    INJECT_JS,
    MAX_REWRITE_BYTES,
    rewrite_body,
    rewrite_css,
    rewrite_html,
)

P = "/collab/api/playground/view/tok_-1"
PREFIX = P + "/"
SCRIPT = f'<script>window.__PLAYGROUND_VIEW = "{P}";\n{INJECT_JS}</script>'.encode()
B = P.encode()


def _markup(html: bytes) -> bytes:
    """The rewritten page without the injected script, which must be there exactly once."""
    out = rewrite_html(html, PREFIX)
    assert out.count(SCRIPT) == 1
    return out.replace(SCRIPT, b"")


# ---- AC-13: attributes ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (b'<a href="/x">', b'<a href="%P/x">'),
        (b'<a href="/">', b'<a href="%P/">'),
        (b"<a href='/x'>", b"<a href='%P/x'>"),
        (b"<a href=/x>", b"<a href=%P/x>"),
        (b"<a href=/x/>t", b"<a href=%P/x/>t"),
        (b"<A HREF = /x class=y>", b"<A HREF = %P/x class=y>"),
        (b'<img src="/i.png"/>', b'<img src="%P/i.png"/>'),
        (b'<img alt="a>b" src="/i.png">', b'<img alt="a>b" src="%P/i.png">'),
        (b'<img alt=""src="/i.png">', b'<img alt=""src="%P/i.png">'),
        (b'<form action="/save?a=1&amp;b=2">', b'<form action="%P/save?a=1&amp;b=2">'),
        (b'<video poster="/p.png">', b'<video poster="%P/p.png">'),
        (b'<a href="  /x">', b'<a href="  %P/x">'),
        (b'<a\nhref="/x"\nid=q>', b'<a\nhref="%P/x"\nid=q>'),
        (b'<a href="&#x2F;x">', b'<a href="%P&#x2F;x">'),
        (b'<img srcset="/a.png 1x, /b.png 2x">', b'<img srcset="%P/a.png 1x, %P/b.png 2x">'),
        (b'<img srcset="/a.png, b.png 2x,/c.png">', b'<img srcset="%P/a.png, b.png 2x,%P/c.png">'),
        (
            b'<img srcset="data:image/png;base64,AA/B= 1x, //h/b 2x">',
            b'<img srcset="data:image/png;base64,AA/B= 1x, //h/b 2x">',
        ),
        (b'<script src="/a.js"></script>', b'<script src="%P/a.js"></script>'),
        (b'<p style="background:url(/a.png)">', b'<p style="background:url(%P/a.png)">'),
        (
            b'<p style="background:url(&quot;/a.png&quot;)">',
            b'<p style="background:url(&quot;%P/a.png&quot;)">',
        ),
        (
            b"<style>a{background:url('/a.png')}</style>",
            b"<style>a{background:url('%P/a.png')}</style>",
        ),
    ],
)
def test_root_relative_values_get_the_prefix(given: bytes, expected: bytes) -> None:
    assert _markup(given) == expected.replace(b"%P", B)


@pytest.mark.parametrize(
    "html",
    [
        b'<a href="x">',
        b'<a href="./x"><a href="../x"><a href="?q"><a href="#f"><a href=""><a href>',
        b'<a href="//host/x">',
        b'<a href="&#47;/host/x">',
        b'<a href="/\\host/x">',
        b'<a href="/\t/host/x">',
        b'<a href="https://host/x"><a href="mailto:a@b"><a href="data:text/html,/x">',
        b'<a data-href="/x" title="/x" hreflang="/x">',
        b'<a href="' + B + b'/x"><a href="' + B + b'"><a href="&#x2F;' + B[1:] + b'/x">',
        b'<p style="background:url(//h/a.png)">',
        b"plain /text url(/x) href=\"/x\" 1 < 2 <3 src='/y'",
        b"<!-- <a href='/x'> --><!--><!---><a>",
        b"<!doctype html SYSTEM '/x'>",
        b"<script>const a = '<a href=\"/x\">'; fetch('/y')</script>",
        b"<textarea><a href='/x'></textarea><title><a href='/x'></title>",
        b"<iframe srcdoc=x><a href='/x'></iframe>",
        b"</a href='/x'>",
        b'<style>a{content:"url(/x)"} /* url(/x) */</style>',
        b"<script>never closed <a href='/x'>",
        b"<!-- never closed <a href='/x'>",
        b'<a href="/never closed><a b>',
        b"<a href=/x",
        b"<",
        b"<a ==/x>",
    ],
)
def test_everything_else_is_left_unchanged(html: bytes) -> None:
    assert _markup(html) == html


def test_broken_markup_keeps_being_rewritten() -> None:
    html = b'<div><p <a href="/x"></b><img src=/y alt=\'q><i src="/z">\'>'
    assert _markup(html) == html.replace(b'"/x', b'"%b/x' % B).replace(b"=/y", b"=%b/y" % B)


def test_a_prefix_that_only_looks_alike_is_still_prefixed() -> None:
    assert _markup(b'<a href="%b2/x">' % B) == b'<a href="%b%b2/x">' % (B, B)


def test_rewriting_twice_changes_no_address_again() -> None:
    once = _markup(b'<a href="/x"><img srcset="/a 1x"><style>b{background:url(/c)}</style>')
    assert _markup(once) == once


@pytest.mark.parametrize("prefix", [P, PREFIX, "https://hub.example" + PREFIX])
def test_prefix_forms(prefix: str) -> None:
    assert rewrite_html(b'<a href="/x">', prefix) == SCRIPT + b'<a href="%b/x">' % B


def test_a_prefix_that_could_break_out_of_markup_is_refused() -> None:
    with pytest.raises(ValueError, match="prefix"):
        rewrite_html(b"<p>", '/a"><script>/')


# ---- AC-13: charsets ------------------------------------------------------------------------


@pytest.mark.parametrize("charset", ["utf-8", "iso-8859-1", "shift_jis", "gbk", "windows-1252"])
def test_other_bytes_survive(charset: str) -> None:
    text = {"shift_jis": "表ソ", "gbk": "中文乗"}.get(charset, "àÀ é")
    html = f'<p title={text}>{text}<a href="/{text}">'.encode(charset)
    assert _markup(html) == html.replace(b'"/', b'"%b/' % B)


@pytest.mark.parametrize("charset", ["utf-16-le", "utf-16-be"])
def test_utf16_with_a_byte_order_mark(charset: str) -> None:
    out = rewrite_html('﻿<a href="/é">'.encode(charset), PREFIX)
    assert out.decode(charset) == "﻿" + SCRIPT.decode() + f'<a href="{P}/é">'


def test_utf16_named_by_the_content_type() -> None:
    body = '<a href="/x">'.encode("utf-16-le")
    out = rewrite_body(body, "text/html; charset=UTF-16LE", PREFIX)
    assert out.decode("utf-16-le").endswith(f'<a href="{P}/x">')
    broken = b"\xff\xfe<\x00a"
    assert rewrite_html(broken + b"\x00\xd8", PREFIX) == broken + b"\x00\xd8"


def test_a_declared_charset_stays_within_reach_of_the_browser() -> None:
    """Browsers look for it in the first 1024 bytes only, which the script would fill."""
    html = b'<!doctype html><html><head><meta charset="shift_jis"><title>x</title>'
    out = rewrite_html(html, PREFIX)
    assert out == html.replace(b"<head>", b'<head><meta charset="shift_jis">' + SCRIPT)
    old = b'<meta http-equiv=Content-Type content="text/html; charset=gbk">'
    assert rewrite_html(old, PREFIX) == b'<meta charset="gbk">' + SCRIPT + old


# ---- AC-13: where the script goes -----------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"<!doctype html><html><head>", b"<title>x</title></head>"),
        (b"<!doctype html>\n<HTML lang=en>\n<HEAD data-a='>'>", b"\n<script>1</script>"),
        (b"<!-- <head> --><!doctype html><html><!-- <head> --><head>", b"<title>x</title>"),
        (b"<html><head>", b""),
        (b"<?xml version='1.0'?><!doctype html><html><head>", b"<title>x</title>"),
        (b"\xef\xbb\xbf", b"<p>bom"),
        (b"\xef\xbb\xbf<!doctype html>", b"<p>bom"),
        (b"<!doctype html>", b"<html><body><p>no head"),
        (b"\n<!-- c --><!DOCTYPE html>", b"<p>no head"),
        (b"", b"<!-- c --><p>no head, no doctype"),
        (b"", b"hello"),
        (b"", b"<header>not a head</header>"),
        (b"", b"text first<html><head>"),
        (b"<!doctype html>", b"<html><script>first()</script><head>"),
        (b"", b"<html><head unfinished"),
    ],
)
def test_script_runs_first_and_after_the_doctype(before: bytes, after: bytes) -> None:
    assert rewrite_html(before + after, PREFIX) == before + SCRIPT + after


def test_script_is_safe_to_inline_in_any_charset() -> None:
    assert INJECT_JS.isascii()
    assert "</script" not in INJECT_JS.lower()
    assert "<!--" not in INJECT_JS


def test_empty_body_stays_empty() -> None:
    assert rewrite_html(b"", PREFIX) == b""


# ---- AC-13: CSS -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (b"a{background:url(/a.png)}", b"a{background:url(%P/a.png)}"),
        (b"a{background:URL( '/a.png' )}", b"a{background:URL( '%P/a.png' )}"),
        (b'@import url("/b.css");', b'@import url("%P/b.css");'),
        (b"a{b:url(/1),url(/2)}", b"a{b:url(%P/1),url(%P/2)}"),
        (b"a{b:url(x) url(//h/x) url(http://h/x)}", b"a{b:url(x) url(//h/x) url(http://h/x)}"),
        (b"/* url(/x) */ a{content:'url(/x)'}", b"/* url(/x) */ a{content:'url(/x)'}"),
        (b"a{b:url(%P/x)}", b"a{b:url(%P/x)}"),
        (b"a{b:url(data:x;url\\(/x)}", b"a{b:url(data:x;url\\(/x)}"),
        (b"a{b:my-url(/x)}", b"a{b:my-url(/x)}"),
        (b"a{b:'open\n} c{d:url(/x)}", b"a{b:'open\n} c{d:url(%P/x)}"),
        (b"\xe4 url(/\xe4) /* open url(/x)", b"\xe4 url(%P/\xe4) /* open url(/x)"),
    ],
)
def test_css(given: bytes, expected: bytes) -> None:
    given, expected = given.replace(b"%P", B), expected.replace(b"%P", B)
    assert rewrite_css(given, PREFIX) == expected
    assert rewrite_body(given, "text/css; charset=utf-8", PREFIX) == expected


# ---- What is rewritten at all ----------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type",
    [None, "", "text/plain", "application/json", "text/javascript", "image/svg+xml", "text/htmlx"],
)
def test_other_types_are_unchanged(content_type: str | None) -> None:
    body = b'<a href="/x"> url(/x)'
    assert rewrite_body(body, content_type, PREFIX) == body


def test_html_by_content_type() -> None:
    html = b'<a href="/x">'
    assert rewrite_body(html, "Text/HTML;charset=utf-8", PREFIX) == rewrite_html(html, PREFIX)


def test_a_fetched_fragment_can_be_rewritten_without_the_script() -> None:
    html = b'<a href="/x">'
    out = rewrite_body(html, "text/html", PREFIX, inject=False)
    assert out == b'<a href="%b/x">' % B


def test_over_five_megabytes_is_unchanged() -> None:
    html = b'<a href="/x">'
    assert MAX_REWRITE_BYTES == 5 * 1024 * 1024
    fits = html.ljust(MAX_REWRITE_BYTES)
    assert B in rewrite_html(fits, PREFIX)
    assert rewrite_html(fits + b" ", PREFIX) == fits + b" "
    css = b"a{b:url(/x)}".ljust(MAX_REWRITE_BYTES + 1)
    assert rewrite_css(css, PREFIX) == css


@pytest.mark.parametrize(
    "piece",
    [b"<a ", b"<!", b"<!--", b"<a href='", b"url(", b"<style>url(", b"<title>", b"/*", b"&", b"\t"],
)
def test_hostile_input_takes_linear_time(piece: bytes) -> None:
    body = piece * (200_000 // len(piece))
    start = time.perf_counter()
    rewrite_html(body, PREFIX)
    rewrite_html(b'<a srcset="' + body.replace(b'"', b"") + b'">', PREFIX)
    rewrite_html(b'<a style="' + body.replace(b'"', b"") + b'">', PREFIX)
    rewrite_css(body, PREFIX)
    assert time.perf_counter() - start < 2


# ---- AC-14: the injected script, run in Node -------------------------------------------------

_HARNESS = r"""
const vm = require("node:vm");
const input = require("node:fs").readFileSync(0, "utf8");
const { js, prefix, at, code } = JSON.parse(input);
const url = new URL(at);
const calls = [];
const reports = [];
const listeners = {};
class NativeSocket {
  static OPEN = 1;
  constructor(address, protocols) { calls.push(["ws", String(address), protocols ?? null]); }
}
class Xhr {
  open(...args) { calls.push(["xhr", ...args.map(String)]); }
}
const go = (kind) => (state, title, to) => {
  calls.push([kind, state, to === undefined || to === null ? null : String(to)]);
  if (to === undefined || to === null) return;
  url.href = new URL(to, url).href;
};
const window = {
  location: url, URL,
  document: { currentScript: { remove() {} } },
  parent: { postMessage: (msg, target) => reports.push([msg, target]) },
  addEventListener: (type, fn) => { listeners[type] = fn; },
  fetch: (input) => { calls.push(["fetch", String(input)]); },
  WebSocket: NativeSocket, XMLHttpRequest: Xhr,
  history: { pushState: go("push"), replaceState: go("replace") },
  __PLAYGROUND_VIEW: prefix,
  listeners, calls,
};
window.window = window;
vm.createContext(window);
vm.runInContext(js, window);
if (code) vm.runInContext(code, window);
console.log(JSON.stringify({ calls, reports }));
"""

ORIGIN = "https://hub.example"


def _run(code: str = "", at: str = "/start?q=1") -> dict:
    node = shutil.which("node")
    assert node, "node is needed, as for the frontend"
    done = subprocess.run(  # noqa: S603 (fixed program, no shell)
        [node, "-e", _HARNESS],
        input=json.dumps(
            {
                "js": INJECT_JS,
                "prefix": P,
                "at": ORIGIN + P + at,
                "code": code,
            }
        ),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _paths(result: dict) -> list[str]:
    assert all(target == "*" for _, target in result["reports"])
    assert all(set(msg) == {"playground", "path"} for msg, _ in result["reports"])
    assert all(msg["playground"] == "path" for msg, _ in result["reports"])
    return [msg["path"] for msg, _ in result["reports"]]


def test_script_reports_the_path_at_start_and_after_every_change() -> None:
    result = _run(
        "history.pushState(1, '', '/a?x=1#f');"
        "history.replaceState(2, '', 'b');"
        f"location.href = '{ORIGIN}{P}/back';"
        "listeners.popstate({});"
    )
    assert _paths(result) == ["/start?q=1", "/a?x=1#f", "/b", "/back"]
    assert result["calls"] == [["push", 1, P + "/a?x=1#f"], ["replace", 2, "b"]]


def test_script_reports_the_root_as_a_slash() -> None:
    assert _paths(_run(at="/")) == ["/"]


def test_script_never_reports_an_address_outside_the_view() -> None:
    result = _run(f"location.href = '{ORIGIN}{P}2/x'; listeners.popstate({{}});")
    assert _paths(result) == ["/start?q=1"]


def test_script_prefixes_websocket_addresses() -> None:
    result = _run(
        "for (const a of ['/ws', 'wss://hub.example/ws?a=1', 'ws://hub.example/ws',"
        f"  'wss://hub.example{P}/ws', 'wss://other.example/ws', '//other.example/ws'])"
        "  new WebSocket(a, 'chat');"
        "new WebSocket(new URL('wss://hub.example/u'));"
        "if (WebSocket.OPEN !== 1) throw new Error('constants');"
        "if (!(new WebSocket('/z') instanceof WebSocket)) throw new Error('instanceof');"
    )
    own = f"wss://hub.example{P}"
    assert result["calls"] == [
        ["ws", own + "/ws", "chat"],
        ["ws", own + "/ws?a=1", "chat"],
        ["ws", own + "/ws", "chat"],
        ["ws", own + "/ws", "chat"],
        ["ws", "wss://other.example/ws", "chat"],
        ["ws", "//other.example/ws", "chat"],
        ["ws", own + "/u", None],
        ["ws", own + "/z", None],
    ]


def test_script_prefixes_fetch_and_xhr() -> None:
    addresses = ["/x", "/x?y#z", "x", "//h/x", "/\\\\h/x", "https://h/x", P + "/x", P + "2"]
    result = _run(
        f"for (const a of {json.dumps(addresses)})"
        " { fetch(a); new XMLHttpRequest().open('GET', a); }"
        "new XMLHttpRequest().open('POST', '/x', false);"
    )
    expected = [P + "/x", P + "/x?y#z", *addresses[2:7], P + P + "2"]
    assert [c[1] for c in result["calls"] if c[0] == "fetch"] == expected
    assert [c[2] for c in result["calls"][:-1] if c[0] == "xhr"] == expected
    assert result["calls"][-1] == ["xhr", "POST", P + "/x", "false"]
