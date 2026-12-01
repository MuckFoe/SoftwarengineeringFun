"""Spec 023 task 33: WebSockets through the browser view, and what `revoke` and the port list end
(AC-13, AC-15). Real containers on the real test machine, a real server in front."""

import asyncio
import base64
import contextlib
import time
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.playground import pages
from app.playground.config import load_playground_config
from app.playground.machine import Machine
from app.playground.samples import Samples
from tests.integration.playground_fixtures import clean, connected, playground_env
from tests.integration.test_playground_proxy import (
    BASE,
    OTHER,
    PORT,
    SESSION,
    SESSION_2,
    Stack,
    assert_error,
    assert_isolated,
    server,
    sh,
)

pytestmark = pytest.mark.asyncio(loop_scope="module")

SAMPLE = 8090
WS, MOVING = 8091, 8092
# The time a stream may outlive the permission.
END_SECONDS = 1

# Frames by hand, to be able to misbehave. Prints the head of each request and how it ended.
SERVER = r"""
import base64, hashlib, socketserver, time

class Handler(socketserver.StreamRequestHandler):
    def frame(self, data, kind=1):
        size = len(data)
        if size < 126:
            length = bytes([size])
        elif size < 65536:
            length = bytes([126]) + size.to_bytes(2)
        else:
            length = bytes([127]) + size.to_bytes(8)
        self.wfile.write(bytes([0x80 | kind]) + length + data)

    def frames(self):
        while len(head := self.rfile.read(2)) == 2:
            size = head[1] & 0x7F
            if size >= 126:
                size = int.from_bytes(self.rfile.read(2 if size == 126 else 8))
            mask = self.rfile.read(4)
            data = self.rfile.read(size)
            yield head[0] & 15, bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))

    def handle(self):
        try:
            self.answer()
        except OSError:
            pass
        print("ENDED", flush=True)

    def answer(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.rfile.readline()
            if not line:
                return
            head += line
        text = head.decode("latin-1")
        print(text.split("\r\n")[0], flush=True)
        path, _, query = text.split(" ")[1].partition("?")
        fields = {}
        for line in text.split("\r\n")[1:-2]:
            name, _, value = line.partition(": ")
            fields[name.lower()] = value
        if path == "/refuse":
            self.wfile.write(b"HTTP/1.1 403 No\r\nSet-Cookie: a=b\r\nContent-Length: 2\r\n\r\nno")
            return
        if path == "/redirect":
            self.wfile.write(b"HTTP/1.1 302 Found\r\nLocation: /echo\r\nContent-Length: 0\r\n\r\n")
            return
        if path == "/slow":
            time.sleep(20)
            return
        key = fields["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        lines = ["HTTP/1.1 101 Switching Protocols", "Upgrade: websocket", "Connection: Upgrade"]
        lines.append("Sec-WebSocket-Accept: " + accept)
        if path == "/sub":
            lines.append("Sec-WebSocket-Protocol: " + query)
        if path == "/extension":
            lines.append("Sec-WebSocket-Extensions: permessage-deflate")
        if path == "/cookie":
            lines.append("Set-Cookie: a=b")
        if path == "/late":
            time.sleep(0.5)
        self.wfile.write("\r\n".join([*lines, "", ""]).encode())
        if path == "/head":
            self.frame(head)
        elif path == "/big":
            self.frame(b"x" * int(query))
        elif path == "/close":
            self.frame((int(query)).to_bytes(2) + b"why", 8)
        elif path == "/drop":
            return
        elif path == "/bad-text":
            self.frame(b"\xff\xfe")
        elif path == "/flood":
            for n in range(1 << 14):
                self.frame(b"x" * 65536)
                print("SENT", flush=True)
        elif path == "/no-read":
            time.sleep(20)
        for kind, data in self.frames():
            if kind == 8:
                print("CLOSE", int.from_bytes(data[:2]), flush=True)
                self.frame(data, 8)
                return
            if kind in (1, 2):
                self.frame(data, kind)

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

print("READY", flush=True)
Server(("", 8000), Handler).serve_forever()
"""


def ws_server(name: str, port: int) -> str:
    code = base64.b64encode(SERVER.encode()).decode()
    return server(name, port).replace(server(name, port).split("CODE=")[1].split(" ")[0], code)


