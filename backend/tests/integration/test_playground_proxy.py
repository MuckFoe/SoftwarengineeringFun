"""Spec 023 task 29: view tokens and the HTTP proxy (AC-13, AC-15, AC-16, AC-27), with a real
container on the real test machine and a real HTTP server in front. Crafted requests are written
to the socket byte by byte, since clients tidy paths up."""

import asyncio
import base64
import contextlib
import html
import itertools
import socket
import time
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
import uvicorn

from app.playground import pages
from app.playground.config import load_playground_config
from app.playground.machine import Machine
from app.playground.pages import PublishedPorts, Views
from app.playground.view_rewrite import MAX_REWRITE_BYTES
from tests.integration.playground_fixtures import clean, connected, playground_env

pytestmark = pytest.mark.asyncio(loop_scope="module")

BASE = "https://hub.example/collab"
PORT, OTHER, DEAD = 8080, 8081, 8082
SESSION, SESSION_2 = uuid.uuid4(), uuid.uuid4()

# Prints a line for each request it gets. Everything is answered by hand, to be able to misbehave.
SERVER = r"""
import gzip, socketserver, struct, socket, time

HTML = b"<!doctype html><html><head></head><body><a href=/about>x</a></body></html>"
CSS = b"body { background: url(/bg.png) }"
DATA = bytes(range(256)) * 4

class Handler(socketserver.StreamRequestHandler):
    def reply(self, body=b"", kind="text/plain", status="200 OK", length=None, headers=(), v="1.1"):
        lines = [f"HTTP/{v} {status}", f"Content-Type: {kind}", *headers]
        if length is not False:
            lines.append(f"Content-Length: {len(body) if length is None else length}")
        self.wfile.write("\r\n".join(lines).encode("latin-1") + b"\r\n\r\n" + body)

    def chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    def handle(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.rfile.readline()
            if not line:
                return
            head += line
        print(head.split(b"\r\n")[0].decode("latin-1"), flush=True)
        method, target, _ = head.decode("latin-1").split("\r\n")[0].split(" ")
        path, _, query = target.partition("?")
        fields = {}
        for line in head.decode("latin-1").split("\r\n")[1:-2]:
            name, _, value = line.partition(": ")
            fields[name.lower()] = value
        body = b""
        if "content-length" in fields:
            body = self.rfile.read(int(fields["content-length"]))
        elif "transfer-encoding" in fields:
            while size := int(self.rfile.readline(), 16):
                body += self.rfile.read(size)
                self.rfile.readline()
        chunked = ("Transfer-Encoding: chunked",)

        if path == "/":
            sent = HTML if method != "HEAD" else b""
            extra = ('ETag: "1"', "Accept-Ranges: bytes")
            self.reply(sent, "text/html", length=len(HTML), headers=extra)
        elif path == "/style.css":
            self.reply(CSS, "text/css; charset=utf-8")
        elif path == "/form":
            self.reply(f"{method} {fields.get('content-type')} {len(body)} ".encode() + body[:100])
        elif path == "/data":
            if "range" not in fields:
                return self.reply(DATA, "application/octet-stream", headers=('ETag: "d"',))
            a, b = map(int, fields["range"].removeprefix("bytes=").split("-"))
            part = (f"Content-Range: bytes {a}-{b}/{len(DATA)}",)
            kind = "text/html" if query else "application/octet-stream"
            self.reply(DATA[a:b + 1], kind, "206 Partial Content", headers=part)
        elif path == "/endless":
            self.reply(kind="text/event-stream", length=False, headers=chunked)
            try:
                for n in range(100000):
                    self.chunk(b"data: %d\n\n" % n)
                    time.sleep(0.02)
            except OSError:
                print("ENDED", flush=True)
        elif path == "/silent":
            self.reply(kind="text/event-stream", length=False, headers=chunked)
            self.chunk(b"data: 1\n\n")
            self.request.recv(1)
            print("ENDED", flush=True)
        elif path == "/flood":
            self.reply(kind="application/octet-stream", length=False, headers=chunked)
            sent = 0
            try:
                while sent < 1 << 30:
                    self.chunk(b"x" * 65536)
                    sent += 65536
                    print("SENT", sent, flush=True)
            except OSError:
                pass
        elif path == "/redirect":
            self.reply(status="302 Found", headers=(f"Location: {bytes.fromhex(query).decode()}",))
        elif path == "/redirects":
            places = ("Location: /ok", "Location: https://evil.example/")
            self.reply(status="302 Found", headers=places)
        elif path == "/status":
            self.reply(b"body", status=f"{query} Any", headers=("X-Own: 1",))
        elif path == "/unmodified":
            self.reply(status="304 Not Modified", length=12)
        elif path == "/both":
            self.reply(kind="text/plain", length=3, headers=chunked)
            self.wfile.write(b"4\r\nfour\r\n0\r\n\r\n")
        elif path == "/hostile":
            self.reply(b"<p>hi", "text/html", headers=(
                "Set-Cookie: a=b", "Clear-Site-Data: *", "Refresh: 0; url=https://evil.example",
                "Content-Security-Policy: default-src *", "Service-Worker-Allowed: /",
                "Access-Control-Allow-Origin: https://hub.example", "Cache-Control: public",
                "Access-Control-Allow-Credentials: true", "Referrer-Policy: unsafe-url",
                "Link: <https://evil.example/>; rel=preload", "Location: https://evil.example",
                "X-Content-Type-Options: none", "Strict-Transport-Security: max-age=1",
                "Alt-Svc: h2=evil.example", "WWW-Authenticate: Basic",
            ))
        elif path == "/gzip":
            data = gzip.compress(HTML)
            self.reply(data, "text/html", headers=("Content-Encoding: gzip",))
        elif path == "/gzip-cut":
            data = gzip.compress(HTML)[:-12]
            self.reply(data, "text/html", headers=("Content-Encoding: gzip",))
        elif path == "/gzip-twice":
            data = gzip.compress(gzip.compress(HTML))
            self.reply(data, "text/html", headers=("Content-Encoding: gzip, gzip",))
        elif path == "/gzip-bad":
            self.reply(b"no gzip", "text/plain", headers=("Content-Encoding: gzip",))
        elif path == "/br":
            self.reply(b"x", "text/plain", headers=("Content-Encoding: br",))
        elif path == "/bomb":
            data = gzip.compress(b"\0" * (64 << 20))
            self.reply(data, "text/html", headers=("Content-Encoding: gzip",))
        elif path == "/big":
            self.reply(b"<a href=/x>" + b" " * int(query), "text/html")
        elif path == "/big-chunked":
            self.reply(kind="text/html", length=False, headers=chunked)
            for _ in range(int(query) // 65536 + 1):
                self.chunk(b"a" * 65536)
            self.wfile.write(b"0\r\n\r\n")
        elif path == "/later":
            time.sleep(0.4)
            self.reply(b"late")
        elif path == "/slow":
            time.sleep(20)
        elif path == "/slow-body":
            self.reply(b"<p>", "text/html", length=100)
            time.sleep(20)
        elif path == "/no-read":
            time.sleep(20)
        elif path == "/reset":
            self.request.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        elif path == "/garbage":
            self.wfile.write(b"\x16\x03\x01<script>alert(1)</script>\r\n\r\n")
        elif path == "/no-colon":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nbroken\r\n\r\n")
        elif path == "/switch":
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\n\r\nhi")
        elif path == "/early-hints":
            self.wfile.write(b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n")
            self.reply(b"after")
        elif path == "/endless-header":
            self.wfile.write(b"HTTP/1.1 200 OK\r\n" + b"X: y\r\n" * 100000)
        elif path == "/bad-chunk":
            self.reply(kind="text/html", length=False, headers=chunked)
            self.wfile.write(b"zz\r\n<p>\r\n")
        elif path == "/short":
            self.reply(b"<p>", "text/html" if query else "text/plain", length=100)
        elif path == "/http10":
            self.reply(b"until the end", length=False, v="1.0")
        else:
            self.reply(head, "text/plain")

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

print("READY", flush=True)
Server(("", 8000), Handler).serve_forever()
"""


