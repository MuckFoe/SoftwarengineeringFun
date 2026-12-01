"""Spec 023 task 1: the test stack's playground machine, through the system `ssh`.

A real Docker host with a real SSH server (constitution 4), `playground-machine` in
`docker-compose.test.yml`. Its keys come from `scripts/playground-test-keys.sh`.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
STATE = REPO / "backend/tests/playground-machine/.state"
KEY_SCRIPT = REPO / "scripts/playground-test-keys.sh"
PORT = os.environ.get("TEST_PLAYGROUND_SSH_PORT", "58422")
BASE_IMAGES = {"python:3.12-alpine", "nginx:alpine-slim"}


def _run(*args: str, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        args, capture_output=True, text=True, timeout=30, check=False, **kwargs
    )


@pytest.fixture(scope="module")
def known_hosts(tmp_path_factory: pytest.TempPathFactory) -> Path:
    host_key = (STATE / "machine/ssh_host_ed25519_key.pub").read_text()
    path = tmp_path_factory.mktemp("playground") / "known_hosts"
    path.write_text(f"[127.0.0.1]:{PORT} {host_key}")
    return path


def _ssh(
    known_hosts: Path,
    *args: str,
    key: Path = STATE / "client_ed25519_key",
    program: str = "ssh",
    **kwargs,
) -> subprocess.CompletedProcess[str]:
    options = [
        "BatchMode=yes",
        "ConnectTimeout=5",
        "ControlMaster=no",
        "IdentitiesOnly=yes",
        "StrictHostKeyChecking=yes",
        f"UserKnownHostsFile={known_hosts}",
    ]
    flags = [flag for option in options for flag in ("-o", option)]
    base = [program, "-F", "none", *flags, "-i", str(key), "-o", f"Port={PORT}"]
    return _run(*base, *args, **kwargs)


def test_playground_runs_docker_over_ssh(known_hosts: Path) -> None:
    """AC-8: `docker ps` works for the user a terminal logs in as."""
    result = _ssh(known_hosts, "playground@127.0.0.1", "docker ps && id -un")
    assert result.returncode == 0, result.stderr
    assert "CONTAINER ID" in result.stdout
    assert result.stdout.splitlines()[-1] == "playground"


def test_another_key_is_refused(known_hosts: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    assert _run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)).returncode == 0
    result = _ssh(known_hosts, "playground@127.0.0.1", "docker ps", key=other)
    assert result.returncode == 255
    assert "Permission denied (publickey)" in result.stderr


def test_root_is_refused_with_the_right_key(known_hosts: Path) -> None:
    result = _ssh(known_hosts, "root@127.0.0.1", "true")
    assert result.returncode == 255
    assert "Permission denied" in result.stderr


def test_agent_forwarding_is_refused(known_hosts: Path) -> None:
    started = _run("ssh-agent", "-s")
    agent = dict(
        part.split("=", 1) for part in started.stdout.replace("\n", ";").split(";") if "=" in part
    )
    env = {**os.environ, **agent}
    try:
        result = _ssh(
            known_hosts,
            "-v",
            "-A",
            "playground@127.0.0.1",
            'echo "agent=[$SSH_AUTH_SOCK]"',
            env=env,
        )
    finally:
        _run("ssh-agent", "-k", env=env)
    assert re.search(r"Requesting .*agent forwarding", result.stderr)  # the client did ask
    assert result.stdout.strip() == "agent=[]"


def test_pty_sftp_and_port_forwards_work(known_hosts: Path) -> None:
    """What the app's single connection needs: plan "Architecture"."""
    pty = _ssh(known_hosts, "-tt", "playground@127.0.0.1", "tty")
    assert pty.stdout.startswith("/dev/pts/"), pty.stderr
    forward = _ssh(
        known_hosts, "-W", "127.0.0.1:22", "playground@127.0.0.1", stdin=subprocess.DEVNULL
    )
    assert forward.stdout.startswith("SSH-2.0-"), forward.stderr
    sftp = _ssh(known_hosts, "-b", "-", "playground@127.0.0.1", program="sftp", input="pwd\n")
    assert "/home/playground" in sftp.stdout, sftp.stderr


def test_base_images_load_without_a_registry(known_hosts: Path) -> None:
    result = _ssh(
        known_hosts,
        "playground@127.0.0.1",
        "playground-load-images && docker image ls --format '{{.Repository}}:{{.Tag}}'",
    )
    assert result.returncode == 0, result.stderr
    assert set(result.stdout.split()) >= BASE_IMAGES
    runs = _ssh(
        known_hosts,
        "playground@127.0.0.1",
        "docker run --rm --pull=never python:3.12-alpine python -c 'print(6 * 7)'",
    )
    assert runs.stdout.strip() == "42", runs.stderr


def test_docker_has_no_network_port(known_hosts: Path) -> None:
    """Docker answers on its unix socket only; SSH is the only way in."""
    result = _ssh(known_hosts, "playground@127.0.0.1", "netstat -ltn")
    assert result.returncode == 0, result.stderr
    assert ":22 " in result.stdout
    assert ":2375 " not in result.stdout
    assert ":2376 " not in result.stdout


def test_ssh_is_published_on_loopback_only() -> None:
    """NFR-2, on the test stack too: the host has a privileged container behind this port."""
    result = _run(
        "docker",
        "ps",
        "--filter",
        "label=com.docker.compose.service=playground-machine",
        "--filter",
        f"publish={PORT}",
        "--format",
        "{{.Ports}}",
    )
    published = [port for port in result.stdout.strip().split(", ") if "->" in port]
    assert published == [f"127.0.0.1:{PORT}->22/tcp"]


def test_keys_are_kept_private_and_out_of_the_repo() -> None:
    """Constitution 7: generated, ignored by git, and kept while the stack is kept."""
    secrets = [STATE / "client_ed25519_key", STATE / "machine/ssh_host_ed25519_key"]
    before = [path.read_bytes() for path in secrets]
    assert [path.stat().st_mode & 0o777 for path in secrets] == [0o600, 0o600]
    ignored = _run("git", "-C", str(REPO), "check-ignore", *map(str, secrets))
    assert len(ignored.stdout.split()) == 2
    assert _run(str(KEY_SCRIPT)).returncode == 0
    assert [path.read_bytes() for path in secrets] == before
