"""The playground machine's settings (spec 023, FR-20, NFR-4).

Loading never raises: the playground is optional, so a missing or malformed setting means
"not configured" and the rest of the app starts as usual. `problems` names the settings and
never repeats a value; a malformed value is not kept at all.
"""

import base64
import binascii
import ipaddress
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

DEFAULT_PORT = 22

_HOST_LABEL = r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST_RE = re.compile(rf"(?=.{{1,253}}\Z){_HOST_LABEL}(\.{_HOST_LABEL})*")
_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
_PORT_RE = re.compile(r"[0-9]{1,5}")
_PEM_RE = re.compile(
    r"-----BEGIN OPENSSH PRIVATE KEY-----\n([A-Za-z0-9+/=\n]+)\n"
    r"-----END OPENSSH PRIVATE KEY-----\n*"
)
_OPENSSH_MAGIC = b"openssh-key-v1\0"
# Fields of a public key blob, the type included.
_PUBLIC_KEY_FIELDS = {
    "ssh-ed25519": 2,
    "ssh-rsa": 3,
    "ecdsa-sha2-nistp256": 3,
    "ecdsa-sha2-nistp384": 3,
    "ecdsa-sha2-nistp521": 3,
}


@dataclass(frozen=True)
class PlaygroundConfig:
    host: str | None = None
    port: int | None = DEFAULT_PORT
    user: str | None = None
    # The private key in OpenSSH's own text format.
    key: str | None = field(default=None, repr=False)
    # "<type> <base64>", without a comment.
    host_key: str | None = None
    # What is wrong, by setting name; safe to log and to show to an admin.
    problems: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return None not in (self.host, self.port, self.user, self.key, self.host_key)


def load_playground_config(env: Mapping[str, str] | None = None) -> PlaygroundConfig:
    env = os.environ if env is None else env
    problems: list[str] = []

    def setting[T](name: str, parse: Callable[[str], T], default: T | None = None) -> T | None:
        value = (env.get(name) or "").strip()
        if not value:
            if default is None:
                problems.append(f"{name} is not set")
            return default
        try:
            return parse(value)
        except ValueError:
            problems.append(f"{name} is malformed")
            return None

    return PlaygroundConfig(
        host=setting("PLAYGROUND_SSH_HOST", _host),
        port=setting("PLAYGROUND_SSH_PORT", _port, DEFAULT_PORT),
        user=setting("PLAYGROUND_SSH_USER", _user),
        key=setting("PLAYGROUND_SSH_KEY", _private_key),
        host_key=setting("PLAYGROUND_SSH_HOST_KEY", _host_key),
        problems=tuple(problems),
    )


def _host(value: str) -> str:
    if not _HOST_RE.fullmatch(value):
        ipaddress.IPv6Address(value)  # ValueError unless it is one
    return value


def _port(value: str) -> int:
    if not _PORT_RE.fullmatch(value) or not 1 <= int(value) <= 65535:
        raise ValueError("port")
    return int(value)


def _user(value: str) -> str:
    if not _USER_RE.fullmatch(value):
        raise ValueError("user")
    return value


def _private_key(value: str) -> str:
    """The base64 of an OpenSSH private key file without a passphrase (what ssh-keygen writes)."""
    text = _unbase64("".join(value.split())).decode("ascii").replace("\r\n", "\n")
    match = _PEM_RE.fullmatch(text)
    if not match:
        raise ValueError("not an OpenSSH private key")
    data = _unbase64(match[1].replace("\n", ""))
    if not data.startswith(_OPENSSH_MAGIC):
        raise ValueError("not an OpenSSH private key")
    cipher, rest = _take(data[len(_OPENSSH_MAGIC) :])
    kdf, rest = _take(rest)
    _, rest = _take(rest)
    if (cipher, kdf) != (b"none", b"none"):
        raise ValueError("protected by a passphrase")
    if rest[:4] != b"\0\0\0\1":
        raise ValueError("not exactly one key")
    public, rest = _take(rest[4:])
    private, rest = _take(rest)
    # The two check numbers are equal, and the private part is of the public key's type.
    if rest or private[:4] != private[4:8] or _take(private[8:])[0] != _public_key_type(public):
        raise ValueError("damaged key")
    return text


def _host_key(value: str) -> str:
    """A public key line: "<type> <base64> [comment]", as in /etc/ssh/ssh_host_*_key.pub."""
    if len(value.splitlines()) != 1:
        raise ValueError("not one line")
    parts = value.split(maxsplit=2)
    if len(parts) < 2 or _public_key_type(_unbase64(parts[1])) != parts[0].encode():
        raise ValueError("not a public key line")
    return f"{parts[0]} {parts[1]}"


def _public_key_type(blob: bytes) -> bytes:
    fields = []
    while blob:
        value, blob = _take(blob)
        fields.append(value)
    if not fields or len(fields) != _PUBLIC_KEY_FIELDS.get(fields[0].decode("ascii")):
        raise ValueError("not a supported public key")
    if not all(fields):
        raise ValueError("damaged key")
    return fields[0]


def _take(data: bytes) -> tuple[bytes, bytes]:
    """The first length-prefixed string of the SSH wire format, and what follows it."""
    end = 4 + int.from_bytes(data[:4])
    if len(data) < 4 or len(data) < end:
        raise ValueError("truncated")
    return data[4:end], data[end:]


def _unbase64(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except binascii.Error as error:
        raise ValueError("not base64") from error
