"""Spec 023 task 8: the sample projects (FR-17), run on the test stack's playground machine.

The commands are the READMEs' own: every `sh` block, in order, as someone would type them in a
terminal. A block's heading tells the tests which terminal it belongs to.
"""

import io
import os
import queue
import re
import socket
import subprocess
import tarfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

REPO = Path(__file__).resolve().parents[3]
SAMPLES = REPO / "playground/samples"
STATE = REPO / "backend/tests/playground-machine/.state"
PORT = os.environ.get("TEST_PLAYGROUND_SSH_PORT", "58422")
BASE_IMAGES = {"python:3.12-alpine", "nginx:alpine-slim"}
NAMES = {"static-page", "web-app", "messages"}
PORTS = {"static-page": 8080, "web-app": 8081}
IMAGES = "static-page web-app messages"
# What a failed run may leave behind; the machine is shared with the other tests.
CLEAN_UP = (
    "docker rm -f static-page web-app receiver sender; docker network rm messages;"
    f" docker rmi -f {IMAGES}"
)


def _files() -> list[Path]:
    files = sorted(path for path in SAMPLES.rglob("*") if path.is_file())
    assert files, "no samples"
    return files


def _commands(sample: str, heading: str) -> str:
    """The `sh` block under a heading of a sample's README."""
    readme = (SAMPLES / sample / "README.md").read_text()
    found = re.search(
        rf"^## {re.escape(heading)}\n(?:(?!## ).*\n)*?```sh\n([^`]*)```", readme, re.M
    )
    assert found, f"{sample}/README.md: no commands under {heading!r}"
    return found[1]


