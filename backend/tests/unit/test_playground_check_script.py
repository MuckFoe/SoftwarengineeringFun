"""Spec 023 task 50: `deploy/hub/playground-check.sh` and the RUNBOOK's playground section.

AC-25, AC-26, AC-29, AC-31; NFR-4 (it prints no key). The script runs against the test
stack's real machine and the real app. The only fake is the image registry, a third-party
service (constitution 4). The checks on the real hub are the owner's, at validation.
"""

import base64
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import socket
import subprocess
import tarfile
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import asyncpg
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import db as app_db
from app import main
from tests.integration.playground_app import (
    SESSIONS,
    joined,
    playground_of,
    settings,
    signed_in,
)
from tests.integration.playground_fixtures import STATE, playground_env

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "deploy/hub/playground-check.sh"
RUNBOOK = REPO / "deploy/hub/RUNBOOK.md"
HOST_PORT = 18123  # published by a container on the test machine
REGISTRY_PORT = 18124
SAMPLES = ("messages", "static-page", "web-app")


def _run(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["bash", str(SCRIPT), *args],  # noqa: S607
        env={k: v for k, v in os.environ.items() if not k.startswith("COLLAB_")} | env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


def _verdicts(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    found = re.findall(r"^(PASS|FAIL)  (\S+)", result.stdout, re.M)
    verdicts = {name: verdict for verdict, name in found}
    assert len(verdicts) == len(found), result.stdout
    # The exit status says the same as the lines.
    assert verdicts or result.returncode == 2, result.stdout + result.stderr
    assert (result.returncode == 0) == (set(verdicts.values()) == {"PASS"}), result.stdout
    return verdicts


def _assert_no_key(result: subprocess.CompletedProcess[str], env: dict[str, str]) -> None:
    output = result.stdout + result.stderr
    private = env["PLAYGROUND_SSH_KEY"]
    texts = [private, env["PLAYGROUND_SSH_HOST_KEY"]]
    texts += base64.b64decode(private.encode()).decode("ascii", "replace").splitlines()
    for text in texts:
        for piece in text.split():
            assert len(piece) < 16 or piece not in output, "a key is in the output"
    assert "BEGIN" not in output


def _env_file(tmp_path: Path, env: dict[str, str], **more: str) -> Path:
    path = tmp_path / "env.hub"
    lines = [f"{name}={value.strip()}" for name, value in (env | more).items()]
    path.write_text("\n".join(lines) + "\n")
    return path


def _ssh_keygen(path: Path, *args: str) -> Path:
    command = ["ssh-keygen", "-q", "-f", str(path), *args]
    subprocess.run(command, check=True, capture_output=True)  # noqa: S603
    return path


def _docker(*args: str) -> str:
    command = ["docker", *args]
    done = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)  # noqa: S603
    return done.stdout.strip()


def _machine(script: str) -> str:
    container = _docker(
        *("ps", "-q", "--filter", "label=com.docker.compose.service=playground-machine"),
        *("--filter", f"publish={playground_env()['PLAYGROUND_SSH_PORT']}"),
    )
    assert container, "the test stack's playground-machine is not running"
    return _docker("exec", container, "sh", "-c", script)


# --- The settings ------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [["nonsense"], ["--nonsense"], ["--env-file"], ["machine", "--port", "x"], ["outside"]],
)
def test_bad_usage_is_not_a_result(args: list[str]) -> None:
    result = _run(*args)
    assert result.returncode == 2
    assert "PASS" not in result.stdout


def test_a_missing_env_file_is_not_a_result(tmp_path: Path) -> None:
    assert _run("machine", "--env-file", str(tmp_path / "none")).returncode == 2