class People:
    """What the session knows about its participants."""

    def __init__(self) -> None:
        self.typists: set[tuple[uuid.UUID, uuid.UUID]] = set()
        self.absent: dict[tuple[uuid.UUID, uuid.UUID], float] = {}
        self.owner: uuid.UUID | None = SESSION

    def typist(self, session: uuid.UUID = SESSION) -> uuid.UUID:
        pid = uuid.uuid4()
        self.typists.add((session, pid))
        self.absent[session, pid] = 0
        return pid

    def may_type(self, session: uuid.UUID, pid: uuid.UUID) -> bool:
        return (session, pid) in self.typists

    def absent_seconds(self, session: uuid.UUID, pid: uuid.UUID) -> float:
        return self.absent.get((session, pid), float("inf"))

    def owns_machine(self, session: uuid.UUID) -> bool:
        return self.owner == session


class Clock:
    ahead = 0.0

    def __call__(self) -> float:
        return time.monotonic() + self.ahead


class Stack:
    """The proxy behind a real server, and the containers behind the proxy."""

    def __init__(self, machine: Machine) -> None:
        self.machine = machine
        self.clock = Clock()
        self.people = People()
        self.ports = PublishedPorts(machine, lambda: True, clock=self.clock)
        self.views = Views(
            self.ports,
            may_type=self.people.may_type,
            absent_seconds=self.people.absent_seconds,
            owns_machine=self.people.owns_machine,
        )
        self.address = ("127.0.0.1", 0)

    async def app(self, scope, receive, send) -> None:
        await self.views.http(scope, receive, send, base_url=BASE)

    async def __aenter__(self) -> "Stack":
        listening = socket.socket()
        listening.bind(self.address)
        self.address = listening.getsockname()
        config = uvicorn.Config(
            self.app, interface="asgi3", lifespan="off", log_config=None, access_log=False
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server._serve([listening]))
        while not self._server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *_: object) -> None:
        self._server.should_exit = self._server.force_exit = True
        await self._task

    def token(self, port: int = PORT) -> str:
        return self.views.open(SESSION, self.people.typist(), port)

    async def get(self, path: str, token: str | None = None, method: str = "GET", **kwargs):
        url = f"http://127.0.0.1:{self.address[1]}/collab/api/playground/view/"
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            return await client.request(method, url + (token or self.token()) + path, **kwargs)

    async def raw(self, request: bytes) -> bytes:
        """The answer to a request written as it is."""
        reader, writer = await asyncio.open_connection(*self.address)
        try:
            writer.write(request)
            async with asyncio.timeout(10):
                return await reader.read()
        finally:
            writer.close()

    async def target(self, target: str, *headers: str) -> str:
        """The answer to a GET of that request target."""
        lines = [f"GET {target} HTTP/1.1", "Host: hub.example", *headers, "Connection: close"]
        return (await self.raw("\r\n".join([*lines, "", ""]).encode("latin-1"))).decode("latin-1")

    async def log(self, name: str = "web") -> list[str]:
        return (await sh(self.machine, f"docker logs {name}")).splitlines()

    async def mark(self) -> int:
        return len(await self.log())

    async def ended(self, since: int) -> None:
        async with asyncio.timeout(5):
            while "ENDED" not in (await self.log())[since:]:  # noqa: ASYNC110
                await asyncio.sleep(0.05)


