"""Spec 023 task 4: the playground's settings, and how compose passes them.

AC-20 (unconfigured), AC-26 (NFR-2), AC-28 (NFR-4), AC-31 (NFR-7). Keys are generated per
run with ssh-keygen, never committed (constitution 7). Compose is read statically through
`docker compose config`, like `test_hint_compose.py`; nothing is started.
"""

import base64
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from app.config import REQUIRED, load_settings
from app.playground.config import PlaygroundConfig, load_playground_config

REPO = Path(__file__).resolve().parents[3]
DEV_COMPOSE = REPO / "docker-compose.yml"
HUB_COMPOSE = REPO / "docker-compose.hub.yml"
APP_COMPOSES = [DEV_COMPOSE, HUB_COMPOSE]
ENV_EXAMPLES = [REPO / ".env.example", REPO / ".env.hub.example"]
SETTINGS = (
    "PLAYGROUND_SSH_HOST",
    "PLAYGROUND_SSH_PORT",
    "PLAYGROUND_SSH_USER",
    "PLAYGROUND_SSH_KEY",
    "PLAYGROUND_SSH_HOST_KEY",
)
NEEDED = tuple(name for name in SETTINGS if name != "PLAYGROUND_SSH_PORT")


def _keygen(path: Path, *, kind: str = "ed25519", passphrase: str = "") -> Path:
    subprocess.run(  # noqa: S603
        ["ssh-keygen", "-q", "-t", kind, "-N", passphrase, "-C", "a comment", "-f", str(path)],  # noqa: S607
        check=True,
        capture_output=True,
    )
    return path


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest.fixture(scope="module")
def keys(tmp_path_factory) -> Path:
    directory = tmp_path_factory.mktemp("keys")
    _keygen(directory / "client")
    _keygen(directory / "locked", passphrase="a passphrase")
    _keygen(directory / "host")
    return directory


@pytest.fixture
def env(keys) -> dict[str, str]:
    return {
        "PLAYGROUND_SSH_HOST": "192.0.2.10",
        "PLAYGROUND_SSH_PORT": "2222",
        "PLAYGROUND_SSH_USER": "playground",
        "PLAYGROUND_SSH_KEY": _b64((keys / "client").read_bytes()),
        "PLAYGROUND_SSH_HOST_KEY": (keys / "host.pub").read_text(),
    }


# --- Loading ------------------------------------------------------------------


def test_complete_settings_are_parsed(env, keys):
    config = load_playground_config(env)
    assert config.configured is True
    assert config.problems == ()
    assert (config.host, config.port, config.user) == ("192.0.2.10", 2222, "playground")
    assert config.key == (keys / "client").read_text()
    # The type and the key only: no comment, so it can be pinned for any address.
    assert config.host_key == " ".join((keys / "host.pub").read_text().split()[:2])


def test_reads_the_process_environment_by_default(env, monkeypatch):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert load_playground_config().configured is True


@pytest.mark.parametrize("value", [None, "", " "])
def test_the_port_defaults_to_22(env, value):
    env.pop("PLAYGROUND_SSH_PORT")
    config = load_playground_config(env if value is None else env | {"PLAYGROUND_SSH_PORT": value})
    assert config.configured is True
    assert config.port == 22


def test_a_key_wrapped_over_several_lines_is_accepted(env):
    raw = base64.b64decode(env["PLAYGROUND_SSH_KEY"])
    env["PLAYGROUND_SSH_KEY"] = base64.encodebytes(raw).decode()
    assert load_playground_config(env).configured is True


@pytest.mark.parametrize("kind", ["rsa", "ecdsa"])
def test_other_key_types_are_accepted(env, tmp_path, kind):
    path = _keygen(tmp_path / kind, kind=kind)
    env["PLAYGROUND_SSH_KEY"] = _b64(path.read_bytes())
    env["PLAYGROUND_SSH_HOST_KEY"] = path.with_suffix(".pub").read_text()
    assert load_playground_config(env).configured is True


# --- AC-20: unconfigured ------------------------------------------------------


@pytest.mark.parametrize("name", NEEDED)
@pytest.mark.parametrize("value", [None, "", "  "], ids=["absent", "empty", "blank"])
def test_ac20_each_missing_setting_alone_is_not_configured(env, name, value):
    env.pop(name)
    config = load_playground_config(env if value is None else env | {name: value})
    assert config.configured is False
    assert config.problems == (f"{name} is not set",)


def test_ac20_nothing_set_names_every_needed_setting():
    config = load_playground_config({})
    assert config.configured is False
    assert config.problems == tuple(f"{name} is not set" for name in NEEDED)


