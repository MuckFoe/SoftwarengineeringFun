"""Pages of the playground machine's containers (spec 023 plan, "Pages and their isolation";
FR-13, FR-15, FR-16, NFR-3): which ports are published, the way to each, and the proxy that
shows them.
"""

import asyncio
import contextlib
import html
import ipaddress
import json
import logging
import re
import secrets
import ssl
import time
import uuid
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
from starlette.types import Receive, Scope, Send
from websockets.asyncio.client import ClientConnection
from websockets.client import ClientProtocol
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.frames import EXTERNAL_CLOSE_CODES
from websockets.http11 import Request
from websockets.uri import parse_uri

from app.playground.machine import Machine, MachineDown, Status
from app.playground.view_headers import (
    csp,
    preflight_headers,
    request_headers,
    response_headers,
    rewrite_location,
    security_headers,
    view_prefix,
)
from app.playground.view_rewrite import MAX_REWRITE_BYTES, rewrite_body

logger = logging.getLogger(__name__)

CACHE_SECONDS = 2
POLL_SECONDS = 3
POLL_TIMEOUT_SECONDS = 10
MAX_PORTS = 100
# How long someone may be gone, as in a reload, before their pages close.
GRACE_SECONDS = 60
# Until a container's answer starts; for a body that is rewritten, until it is complete.
ANSWER_SECONDS = 30
# SSH and Docker. The container holding such a port is not the point: whoever types on the
# machine decides what the list says.
_ADMIN_PORTS = frozenset({22, 2375, 2376})

# Names and bindings only: labels and environments are free text, and long. A container that
# ends in between is missing from the output. JSON keeps each on a line of its own.
_SCRIPT = """
ip -o addr
ids=$(docker ps -q --no-trunc) || exit 1
[ -z "$ids" ] || docker inspect --type container \
    --format '[{{json .Name}},{{json .NetworkSettings.Ports}}]' $ids 2> /dev/null
exit 0
"""

_OWN_ADDRESS_RE = re.compile(r"[0-9]+: [^\s/]+ +inet6? ([0-9a-fA-F.:]+)/[0-9]+ ")
# What Docker allows, after the slash it puts in front.
_NAME_RE = re.compile(r"/([A-Za-z0-9][A-Za-z0-9_.-]{0,127})")
_TCP_RE = re.compile(r"[0-9]+/tcp")
_PORT_RE = re.compile(r"[1-9][0-9]{0,4}")

type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class PortNotPublished(Exception):
    """No container publishes that port, or it is one that is never offered."""


@dataclass(frozen=True, order=True)
class PublishedPort:
    port: int
    container: str
    # Where the machine reaches it. Not for clients.
    address: str