async def sh(machine: Machine, script: str) -> str:
    result = await machine.run(script, 30)
    assert result.exit_code == 0, result.stderr
    return result.stdout


def server(name: str, port: int) -> str:
    code = base64.b64encode(SERVER.encode()).decode()
    return (
        f"docker run -d --name {name} -p {port}:8000 -e CODE={code} python:3.12-alpine"
        " python -c 'import base64, os; exec(base64.b64decode(os.environ[\"CODE\"]))' > /dev/null"
    )


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def stack() -> AsyncIterator[Stack]:
    machine = Machine(load_playground_config(playground_env()))
    try:
        await connected(machine)
        await clean(machine)
        await sh(
            machine,
            f"{server('web', PORT)}; {server('other', OTHER)}; "
            f"docker run -d --name dead -p {DEAD}:8000 python:3.12-alpine sleep 600 > /dev/null; "
            "for n in web other; do until docker logs $n | grep -q READY; do sleep .05; done; done",
        )
        async with Stack(machine) as stack:
            yield stack
    finally:
        await machine.close()


def assert_isolated(response: httpx.Response, token: str | None) -> None:
    policy = response.headers["content-security-policy"]
    assert policy.startswith("sandbox allow-scripts allow-forms; default-src ")
    if token is None:
        assert "'none'; connect-src 'none'; form-action 'none'" in policy
    else:
        assert f"form-action {BASE}/api/playground/view/{token}/;" in policy
    assert response.headers.get_list("content-security-policy") == [policy]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["access-control-allow-origin"] == "*"
    assert "set-cookie" not in response.headers


def assert_error(
    response: httpx.Response, status: int, code: str, token: str | None = None
) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert f'data-code="{code}"' in response.text
    assert "<script" not in response.text
    assert_isolated(response, token)


# AC-13


async def test_a_page_is_shown_with_its_addresses_below_the_prefix(stack: Stack):
    token = stack.token()
    response = await stack.get("/", token)
    assert response.status_code == 200
    assert f"<a href=/collab/api/playground/view/{token}/about>" in response.text
    assert f'__PLAYGROUND_VIEW = "/collab/api/playground/view/{token}"' in response.text
    assert response.headers["content-type"] == "text/html"
    assert int(response.headers["content-length"]) == len(response.content)
    # They would describe the body the container sent.
    assert "etag" not in response.headers
    assert "accept-ranges" not in response.headers
    assert_isolated(response, token)


async def test_sub_resources(stack: Stack):
    token = stack.token()
    css = await stack.get("/style.css", token)
    assert css.text == f"body {{ background: url(/collab/api/playground/view/{token}/bg.png) }}"
    data = await stack.get("/data", token)
    assert data.content == bytes(range(256)) * 4
    assert data.headers["etag"] == '"d"'
    assert data.headers["content-length"] == "1024"
    for response in (css, data):
        assert_isolated(response, token)


@pytest.mark.parametrize("dest", ["document", "iframe", "frame", None, "empty", "script"])
async def test_the_script_goes_into_shown_html_only(stack: Stack, dest: str | None):
    headers = {} if dest is None else {"Sec-Fetch-Dest": dest}
    text = (await stack.get("/", headers=headers)).text
    assert ("__PLAYGROUND_VIEW" in text) is (dest not in ("empty", "script"))
    assert "/about>" in text
    assert "href=/about" not in text


async def test_a_form_post(stack: Stack):
    response = await stack.get("/form", method="POST", data={"name": "Ada"})
    assert response.text == "POST application/x-www-form-urlencoded 8 name=Ada"