class Sockets(Stack):
    """The stack, with the socket side of the proxy as well."""

    async def app(self, scope, receive, send) -> None:
        serve = self.views.websocket if scope["type"] == "websocket" else self.views.http
        await serve(scope, receive, send, base_url=BASE)

    def url(self, path: str, token: str | None = None) -> str:
        token = token or self.token(WS)
        return f"ws://127.0.0.1:{self.address[1]}/collab/api/playground/view/{token}{path}"

    def ws(self, path: str, token: str | None = None, **kwargs) -> connect:
        return connect(self.url(path, token), proxy=None, open_timeout=10, **kwargs)

    async def refusal(self, path: str, token: str | None = None, **kwargs) -> httpx.Response:
        """The answer to a socket that does not open."""
        with pytest.raises(InvalidStatus) as refused:
            await self.ws(path, token, **kwargs)
        raw = refused.value.response
        return httpx.Response(
            raw.status_code, headers=list(raw.headers.raw_items()), content=bytes(raw.body)
        )


async def closed(ws: ClientConnection) -> int | None:
    """The code with which `ws` is closed, and it must be soon."""
    async with asyncio.timeout(END_SECONDS):
        with contextlib.suppress(ConnectionClosed):
            while True:
                await ws.recv()
    return ws.close_code


async def echoes(ws: ClientConnection, text: str = "still here") -> bool:
    async with asyncio.timeout(5):
        await ws.send(text)
        return await ws.recv() == text


@contextlib.asynccontextmanager
async def endless(stack: Stack, token: str, path: str = "/endless") -> AsyncIterator[asyncio.Task]:
    """A response being read; the task ends when the response does."""
    started = asyncio.Event()

    async def read() -> None:
        url = f"http://127.0.0.1:{stack.address[1]}/api/playground/view/{token}{path}"
        async with (
            httpx.AsyncClient(timeout=30, trust_env=False) as client,
            client.stream("GET", url) as response,
        ):
            assert response.status_code == 200
            async for _ in response.aiter_raw():
                started.set()

    task = asyncio.create_task(read())
    try:
        async with asyncio.timeout(10):
            waiting = asyncio.create_task(started.wait())
            await asyncio.wait({waiting, task}, return_when=asyncio.FIRST_COMPLETED)
            waiting.cancel()
        assert not task.done(), task.exception()
        yield task
    finally:
        task.cancel()
        await asyncio.wait([task])


async def cut(task: asyncio.Task) -> None:
    """The response ends soon, and is not taken for a complete one."""
    done, _ = await asyncio.wait([task], timeout=END_SECONDS)
    assert done, "still open"
    assert isinstance(task.exception(), httpx.RemoteProtocolError)


async def until(stack: Stack, line: str, since: int, name: str = "ws") -> None:
    async with asyncio.timeout(5):
        while line not in (await stack.log(name))[since:]:  # noqa: ASYNC110
            await asyncio.sleep(0.05)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def stack() -> AsyncIterator[Sockets]:
    machine = Machine(load_playground_config(playground_env()))
    try:
        await connected(machine)
        await clean(machine)
        await Samples(machine).ensure()
        await sh(
            machine,
            f"{server('web', PORT)}; {server('other', OTHER)}; {ws_server('ws', WS)}; "
            "cd ~/samples/web-app && docker build -q -t web-app . > /dev/null && "
            f"docker run -d --rm --name web-app -p {SAMPLE}:8000 web-app > /dev/null; "
            "for n in web other ws; do until docker logs $n | grep -q READY; do sleep .05; done;"
            f" done; until wget -qO /dev/null http://127.0.0.1:{SAMPLE}/; do sleep .05; done",
        )
        async with Sockets(machine) as stack:
            yield stack
    finally:
        await machine.close()


# AC-13: the sample's WebSocket, and the rules of the relay


async def test_the_samples_socket_echoes_through_the_view(stack: Sockets):
    async with stack.ws("/echo", stack.token(SAMPLE)) as ws:
        assert await echoes(ws, "hello é")
        await ws.send(bytes(range(256)))
        assert await ws.recv() == bytes(range(256))
        big = "y" * (pages.MAX_MESSAGE_BYTES - 1)
        assert await echoes(ws, big)