@pytest.fixture(scope="module")
def keys(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("keys")
    _ssh_keygen(directory / "client", "-t", "ed25519", "-N", "")
    _ssh_keygen(directory / "locked", "-t", "ed25519", "-N", "a passphrase")
    _ssh_keygen(directory / "pem", "-t", "rsa", "-b", "2048", "-m", "PEM", "-N", "")
    return directory


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode()


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("PLAYGROUND_SSH_HOST", ""),
        ("PLAYGROUND_SSH_HOST", "-oProxyCommand=touch"),
        ("PLAYGROUND_SSH_PORT", "0"),
        ("PLAYGROUND_SSH_USER", "-v"),
        ("PLAYGROUND_SSH_KEY", ""),
        ("PLAYGROUND_SSH_KEY", "not base64!"),
        ("PLAYGROUND_SSH_KEY", "locked"),
        ("PLAYGROUND_SSH_KEY", "pem"),
        ("PLAYGROUND_SSH_KEY", "client.pub"),
        ("PLAYGROUND_SSH_HOST_KEY", ""),
        ("PLAYGROUND_SSH_HOST_KEY", "AAAA"),
        ("PLAYGROUND_SSH_HOST_KEY", "ssh-ed25519 AAAA"),
    ],
)
def test_a_malformed_setting_is_named_and_not_shown(
    tmp_path: Path, keys: Path, setting: str, value: str
) -> None:
    """Both key formats of the settings, as the app reads them. Nothing is contacted."""
    env = {
        "PLAYGROUND_SSH_HOST": "192.0.2.10",
        "PLAYGROUND_SSH_USER": "playground",
        "PLAYGROUND_SSH_KEY": _b64(keys / "client"),
        "PLAYGROUND_SSH_HOST_KEY": (keys / "client.pub").read_text(),
    }
    if value in ("locked", "pem", "client.pub"):
        value = _b64(keys / value)
    result = _run("machine", "--env-file", str(_env_file(tmp_path, env, **{setting: value})))
    assert _verdicts(result) == {"settings": "FAIL"}
    assert re.search(rf"{setting}\b", result.stdout)
    if len(value) > 4:
        assert value not in result.stdout + result.stderr


# --- The machine -------------------------------------------------------------


def _registry_script() -> str:
    """A read-only image registry with one image, `check:latest`, as a Python program."""
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w"):
        pass
    diff = hashlib.sha256(layer.getvalue()).hexdigest()
    packed = gzip.compress(layer.getvalue(), mtime=0)
    config = json.dumps(
        {
            "architecture": "amd64",
            "os": "linux",
            "config": {},
            "rootfs": {"type": "layers", "diff_ids": [f"sha256:{diff}"]},
        }
    ).encode()
    kind = "application/vnd.docker.distribution.manifest.v2+json"

    def part(media: str, data: bytes) -> dict[str, Any]:
        digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
        return {"mediaType": media, "size": len(data), "digest": digest}

    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": kind,
            "config": part("application/vnd.docker.container.image.v1+json", config),
            "layers": [part("application/vnd.docker.image.rootfs.diff.tar.gzip", packed)],
        }
    ).encode()
    blobs = {hashlib.sha256(d).hexdigest(): d.hex() for d in (config, packed)}
    return f"""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
MANIFEST = bytes.fromhex({manifest.hex()!r})
BLOBS = {blobs!r}
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
class Registry(BaseHTTPRequestHandler):
    # A status line also for Docker's try at TLS, so that it goes on with plain HTTP.
    default_request_version = "HTTP/1.0"
    def do_GET(self):
        data, kind = b"{{}}", "application/json"
        if "/manifests/" in self.path:
            data, kind = MANIFEST, {kind!r}
        elif "/blobs/" in self.path:
            data = bytes.fromhex(BLOBS[self.path.rsplit(":", 1)[1]])
            kind = "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        if "/manifests/" in self.path:
            self.send_header("Docker-Content-Digest", DIGEST)
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(data)
    do_HEAD = do_GET
    def log_message(self, *args):
        pass
HTTPServer(("", 8000), Registry).serve_forever()
"""


@pytest.fixture(scope="module")
def published() -> Iterator[None]:
    """A published port, one published to the machine alone, and the registry."""
    code = base64.b64encode(_registry_script().encode()).decode()
    names = "t50-web t50-local t50-registry"
    _machine(
        f"docker rm -f {names} >/dev/null 2>&1; "
        f"docker run -d --name t50-web -p {HOST_PORT}:8000 python:3.12-alpine sleep 300 &&"
        f"docker run -d --name t50-local -p 127.0.0.1:{HOST_PORT + 2}:8000"
        " python:3.12-alpine sleep 300 &&"
        f"docker run -d --name t50-registry -p 127.0.0.1:{REGISTRY_PORT}:8000 -e CODE={code}"
        " python:3.12-alpine python -c"
        " 'import base64, os; exec(base64.b64decode(os.environ[\"CODE\"]))' &&"
        f" until wget -q -O /dev/null http://127.0.0.1:{REGISTRY_PORT}/v2/; do sleep .05; done"
    )
    yield
    _machine(f"docker rm -f {names}")