async def test_a_body_of_unknown_length_is_streamed(stack: Stack):
    async def body() -> AsyncIterator[bytes]:
        for _ in range(64):
            yield b"z" * 65536

    response = await stack.get("/form", method="PUT", content=body())
    assert response.text.startswith(f"PUT None {64 * 65536} zzz")
    assert (await stack.get("/form", method="DELETE")).text == "DELETE None 0 "
    empty = await stack.get("/form", method="POST", content=b"")
    assert empty.text == "POST None 0 "


async def test_a_body_sent_slowly_is_not_a_slow_container(stack: Stack, monkeypatch):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.5)

    async def body() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"z"
            await asyncio.sleep(0.3)

    response = await stack.get("/form", method="POST", content=body())
    assert response.text == "POST None 4 zzzz"


async def test_a_range_request(stack: Stack):
    for path in ("/data", "/data?html"):  # a part is never rewritten
        response = await stack.get(path, headers={"Range": "bytes=10-19"})
        assert response.status_code == 206
        assert response.headers["content-range"] == "bytes 10-19/1024"
        assert response.content == bytes(range(10, 20))


async def test_head_and_answers_without_a_body(stack: Stack):
    head = await stack.get("/", method="HEAD")
    assert (head.status_code, head.content) == (200, b"")
    assert "content-length" not in head.headers
    assert (await stack.get("/data", method="HEAD")).headers["content-length"] == "1024"
    assert (await stack.get("/unmodified")).status_code == 304
    assert (await stack.get("/status?404")).status_code == 404
    assert (await stack.get("/status?500")).text == "body"


async def test_an_endless_response_arrives_as_it_is_sent_and_ends_with_its_reader(stack: Stack):
    mark = await stack.mark()
    for path, lines in (("/endless", 5), ("/silent", 1)):
        url = f"http://127.0.0.1:{stack.address[1]}/api/playground/view/{stack.token()}{path}"
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(trust_env=False) as client,
            client.stream("GET", url) as response,
        ):
            seen = 0
            async for line in response.aiter_lines():
                seen += line.startswith("data: ")
                if seen == lines:
                    break
        await stack.ended(mark)
        mark = await stack.mark()


async def test_an_endless_response_outlives_the_time_for_an_answer(stack: Stack, monkeypatch):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.3)
    answer = stack.raw(
        f"GET /api/playground/view/{stack.token()}/endless HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    )
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1):
            await answer