class PublishedPorts:
    """The machine's published ports, and one forwarded socket for each that was asked for.

    Fails closed: if the machine does not answer properly, nothing is published.
    """

    def __init__(
        self,
        machine: Machine,
        present: Callable[[], bool],
        *,
        ssh_port: int = 22,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """`present`: whether there is anyone to poll for."""
        self._machine = machine
        self._present = present
        self._ssh_port = ssh_port
        self._clock = clock
        self._sleep = sleep
        self._listeners: list[Callable[[tuple[PublishedPort, ...]], None]] = []
        self._latest: tuple[PublishedPort, ...] = ()
        self._read_at: float | None = None
        self._sockets: dict[int, Path] = {}
        # Changes when the link ends: what was read over it does not count any more.
        self._link = 0
        self._failing = False
        # One read of the list at a time, and no forward opened during one.
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        machine.on_status(self._status_changed)

    @property
    def latest(self) -> tuple[PublishedPort, ...]:
        """The list as last read, sorted by port."""
        return self._latest

    def on_change(self, listener: Callable[[tuple[PublishedPort, ...]], None]) -> None:
        """`listener` is called with each new list, on the event loop; it must not block.

        A port whose container or address is another now counts as a change too. The sockets
        of ports that left are closed by then; connections made through them are not.
        """
        self._listeners.append(listener)

    def start(self) -> None:
        """Polls from now on, while someone is present."""
        if self._task is None:
            self._task = asyncio.create_task(self._poll())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait([task])
        self._set(())

    async def current(self) -> tuple[PublishedPort, ...]:
        """The list, at most `CACHE_SECONDS` old."""
        async with self._lock:
            await self._refresh()
            return self._latest

    async def socket(self, port: object) -> Path:
        """The unix socket to `port`, which may be anything a client sent.

        Raises `PortNotPublished` or `MachineDown`.
        """
        # Not bool, nor a float or string that equals a listed port.
        if type(port) is not int:
            raise PortNotPublished
        async with self._lock:
            await self._refresh()
            entry = next((entry for entry in self._latest if entry.port == port), None)
            if entry is None:
                raise PortNotPublished
            if port not in self._sockets:
                link = self._link
                socket = await self._machine.forward(entry.address, entry.port)
                if link != self._link:
                    self._machine.close_forward(socket)
                    raise MachineDown("the link dropped")
                self._sockets[port] = socket
            return self._sockets[port]

    async def _poll(self) -> None:
        while True:
            await self._sleep(POLL_SECONDS)
            if self._present():
                await self.current()

    async def _refresh(self) -> None:
        now = self._clock()
        if self._machine.status != "up":
            return  # emptied already
        if self._read_at is not None and now - self._read_at < CACHE_SECONDS:
            return
        link = self._link
        try:
            result = await self._machine.run(_SCRIPT, POLL_TIMEOUT_SECONDS)
            problem = "truncated" if result.truncated else f"exit code {result.exit_code}"
            ok = not result.truncated and result.exit_code == 0
            ports = read_ports(result.stdout, self._ssh_port) if ok else ()
        except (MachineDown, TimeoutError) as error:
            problem, ok, ports = type(error).__name__, False, ()
        if link != self._link:
            return
        if not ok and not self._failing:
            # Once per outage. Nothing of the output: it is the typists'.
            logger.warning("playground ports: no list (%s)", problem)
        self._failing = not ok
        self._read_at = now
        self._set(ports)

    def _status_changed(self, status: Status) -> None:
        if status != "up":
            self._link += 1
            self._read_at = None
            self._failing = False
            self._set(())

    def _set(self, ports: tuple[PublishedPort, ...]) -> None:
        before, self._latest = self._latest, ports
        if ports == before:
            return
        addresses = {entry.port: entry.address for entry in ports}
        for entry in before:
            if addresses.get(entry.port) != entry.address:
                socket = self._sockets.pop(entry.port, None)
                if socket is not None:
                    self._machine.close_forward(socket)
        for listener in self._listeners:
            try:
                listener(ports)
            except Exception:
                logger.exception("playground ports: a listener failed")


def read_ports(output: str, ssh_port: int) -> tuple[PublishedPort, ...]:
    """The published ports in what `_SCRIPT` printed, which is untrusted.

    One entry per port number, the same one each time; of several, loopback comes first.
    """
    own: set[_Address] = set()
    containers: list[list] = []
    # Not splitlines: it also splits at characters that are no end of a line.
    for line in output.split("\n"):
        if match := _OWN_ADDRESS_RE.match(line):
            address = _address(match[1])
            if address is not None and not (address.is_link_local or address.is_multicast):
                own.add(address)
        elif line.startswith("["):
            with contextlib.suppress(ValueError, RecursionError):
                containers.append(json.loads(line))

    found: dict[int, tuple[tuple[bool, int, int, str], PublishedPort]] = {}
    for name, host_ip, host_port in _bindings(containers):
        address = _dial_address(host_ip, own)
        if address is None or not _PORT_RE.fullmatch(host_port):
            continue
        port = int(host_port)
        if port > 65535 or port == ssh_port or port in _ADMIN_PORTS:
            continue
        rank = (not address.is_loopback, address.version, int(address), name)
        if port not in found or rank < found[port][0]:
            found[port] = (rank, PublishedPort(port, name, str(address)))
    return tuple(sorted(entry for _, entry in found.values()))[:MAX_PORTS]


def _bindings(containers: list[list]) -> Iterator[tuple[str, str, str]]:
    """(container, host address, host port) of every TCP binding that has the right shape."""
    for container in containers:
        match container:
            case [str(name), dict(ports)] if found := _NAME_RE.fullmatch(name):
                for key, bindings in ports.items():
                    if not _TCP_RE.fullmatch(key) or not isinstance(bindings, list):
                        continue
                    for binding in bindings:
                        match binding:
                            case {"HostIp": str(ip), "HostPort": str(port)}:
                                yield found[1], ip, port


def _dial_address(host_ip: str, own: set[_Address]) -> _Address | None:
    """Where to dial for a binding: this machine, or nowhere."""
    address = _address(host_ip or "0.0.0.0")  # noqa: S104  (older Docker: empty)
    if address is None:
        return None
    if address.is_unspecified:
        return ipaddress.ip_address("127.0.0.1" if address.version == 4 else "::1")
    return address if address.is_loopback or address in own else None


def _address(text: str) -> _Address | None:
    """Never a name to look up, nor an address with a zone."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None:
            return None
        return address.ipv4_mapped or address
    return address


# ---- The proxy --------------------------------------------------------------------------

_VIEW_PATH = b"/api/playground/view/"
_TOKEN_BYTES = 32
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# What can stand in a request line.
_TARGET_RE = re.compile(rb"[!-~]+")
_REWRITTEN = frozenset({"text/html", "text/css"})
_SHOWN = frozenset({"document", "iframe", "frame"})
_NO_BODY = frozenset({204, 304})
_PIECE_BYTES = 64 * 1024
_THREAD_BYTES = 64 * 1024
_NAMED_CHARS = 500
# Of a WebSocket message, either way.
MAX_MESSAGE_BYTES = 1024 * 1024
# A frame can be as large as a message; more than these wait at the container.
_WAITING_FRAMES = 2
# For the other side to answer a close, and for a browser to take one.
_CLOSE_SECONDS = 0.5
_SUBPROTOCOL_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,200}")
# Never used: the socket carries plain HTTP. Making one for each request would take longer
# than the request.
_NO_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_ONE_CONNECTION = httpx.Limits(max_connections=1, max_keepalive_connections=0)

# code: (status, title, text). The pages carry no style: their policy allows none.
ERRORS = {
    "revoked": (
        403,
        "This page is closed",
        "It was closed, or you may not use it at the moment. Open its port again in the session.",
    ),
    "port_not_published": (
        404,
        "Nothing here",
        "No container publishes this port at the moment.",
    ),
    "method": (405, "Not possible here", "The browser view does not support this kind of request."),
    "broken": (502, "No usable answer", "The container did not answer, or not with valid HTTP."),
    "redirect": (502, "Redirect stopped", "The container wanted to lead to another address:"),
    "slow": (504, "No answer", "The container took too long to answer."),
}


@dataclass(frozen=True)
class View:
    """What one token opens."""

    session_id: uuid.UUID
    participant_id: uuid.UUID
    port: int


class _Refused(Exception):
    """The answer is an error page."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class _Close:
    """How a WebSocket ends."""

    code: int
    reason: str = ""


# Why an open stream is ended: the answer if it has not started, the code if it has.
_ENDED = {"revoked": _Close(1008), "port_not_published": _Close(1001)}


class _Stream:
    """One request or WebSocket while it lasts."""

    def __init__(self) -> None:
        self.task: asyncio.Task[None] | None = None
        self.token: str | None = None
        # Set once its socket is known: the list's entry it goes to.
        self.entry: PublishedPort | None = None
        self.ended: str | None = None

    def end(self, code: str) -> None:
        if self.task is not None and self.ended is None and not self.task.done():
            self.ended = code
            self.task.cancel()


class _BrokenBody(Exception):
    """The container's compressed body is not what it says."""


class _Gone(Exception):
    """The browser is."""


type _Proxy = Callable[..., Awaitable[None]]


class Views:
    """The open pages and the proxy to them. One for each `PublishedPorts`.

    A token is asked about on every request: the callables say whether its participant may
    type, for how many seconds they have been away (0: present; infinite: not a participant),
    and whether the session owns the machine.
    """

    def __init__(
        self,
        ports: PublishedPorts,
        *,
        may_type: Callable[[uuid.UUID, uuid.UUID], bool],
        absent_seconds: Callable[[uuid.UUID, uuid.UUID], float],
        owns_machine: Callable[[uuid.UUID], bool],
    ) -> None:
        self._ports = ports
        self._may_type = may_type
        self._absent_seconds = absent_seconds
        self._owns_machine = owns_machine
        # Only here, never stored.
        self._views: dict[str, View] = {}
        self._streams: set[_Stream] = set()
        ports.on_change(self._listed)

    def open(self, session_id: uuid.UUID, participant_id: uuid.UUID, port: int) -> str:
        """A new token; one given earlier for the same three ends. Checks nothing yet."""
        self.revoke(session_id=session_id, participant_id=participant_id, port=port)
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        self._views[token] = View(session_id, participant_id, port)
        return token

    def revoke(
        self,
        *,
        session_id: uuid.UUID | None = None,
        participant_id: uuid.UUID | None = None,
        port: int | None = None,
    ) -> None:
        """Ends the tokens to which everything given applies, and what is open through them."""
        if session_id is None and participant_id is None and port is None:
            raise ValueError("revoke what?")
        for token, view in list(self._views.items()):
            if (
                session_id in (None, view.session_id)
                and participant_id in (None, view.participant_id)
                and port in (None, view.port)
            ):
                del self._views[token]
                for stream in list(self._streams):
                    if stream.token == token:
                        stream.end("revoked")

    async def http(self, scope: Scope, receive: Receive, send: Send, *, base_url: str) -> None:
        """Answers one request below `.../view/<token>/`, as an ASGI application does.

        Only the raw path counts: what the browser encoded (`%2f`, `%2e`) is never decoded, so
        it can't change which token or which path of the container is meant. `base_url` is
        the app's public address.
        """
        browser = _Browser(receive, send)
        await self._run(scope, browser, base_url, self._proxy)

    async def websocket(self, scope: Scope, receive: Receive, send: Send, *, base_url: str) -> None:
        """The same for a WebSocket below `.../view/<token>/`.

        Messages pass one at a time in each direction, so that whoever does not read holds the
        other side back. A refusal before it opens is an error page, as with a request.
        """
        browser = _BrowserSocket(scope, receive, send)
        await self._run(scope, browser, base_url, self._relay)

    async def _run(
        self,
        scope: Scope,
        browser: "_Browser | _BrowserSocket",
        base_url: str,
        proxy: "_Proxy",
    ) -> None:
        stream = _Stream()
        work = asyncio.create_task(self._answer(scope, browser, base_url, proxy, stream))
        stream.task = work
        gone = asyncio.create_task(browser.gone())
        self._streams.add(stream)
        try:
            await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._streams.discard(stream)
            work.cancel()
            gone.cancel()
            await asyncio.wait({work, gone})
        for task in (work, gone):
            if not task.cancelled():
                task.result()
        if stream.ended is not None:
            if not browser.started:
                await browser.error(_Refused(stream.ended), None)
            elif isinstance(browser, _BrowserSocket):
                await browser.close(_ENDED[stream.ended])

    def _listed(self, ports: tuple[PublishedPort, ...]) -> None:
        """Ends what is open to a port that left the list, or is another container's now. The
        tokens stay: the port may come back."""
        for stream in list(self._streams):
            if stream.entry is not None and stream.entry not in ports:
                stream.end("port_not_published")

    def _view(self, token: str) -> View:
        view = self._views.get(token)
        if (
            view is None
            or not self._owns_machine(view.session_id)
            # Written so that a NaN refuses too.
            or not self._absent_seconds(view.session_id, view.participant_id) <= GRACE_SECONDS
            or not self._may_type(view.session_id, view.participant_id)
        ):
            raise _Refused("revoked")
        return view

    async def _answer(
        self,
        scope: Scope,
        browser: "_Browser | _BrowserSocket",
        base_url: str,
        proxy: "_Proxy",
        stream: _Stream,
    ) -> None:
        prefix: str | None = None
        try:
            try:
                token, target = _split(scope)
                stream.token = token
                self._view(token)
                prefix = _prefix(base_url, token)
                await proxy(scope, browser, token, target, prefix, stream)
            except _Gone:
                return
            except _Refused:
                raise
            except PortNotPublished:
                raise _Refused("port_not_published") from None
            except TimeoutError:
                raise _Refused("slow") from None
            except (httpx.HTTPError, WebSocketException, OSError, MachineDown, _BrokenBody):
                raise _Refused("broken") from None
            except Exception as error:
                # The type only: messages can repeat the address, and with it the token.
                logger.error("playground view: %s", type(error).__name__)
                raise _Refused("broken") from None
        except _Refused as refused:
            # After the start, all that is left is not to complete the answer: the server then
            # drops the connection, and nobody takes half a body for a whole one.
            if not browser.started:
                if refused.code == "revoked":
                    prefix = None
                await browser.error(refused, prefix)

    async def _proxy(
        self,
        scope: Scope,
        browser: "_Browser",
        token: str,
        target: bytes,
        prefix: str,
        stream: _Stream,
    ) -> None:
        method: str = scope["method"]
        incoming = [(n.decode("latin-1"), v.decode("latin-1")) for n, v in scope["headers"]]
        fields = {name.lower(): value for name, value in incoming}
        if method not in _METHODS:
            raise _Refused("method")
        if method == "OPTIONS" and "access-control-request-method" in fields:
            await browser.start(204, preflight_headers(prefix))
            await browser.body(b"", last=True)
            return

        socket, port = await self._way(token, stream)

        headers = request_headers(incoming, port)
        if "transfer-encoding" in fields:
            headers = [(n, v) for n, v in headers if n.lower() != "content-length"]
        has_body = "transfer-encoding" in fields or "content-length" in fields
        if not has_body:
            browser.uploaded()
        async with contextlib.AsyncExitStack() as closing:
            # Nothing is shared with other requests, and only `socket` is ever dialled: no
            # redirects, cookies, proxies or defaults, unlike in an httpx client.
            transport = httpx.AsyncHTTPTransport(
                verify=_NO_TLS, trust_env=False, limits=_ONE_CONNECTION, uds=str(socket)
            )
            closing.push_async_callback(transport.aclose)
            async with asyncio.timeout(ANSWER_SECONDS) as limit:
                request = httpx.Request(
                    method,
                    "http://localhost/",
                    headers=[(n.encode("latin-1"), v.encode("latin-1")) for n, v in headers],
                    content=browser.upload(limit) if has_body else None,
                    # As it is; httpx would resolve dots and encode again.
                    extensions={"target": target},
                )
                response = await transport.handle_async_request(request)
                browser.uploaded()  # also if the container did not take all of it
                closing.push_async_callback(response.aclose)
                # 1xx other than 101 was skipped; above 599 is nothing a server can send on.
                if not 200 <= response.status_code < 600:
                    raise _BrokenBody
                upstream = [
                    (n.decode("latin-1"), v.decode("latin-1")) for n, v in response.headers.raw
                ]
                path = target.decode("ascii")
                if 300 <= response.status_code < 400:
                    _check_redirects(upstream, port, prefix, path)
                answer = response_headers(upstream, port, prefix, path=path)
                pieces, whole, answer = await self._body(
                    method, response, upstream, answer, prefix, fields.get("sec-fetch-dest")
                )
                closing.push_async_callback(pieces.aclose)
            # The container could take its time.
            self._view(token)
            await browser.start(response.status_code, answer)
            await browser.body(whole)
            async for piece in pieces:
                await browser.body(piece)
            await browser.body(b"", last=True)

    async def _way(self, token: str, stream: _Stream) -> tuple[Path, int]:
        """The socket to the port of `token`, and the port."""
        socket = await self._ports.socket(self._view(token).port)
        # Reading the list takes time, in which the permission may have ended.
        port = self._view(token).port
        stream.entry = next((e for e in self._ports.latest if e.port == port), None)
        return socket, port

    async def _relay(
        self,
        scope: Scope,
        browser: "_BrowserSocket",
        token: str,
        target: bytes,
        prefix: str,
        stream: _Stream,
    ) -> None:
        socket, port = await self._way(token, stream)
        incoming = [(n.decode("latin-1"), v.decode("latin-1")) for n, v in scope["headers"]]
        headers = [
            (name, value)
            for name, value in request_headers(incoming, port)
            # There is no body; a container that waits for one would never answer.
            if not name.lower().startswith("content-")
        ]
        asked = [p for p in scope.get("subprotocols", ()) if _SUBPROTOCOL_RE.fullmatch(p)]
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(ANSWER_SECONDS):
            # Not `connect`: it follows redirects, and changes the path.
            _, container = await loop.create_unix_connection(
                lambda: ClientConnection(
                    _Handshake(target.decode("ascii"), headers, asked),
                    ping_interval=None,  # a container need not answer them
                    close_timeout=_CLOSE_SECONDS,
                    max_queue=_WAITING_FRAMES,
                ),
                str(socket),
            )
        try:
            async with asyncio.timeout(ANSWER_SECONDS):
                await container.handshake(user_agent_header=None)
            # The container could take its time.
            self._view(token)
            await browser.accept(container.subprotocol)
            close = await _exchange(browser, container)
            await browser.close(close)
            # Bounded by its `close_timeout`.
            await container.close(close.code, close.reason)
        finally:
            container.transport.abort()

    async def _body(
        self,
        method: str,
        response: httpx.Response,
        upstream: list[tuple[str, str]],
        answer: list[tuple[str, str]],
        prefix: str,
        dest: str | None,
    ) -> tuple[AsyncIterator[bytes], bytes, list[tuple[str, str]]]:
        """(what is still to stream, what is there already, headers)."""
        sent = {name.lower(): value for name, value in upstream}
        kept = {name.lower(): value for name, value in answer}
        kind = kept.get("content-type")
        media = (kind or "").partition(";")[0].strip().lower()
        pieces = _decoded(response, sent.get("content-encoding"))
        encoded = sent.get("content-encoding", "identity").strip().lower() != "identity"
        rewritten = media in _REWRITTEN and response.status_code not in {206, *_NO_BODY}
        if method == "HEAD" or response.status_code in _NO_BODY:
            if rewritten or encoded or response.status_code in _NO_BODY:
                answer = _without(answer, "content-length", "etag", "accept-ranges")
            return _nothing(), b"", answer
        if encoded or "transfer-encoding" in sent:
            answer = _without(answer, "content-length")
        if not rewritten or _declared(kept) > MAX_REWRITE_BYTES:
            # Whether it can be unpacked should show before the answer starts.
            return pieces, await anext(pieces, b"") if encoded else b"", answer

        whole = bytearray()
        async for piece in pieces:
            whole += piece
            if len(whole) > MAX_REWRITE_BYTES:
                return pieces, bytes(whole), answer
        body = bytes(whole)
        inject = dest is None or dest in _SHOWN
        if len(body) > _THREAD_BYTES:
            changed = await asyncio.to_thread(rewrite_body, body, kind, prefix, inject=inject)
        else:
            changed = rewrite_body(body, kind, prefix, inject=inject)
        answer = _without(answer, "content-length")
        if changed != body:
            answer = _without(answer, "etag", "accept-ranges")
        answer.append(("Content-Length", str(len(changed))))
        return pieces, changed, answer


class _Browser:
    """The ASGI side of one request. Nothing but `upload` and `gone` receives, one after the
    other."""

    def __init__(self, receive: Receive, send: Send) -> None:
        self._receive = receive
        self._send = send
        self._uploaded = asyncio.Event()
        self.started = False

    async def upload(self, limit: asyncio.Timeout) -> AsyncIterator[bytes]:
        """The request's body. Waiting for the browser does not count towards `limit`."""
        loop = asyncio.get_running_loop()
        while True:
            limit.reschedule(None)
            message = await self._receive()
            if message["type"] == "http.disconnect":
                raise _Gone
            limit.reschedule(loop.time() + ANSWER_SECONDS)
            if message.get("body"):
                yield message["body"]
            if not message.get("more_body"):
                self.uploaded()
                return

    def uploaded(self) -> None:
        """Nobody asks `upload` any more."""
        self._uploaded.set()

    async def gone(self) -> None:
        """Until the browser has left."""
        await self._uploaded.wait()
        while (await self._receive())["type"] != "http.disconnect":
            pass

    async def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.started = True
        await self._send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": _encoded(headers),
            }
        )

    async def body(self, body: bytes, *, last: bool = False) -> None:
        if body or last:
            await self._send({"type": "http.response.body", "body": body, "more_body": not last})

    async def error(self, refused: _Refused, prefix: str | None) -> None:
        status, headers, page = _error_page(refused, prefix)
        self.started = True
        await self._send({"type": "http.response.start", "status": status, "headers": headers})
        await self.body(page, last=True)