IMAGE = f"127.0.0.1:{REGISTRY_PORT}/check:latest"


def test_a_machine_set_up_as_the_runbook_says_passes(tmp_path: Path, published: None) -> None:
    env = playground_env()
    args = ["--env-file", str(_env_file(tmp_path, env)), "--image", IMAGE]
    result = _run("machine", *args, "--port", str(HOST_PORT))
    assert _verdicts(result) == dict.fromkeys(
        ("settings", "ssh", "restricted", "docker", "pull", "port"), "PASS"
    ), result.stdout
    _assert_no_key(result, env)
    # It leaves nothing behind that wasn't there.
    assert not _machine(f"docker images -q {IMAGE}")


def test_a_failing_pull_and_an_unpublished_port_fail(tmp_path: Path, published: None) -> None:
    env_file = str(_env_file(tmp_path, playground_env()))
    result = _run(
        *("machine", "--env-file", env_file, "--port", str(HOST_PORT + 1)),
        *("--image", "localhost:1/nothing"),
    )
    verdicts = _verdicts(result)
    assert (verdicts["docker"], verdicts["pull"], verdicts["port"]) == ("PASS", "FAIL", "FAIL")
    # Published on the machine's own loopback: says nothing about reaching it from outside.
    local = _run(
        *("machine", "--env-file", env_file, "--port", str(HOST_PORT + 2), "--image", IMAGE)
    )
    assert _verdicts(local)["port"] == "FAIL"


def test_a_wrong_host_key_fails(tmp_path: Path, keys: Path) -> None:
    env = playground_env() | {"PLAYGROUND_SSH_HOST_KEY": (keys / "client.pub").read_text()}
    result = _run("machine", "--env-file", str(_env_file(tmp_path, env)), "--image", IMAGE)
    assert _verdicts(result) == {"settings": "PASS", "ssh": "FAIL"}
    assert "PLAYGROUND_SSH_HOST_KEY" in result.stdout
    _assert_no_key(result, env)
    _assert_no_key(result, playground_env())


def test_another_client_key_fails(tmp_path: Path, keys: Path) -> None:
    env = playground_env() | {"PLAYGROUND_SSH_KEY": _b64(keys / "client")}
    result = _run("machine", "--env-file", str(_env_file(tmp_path, env)), "--image", IMAGE)
    assert _verdicts(result) == {"settings": "PASS", "ssh": "FAIL"}
    _assert_no_key(result, env)


def test_a_key_without_restrictions_fails(tmp_path: Path, keys: Path, published: None) -> None:
    """NFR-4: the key opens nothing but what the app uses."""
    env = playground_env() | {"PLAYGROUND_SSH_KEY": _b64(keys / "client")}
    public = (keys / "client.pub").read_text().strip()
    authorized = "/home/playground/.ssh/authorized_keys"
    _machine(f"cp -p {authorized} {authorized}.t50 && echo '{public}' >> {authorized}")
    try:
        result = _run("machine", "--env-file", str(_env_file(tmp_path, env)), "--image", IMAGE)
    finally:
        _machine(f"mv {authorized}.t50 {authorized}")
    verdicts = _verdicts(result)
    assert (verdicts["ssh"], verdicts["restricted"]) == ("PASS", "FAIL")
    _assert_no_key(result, env)


# --- The app -----------------------------------------------------------------