async def test_a_reader_that_stops_reading_holds_the_container_back(stack: Stack):
    mark = await stack.mark()
    reader, writer = await asyncio.open_connection(*stack.address, limit=1024)
    writer.write(
        f"GET /api/playground/view/{stack.token()}/flood HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    )
    await reader.read(100)
    before = -1
    async with asyncio.timeout(10):
        while (sent := len((await stack.log())[mark:])) != before:
            before = sent
            await asyncio.sleep(0.3)
    writer.close()
    assert 0 < sent < 16 * 64  # 64 MB of the 1 GB


async def test_two_requests_do_not_wait_for_each_other(stack: Stack):
    token = stack.token()
    slow = asyncio.create_task(stack.get("/slow", token))
    async with asyncio.timeout(3):
        assert (await stack.get("/", token)).status_code == 200
    slow.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await slow


async def test_http_1_0_until_the_end(stack: Stack):
    assert (await stack.get("/http10")).text == "until the end"
    assert (await stack.get("/early-hints")).text == "after"
    assert (await stack.get("/both")).text == "four"


async def test_a_container_that_compresses_anyway(stack: Stack):
    token = stack.token()
    response = await stack.get("/gzip", token)
    assert f"href=/collab/api/playground/view/{token}/about" in response.text
    assert "content-encoding" not in response.headers


@pytest.mark.parametrize("path", ["/big?", "/big-chunked?"])
async def test_html_over_five_megabytes_is_passed_on_unchanged(stack: Stack, path: str):
    response = await stack.get(path + str(MAX_REWRITE_BYTES))
    assert len(response.content) > MAX_REWRITE_BYTES
    assert "__PLAYGROUND_VIEW" not in response.text[:10000]
    assert response.text.startswith(("<a href=/x>", "aaaa"))


async def test_preflights_are_answered_by_the_proxy(stack: Stack):
    mark = await stack.mark()
    token = stack.token()
    asked = {"Origin": "null", "Access-Control-Request-Method": "PUT"}
    response = await stack.get("/form", token, method="OPTIONS", headers=asked)
    assert (response.status_code, response.content) == (204, b"")
    assert "PUT" in response.headers["access-control-allow-methods"]
    assert response.headers["access-control-allow-headers"] == "*"
    assert_isolated(response, token)
    assert await stack.mark() == mark
    assert (await stack.get("/form", token, method="OPTIONS")).text.startswith("OPTIONS")


# AC-15


async def test_tokens_are_long_unguessable_and_separate(stack: Stack):
    pid = stack.people.typist()
    tokens = {stack.views.open(SESSION, pid, port) for port in (PORT, OTHER)}
    tokens |= {stack.token() for _ in range(20)}
    assert len(tokens) == 22
    assert all(len(token) == 43 for token in tokens)  # 32 bytes


async def test_a_token_opens_its_own_port_only(stack: Stack):
    mark = await stack.mark()
    token = stack.token(OTHER)
    assert (await stack.get("/mine", token)).text.startswith("GET /mine HTTP/1.1")
    assert await stack.mark() == mark
    assert (await stack.log("other"))[-1] == "GET /mine HTTP/1.1"


async def test_whoever_may_not_gets_403_and_nothing_reaches_the_container(stack: Stack):
    people = stack.people
    mark = await stack.mark()

    watcher = uuid.uuid4()
    people.absent[SESSION, watcher] = 0
    refused = [stack.views.open(SESSION, watcher, PORT)]

    withdrawn = people.typist()
    refused.append(stack.views.open(SESSION, withdrawn, PORT))
    people.typists.remove((SESSION, withdrawn))

    gone = people.typist()
    refused.append(stack.views.open(SESSION, gone, PORT))
    people.absent[SESSION, gone] = 61

    removed = people.typist()
    refused.append(stack.views.open(SESSION, removed, PORT))
    del people.absent[SESSION, removed]

    # A session that does not own the machine, and one that no longer does.
    refused.append(stack.views.open(SESSION_2, people.typist(SESSION_2), PORT))

    revoked = people.typist()
    refused.append(stack.views.open(SESSION, revoked, PORT))
    stack.views.revoke(participant_id=revoked)

    valid = stack.token()
    unknown = ["A" * 43, "x", "..", valid[:-1], valid + "A", valid.swapcase(), valid + "%00"]
    for token in refused + unknown:
        for method in ("GET", "POST", "OPTIONS"):
            response = await stack.get("/form?secret", token, method=method)
            assert_error(response, 403, "revoked")
    assert await stack.mark() == mark

    people.owner = SESSION_2
    try:
        assert_error(await stack.get("/", valid), 403, "revoked")
        people.owner = None
        assert_error(await stack.get("/", valid), 403, "revoked")
    finally:
        people.owner = SESSION
    assert await stack.mark() == mark
    assert (await stack.get("/", valid)).status_code == 200


async def test_a_short_absence_is_a_reload(stack: Stack):
    pid = stack.people.typist()
    token = stack.views.open(SESSION, pid, PORT)
    stack.people.absent[SESSION, pid] = 60
    assert (await stack.get("/", token)).status_code == 200
    stack.people.absent[SESSION, pid] = 60.1
    assert_error(await stack.get("/", token), 403, "revoked")


async def test_revoking_by_participant_session_and_port(stack: Stack):
    people, views = stack.people, stack.views
    one, two, elsewhere = people.typist(), people.typist(), people.typist(SESSION_2)

    def opened() -> list[str]:
        mine = [views.open(SESSION, one, PORT), views.open(SESSION, one, OTHER)]
        return [*mine, views.open(SESSION, two, PORT), views.open(SESSION_2, elsewhere, PORT)]

    async def left(tokens: list[str]) -> list[bool]:
        seen = [(await stack.get("/", token)).status_code for token in tokens[:3]]
        people.owner = SESSION_2
        seen.append((await stack.get("/", tokens[3])).status_code)
        people.owner = SESSION
        assert set(seen) <= {200, 403}
        return [status == 200 for status in seen]

    for target, expected in (
        ({"participant_id": one}, [False, False, True, True]),
        ({"participant_id": one, "port": PORT}, [False, True, True, True]),
        ({"session_id": SESSION}, [False, False, False, True]),
        ({"port": PORT}, [False, True, False, False]),
        ({"session_id": SESSION, "port": PORT}, [False, True, False, True]),
        ({"participant_id": uuid.uuid4()}, [True, True, True, True]),
    ):
        tokens = opened()
        assert await left(tokens) == [True] * 4
        views.revoke(**target)
        assert await left(tokens) == expected, target
    with pytest.raises(ValueError):
        views.revoke()


async def test_opening_a_port_again_ends_the_earlier_token(stack: Stack):
    pid = stack.people.typist()
    old, new = (stack.views.open(SESSION, pid, PORT) for _ in range(2))
    assert_error(await stack.get("/", old), 403, "revoked")
    assert (await stack.get("/", new)).status_code == 200


async def test_permission_withdrawn_while_the_port_list_is_read(stack: Stack, monkeypatch):
    """The check is repeated after every wait."""
    mark = await stack.mark()
    pid = stack.people.typist()
    token = stack.views.open(SESSION, pid, PORT)
    reading, go_on = asyncio.Event(), asyncio.Event()
    original = stack.ports.socket

    async def held(port: object):
        path = await original(port)
        reading.set()
        await go_on.wait()
        return path

    monkeypatch.setattr(stack.ports, "socket", held)
    request = asyncio.create_task(stack.get("/", token))
    await asyncio.wait_for(reading.wait(), 5)
    stack.people.typists.remove((SESSION, pid))
    go_on.set()
    assert_error(await request, 403, "revoked")
    assert await stack.mark() == mark


async def test_permission_withdrawn_while_the_container_thinks(stack: Stack):
    pid = stack.people.typist()
    token = stack.views.open(SESSION, pid, PORT)
    request = asyncio.create_task(stack.get("/later", token))
    await asyncio.sleep(0.2)
    stack.people.typists.remove((SESSION, pid))
    assert_error(await request, 403, "revoked")


# AC-16


@pytest.mark.parametrize(
    "path",
    [
        "//host/x",
        "///host",
        "/../x",
        "/../../../../api/home",
        "/..%2f..%2f..%2fapi/home",
        "/..%2F..%2Fx",
        "/%2e%2e/%2e%2e/x",
        "/%2e%2e%2fx",
        "/%252e%252e%252f",
        "/..%5c..%5cx",
        "/..\\..\\x",
        "/a%2fb",
        "/%2f%2fhost/x",
        "/a;b=c",
        "/@127.0.0.1:22/",
        "/user:pw@host:22/x",
        "/:8081/",
        "/http://127.0.0.1:8081/x",
        "/http:%2f%2f127.0.0.1:8081/x",
        "/%00",
        "/%0d%0aHost:%20evil",
        "/%0d%0a%0d%0aGET%20/smuggled%20HTTP/1.1",
        "/%C3%A4",
        "/q?a=//host&b=%2f..#",
        "/x?http://127.0.0.1:8081/?y?z",
        "/x?%0d%0aX:%20y",
        "/*",
        "/api/playground/view/AAAA/x",
    ],
)
async def test_a_crafted_path_is_only_that_ports_path(stack: Stack, path: str):
    """The container gets the bytes as sent: nothing is decoded, resolved or routed by."""
    before = await stack.log("other")
    token = stack.token()
    answer = await stack.target(f"/collab/api/playground/view/{token}{path}")
    head, _, body = answer.partition("\r\n\r\n")
    assert head.startswith("HTTP/1.1 200 ")
    lines = body.split("\r\n")
    assert lines[0] == f"GET {path.partition('#')[0]} HTTP/1.1"
    assert [line for line in lines if line.lower().startswith("host:")] == ["Host: localhost:8080"]
    assert await stack.log("other") == before


async def test_a_path_that_names_another_token_after_dots_is_the_first_tokens(stack: Stack):
    before = await stack.log("other")
    other, mine = stack.token(OTHER), stack.token()
    for tail in (f"/../{other}/x", f"/..%2f{other}/x", f"/%2e%2e/{other}/x"):
        answer = await stack.target(f"/api/playground/view/{mine}{tail}")
        assert f"GET {tail} HTTP/1.1" in answer
    assert await stack.log("other") == before


async def test_an_encoded_token_or_route_is_no_token(stack: Stack):
    mark = await stack.mark()
    token = stack.token()
    view = "/api/playground/view/"
    for target in (
        f"{view}%{ord(token[0]):02x}{token[1:]}/x",
        f"{view}{token}%2fx",
        f"{view}{token}%2f..%2fx",
        f"{view}x/../{token}/x",
        f"{view}/{token}/x",
        f"{view}{token}",
        f"{view}{token}?x",
        f"{view}{token};a/x",
        f"/api/playground/%76iew/{token}/x",
        f"/api%2fplayground/view/{token}/x",
        f"/api/playground/view%2f{token}/x",
        f"/x?/api/playground/view/{token}/x",
        "/",
    ):
        answer = await stack.target(target)
        assert answer.startswith("HTTP/1.1 403 "), target
        assert 'data-code="revoked"' in answer
        assert "sandbox allow-scripts allow-forms; default-src 'none'" in answer.lower()
    assert await stack.mark() == mark


async def test_crafted_hosts_and_absolute_form_reach_only_that_port(stack: Stack):
    before = await stack.log("other")
    for headers in (
        ("X-Forwarded-Host: 127.0.0.1:8081", "X-Forwarded-For: 10.0.0.1", "Forwarded: host=evil"),
        ("X-Host: evil", "X-Original-URL: /secret", "X-Rewrite-URL: /secret", "X-Real-IP: 1.1.1.1"),
        ("Proxy-Authorization: Basic x", "Proxy-Connection: keep-alive", "Via: 1.1 x"),
        ("X-HTTP-Method-Override: DELETE", "Content-Location: http://127.0.0.1:8081/"),
    ):
        answer = await stack.target(f"/api/playground/view/{stack.token()}/headers", *headers)
        body = answer.partition("\r\n\r\n")[2]
        assert body.startswith("GET /headers HTTP/1.1\r\n")
        sent = {line.partition(":")[0].lower() for line in body.split("\r\n")[1:] if line}
        assert sent <= {"host", "accept-encoding", "content-location"}
    for start in ("http://127.0.0.1:8081", "http://evil@127.0.0.1:8081", "http://hub.example"):
        answer = await stack.target(f"{start}/api/playground/view/{stack.token()}/absolute")
        assert "GET /absolute HTTP/1.1\r\nHost: localhost:8080\r\n" in answer
    for host in ("127.0.0.1:8081", "evil.example", "localhost:22", "a, b", "x/y@z"):
        request = f"GET /api/playground/view/{stack.token()}/h HTTP/1.1\r\nHost: {host}\r\n"
        answer = await stack.raw(f"{request}Connection: close\r\n\r\n".encode())
        assert b"GET /h HTTP/1.1\r\nHost: localhost:8080\r\n" in answer
    assert await stack.log("other") == before


async def test_a_request_smuggled_in_a_body_stays_a_body(stack: Stack):
    """Two lengths, or a chunked body behind a length: never a second request upstream."""
    path = f"/api/playground/view/{stack.token()}/form"
    inner = b"GET /smuggled HTTP/1.1\r\nHost: x\r\n\r\n"
    mark = await stack.mark()
    for fields in (
        f"Content-Length: {len(inner)}\r\nTransfer-Encoding: chunked",
        "Content-Length: 4\r\nContent-Length: 40",
        "Transfer-Encoding: chunked\r\nTransfer-Encoding: identity",
        "Content-Length: +4",
        "Content-Length: 4, 4",
        "Transfer-Encoding: xchunked",
    ):
        request = f"POST {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n{fields}\r\n\r\n"
        await stack.raw(request.encode() + b"0\r\n\r\n" + inner)
    assert not [line for line in (await stack.log())[mark:] if "smuggled" in line]


@pytest.mark.parametrize("method", ["TRACE", "CONNECT", "PROPFIND", "PURGE"])
async def test_other_methods_are_refused(stack: Stack, method: str):
    mark = await stack.mark()
    token = stack.token()
    target = "x:1" if method == "CONNECT" else f"/api/playground/view/{token}/x"
    answer = await stack.raw(
        f"{method} {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()
    )
    assert answer.split(b" ")[1][:1] == b"4"
    assert await stack.mark() == mark


@pytest.mark.parametrize("port", [22, 80, 2375, 8999])
async def test_a_port_nobody_publishes(stack: Stack, port: int):
    token = stack.token(port)
    assert_error(await stack.get("/", token), 404, "port_not_published", token)


async def test_a_port_that_stops_and_returns(stack: Stack):
    token = stack.token(8083)
    run = "docker run -d --name late -p 8083:80 nginx:alpine-slim"
    await sh(
        stack.machine,
        f"{run}; until wget -qO /dev/null http://127.0.0.1:8083/; do sleep .05; done",
    )
    stack.clock.ahead += 3
    assert "Welcome to nginx" in (await stack.get("/", token)).text
    await sh(stack.machine, "docker stop -t 0 late")
    stack.clock.ahead += 3
    assert_error(await stack.get("/", token), 404, "port_not_published", token)


@pytest.mark.parametrize(
    ("location", "where"),
    [
        ("/there?a=b#c", "there?a=b#c"),
        ("there", "there"),
        ("../../x", "x"),
        ("http://localhost:8080/there", "there"),
        ("http://127.0.0.1:8080", ""),
    ],
)
async def test_a_redirect_to_the_same_port_stays_below_the_prefix(
    stack: Stack, location: str, where: str
):
    token = stack.token()
    response = await stack.get(f"/redirect?{location.encode().hex()}", token)
    assert response.status_code == 302
    assert response.headers["location"] == f"{BASE}/api/playground/view/{token}/{where}"
    assert_isolated(response, token)


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/<script>alert(1)</script>",
        'https://evil.example/"onload=x',
        "//evil.example/",
        "http://localhost:8081/",
        "http://localhost:22/",
        "https://localhost:8080/",
        "http://localhost:8080@evil.example/",
        "http://127.0.0.1:8080.evil.example/",
        "javascript:alert(1)",
        "\\\\evil.example",
        "/..%2f..%2fapi/home",
        "https://evil.example/" + "a" * 5000,
    ],
)
async def test_a_redirect_elsewhere_names_the_target_as_text(stack: Stack, location: str):
    before = await stack.log("other")
    token = stack.token()
    response = await stack.get(f"/redirect?{location.encode().hex()}", token)
    assert_error(response, 502, "redirect", token)
    assert "location" not in response.headers
    text = html.unescape(response.text)
    assert location[:200] in text
    assert '"onload' not in response.text
    assert len(response.text) < 3000
    assert "<a" not in response.text
    assert await stack.log("other") == before