async def test_the_container_gets_the_allowed_headers_only(stack: Sockets):
    token = stack.token(WS)
    async with stack.ws(
        "/head?a=b%2f..%2fc",
        token,
        origin="null",
        subprotocols=["one"],
        additional_headers={
            "Cookie": "session=SECRET",
            "Authorization": "Bearer SECRET",
            "Referer": "https://hub.example/SECRET",
            "X-Forwarded-For": "1.2.3.4",
            "X-Own": "SECRET",
            "Accept-Language": "de",
            "Content-Type": "SECRET",
        },
    ) as ws:
        head = (await ws.recv()).lower()
    lines = head.split("\r\n")
    assert lines[0] == "get /head?a=b%2f..%2fc http/1.1"
    names = [line.partition(":")[0] for line in lines[1:] if line]
    assert sorted(names) == sorted(
        [
            *("host", "origin", "user-agent", "accept-language", "accept-encoding"),
            *("upgrade", "connection", "sec-websocket-key", "sec-websocket-version"),
            "sec-websocket-protocol",
        ]
    )
    assert f"host: localhost:{WS}" in lines
    assert f"origin: http://localhost:{WS}" in lines
    assert "secret" not in head and token.lower() not in head


async def test_the_containers_headers_stay_behind(stack: Sockets):
    async with stack.ws("/cookie") as ws:
        assert "set-cookie" not in ws.response.headers
        assert await echoes(ws)


@pytest.mark.parametrize("path", ["//evil.example/head", "/head;a=b", "/..%2f..%2fhead", "/%00"])
async def test_the_path_is_passed_on_as_it_is(stack: Sockets, path: str):
    mark = len(await stack.log("ws"))
    async with stack.ws(path):
        pass
    await until(stack, f"GET {path} HTTP/1.1", mark)


async def test_subprotocols(stack: Sockets):
    async with stack.ws("/sub?two", subprotocols=["one", "two"]) as ws:
        assert ws.subprotocol == "two"
    async with stack.ws("/echo", subprotocols=["one"]) as ws:
        assert ws.subprotocol is None
    # One that nobody asked for.
    token = stack.token(WS)
    assert_error(
        await stack.refusal("/sub?three", token, subprotocols=["one"]), 502, "broken", token
    )
    assert_error(await stack.refusal("/sub?three", token), 502, "broken", token)


@pytest.mark.parametrize("path", ["/refuse", "/redirect", "/extension"])
async def test_a_container_that_does_not_open_it(stack: Sockets, path: str):
    token = stack.token(WS)
    mark = len(await stack.log("ws"))
    answer = await stack.refusal(path, token)
    assert_error(answer, 502, "broken", token)
    assert not any("/echo" in line for line in (await stack.log("ws"))[mark:]), "redirect followed"


async def test_a_container_that_never_opens_it(stack: Sockets, monkeypatch):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.4)
    token = stack.token(WS)
    assert_error(await stack.refusal("/slow", token), 504, "slow", token)


async def test_an_open_socket_outlives_the_time_for_an_answer(stack: Sockets, monkeypatch):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.4)
    async with stack.ws("/echo") as ws:
        await asyncio.sleep(0.8)
        assert await echoes(ws)