def _error_page(
    refused: _Refused, prefix: str | None
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    status, title, text = ERRORS[refused.code]
    detail = f"<p>{html.escape(refused.detail[:_NAMED_CHARS])}</p>" if refused.detail else ""
    page = (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        f'<meta name=color-scheme content="light dark"><title>{title}</title></head>'
        f'<body data-code="{refused.code}"><h1>{title}</h1><p>{text}</p>{detail}</body></html>'
    ).encode()
    kind = [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(page)))]
    return status, _encoded([*kind, *security_headers(prefix)]), page


def _encoded(headers: list[tuple[str, str]]) -> list[tuple[bytes, bytes]]:
    return [(n.lower().encode("latin-1"), v.encode("latin-1")) for n, v in headers]


class _Handshake(ClientProtocol):
    """The client's side of opening a WebSocket, with exactly these headers and this target."""

    def __init__(self, target: str, headers: list[tuple[str, str]], asked: list[str]) -> None:
        super().__init__(
            parse_uri("ws://localhost/"),
            # No extensions: nothing is compressed, so a message is as large as it looks.
            subprotocols=asked or None,
            max_size=MAX_MESSAGE_BYTES,
        )
        self._target = target
        self._headers = headers

    def connect(self) -> Request:
        own = super().connect().headers
        del own["Host"]  # `request_headers` has it
        return Request(self._target, Headers([*self._headers, *own.raw_items()]))