async def test_one_of_two_redirects_leads_elsewhere(stack: Stack):
    token = stack.token()
    assert_error(await stack.get("/redirects", token), 502, "redirect", token)


# AC-27


async def test_the_container_receives_no_sign_in_data(stack: Stack):
    token = stack.token()
    response = await stack.get(
        "/headers",
        token,
        headers={
            "Cookie": "session=SECRET; KEYCLOAK_IDENTITY=SECRET",
            "Authorization": "Bearer SECRET",
            "Proxy-Authorization": "Basic SECRET",
            "X-Rejoin-Token": "SECRET",
            "X-CSRF-Token": "SECRET",
            "X-Forwarded-User": "SECRET",
            "Referer": "https://hub.example/collab/SECRET",
            "Origin": "https://hub.example",
            "Accept": "text/html",
            "Accept-Encoding": "gzip, br",
            "Accept-Language": "de",
            "User-Agent": "Browser/1",
            "Sec-Fetch-Site": "same-origin",
            "If-None-Match": '"a"',
            "X-Custom": "SECRET",
        },
    )
    lines = response.text.strip().split("\r\n")
    assert "SECRET" not in response.text
    assert token not in response.text
    assert "hub.example" not in response.text
    assert lines[0] == "GET /headers HTTP/1.1"
    assert sorted(line.lower() for line in lines[1:]) == [
        "accept-encoding: identity",
        "accept-language: de",
        "accept: text/html",
        "host: localhost:8080",
        'if-none-match: "a"',
        "origin: http://localhost:8080",
        "user-agent: browser/1",
    ]