class Served:
    """The app behind a real server, and at will behind a proxy that decodes paths, as the hub's
    must not."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.decoding = False
        self.url = ""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if self.decoding and scope["type"] == "http":
            path = posixpath.normpath(unquote(scope["path"]))
            scope = scope | {"path": path, "raw_path": path.encode()}
        await self.client.app(scope, receive, send)


@pytest.fixture
async def served(
    database_url: str, db: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[Served]:
    await app_db.migrate(db)
    await db.execute("truncate playground_event, playground_session cascade")
    for name, value in playground_env().items():
        monkeypatch.setenv(name, value)
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist/index.html").write_text("<!doctype html>")
    monkeypatch.setattr(main, "FRONTEND_DIST", tmp_path / "dist")
    with TestClient(main.create_app(settings(database_url))) as client:
        app = Served(client)
        with _serving(client, app):
            yield app


@contextmanager
def _serving(client: TestClient, app: Served) -> Iterator[None]:
    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    app.url = f"http://127.0.0.1:{listening.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False))
    assert client.portal is not None
    task = client.portal.start_task_soon(server._serve, [listening])
    while not server.started:
        time.sleep(0.01)
    try:
        yield
    finally:
        server.should_exit = server.force_exit = True
        task.result(timeout=10)


@contextmanager
def _api_container(*, workers: str = "1", samples: bool = True) -> Iterator[str]:
    """Something that looks like the hub's api container; gives its compose project."""
    project = f"t50-{secrets.token_hex(4)}"
    make = "".join(
        f"mkdir -p /app/playground/samples/{s}; touch /app/playground/samples/{s}/Dockerfile; "
        for s in SAMPLES
        if samples
    )
    container = _docker(
        *("run", "-d", "--rm", "--init", "--label", f"com.docker.compose.project={project}"),
        *("--label", "com.docker.compose.service=api", "python:3.12-alpine"),
        *("sh", "-c", f"{make} touch /ready; sleep 120", "uvicorn", "--workers", workers),
    )
    try:
        _docker("exec", container, "sh", "-c", "until test -e /ready; do sleep .05; done")
        yield project
    finally:
        _docker("rm", "-f", container)


def _admin_cookie(*roles: str) -> str:
    return signed_in("ada-sub", *roles, name="Ada")["cookie"].partition("=")[2]


def _check_app(served: Served, env_file: Path, project: str, cookie: str = "") -> Any:
    env = {"COMPOSE_PROJECT_NAME": project}
    if cookie:
        env["COLLAB_ADMIN_COOKIE"] = cookie
    return _run("app", "--env-file", str(env_file), **env)


def test_the_app_with_a_connected_session_passes(served: Served, tmp_path: Path) -> None:
    admin = signed_in("ada-sub", "admin", name="Ada")
    cookie = _admin_cookie("admin")
    env_file = _env_file(tmp_path, {}, PUBLIC_BASE_URL=served.url)
    invite = served.client.post(SESSIONS, headers=admin).json()["invite_id"]
    with _api_container() as project:
        before = _check_app(served, env_file, project, cookie)
        assert _verdicts(before) == {
            **dict.fromkeys(("api", "samples", "address", "encoded"), "PASS"),
            "status": "FAIL",
        }, before.stdout
        with joined(served.client, invite, headers=admin):
            connect = f"{SESSIONS}/{invite}/connect"
            assert served.client.post(connect, headers=admin, json={"take_over": False}).is_success
            machine = playground_of(served.client).machine
            deadline = time.monotonic() + 10
            while machine.status != "up":
                assert time.monotonic() < deadline
                time.sleep(0.05)
            result = _check_app(served, env_file, project, cookie)
    assert set(_verdicts(result).values()) == {"PASS"}, result.stdout
    assert cookie not in result.stdout + result.stderr


def test_status_needs_an_admin_sign_in(served: Served, tmp_path: Path) -> None:
    env_file = _env_file(tmp_path, {}, PUBLIC_BASE_URL=served.url)
    for cookie in ("", _admin_cookie("editor"), 'x"\nurl = "http://127.0.0.1:1'):
        result = _check_app(served, env_file, "t50-none", cookie)
        verdicts = _verdicts(result)
        assert verdicts["status"] == "FAIL", result.stdout
        # No such project on this host: the container checks say so.
        assert verdicts["api"] == "FAIL"


def test_a_proxy_that_decodes_paths_fails(served: Served, tmp_path: Path) -> None:
    """`%2f` must reach the app as it is, or a container page could leave its own address."""
    served.decoding = True
    result = _run("app", "--env-file", str(_env_file(tmp_path, {}, PUBLIC_BASE_URL=served.url)))
    verdicts = _verdicts(result)
    assert (verdicts["address"], verdicts["encoded"]) == ("PASS", "FAIL"), result.stdout


def test_another_address_than_the_public_one_fails(served: Served, tmp_path: Path) -> None:
    """Frames load only at PUBLIC_BASE_URL."""
    other = served.url.replace("127.0.0.1", "localhost")
    env_file = _env_file(tmp_path, {}, PUBLIC_BASE_URL=other)
    result = _run("app", "--env-file", str(env_file), "--url", served.url)
    assert _verdicts(result)["address"] == "FAIL", result.stdout