class Remote:
    """The machine, through the system `ssh`, with the samples in a directory of their own."""

    def __init__(self, known_hosts: Path, directory: str) -> None:
        options = [
            "BatchMode=yes",
            "ConnectTimeout=5",
            "ControlMaster=no",
            "ExitOnForwardFailure=yes",
            "IdentitiesOnly=yes",
            "LogLevel=ERROR",
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={known_hosts}",
            f"Port={PORT}",
        ]
        flags = [flag for option in options for flag in ("-o", option)]
        self._ssh = ["ssh", "-F", "none", *flags, "-i", str(STATE / "client_ed25519_key")]
        self.directory = directory

    def command(self, *args: str) -> list[str]:
        return [*self._ssh, *args]

    def run(self, script: str, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        command = self.command("playground@127.0.0.1", script)
        stdin = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(command, capture_output=True, timeout=60, check=False, **stdin)  # noqa: S603

    def type(self, sample: str, heading: str) -> None:
        script = f"set -e\ncd {self.directory}/{sample}\n{_commands(sample, heading)}"
        result = self.run(script)
        assert result.returncode == 0, (result.stdout + result.stderr).decode()


class Terminal:
    """One command in a terminal of its own, kept open."""

    def __init__(self, remote: Remote, command: str) -> None:
        self._process = subprocess.Popen(  # noqa: S603
            remote.command("-tt", "playground@127.0.0.1", command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self._output: queue.Queue[bytes] = queue.Queue()
        self.seen = b""
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while chunk := os.read(self._process.stdout.fileno(), 4096):
            self._output.put(chunk)

    def type(self, text: str) -> None:
        self._process.stdin.write(text.encode())
        self._process.stdin.flush()

    def wait_for(self, text: str, seconds: float = 15) -> None:
        end = time.monotonic() + seconds
        while text.encode() not in self.seen:
            try:
                self.seen += self._output.get(timeout=max(end - time.monotonic(), 0.01))
            except queue.Empty:
                pytest.fail(f"{text!r} did not appear, only: {self.seen.decode(errors='replace')}")

    def ended(self) -> int:
        return self._process.wait(timeout=10)

    def close(self) -> None:
        self._process.kill()
        self._process.wait()


@pytest.fixture(scope="module")
def remote(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Remote]:
    host_key = (STATE / "machine/ssh_host_ed25519_key.pub").read_text()
    known_hosts = tmp_path_factory.mktemp("playground") / "known_hosts"
    known_hosts.write_text(f"[127.0.0.1]:{PORT} {host_key}")
    remote = Remote(known_hosts, f"/tmp/samples-{uuid.uuid4().hex}")  # noqa: S108

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for path in _files():
            tar.add(path, arcname=str(path.relative_to(SAMPLES)))
    ready = remote.run(
        f"playground-load-images && mkdir {remote.directory} && tar -xf - -C {remote.directory}",
        archive.getvalue(),
    )
    assert ready.returncode == 0, ready.stderr.decode()
    remote.run(CLEAN_UP)
    yield remote
    remote.run(f"{CLEAN_UP}; rm -rf {remote.directory}")


@pytest.fixture(scope="module")
def web(remote: Remote) -> Iterator[dict[str, str]]:
    """Both web samples built and started by their READMEs; their published ports, forwarded."""
    local = {}
    forwards = []
    for sample, port in PORTS.items():
        remote.type(sample, "Build and start")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            local[sample] = free.getsockname()[1]
        forwards += ["-L", f"127.0.0.1:{local[sample]}:127.0.0.1:{port}"]
    tunnel = subprocess.Popen(remote.command("-N", *forwards, "playground@127.0.0.1"))  # noqa: S603
    try:
        for port in local.values():
            _until_answers(f"http://127.0.0.1:{port}/")
        yield {sample: f"127.0.0.1:{port}" for sample, port in local.items()}
    finally:
        tunnel.terminate()
        tunnel.wait()


def _until_answers(url: str) -> None:
    end = time.monotonic() + 15
    while True:
        try:
            httpx.get(url)
            return
        except httpx.TransportError:
            if time.monotonic() > end:
                raise
            time.sleep(0.1)


@pytest.mark.parametrize("sample", sorted(PORTS))
def test_web_samples_answer_on_their_published_port(web: dict[str, str], sample: str) -> None:
    """AC-17: "both web samples answer 200 on their published port"."""
    page = httpx.get(f"http://{web[sample]}/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "<title>" in page.text


def test_the_web_app_uses_root_relative_links_a_fetch_and_a_websocket(web: dict[str, str]) -> None:
    """Plan "Pages": these are what the browser view has to carry."""
    base = f"http://{web['web-app']}"
    page = httpx.get(f"{base}/").text
    links = set(re.findall(r'(?:href|src)="(/[^"]*)"', page))
    assert len(links) >= 3
    assert {httpx.get(base + link).status_code for link in links} == {200}
    assert httpx.get(f"{base}/nowhere").status_code == 404

    script = "".join(httpx.get(base + link).text for link in links if link.endswith(".js"))
    fetched = re.search(r'fetch\("(/[^"]*)"', script)
    assert fetched and httpx.get(base + fetched[1]).status_code == 200
    opened = re.search(r"new WebSocket\(`[^`]*\$\{location\.host\}(/[^`]*)`", script)
    assert opened

    with connect(f"ws://{web['web-app']}{opened[1]}", proxy=None) as socket_:
        for message in ["hello", "", "ü" * 200, "x" * 70_000]:
            socket_.send(message)
            assert socket_.recv(timeout=5) == message


def test_the_web_app_serves_others_while_a_websocket_is_open(web: dict[str, str]) -> None:
    with connect(f"ws://{web['web-app']}/echo", proxy=None) as first:
        assert httpx.get(f"http://{web['web-app']}/").status_code == 200
        with connect(f"ws://{web['web-app']}/echo", proxy=None) as second:
            second.send("two")
            assert second.recv(timeout=5) == "two"
        first.send("one")
        assert first.recv(timeout=5) == "one"


def test_a_sent_message_appears_in_the_other_terminal(remote: Remote) -> None:
    """AC-17: "a sent message appears in the other" — two containers, one user-defined network."""
    remote.type("messages", "Build and create the network")
    enter = f"cd {remote.directory}/messages && "
    receiver = Terminal(remote, enter + _commands("messages", "Terminal 1: the receiver"))
    sender = None
    try:
        receiver.wait_for("Waiting for messages")
        sender = Terminal(remote, enter + _commands("messages", "Terminal 2: the sender"))
        sender.wait_for("> ")
        sender.type("hello from the other terminal\n")
        receiver.wait_for("hello from the other terminal")
        sender.type("grüße\n")
        receiver.wait_for("grüße")
        drivers = remote.run("docker network inspect -f '{{len .Containers}}' messages").stdout
        assert drivers.strip() == b"2"
        sender.type("\x03")  # Ctrl+C ends each of them
        assert sender.ended() != 255
        receiver.wait_for("left")
        receiver.type("\x03")
        assert receiver.ended() != 255
        assert b"Traceback" not in receiver.seen + sender.seen
    finally:
        receiver.close()
        if sender:
            sender.close()
    remote.type("messages", "Clean up")
    assert remote.run("docker network ls -q -f name=^messages$").stdout == b""


# After the tests that need them running: pytest keeps the file's order.
@pytest.mark.parametrize("sample", sorted(PORTS))
def test_stopping_a_web_sample_is_quick_and_leaves_nothing(
    remote: Remote, web: dict[str, str], sample: str
) -> None:
    started = time.monotonic()
    remote.type(sample, "Stop")
    assert time.monotonic() - started < 5  # Docker kills a program that ignores it after 10 s
    assert remote.run(f"docker ps -aq -f name=^{sample}$").stdout == b""


def test_samples_are_complete_and_small() -> None:
    assert {path.name for path in SAMPLES.iterdir()} == NAMES
    for name in NAMES:
        assert {"Dockerfile", "README.md"} <= {path.name for path in (SAMPLES / name).iterdir()}
    assert all(path.stat().st_size < 8192 for path in _files())


def test_samples_download_nothing() -> None:
    """Only base images the machine has, no build steps that could fetch something."""
    for dockerfile in SAMPLES.glob("*/Dockerfile"):
        lines = dockerfile.read_text().splitlines()
        assert {line.split()[1] for line in lines if line.startswith("FROM")} <= BASE_IMAGES
        assert not [line for line in lines if line.startswith(("RUN", "ADD"))]
    for path in _files():
        assert not re.search(r"https?://(?!localhost|127\.0\.0\.1)", path.read_text()), path


def test_the_web_samples_use_only_addresses_the_view_rewrites() -> None:
    """Plan "Pages": Paths. These forms of a root-relative address get no prefix there."""
    missed = r"formaction|http-equiv|@import|EventSource|sendBeacon|location(?:\.href)?\s*=[^=]"
    for path in (path for name in PORTS for path in (SAMPLES / name).iterdir()):
        assert not re.search(missed, path.read_text()), path


def test_samples_hold_no_secret_or_personal_data() -> None:
    """Constitution 7; gitleaks, in the gate, looks for real credentials."""
    for path in _files():
        assert not path.name.startswith("."), path
        assert not re.search(
            r"PRIVATE KEY|passw|secret|token|/Users/|/home/|[\w.]+@[\w-]+\.\w|192\.168\.",
            path.read_text(),
            re.I,
        ), path


def test_the_api_image_contains_the_samples(tmp_path: Path) -> None:
    """The image's own COPY line, against the real build context and .dockerignore."""
    dockerfile = (REPO / "backend/Dockerfile").read_text()
    final_stage = dockerfile[dockerfile.rindex("\nFROM ") :]
    copy = re.search(r"^COPY playground/samples /app/playground/samples$", final_stage, re.M)
    assert copy, "backend/Dockerfile does not copy the samples"
    # Sends only the copied files, so this takes about a second, not a whole image build.
    built = subprocess.run(  # noqa: S603
        ["docker", "build", "-q", "-f", "-", "-o", f"type=local,dest={tmp_path}", str(REPO)],  # noqa: S607
        input=f"FROM scratch\n{copy[0]}\n".encode(),
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert built.returncode == 0, built.stderr.decode()
    root = tmp_path / "app/playground/samples"
    inside = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert inside == {p.relative_to(SAMPLES): p.read_bytes() for p in _files()}
    assert inside