async def test_nothing_the_container_sends_weakens_the_isolation(stack: Stack):
    token = stack.token()
    response = await stack.get("/hostile", token)
    assert response.status_code == 200
    assert_isolated(response, token)
    assert set(response.headers) == {
        "date",
        "server",
        "content-type",
        "content-length",
        "content-security-policy",
        "cache-control",
        "x-content-type-options",
        "referrer-policy",
        "permissions-policy",
        "access-control-allow-origin",
    }


@pytest.mark.parametrize("path", ["/slow", "/slow-body"])
async def test_a_slow_container(stack: Stack, monkeypatch, path: str):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.3)
    token = stack.token()
    assert_error(await stack.get(path, token), 504, "slow", token)


async def test_a_container_that_does_not_take_the_body(stack: Stack, monkeypatch):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.5)
    token = stack.token()

    async def body() -> AsyncIterator[bytes]:
        for _ in itertools.repeat(None, 1000):
            yield b"z" * 65536

    with contextlib.suppress(httpx.WriteError, httpx.ReadError):
        response = await stack.get(
            "/no-read", token, method="POST", content=body(), headers={"Content-Length": "65536000"}
        )
        assert_error(response, 504, "slow", token)


@pytest.mark.parametrize(
    "path",
    [
        "/reset",
        "/garbage",
        "/no-colon",
        "/switch",
        "/endless-header",
        "/bad-chunk",
        "/short?html",
        "/status?600",
        "/status?999",
        "/status?42",
        "/gzip-cut",
        "/gzip-twice",
        "/gzip-bad",
        "/br",
    ],
)
async def test_a_broken_answer(stack: Stack, path: str):
    token = stack.token()
    assert_error(await stack.get(path, token), 502, "broken", token)