class _BrowserSocket:
    """The ASGI side of one WebSocket. Only `gone` receives."""

    def __init__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._receive = receive
        self._send = send
        self._pages = "websocket.http.response" in (scope.get("extensions") or {})
        # One message: what follows waits at the browser.
        self._messages: asyncio.Queue[str | bytes | _Close] = asyncio.Queue(1)
        self._left = False
        self._closed = False
        self.started = False

    async def gone(self) -> None:
        """Until the browser has left, if that is before the socket opened."""
        while True:
            message = await self._receive()
            if message["type"] == "websocket.disconnect":
                self._left = True
                if not self.started:
                    return
                # After its last messages.
                await self._messages.put(
                    _Close(message.get("code") or 1005, message.get("reason") or "")
                )
                await asyncio.get_running_loop().create_future()
            elif message["type"] == "websocket.receive":
                data = message.get("bytes")
                await self._messages.put(message["text"] if data is None else data)

    async def receive(self) -> "str | bytes | _Close":
        return await self._messages.get()

    async def accept(self, subprotocol: str | None) -> None:
        self.started = True
        await self._send({"type": "websocket.accept", "subprotocol": subprotocol, "headers": []})

    async def send(self, data: str | bytes) -> None:
        kind = "text" if isinstance(data, str) else "bytes"
        await self._send({"type": "websocket.send", kind: data})

    async def close(self, close: "_Close") -> None:
        """Gives up on a browser that does not take it: its connection is dropped then."""
        if self._left or self._closed:
            return
        self._closed = True
        with contextlib.suppress(TimeoutError, OSError):
            async with asyncio.timeout(_CLOSE_SECONDS):
                await self._send(
                    {"type": "websocket.close", "code": close.code, "reason": close.reason}
                )

    async def error(self, refused: _Refused, prefix: str | None) -> None:
        self.started = self._closed = True
        if not self._pages:
            await self._send({"type": "websocket.close", "code": 1008})
            return
        status, headers, page = _error_page(refused, prefix)
        await self._send(
            {"type": "websocket.http.response.start", "status": status, "headers": headers}
        )
        await self._send({"type": "websocket.http.response.body", "body": page})


