"""Spec 023 task 44: the credential and the pages' addresses do not leak (plan.md "Test strategy",
AC 28). NFR-4.

A full session in the real app behind a real server, on the real test machine. Everything a
browser receives and everything logged, at debug level, is kept and then searched.
"""

import asyncio
import base64
import http.client
import json
import logging
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import asyncpg
import asyncssh
import pytest
from fastapi.testclient import TestClient
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from app import db as app_db
from app.main import create_app
from app.playground import repo
from tests.integration.playground_app import SESSIONS, settings, signed_in
from tests.integration.playground_fixtures import playground_env
from tests.integration.test_playground_ws_pages import (  # noqa: F401  (containers: a fixture)
    VIEW,
    WEB,
    WS,
    _serving,
    containers,
)

ADA = signed_in("ada-sub", "admin", name="Ada")
BEN = signed_in("ben-sub", "admin", name="Ben")
PAT = signed_in("pat-sub", "editor", name="Pat")
REPO = Path(__file__).resolve().parents[3]
WAIT_SECONDS = 20
# Characters of an encoded secret that nothing else contains by chance.
PART = 24

# The test's own sockets: what they log is a browser's, not the app's.
_browser_log = logging.Logger("browser", logging.CRITICAL)


# --- what is looked for --------------------------------------------------------------------------


def _seed(pem: str) -> bytes:
    """The secret of an Ed25519 key."""
    seed: bytes = asyncssh.import_private_key(pem).pyca_key.private_bytes_raw()  # type: ignore[attr-defined]
    return seed


def _parts(text: bytes) -> set[bytes]:
    return {text[i : i + PART] for i in range(len(text) - PART + 1)}


def _position(pem: str, n: int) -> int:
    """Where the key text's `n`th character is in the file, with its first line and line ends."""
    start = pem.index("\n") + 1
    width = pem.index("\n", start) - start
    return start + n + n // width