@pytest.mark.parametrize(
    ("made", "failing"), [({"workers": "2"}, "api"), ({"samples": False}, "samples")]
)
def test_several_processes_or_missing_samples_fail(
    tmp_path: Path, made: dict[str, Any], failing: str
) -> None:
    env_file = _env_file(tmp_path, {}, PUBLIC_BASE_URL="http://127.0.0.1:1")
    with _api_container(**made) as project:
        result = _run("app", "--env-file", str(env_file), COMPOSE_PROJECT_NAME=project)
    verdicts = _verdicts(result)
    assert verdicts.pop(failing) == "FAIL", result.stdout
    assert [n for n in ("api", "samples") if verdicts.get(n) == "PASS"], result.stdout


# --- From outside ------------------------------------------------------------


def _closed_port() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return str(sock.getsockname()[1])


def test_outside_passes_only_if_the_app_answers_and_the_port_does_not(served: Served) -> None:
    """AC-26. The ssh port is asked as well; the test machine's is not at 22."""
    args = ["outside", "--url", served.url]
    closed = _run(*args, "--ssh-port", _closed_port(), "--port", _closed_port(), "127.0.0.1")
    assert set(_verdicts(closed).values()) == {"PASS"}, closed.stdout

    app_port = served.url.rpartition(":")[2]
    opened = _run(*args, "--ssh-port", _closed_port(), "--port", app_port, "127.0.0.1")
    assert _verdicts(opened)["closed"] == "FAIL", opened.stdout
    # Any answer counts, not only HTTP's.
    ssh = playground_env()["PLAYGROUND_SSH_PORT"]
    opened = _run(*args, "--ssh-port", ssh, "--port", _closed_port(), "127.0.0.1")
    assert _verdicts(opened)["closed"] == "FAIL", opened.stdout


def test_outside_without_network_proves_nothing(served: Served) -> None:
    closed = _closed_port()
    ports = ["--ssh-port", closed, "--port", closed]
    unknown = _run("outside", "--url", served.url, *ports, "no-such-host.invalid")
    assert _verdicts(unknown)["closed"] == "FAIL", unknown.stdout
    offline = _run("outside", "--url", f"http://127.0.0.1:{closed}", *ports, "127.0.0.1")
    assert _verdicts(offline)["app"] == "FAIL", offline.stdout


# --- The RUNBOOK -------------------------------------------------------------


@pytest.fixture(scope="module")
def section() -> str:
    found = re.search(r"^## Docker playground\n(.*?)(?=^## |\Z)", RUNBOOK.read_text(), re.M | re.S)
    assert found, "no section on the Docker playground"
    return found[1]


def test_script_is_executable_and_its_options_exist(section: str) -> None:
    assert os.access(SCRIPT, os.X_OK)
    assert shutil.which("bash")
    script = SCRIPT.read_text()
    calls = re.findall(r"deploy/hub/playground-check\.sh[^\n`]*", section)
    assert {"outside", "--port"} <= {word for call in calls for word in call.split()}
    for option in {o for call in calls for o in re.findall(r"--[a-z-]+", call)}:
        assert f"{option})" in script, option


def test_the_checklist_is_complete(section: str) -> None:
    """AC-29, and the plan's prerequisites."""
    text = " ".join(section.split())
    for needed in (
        r"/etc/os-release",
        r"docker version",
        r"fixed address",
        r"group `docker`",
        r"restrict,pty,port-forwarding ssh-ed25519",
        r"/etc/ssh/ssh_host_ed25519_key\.pub",
        r"no passphrase",
        r"base64 < ",
        r"No port forwarding",
        r"Nothing else",
        r"personal data",
        r"[Rr]einstall",
        r"deploy closes (all )?(open )?terminals",
        r"PUBLIC_BASE_URL",
        r"one api process",
        r"kc-gzip-cache",
        r"/app/playground/samples",
        r"%2f",
        r"specs/023-docker-playground/notes\.md",
    ):
        assert re.search(needed, text), needed
    for criterion in ("AC-25", "AC-26", "AC-29"):
        heading = re.search(rf"^### .*\b{criterion}\b.*$", section, re.M)
        assert heading, criterion
        assert "notes.md" in section[heading.end() :].split("\n### ", 1)[0], criterion


def test_one_machine_and_one_session_are_all_it_configures(section: str) -> None:
    """AC-31."""
    assert set(re.findall(r"PLAYGROUND\w*", section)) == set(playground_env())
    assert STATE.name not in section