async def _exchange(browser: _BrowserSocket, container: ClientConnection) -> _Close:
    """Passes messages on until either side ends it. With what to close the other."""

    async def to_container() -> _Close:
        while True:
            data = await browser.receive()
            if isinstance(data, _Close):
                return data
            if len(data.encode() if isinstance(data, str) else data) > MAX_MESSAGE_BYTES:
                return _Close(1009)
            try:
                async with asyncio.timeout(ANSWER_SECONDS):
                    await container.send(data)
            except TimeoutError:
                return _Close(1011)
            except ConnectionClosed:
                # `to_browser` may still have messages that came before, and has the code.
                await asyncio.get_running_loop().create_future()

    async def to_browser() -> _Close:
        while True:
            try:
                data = await container.recv()
            except ConnectionClosed as error:
                # What it closed with, or what it was closed with here for breaking the rules.
                close = error.rcvd if error.rcvd_then_sent else error.sent or error.rcvd
                return _Close(close.code, close.reason) if close else _Close(1011)
            await browser.send(data)

    tasks = [asyncio.create_task(to_container()), asyncio.create_task(to_browser())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        # Also takes what the other may have raised.
        await asyncio.gather(*tasks, return_exceptions=True)
    close = done.pop().result()
    if close.code in EXTERNAL_CLOSE_CODES or 3000 <= close.code < 5000:
        return close
    # The others are not to be sent: they say that there was none.
    return _Close(1000 if close.code == 1005 else 1011)


def _split(scope: Scope) -> tuple[str, bytes]:
    """The token, and what to ask the container for."""
    raw: bytes = scope.get("raw_path") or b""
    _, found, rest = raw.partition(_VIEW_PATH)
    token, slash, path = rest.partition(b"/")
    target = b"/" + path
    if query := scope.get("query_string"):
        target += b"?" + query
    if not found or not slash or not _TARGET_RE.fullmatch(target):
        raise _Refused("revoked")
    return token.decode("latin-1"), target


def _prefix(base_url: str, token: str) -> str:
    prefix = view_prefix(base_url, token)
    csp(prefix)  # an address no policy can name is refused before anything is asked
    return prefix


def _check_redirects(upstream: list[tuple[str, str]], port: int, prefix: str, path: str) -> None:
    for name, value in upstream:
        if name.lower() == "location":
            if rewrite_location(value, port, prefix, path=path) is None:
                raise _Refused("redirect", value)


def _without(headers: list[tuple[str, str]], *names: str) -> list[tuple[str, str]]:
    return [(name, value) for name, value in headers if name.lower() not in names]


def _declared(fields: dict[str, str]) -> int:
    length = fields.get("content-length", "")
    return int(length) if re.fullmatch(r"[0-9]{1,18}", length) else 0


async def _nothing() -> AsyncIterator[bytes]:
    return
    yield b""


async def _decoded(response: httpx.Response, encoding: str | None) -> AsyncIterator[bytes]:
    """The body, also if the container compressed it without being asked to. In pieces of a
    bounded size however well it is packed, which httpx's own decoding does not promise."""
    raw = response.stream
    match (encoding or "identity").strip().lower():
        case "identity":
            async for data in raw:
                yield data
        case "gzip" | "x-gzip" | "deflate":
            inflate = zlib.decompressobj(zlib.MAX_WBITS | 32)
            try:
                async for data in raw:
                    while not inflate.eof:
                        piece = inflate.decompress(data, _PIECE_BYTES)
                        if piece:
                            yield piece
                        data = inflate.unconsumed_tail
                        if not data and len(piece) < _PIECE_BYTES:
                            break
            except zlib.error:
                raise _BrokenBody from None
            if not inflate.eof:
                raise _BrokenBody
        case _:
            raise _BrokenBody