class Credential:
    """The private key, in every form it could come out in."""

    def __init__(self, setting: str) -> None:
        pem = base64.b64decode(setting).decode()
        # The rest of the key's text is its public half, its type and its comment: no secrets,
        # and the machine itself lists them as what may log in.
        seed = _seed(pem)
        forms = {seed, seed.hex().encode(), seed.hex().upper().encode()}
        forms |= {repr(seed)[2:-1].encode(), json.dumps(list(seed))[1:-1].encode()}
        # Encoded, wherever in an encoded text it starts.
        for before in range(3):
            for encode in (base64.b64encode, base64.urlsafe_b64encode):
                forms |= _parts(encode(b"\0" * before + seed)[4:-4])
        # As it is in the setting, which is the encoded text of the encoded key.
        body = "".join(line for line in pem.splitlines() if not line.startswith("-----"))
        at = base64.b64decode(body).index(seed)
        first, last = (_position(pem, n) for n in (at * 4 // 3 + 1, (at + len(seed)) * 4 // 3 - 1))
        forms |= _parts(setting[first * 4 // 3 + 2 : last * 4 // 3 - 1].encode())
        self.forms = sorted(forms)

    def found_in(self, data: bytes) -> bool:
        # Line ends as they are, or escaped in JSON or a repr, could be anywhere.
        joined = data.replace(b"\r", b"").replace(b"\\r", b"")
        joined = joined.replace(b"\n", b"").replace(b"\\n", b"")
        return any(form in data or form in joined for form in self.forms)


@pytest.fixture
def credential() -> Credential:
    return Credential(playground_env()["PLAYGROUND_SSH_KEY"])


# --- what is searched ----------------------------------------------------------------------------


class Logs(logging.Handler):
    """Every record of every logger, as it would be written."""

    def __init__(self) -> None:
        super().__init__(logging.NOTSET)
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # A copy: formatting leaves the traceback on the record.
        self.lines.append(self.format(logging.makeLogRecord(record.__dict__)))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def of(self, logger: str) -> list[str]:
        return [line for line in self.lines if line.split(" ")[1].startswith(logger)]


@pytest.fixture
def logs() -> Iterator[Logs]:
    handler = Logs()
    root = logging.getLogger()
    loggers = [
        logger for logger in root.manager.loggerDict.values() if isinstance(logger, logging.Logger)
    ]
    before = [(logger, logger.level, logger.propagate, logger.disabled) for logger in loggers]
    root_level = root.level
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
        logger.propagate, logger.disabled = True, False
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(root_level)
        for logger, level, propagate, disabled in before:
            logger.setLevel(level)
            logger.propagate, logger.disabled = propagate, disabled


class Answer:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def json(self) -> Any:
        return json.loads(self.body)


class Browser:
    """Keeps everything it is sent."""

    def __init__(self, address: tuple[str, int]) -> None:
        self.address = address
        self.received: list[bytes] = []

    def ask(
        self, method: str, target: str, headers: dict[str, str] | None = None, **body: Any
    ) -> Answer:
        headers = dict(headers or {})
        if body:
            headers["content-type"] = "application/json"
        connection = http.client.HTTPConnection(*self.address, timeout=WAIT_SECONDS)
        try:
            content = json.dumps(body) if body else None
            connection.request(method, target, body=content, headers=headers)
            response = connection.getresponse()
            answer = Answer(response.status, response.read())
            self.received += [str(response.headers).encode(), answer.body]
            return answer
        finally:
            connection.close()

    @contextmanager
    def socket(self, target: str, headers: dict[str, str] | None = None) -> Iterator["Socket"]:
        url = f"ws://{self.address[0]}:{self.address[1]}{target}"
        try:
            ws = connect(
                url,
                additional_headers=headers or {},
                origin=f"http://{self.address[0]}:{self.address[1]}",  # type: ignore[arg-type]
                proxy=None,
                close_timeout=1,
                logger=_browser_log,
            )
        except InvalidStatus as refused:
            response = refused.response
            self.received += [str(response.headers).encode(), bytes(response.body or b"")]
            raise
        with ws:
            assert ws.response is not None
            self.received.append(str(ws.response.headers).encode())
            socket = Socket(ws, self.received)
            yield socket
            # What is still on its way was sent to the browser, too.
            socket.drain()

    @contextmanager
    def joined(
        self, session: repo.PlaygroundSession, name: str = "", headers: dict[str, str] | None = None
    ) -> Iterator["Socket"]:
        query = f"?name={quote(name)}" if name else ""
        with self.socket(f"{SESSIONS}/{session.invite_id}/ws{query}", headers) as socket:
            socket.me = socket.next("welcome")["you"]["participant_id"]
            yield socket


class Socket:
    def __init__(self, ws: ClientConnection, received: list[bytes]) -> None:
        self._ws = ws
        self._received = received
        self._shown = b""
        self.me = ""

    def receive(self, wait: float = WAIT_SECONDS) -> str | bytes:
        data = self._ws.recv(wait)
        self._received.append(data.encode() if isinstance(data, str) else data)
        if isinstance(data, bytes):
            self._shown += data[2:]
        return data

    def drain(self) -> None:
        try:
            while True:
                self.receive(0.1)
        except (TimeoutError, ConnectionClosed):
            pass

    def send(self, **message: Any) -> None:
        self._ws.send(json.dumps(message))

    def send_text(self, text: str) -> None:
        self._ws.send(text)

    def next(self, kind: str, **fields: Any) -> dict:
        while True:
            data = self.receive()
            if isinstance(data, str):
                message: dict = json.loads(data)
                if message["type"] == kind and fields.items() <= message.items():
                    return message

    def type(self, n: int, command: str) -> None:
        """Runs `command` and waits until it has ended."""
        self._shown = b""
        self.send(type="input", n=n, data=f"{command}; echo do''ne\n")
        while b"done\r\n" not in self._shown:
            self.receive()

    def open_page(self, port: int) -> str:
        self.send(type="open_page", port=port, path="/")
        url: str = self.next("page_ready")["view_url"]
        return urlsplit(url).path


# --- the app -------------------------------------------------------------------------------------


@pytest.fixture
async def conn(database_url: str, db: asyncpg.Connection) -> asyncpg.Connection:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    await db.execute("delete from deleted_session where kind = 'playground'")
    return db


@contextmanager
def _app(database_url: str, monkeypatch: pytest.MonkeyPatch, **changes: str) -> Iterator[Browser]:
    for name, value in (playground_env() | changes).items():
        monkeypatch.setenv(name, value)
    # No request goes through the test client, which would log it.
    client = TestClient(create_app(settings(database_url)))
    with client, _serving(client) as address:
        yield Browser(address)


def _action(
    browser: Browser,
    session: repo.PlaygroundSession,
    action: str,
    headers: dict[str, str] = ADA,
    **body: Any,
) -> int:
    return browser.ask("POST", f"{SESSIONS}/{session.invite_id}/{action}", headers, **body).status


def _read_everything(browser: Browser, session: repo.PlaygroundSession) -> None:
    """Every answer an admin, and someone with the link only, can get by reading."""
    at = f"{SESSIONS}/{session.invite_id}"
    for target in (
        "/api/playground/status",
        SESSIONS,
        "/api/playground/events",
        at,
        f"{at}/chat",
        "/api/home",
        "/api/me",
        "/api/me/sessions",
    ):
        assert browser.ask("GET", target, ADA).status == 200, target
        browser.ask("GET", target)


def _full_session(
    browser: Browser, session: repo.PlaygroundSession, other: repo.PlaygroundSession
) -> list[str]:
    """What people do in a session, and what they are refused. The addresses of its pages."""
    with (
        browser.joined(session, headers=ADA) as ada,
        browser.joined(other, headers=BEN) as ben,
        browser.joined(session, "Gus") as gus,
        browser.joined(session, "Wim") as wim,
    ):
        assert _action(browser, session, "connect", PAT, take_over=False) == 403
        assert _action(browser, session, "connect", take_over=False) == 200
        ada.next("machine", machine="up", connected=True)
        assert _action(browser, other, "connect", BEN, take_over=False) == 409
        ada.send(type="allow", participant_id=gus.me)
        gus.next("role", participant_id=gus.me, role="typist")

        # Terminals: what a typist could look for.
        ada.send(type="open_terminal")
        n = gus.next("terminal_opened")["n"]
        gus.type(n, "env; set; cat ~/.ssh/* ~/.bash_history /proc/*/environ 2> /dev/null")
        gus.type(n, "ssh-add -L; tail -c 4096 /proc/self/mountinfo")
        ada.send(type="rename_terminal", n=n, name="server")
        wim.next("terminal_renamed")
        with browser.joined(session, "Late") as late:
            late.next("size")
            while not late.receive():
                pass

        # Pages, also as they go wrong.
        page, sockets = ada.open_page(WEB), gus.open_page(WS)
        theirs = gus.open_page(WEB)
        for target in ("", "style.css", "deep/path?q=1", "garbage", "no-colon", "short?1", "x%0ay"):
            browser.ask("GET", page + target)
        away = "redirect?" + b"https://evil.example/".hex()
        assert browser.ask("GET", page + away).status == 502
        assert browser.ask("TRACE", page).status == 405
        browser.ask("OPTIONS", page, {"access-control-request-method": "PUT"})
        browser.ask("GET", page.replace("/view/", "/view%2f"))
        # A page says where it is: its own scripts can read that.
        origin = f"http://testserver{theirs}"
        assert browser.ask("GET", f"{theirs}seen?from={quote(origin)}", {"referer": origin}).status
        assert browser.ask("GET", theirs, {"accept-language": origin, "x-own": origin}).status
        for said in (sockets, quote(sockets, safe="")):
            with browser.socket(f"{sockets}echo?from={said}") as socket:
                socket.send_text(f"I am {origin}")
                assert socket.receive()
        # And its container repeats it.
        for said in (theirs, quote(theirs, safe="")):
            back = f"http://localhost:{WEB}/x?next={said}".encode().hex()
            assert browser.ask("GET", f"{theirs}redirect?{back}").status == 302
        for target in ("refuse", "redirect", "drop", "bad-text"):
            try:
                with browser.socket(sockets + target):
                    pass
            except InvalidStatus:
                pass
        ada.send(type="page_path", port=WEB, path="/deep")
        gus.send(type="open_page", port=9999, path="/")
        gus.next("error", code="port_not_published")
        wim.send(type="open_page", port=WEB, path="/")
        wim.next("error", code="forbidden")
        wim.send(type="input", n=n, data="id\n")
        wim.next("error", code="forbidden")
        for text in ("{", "[]", '{"type": 1}', "x" * 2000):
            wim.send_text(text)
            wim.next("error")

        # Refused resets.
        assert _action(browser, session, "reset", PAT) == 403
        assert _action(browser, session, "reset", {}) == 403
        assert _action(browser, session, "reset", ADA | {"origin": "https://evil.example"}) == 403
        assert _action(browser, other, "reset", BEN) == 409
        assert _action(browser, session, "samples/restore") == 200
        _read_everything(browser, session)

        # Ended pages stay secret as well.
        ada.send(type="withdraw", participant_id=gus.me)
        gus.next("page_revoked", port=WS)
        assert browser.ask("GET", theirs).status == 403
        with pytest.raises(InvalidStatus), browser.socket(sockets + "echo"):
            pass
        assert _action(browser, session, "disconnect", PAT) == 403
        assert _action(browser, session, "disconnect") == 200
        wim.next("terminal_closed", n=n, reason="disconnected")
        assert _action(browser, session, "reset") == 409
        assert browser.ask("GET", page).status == 403
        _read_everything(browser, session)
        ben.drain()
    return [page, sockets, theirs]


# --- AC-28 ---------------------------------------------------------------------------------------


async def test_ac28_a_full_session_shows_neither_the_credential_nor_an_address(
    database_url: str,
    conn: asyncpg.Connection,
    credential: Credential,
    logs: Logs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await repo.create_session(conn, "ada-sub", "Ada")
    other = await repo.create_session(conn, "ben-sub", "Ben")
    with _app(database_url, monkeypatch) as browser:
        pages = await asyncio.to_thread(_full_session, browser, session, other)

    # Captured for real, or the search proves nothing.
    for name in ("uvicorn.access", "uvicorn.error", "asyncssh", "httpcore"):
        assert logs.of(name), name
    assert any("DEBUG uvicorn.error" in line for line in logs.lines)
    assert f"{VIEW}[hidden]" in logs.text
    # The environment of the terminal and the page's address, where they belong.
    everything = b"\n".join(browser.received)
    assert b"SSH_CONNECTION=" in everything
    assert all(page.encode() in everything for page in pages)

    assert not [frame[:200] for frame in browser.received if credential.found_in(frame)]
    assert not [line[:200] for line in logs.lines if credential.found_in(line.encode())]
    assert not credential.found_in(everything)
    assert not credential.found_in(logs.text.encode())
    for page in pages:
        token = page.removeprefix(VIEW).strip("/")
        assert len(token) == 43
        # Half of it is as good as all of it to whoever looks for a leak.
        for part in (token[:20], token[-20:]):
            assert not [line[:300] for line in logs.lines if part in line]


def _key_line() -> str:
    key = asyncssh.generate_private_key("ssh-ed25519")
    return key.export_public_key().decode().strip()


@pytest.mark.parametrize(
    ("changes", "logged"),
    [
        ({"PLAYGROUND_SSH_HOST_KEY": _key_line()}, "HostKeyNotVerifiable"),
        ({"PLAYGROUND_SSH_PORT": "1"}, "ConnectionRefusedError"),
        ({"PLAYGROUND_SSH_USER": "nobody"}, "PermissionDenied"),
    ],
    ids=["wrong-host-key", "unreachable", "credential-refused"],
)
async def test_ac28_a_connection_that_fails_shows_no_credential(
    changes: dict[str, str],
    logged: str,
    database_url: str,
    conn: asyncpg.Connection,
    credential: Credential,
    logs: Logs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await repo.create_session(conn, "ada-sub", "Ada")

    def fail(browser: Browser) -> None:
        with browser.joined(session, headers=ADA) as ada:
            assert _action(browser, session, "connect", take_over=False) == 200
            ada.next("machine", machine="down")
            assert _action(browser, session, "reset") in (409, 502)
            _read_everything(browser, session)
            assert _action(browser, session, "disconnect") == 200

    with _app(database_url, monkeypatch, **changes) as browser:
        await asyncio.to_thread(fail, browser)

    assert logged in logs.text
    assert not [frame[:200] for frame in browser.received if credential.found_in(frame)]
    assert not [line[:200] for line in logs.lines if credential.found_in(line.encode())]
    assert not credential.found_in(logs.text.encode())


@pytest.mark.parametrize("part", ["end", "start", "unencoded"])
async def test_ac28_a_malformed_credential_is_not_repeated(
    part: str,
    database_url: str,
    conn: asyncpg.Connection,
    credential: Credential,
    logs: Logs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await repo.create_session(conn, "ada-sub", "Ada")
    setting = playground_env()["PLAYGROUND_SSH_KEY"]
    malformed = {
        "end": setting[:-8],
        "start": setting[8:],
        "unencoded": base64.b64decode(setting).decode(),
    }[part]

    def refused(browser: Browser) -> None:
        with browser.joined(session, headers=ADA):
            assert _action(browser, session, "connect", take_over=False) == 503
            _read_everything(browser, session)

    with _app(database_url, monkeypatch, PLAYGROUND_SSH_KEY=malformed) as browser:
        await asyncio.to_thread(refused, browser)

    assert "PLAYGROUND_SSH_KEY is malformed" in logs.text
    assert not [frame[:200] for frame in browser.received if credential.found_in(frame)]
    assert not credential.found_in(logs.text.encode())


def test_ac28_the_credential_is_not_in_the_repository(credential: Credential) -> None:
    """What git has or would take. gitleaks, which knows the history, is in scripts/check.sh."""
    listed = subprocess.run(  # noqa: S603
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],  # noqa: S607
        cwd=REPO,
        capture_output=True,
        check=True,
    ).stdout
    names = [os.fsdecode(name) for name in listed.split(b"\0") if name]
    assert "backend/app/playground/machine.py" in names
    assert not [name for name in names if "playground-machine/.state/" in name]
    found = []
    for name in names:
        path = REPO / name
        # A file another process has just removed counts as gone.
        if path.is_file() and credential.found_in(path.read_bytes()):
            found.append(name)
    assert not found


def test_the_search_finds_the_credential_in_any_form(credential: Credential) -> None:
    setting = playground_env()["PLAYGROUND_SSH_KEY"]
    pem = base64.b64decode(setting).decode()
    body = base64.b64decode("".join(pem.splitlines()[1:-1]))
    seed = _seed(pem)
    leaks: dict[str, bytes] = {
        "setting": setting.encode(),
        "text": pem.encode(),
        "json": json.dumps({"key": pem}).encode(),
        "repr": repr(pem).encode(),
        "raw": body,
        "seed": seed,
        "repr of the seed": repr(seed).encode(),
        "hex": seed.hex().encode(),
        "numbers": json.dumps(list(seed)).encode(),
        **{f"base64 {n}": base64.b64encode(b"x" * n + seed + b"tail") for n in range(3)},
        **{f"url {n}": base64.urlsafe_b64encode(b"x" * n + seed) for n in range(3)},
    }
    for form, leak in leaks.items():
        assert credential.found_in(b"before " + leak + b" after"), form
    public = asyncssh.import_private_key(pem).export_public_key()
    assert not credential.found_in(public)
    assert not credential.found_in(os.urandom(4096))