def _corrupt(kind: str, keys: Path) -> str:
    private = (keys / "client").read_bytes()
    body = base64.b64decode(b"".join(private.splitlines()[1:-1]))

    def armored(data: bytes) -> str:
        begin, end = (f"-----{w} OPENSSH PRIVATE KEY-----\n".encode() for w in ("BEGIN", "END"))
        return _b64(begin + base64.encodebytes(data) + end)

    return {
        "not base64": "!!! not base64 !!!",
        "not ascii": "schlüssel",
        "not a key": _b64(b"hello"),
        "not text": _b64(b"\xff\xfe\x00"),
        "the raw key file": private.decode(),
        "public key": _b64((keys / "client.pub").read_bytes()),
        "passphrase": _b64((keys / "locked").read_bytes()),
        "no footer": _b64(b"\n".join(private.splitlines()[:-1])),
        "truncated": armored(body[:-60]),
        "empty body": armored(b""),
        "wrong magic": armored(b"x" + body[1:]),
        "huge length": armored(body[:15] + b"\xff\xff\xff\xff" + body[19:]),
    }[kind]


@pytest.mark.parametrize(
    "kind",
    [
        "not base64",
        "not ascii",
        "not a key",
        "not text",
        "the raw key file",
        "public key",
        "passphrase",
        "no footer",
        "truncated",
        "empty body",
        "wrong magic",
        "huge length",
    ],
)
def test_ac20_malformed_key_alone_is_not_configured(env, keys, kind):
    env["PLAYGROUND_SSH_KEY"] = _corrupt(kind, keys)
    config = load_playground_config(env)
    assert config.configured is False
    assert config.problems == ("PLAYGROUND_SSH_KEY is malformed",)
    assert config.key is None


def test_ac20_malformed_host_key_alone_is_not_configured(env, keys):
    kind, blob, _ = (keys / "host.pub").read_text().split(maxsplit=2)
    raw = base64.b64decode(blob)
    for value in (
        "nonsense",
        kind,
        blob,
        f"192.0.2.10 {kind} {blob}",
        f"ssh-rsa {blob}",
        f"{kind} !!!",
        f"{kind} schlüssel",
        f"{kind} {_b64(raw[:-4])}",
        f"{kind} {_b64(raw + b'x')}",
        f"ssh-unknown {blob}",
        f"{kind} {blob}\n{kind} {blob}",
        (keys / "host").read_text(),
    ):
        config = load_playground_config(env | {"PLAYGROUND_SSH_HOST_KEY": value})
        assert config.configured is False, value
        assert config.problems == ("PLAYGROUND_SSH_HOST_KEY is malformed",), value


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PLAYGROUND_SSH_HOST", "two words"),
        ("PLAYGROUND_SSH_HOST", "ssh://machine"),
        ("PLAYGROUND_SSH_HOST", "user@machine"),
        ("PLAYGROUND_SSH_HOST", "machine:22"),
        ("PLAYGROUND_SSH_HOST", "-oOption"),
        ("PLAYGROUND_SSH_PORT", "ssh"),
        ("PLAYGROUND_SSH_PORT", "0"),
        ("PLAYGROUND_SSH_PORT", "65536"),
        ("PLAYGROUND_SSH_PORT", "-22"),
        ("PLAYGROUND_SSH_PORT", "22.0"),
        ("PLAYGROUND_SSH_PORT", "٢٢"),
        ("PLAYGROUND_SSH_USER", "two words"),
        ("PLAYGROUND_SSH_USER", "-l"),
        ("PLAYGROUND_SSH_USER", "a@b"),
    ],
)
def test_ac20_malformed_address_settings_alone_are_not_configured(env, name, value):
    config = load_playground_config(env | {name: value})
    assert config.configured is False
    assert config.problems == (f"{name} is malformed",)


@pytest.mark.parametrize("host", ["machine", "machine.example.com", "192.0.2.1", "2001:db8::1"])
def test_names_and_addresses_are_accepted_as_hosts(env, host):
    assert load_playground_config(env | {"PLAYGROUND_SSH_HOST": host}).host == host


# --- AC-28 (NFR-4): the credential stays out of sight --------------------------


def test_ac28_a_valid_key_is_in_neither_repr_nor_str(env, keys):
    config = load_playground_config(env)
    assert config.configured
    secret_lines = (keys / "client").read_text().splitlines()
    for text in (repr(config), str(config), f"{config}"):
        assert "PRIVATE KEY" not in text
        assert env["PLAYGROUND_SSH_KEY"] not in text
        assert not any(line in text for line in secret_lines)


@pytest.mark.parametrize("name", SETTINGS)
def test_ac28_a_malformed_value_is_not_repeated_anywhere(env, name):
    marker = "MARKER-k3y-s3cr3t !"
    config = load_playground_config(env | {name: marker})
    assert config.configured is False
    for text in (repr(config), str(config), *config.problems):
        assert "MARKER" not in text


def test_ac28_a_key_in_the_wrong_setting_is_not_repeated(env):
    key = env["PLAYGROUND_SSH_KEY"]
    raw = base64.b64decode(key).decode()
    for name in SETTINGS:
        if name == "PLAYGROUND_SSH_KEY":
            continue
        for value in (key, raw):
            config = load_playground_config(env | {name: value})
            assert config.configured is False, name
            assert value not in repr(config) + "".join(config.problems), name