async def test_a_port_nothing_listens_behind(stack: Stack):
    token = stack.token(DEAD)
    assert_error(await stack.get("/", token), 502, "broken", token)


async def test_an_answer_cut_short_after_its_start_is_not_taken_as_whole(stack: Stack):
    with pytest.raises(httpx.RemoteProtocolError):
        await stack.get("/short")


async def test_a_compressed_bomb_is_not_unpacked_into_memory(stack: Stack, monkeypatch):
    """64 MB of zeros in 64 KB; HTML over the limit is passed on piece by piece."""
    sizes: list[int] = []
    original = stack.views.http

    async def measured(scope, receive, send, *, base_url: str) -> None:
        async def note(message) -> None:
            sizes.append(len(message.get("body", b"")))
            await send(message)

        await original(scope, receive, note, base_url=base_url)

    monkeypatch.setattr(stack.views, "http", measured)
    url = f"http://127.0.0.1:{stack.address[1]}/api/playground/view/{stack.token()}/bomb"
    total = 0
    async with (
        httpx.AsyncClient(timeout=15, trust_env=False) as client,
        client.stream("GET", url) as response,
    ):
        async for chunk in response.aiter_bytes():
            total += len(chunk)
    assert total == 64 << 20
    assert max(sizes) <= MAX_REWRITE_BYTES + 256 * 1024


async def test_a_lost_link_is_an_isolated_error_page():
    machine = Machine(load_playground_config(playground_env()))
    async with Stack(machine) as down:
        token = down.token()
        assert_error(await down.get("/", token), 404, "port_not_published", token)


async def test_an_unexpected_failure_is_isolated_and_silent(stack: Stack, monkeypatch, caplog):
    def fails(*_: object, **__: object) -> bytes:
        raise RuntimeError("SECRET detail")

    monkeypatch.setattr(pages, "rewrite_body", fails)
    token = stack.token()
    response = await stack.get("/", token)
    assert_error(response, 502, "broken", token)
    assert "SECRET" not in response.text
    assert "SECRET" not in caplog.text
    assert token not in caplog.text


async def test_a_public_address_no_policy_can_name_fails_closed(stack: Stack):
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    path = f"/api/playground/view/{stack.token()}/".encode()
    scope = {"type": "http", "method": "GET", "raw_path": path, "query_string": b"", "headers": []}
    mark = await stack.mark()
    await stack.views.http(scope, receive, send, base_url="https://x; default-src *")
    policy = dict(sent[0]["headers"])[b"content-security-policy"]
    assert b"default-src 'none'" in policy
    assert sent[0]["status"] == 502
    for value in (None, b""):
        sent.clear()
        await stack.views.http({**scope, "raw_path": value}, receive, send, base_url=BASE)
        assert sent[0]["status"] == 403
    assert await stack.mark() == mark