async def test_messages_have_a_limit_in_both_directions(stack: Sockets):
    limit = pages.MAX_MESSAGE_BYTES
    async with stack.ws(f"/big?{limit}", max_size=None) as ws:
        assert len(await ws.recv()) == limit
        assert await echoes(ws)
    async with stack.ws(f"/big?{limit + 1}", max_size=None) as ws:
        assert await closed(ws) == 1009
    mark = len(await stack.log("ws"))
    async with stack.ws("/echo", max_size=None) as ws:
        # Counted in bytes, not in characters.
        await ws.send("é" * (limit // 2 + 1))
        assert await closed(ws) == 1009
    await until(stack, "ENDED", mark)


@pytest.mark.parametrize(("sent", "seen"), [(1000, 1000), (4321, 4321), (1001, 1001)])
async def test_close_codes_pass_both_ways(stack: Sockets, sent: int, seen: int):
    async with stack.ws(f"/close?{sent}") as ws:
        assert await closed(ws) == seen
        assert ws.close_reason == "why"
    mark = len(await stack.log("ws"))
    async with stack.ws("/echo") as ws:
        await ws.close(sent)
    await until(stack, f"CLOSE {seen}", mark)
    await until(stack, "ENDED", mark)


@pytest.mark.parametrize("path", ["/drop", "/bad-text", "/close?1005", "/close?99"])
async def test_a_container_that_breaks_off(stack: Sockets, path: str):
    async with stack.ws(path) as ws:
        assert await closed(ws) is not None


async def test_a_browser_that_goes_ends_the_containers_side(stack: Sockets):
    mark = len(await stack.log("ws"))
    ws = await stack.ws("/echo")
    ws.transport.abort()
    await until(stack, "ENDED", mark)
    # Also before the container opened its side.
    mark = len(await stack.log("ws"))
    opening = asyncio.create_task(stack.ws("/late").__aenter__())
    await until(stack, "GET /late HTTP/1.1", mark)
    opening.cancel()
    await asyncio.wait([opening])
    await until(stack, "ENDED", mark)


async def test_a_browser_that_does_not_read_holds_the_container_back(stack: Sockets):
    mark = len(await stack.log("ws"))
    async with stack.ws(
        "/flood", max_queue=1, compression=None, ping_interval=None, close_timeout=0.1
    ):
        before = -1
        async with asyncio.timeout(10):
            while (sent := (await stack.log("ws"))[mark:].count("SENT")) != before:
                before = sent
                await asyncio.sleep(0.3)
        assert 0 < sent < 1 << 10  # 64 MB of the 1 GB


async def test_a_container_that_does_not_read_is_left(stack: Sockets, monkeypatch):
    monkeypatch.setattr(pages, "ANSWER_SECONDS", 0.5)
    async with stack.ws("/no-read", compression=None, ping_interval=None, close_timeout=0.1) as ws:
        async with asyncio.timeout(10):
            with contextlib.suppress(ConnectionClosed):
                while True:
                    await ws.send(b"x" * pages.MAX_MESSAGE_BYTES)


# AC-15


async def test_whoever_may_not_gets_no_socket_and_nothing_reaches_the_container(stack: Sockets):
    people = stack.people
    mark = len(await stack.log("ws"))
    watcher, absent, gone = uuid.uuid4(), people.typist(), people.typist()
    people.absent[SESSION, watcher] = 0
    people.absent[SESSION, absent] = 60.1
    refused = [
        "nonsense",
        stack.views.open(SESSION, watcher, WS),
        stack.views.open(SESSION, absent, WS),
        stack.views.open(SESSION_2, people.typist(SESSION_2), WS),
        stack.views.open(SESSION, gone, WS),
    ]
    stack.views.revoke(participant_id=gone)
    for token in refused:
        assert_error(await stack.refusal("/echo", token), 403, "revoked")
    assert len(await stack.log("ws")) == mark
    token = refused[1]
    people.typists.add((SESSION, watcher))
    async with stack.ws("/echo", token) as ws:
        assert await echoes(ws)


async def test_a_socket_to_a_port_nobody_publishes(stack: Sockets):
    token = stack.token(9)
    assert_error(await stack.refusal("/echo", token), 404, "port_not_published", token)


async def test_revoking_ends_open_responses_and_sockets_within_a_second(stack: Sockets):
    views = stack.views
    one, two = stack.people.typist(), stack.people.typist()
    marks = {name: len(await stack.log(name)) for name in ("web", "ws")}
    async with (
        endless(stack, views.open(SESSION, one, PORT)) as response,
        endless(stack, views.open(SESSION, one, OTHER), "/silent") as silent,
        stack.ws("/echo", mine := views.open(SESSION, one, WS)) as ws,
        endless(stack, views.open(SESSION, two, PORT)) as their_response,
        stack.ws("/echo", views.open(SESSION, two, WS)) as theirs,
    ):
        assert await echoes(ws)
        start = time.monotonic()
        views.revoke(participant_id=one)
        code, *_ = await asyncio.gather(closed(ws), cut(response), cut(silent))
        assert time.monotonic() - start < END_SECONDS
        assert code == 1008
        # And at the container.
        await until(stack, "ENDED", marks["web"], "web")
        await until(stack, "ENDED", marks["ws"])
        assert_error(await stack.refusal("/echo", mine), 403, "revoked")

        assert not their_response.done()
        assert await echoes(theirs)


@pytest.mark.parametrize("what", ["session", "port", "reopened"])
async def test_revoking_by_session_and_port_and_by_opening_again(stack: Sockets, what: str):
    views, pid = stack.views, stack.people.typist()
    async with (
        stack.ws("/echo", views.open(SESSION, pid, WS)) as ws,
        stack.ws("/echo", views.open(SESSION, pid, SAMPLE)) as elsewhere,
    ):
        if what == "session":
            views.revoke(session_id=SESSION)
            assert await closed(elsewhere) == 1008
        elif what == "port":
            views.revoke(port=WS)
            assert await echoes(elsewhere)
        else:
            views.open(SESSION, pid, WS)
            assert await echoes(elsewhere)
        assert await closed(ws) == 1008


async def test_revoking_while_the_container_thinks(stack: Sockets):
    pid, views = stack.people.typist(), stack.views
    token = views.open(SESSION, pid, PORT)
    page = asyncio.create_task(stack.get("/slow", token))
    socket = asyncio.create_task(stack.refusal("/slow", views.open(SESSION, pid, WS)))
    await asyncio.sleep(0.4)
    start = time.monotonic()
    views.revoke(participant_id=pid)
    assert_error(await page, 403, "revoked")
    assert_error(await socket, 403, "revoked")
    assert time.monotonic() - start < END_SECONDS


async def test_revoking_reaches_a_browser_that_does_not_read(stack: Sockets):
    pid = stack.people.typist()
    token = stack.views.open(SESSION, pid, WS)
    mark = len(await stack.log("ws"))
    async with stack.ws(
        "/flood", token, max_queue=1, compression=None, ping_interval=None, close_timeout=0.1
    ):
        await until(stack, "SENT", mark)
        await asyncio.sleep(0.5)
        stack.views.revoke(participant_id=pid)
        await until(stack, "ENDED", mark)


async def test_revoking_what_is_closing_already(stack: Sockets, caplog):
    pid = stack.people.typist()
    token = stack.views.open(SESSION, pid, WS)
    # Neither side answers the close, and what is unread hides that the browser got one.
    async with stack.ws("/no-read", token, ping_interval=None, close_timeout=0.1) as ws:
        ws.transport.pause_reading()
        for size in (pages.MAX_MESSAGE_BYTES + 1, 1, 1, 1):
            await ws.send(b"x" * size)
        await asyncio.sleep(0.2)
        assert stack.views._streams
        stack.views.revoke(participant_id=pid)
        await asyncio.sleep(0.2)
        assert not stack.views._streams
    assert "Exception" not in caplog.text


async def test_nothing_is_kept_of_what_ended(stack: Sockets):
    async with stack.ws("/echo") as ws:
        assert await echoes(ws)
    await stack.get("/", stack.token(PORT))
    async with asyncio.timeout(3):
        while stack.views._streams:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


# AC-13: the port leaves the list


async def test_streams_end_when_their_port_leaves_the_list(stack: Sockets):
    run = ws_server("moving", MOVING)
    await sh(stack.machine, f"{run}; until docker logs moving | grep -q READY; do sleep .05; done")
    stack.clock.ahead += 3
    token = stack.token(MOVING)
    async with stack.ws("/echo", token) as ws, stack.ws("/echo") as other:
        assert await echoes(ws)
        assert await echoes(other)
        # The connection itself would stay: only the list says that the port is gone.
        real = stack.ports._set
        listed = stack.ports.latest
        real(tuple(entry for entry in listed if entry.port != MOVING))
        assert await closed(ws) == 1001
        assert await echoes(other)
    # The page works again when the port is back.
    stack.clock.ahead += 3
    async with stack.ws("/echo", token) as ws:
        assert await echoes(ws)
        await sh(stack.machine, "docker rm -f moving > /dev/null")
        stack.clock.ahead += 3
        await stack.ports.current()
        assert await closed(ws) is not None
    assert_error(await stack.refusal("/echo", token), 404, "port_not_published", token)


async def test_a_request_whose_own_look_at_the_list_changes_it(stack: Sockets):
    """It reads the list, and is not ended by what it read."""
    run = ws_server("moving", MOVING)
    ready = "until docker logs moving | grep -q READY; do sleep .05; done"
    await sh(stack.machine, f"{run}; {ready}")
    stack.clock.ahead += 3
    token = stack.token(MOVING)
    async with stack.ws("/echo", token) as before:
        assert await echoes(before)
        # Same port, another container.
        await sh(stack.machine, f"docker rename moving moved; {ready.replace('moving', 'moved')}")
        stack.clock.ahead += 3
        async with stack.ws("/echo", token) as ws:
            assert await echoes(ws)
            assert await closed(before) == 1001
            assert await echoes(ws)
    await sh(stack.machine, "docker rm -f moved > /dev/null")


async def test_the_refusals_are_isolated(stack: Sockets):
    answer = await stack.refusal("/echo", "nonsense")
    assert_isolated(answer, None)