def test_ac28_decoded_marker_is_not_repeated(env):
    marker = _b64(b"-----BEGIN OPENSSH PRIVATE KEY-----\nMARKER\n-----END OPENSSH PRIVATE KEY-----")
    config = load_playground_config(env | {"PLAYGROUND_SSH_KEY": marker})
    text = repr(config) + str(config) + "".join(config.problems)
    assert "MARKER" not in text
    assert marker not in text


# --- Compose and env examples --------------------------------------------------


def _render(compose: Path, *extra: str, env: dict[str, str] | None = None) -> dict:
    drop = ("COMPOSE_", "PLAYGROUND_")
    base = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    out = subprocess.run(  # noqa: S603
        # --env-file /dev/null: ignore the repo's .env.
        ["docker", "compose", "-f", str(compose), "--env-file", "/dev/null"]  # noqa: S607
        + ["--profile", "*", "config", "--format", "json", *extra],
        cwd=REPO,
        env=base | (env or {}),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


@pytest.mark.parametrize("compose", APP_COMPOSES, ids=["dev", "hub"])
def test_ac31_compose_passes_exactly_the_five_settings_to_the_api(compose):
    services = _render(compose, "--no-env-resolution", "--no-interpolate")["services"]
    api = services["api"]["environment"]
    assert {k: v for k, v in api.items() if "PLAYGROUND" in k} == {
        name: f"${{{name}:-}}" for name in SETTINGS
    }
    for name, service in services.items():
        if name != "api":
            assert "PLAYGROUND" not in json.dumps(service), name
    assert set(re.findall(r"PLAYGROUND\w*", compose.read_text())) == set(SETTINGS)


@pytest.mark.parametrize("example", ENV_EXAMPLES, ids=["dev", "hub"])
def test_ac31_env_examples_hold_exactly_the_five_settings_without_values(example):
    lines = re.findall(r"^(PLAYGROUND\w*)=(.*)$", example.read_text(), re.MULTILINE)
    assert [name for name, _ in lines] == list(SETTINGS)
    # Empty, but for the default port: a copied example is "not configured".
    assert {name: v for name, v in lines if v} == {"PLAYGROUND_SSH_PORT": "22"}
    assert set(re.findall(r"PLAYGROUND\w*", example.read_text())) == set(SETTINGS)
    assert load_playground_config(dict(lines)).configured is False


@pytest.mark.parametrize("compose", APP_COMPOSES, ids=["dev", "hub"])
def test_ac20_unset_variables_render_not_configured_and_the_app_settings_load(compose):
    required = re.findall(r"\$\{([A-Z_][A-Z0-9_]*):\?", compose.read_text())
    dummies = dict.fromkeys({*required, *REQUIRED}, "x") | {
        "DATABASE_URL": "postgresql://u:p@db/x",
        "OIDC_ISSUER": "http://kc/realms/x",
    }
    rendered = _render(compose, env=dummies)["services"]["api"]["environment"]
    api = {k: str(v) for k, v in rendered.items() if v is not None}
    load_settings(api)
    assert load_playground_config(api).problems == tuple(f"{n} is not set" for n in NEEDED)


@pytest.mark.parametrize("compose", APP_COMPOSES, ids=["dev", "hub"])
def test_the_settings_survive_compose(compose, env):
    """The host key line has a space in it; the rendered values must load unchanged."""
    required = re.findall(r"\$\{([A-Z_][A-Z0-9_]*):\?", compose.read_text())
    values = {name: value.strip() for name, value in env.items()}
    rendered = _render(compose, env=dict.fromkeys(required, "x") | values)
    api = rendered["services"]["api"]["environment"]
    assert load_playground_config({n: str(api[n]) for n in SETTINGS}) == load_playground_config(env)


@pytest.mark.parametrize("compose", APP_COMPOSES, ids=["dev", "hub"])
def test_ac26_no_service_and_no_port_for_the_playground(compose):
    # Every service of the app's own stack; the test machine exists in the test file only.
    services = _render(compose, "--no-env-resolution", "--no-interpolate")["services"]
    assert set(services) == {"db", "sandbox", "runner", "api"}
    published = {name: s["ports"] for name, s in services.items() if s.get("ports")}
    if compose == HUB_COMPOSE:
        assert published == {}
    else:
        assert set(published) == {"api"}
        assert [str(p["target"]) for p in published["api"]] == ["8000"]


def test_ac26_the_test_machine_is_in_no_other_compose_file():
    for path in REPO.glob("docker-compose*.yml"):
        if path.name != "docker-compose.test.yml":
            assert "playground-machine" not in path.read_text(), path.name


def test_an_empty_config_is_not_configured():
    assert PlaygroundConfig().configured is False
