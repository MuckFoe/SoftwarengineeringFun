"""Spec 023 task 26: published ports and their forwards (AC-13, AC-16), against the real test
machine. What the machine prints is untrusted, so reading it is tested with forged output too."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from app.playground import pages
from app.playground.config import PlaygroundConfig
from app.playground.machine import Machine, MachineDown
from app.playground.pages import (
    CACHE_SECONDS,
    POLL_SECONDS,
    PortNotPublished,
    PublishedPort,
    PublishedPorts,
    read_ports,
)
from tests.integration.playground_fixtures import (  # noqa: F401  (pytest fixtures)
    StatusLog,
    connected,
    machine,
    playground_config,
)

NGINX = "nginx:alpine-slim"
IDLE = "python:3.12-alpine sleep 600"
# An address of the machine that is neither loopback nor a wildcard: Docker's own bridge.
BRIDGE = "172.17.0.1"
ANY = "0.0.0.0"  # noqa: S104


class Spied(Machine):
    """The real machine; notes what is asked of it."""

    def __init__(self, config: PlaygroundConfig, **kwargs) -> None:
        super().__init__(config, **kwargs)
        self.scripts: list[str] = []
        self.dials: list[tuple[str, int]] = []

    async def run(self, script: str, timeout: float):  # noqa: ASYNC109
        self.scripts.append(script)
        return await super().run(script, timeout)

    async def forward(self, host: str, port: int) -> Path:
        self.dials.append((host, port))
        return await super().forward(host, port)

    @property
    def polls(self) -> int:
        return self.scripts.count(pages._SCRIPT)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Sleep:
    """Sleeps until the test says so."""

    def __init__(self) -> None:
        self.asked: list[float] = []
        self._woken = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.asked.append(seconds)
        self._woken.clear()
        await self._woken.wait()

    async def round(self) -> None:
        """Lets the loop do one round: until it sleeps again."""
        count = len(self.asked)
        self._woken.set()
        async with asyncio.timeout(10):
            while len(self.asked) == count:  # noqa: ASYNC110
                await asyncio.sleep(0.01)


@pytest.fixture
async def spied(machine: Machine, playground_config: PlaygroundConfig) -> AsyncIterator[Spied]:  # noqa: F811
    """A second link to the cleaned machine; it does not reconnect."""

    async def never(seconds: float) -> None:
        await asyncio.Event().wait()

    link = Spied(playground_config, sleep=never)
    try:
        await connected(link)
        yield link
    finally:
        await link.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ports(spied: Spied, clock: Clock) -> PublishedPorts:
    return PublishedPorts(spied, lambda: True, clock=clock)


async def sh(machine: Machine, script: str) -> str:  # noqa: F811
    result = await machine.run(script, 30)
    assert result.exit_code == 0, result.stderr
    return result.stdout


async def get(socket: Path) -> httpx.Response:
    transport = httpx.AsyncHTTPTransport(uds=str(socket), retries=5)
    async with httpx.AsyncClient(transport=transport, timeout=5) as client:
        return await client.get("http://localhost/")


async def listed(ports: PublishedPorts, clock: Clock) -> list[tuple[int, str]]:
    clock.now += CACHE_SECONDS
    return [(port.port, port.container) for port in await ports.current()]


async def refused(ports: PublishedPorts, port: object) -> None:
    with pytest.raises(PortNotPublished):
        await ports.socket(port)


# AC-13


async def test_a_published_port_is_listed_until_its_container_stops(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
    clock: Clock,
):
    seen: list[tuple[PublishedPort, ...]] = []
    ports.on_change(seen.append)
    assert await ports.current() == ()
    await sh(machine, f"docker run -d --name web -p 8080:80 {NGINX}")
    assert await listed(ports, clock) == [(8080, "web")]
    assert ports.latest == (PublishedPort(8080, "web", "127.0.0.1"),)

    # One socket for a port, however many ask.
    sockets = await asyncio.gather(*(ports.socket(8080) for _ in range(5)))
    assert len(set(sockets)) == 1
    assert spied.dials == [("127.0.0.1", 8080)]
    await sh(machine, "until wget -qO /dev/null http://127.0.0.1:8080/; do sleep .05; done")
    assert "Welcome to nginx" in (await get(sockets[0])).text

    await sh(machine, "docker stop -t 0 web")
    assert await listed(ports, clock) == []
    assert not sockets[0].exists()
    await refused(ports, 8080)
    assert [[port.port for port in change] for change in seen] == [[8080], []]


async def test_requests_learn_of_a_stopped_container_without_a_poll(
    machine: Machine,  # noqa: F811
    ports: PublishedPorts,
    clock: Clock,
):
    await sh(machine, f"docker run -d --name web -p 8080:80 {NGINX}")
    socket = await ports.socket(8080)
    await sh(machine, "docker stop -t 0 web")
    clock.now += CACHE_SECONDS
    await refused(ports, 8080)
    assert not socket.exists()


async def test_several_containers_and_ports(
    machine: Machine,  # noqa: F811
    ports: PublishedPorts,
    clock: Clock,
):
    await sh(
        machine,
        f"docker run -d --name bb -p 8082:80 -p 8081:81 {IDLE}"
        f" && docker run -d --name aa -p 8083:80 -p 8090-8092:90-92 {IDLE}",
    )
    expected = [(8081, "bb"), (8082, "bb"), (8083, "aa")] + [(p, "aa") for p in (8090, 8091, 8092)]
    assert await listed(ports, clock) == expected


async def test_the_list_is_read_once_in_two_seconds(
    spied: Spied, ports: PublishedPorts, clock: Clock
):
    await asyncio.gather(*(ports.current() for _ in range(5)))
    clock.now += CACHE_SECONDS - 0.1
    await ports.current()
    assert spied.polls == 1
    clock.now += 0.1
    await asyncio.gather(*(ports.current() for _ in range(5)))
    assert spied.polls == 2


async def test_polls_only_while_someone_is_present(
    machine: Machine,  # noqa: F811
    spied: Spied,
    clock: Clock,
):
    present = False
    sleep = Sleep()
    ports = PublishedPorts(spied, lambda: present, clock=clock, sleep=sleep)
    seen: list[tuple[PublishedPort, ...]] = []
    ports.on_change(seen.append)
    ports.start()
    ports.start()
    try:
        await sh(machine, f"docker run -d --name web -p 8080:80 {IDLE}")
        await sleep.round()
        await sleep.round()
        assert (spied.polls, seen) == (0, [])
        present = True
        await sleep.round()
        assert spied.polls == 1
        assert [port.port for port in seen[0]] == [8080]
        clock.now += POLL_SECONDS
        await sleep.round()
        assert (spied.polls, len(seen)) == (2, 1)  # nothing new, nothing said
        assert set(sleep.asked) == {POLL_SECONDS}
    finally:
        await ports.stop()
    await ports.stop()


async def test_a_listener_that_fails_does_not_end_the_polling(
    machine: Machine,  # noqa: F811
    spied: Spied,
    clock: Clock,
):
    sleep = Sleep()
    ports = PublishedPorts(spied, lambda: True, clock=clock, sleep=sleep)

    def broken(_: object) -> None:
        raise RuntimeError

    seen: list[tuple[PublishedPort, ...]] = []
    ports.on_change(broken)
    ports.on_change(seen.append)
    ports.start()
    try:
        await sleep.round()
        await sh(machine, f"docker run -d --name web -p 8080:80 {IDLE}")
        clock.now += POLL_SECONDS
        await sleep.round()
        assert len(seen) == 1
        await sh(machine, "docker rm -f web")
        clock.now += POLL_SECONDS
        await sleep.round()
        assert seen[-1] == ()
    finally:
        await ports.stop()


# AC-16


async def test_anything_but_a_published_port_is_refused(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
):
    """Something listens on 22; 80 is exposed by the image; the others are published."""
    forged = '{"80/tcp":[{"HostIp":"0.0.0.0","HostPort":"9999"}]}'
    await sh(
        machine,
        f"docker run -d --name exposed {NGINX}"
        f" && docker run -d --name udp -p 8053:53/udp {IDLE}"
        f" && docker run -d --name docker-port -p 2375:80 -p 2376:81 {IDLE}"
        f" && docker create --name never-started -p 8070:80 {NGINX}"
        f" && docker run -d --name label --label 'ports={forged}' --env 'P={forged}'"
        f" --hostname host-9999 -p 8080:80 {IDLE}",
    )
    assert [port.port for port in await ports.current()] == [8080]
    unpublished = (22, 2375, 2376, 80, 81, 53, 8053, 8070, 9999)
    for port in (*unpublished, 0, -1, 65536, 8080.0, True, None, "8080", "web", b"8080", [8080]):
        await refused(ports, port)
    assert spied.dials == []


async def test_another_address_of_the_machine_is_dialled_at_that_address_only(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
):
    await sh(
        machine,
        f"docker run -d --name web -p {BRIDGE}:8085:80 {NGINX}"
        f" && docker run -d --name other -p 127.0.0.2:8086:80 {IDLE}"
        f" && until wget -qO /dev/null http://{BRIDGE}:8085/; do sleep .05; done",
    )
    socket = await ports.socket(8085)
    assert "Welcome to nginx" in (await get(socket)).text
    await ports.socket(8086)
    assert spied.dials == [(BRIDGE, 8085), ("127.0.0.2", 8086)]


async def test_a_port_published_on_ipv6_only_is_dialled_there(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
):
    await sh(
        machine,
        f"docker run -d --name web -p '[::]:8087:80' {NGINX}"
        " && until wget -qO /dev/null 'http://[::1]:8087/'; do sleep .05; done",
    )
    assert "Welcome to nginx" in (await get(await ports.socket(8087))).text
    assert spied.dials == [("::1", 8087)]


async def test_a_port_that_moves_to_another_address_gets_a_new_socket(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
    clock: Clock,
):
    await sh(machine, f"docker run -d --name one -p 127.0.0.1:8080:80 {IDLE}")
    old = await ports.socket(8080)
    await sh(machine, f"docker rm -f one && docker run -d -p {BRIDGE}:8080:80 {IDLE}")
    clock.now += CACHE_SECONDS
    new = await ports.socket(8080)
    assert new != old
    assert not old.exists()
    assert spied.dials == [("127.0.0.1", 8080), (BRIDGE, 8080)]


@pytest.mark.parametrize(
    "script",
    ["exit 1", "sleep 30", "yes '[\"/web\",{}]' | head -c 2000000", "printf '\\377['; exit 0"],
    ids=["fails", "hangs", "floods", "garbage"],
)
async def test_a_machine_that_does_not_answer_properly_has_no_ports(
    machine: Machine,  # noqa: F811
    ports: PublishedPorts,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
):
    await sh(machine, f"docker run -d --name web -p 8080:80 {IDLE}")
    socket = await ports.socket(8080)
    with monkeypatch.context() as patch:
        patch.setattr(pages, "_SCRIPT", script)
        patch.setattr(pages, "POLL_TIMEOUT_SECONDS", 1)
        clock.now += CACHE_SECONDS
        await refused(ports, 8080)
        assert not socket.exists()
    clock.now += CACHE_SECONDS
    assert await ports.socket(8080) != socket


async def test_a_lost_link_empties_the_list(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
):
    await sh(machine, f"docker run -d --name web -p 8080:80 {IDLE}")
    socket = await ports.socket(8080)
    seen: list[tuple[PublishedPort, ...]] = []
    ports.on_change(seen.append)
    with pytest.raises(MachineDown):
        await spied.run("kill -KILL $PPID; sleep 20", 10)
    # At once, within the two seconds too.
    assert ports.latest == ()
    assert seen == [()]
    assert await ports.current() == ()
    await refused(ports, 8080)
    assert not socket.exists()


async def test_a_new_link_gets_new_sockets(
    machine: Machine,  # noqa: F811
    spied: Spied,
    ports: PublishedPorts,
):
    await sh(machine, f"docker run -d --name web -p 8080:80 {IDLE}")
    old = await ports.socket(8080)
    await spied.close()
    await connected(spied)
    new = await ports.socket(8080)
    assert new.exists()
    assert not old.exists()


# Reading what the machine printed

ADDRESSES = """\
1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
1: lo    inet6 ::1/128 scope host \\       valid_lft forever preferred_lft forever
2: eth0    inet 192.168.178.114/24 brd 192.168.178.255 scope global eth0
2: eth0    inet6 fd00::114/64 scope global \\       valid_lft forever preferred_lft forever
2: eth0    inet6 fe80::1234/64 scope link \\       valid_lft forever preferred_lft forever
3: eth1    inet 169.254.7.7/16 scope link eth1
"""


def printed(*bindings: object, name: object = "/web", key: str = "80/tcp") -> str:
    return ADDRESSES + json.dumps([name, {key: list(bindings)}]) + "\n"


def binding(ip: object, port: object = "8080") -> dict[str, object]:
    return {"HostIp": ip, "HostPort": port}


def dials(output: str) -> list[tuple[str, int]]:
    return [(port.address, port.port) for port in read_ports(output, 22)]


@pytest.mark.parametrize(
    ("address", "dialled"),
    [
        (ANY, "127.0.0.1"),
        ("", "127.0.0.1"),
        ("::", "::1"),
        ("127.0.0.1", "127.0.0.1"),
        ("127.8.8.8", "127.8.8.8"),
        ("::1", "::1"),
        ("::ffff:127.0.0.1", "127.0.0.1"),
        ("192.168.178.114", "192.168.178.114"),
        ("::ffff:192.168.178.114", "192.168.178.114"),
        ("fd00::114", "fd00::114"),
        ("FD00:0::0114", "fd00::114"),
    ],
)
def test_the_machines_own_addresses_are_dialled(address: str, dialled: str):
    assert dials(printed(binding(address))) == [(dialled, 8080)]


@pytest.mark.parametrize(
    "address",
    [
        "192.168.178.1",
        "192.168.178.115",
        "192.168.178.255",
        "::ffff:192.168.178.1",
        "::ffff:0:192.168.178.114",
        "64:ff9b::c0a8:b201",
        "8.8.8.8",
        "fd00::1",
        "fe80::1234",
        "fe80::1234%eth0",
        "fd00::114%eth0",
        "169.254.7.7",
        "169.254.169.254",
        "224.0.0.1",
        "255.255.255.255",
        "localhost",
        "hub.local",
        "fritz.box",
        "host.docker.internal",
        "3232281202",
        "0x7f000001",
        "127.1",
        "127.0.0.01",
        " 127.0.0.1",
        "127.0.0.1\n",
        "127.0.0.1:22",
        "[::1]",
        "１27.0.0.1",
        "127.0.0.1\0",
        "/var/run/docker.sock",
        "*",
        None,
        0,
        2130706433,
        3232281202,
        True,
        ["127.0.0.1"],
        {"a": 1},
    ],
)
def test_any_other_address_is_left_out(address: object):
    assert dials(printed(binding(address))) == []


@pytest.mark.parametrize(
    "port",
    ["22", "2375", "2376", "0", "65536", "-80", "+80", "8e1", "80 ", " 80", "", "８０", "80\n"]
    + ["080", "00022", "9" * 5000, "8080-8090", None, 8080, 80.0, True, ["80"], {"80": 1}],
)
def test_any_other_port_is_left_out(port: object):
    assert dials(printed(binding("127.0.0.1", port))) == []


def test_the_configured_ssh_port_is_left_out():
    output = printed(binding(ANY, "2222"), binding(ANY, "8080"))
    assert [port.port for port in read_ports(output, 2222)] == [8080]


@pytest.mark.parametrize("key", ["80/udp", "80/sctp", "80", "tcp", "", "80/tcp/udp", "x/tcp"])
def test_only_tcp(key: str):
    assert dials(printed(binding("127.0.0.1"), key=key)) == []


@pytest.mark.parametrize(
    "name", ["", "/", "/a b", "/<b>", "/a\n", "/ä", "/‮evil", "/" + "a" * 300, None, 7, []]
)
def test_a_name_docker_would_not_give_is_left_out(name: object):
    assert dials(printed(binding("127.0.0.1"), name=name)) == []


@pytest.mark.parametrize(
    "line",
    [
        "[",
        "[" * 100_000,
        "[]",
        '["/web"]',
        '["/web",null]',
        '["/web",[]]',
        '["/web",{"80/tcp":null}]',
        '["/web",{"80/tcp":{}}]',
        '["/web",{"80/tcp":[null,1,"x",[]]}]',
        '["/web",{"80/tcp":[{}]}]',
        '["/web",{"80/tcp":[{"HostIp":"127.0.0.1"}]}]',
        '["/web",{"80/tcp":[{"HostIp":"127.0.0.1","HostPort":"81"}]},1]',
        '{"HostIp":"127.0.0.1","HostPort":"81"}',
        "null",
        "\x00�",
    ],
)
def test_a_malformed_line_does_not_hide_the_others(line: str):
    assert dials(line + "\n" + printed(binding("127.0.0.1")) + line) == [("127.0.0.1", 8080)]


def test_an_address_is_not_taken_from_anywhere_else_in_the_output():
    """Names on the machine are the typist's: interfaces, containers, labels."""
    crafted = (
        "4: inet    inet 10.0.0.1/24 scope global x\\ 1: lo    inet 192.168.178.1/24 x\n"
        "note 5: x    inet 192.168.178.2/24 x\n"
    )
    output = crafted + printed(*(binding(f"192.168.178.{n}", f"808{n}") for n in (1, 2)))
    assert dials(output) == []


def test_one_entry_for_a_port_and_always_the_same():
    """Views know a port only by its number."""
    both = [binding(ANY), binding("::")]
    assert dials(printed(*both)) == dials(printed(*reversed(both))) == [("127.0.0.1", 8080)]
    a = json.dumps(["/a", {"80/tcp": [binding("192.168.178.114")]}]) + "\n"
    b = json.dumps(["/b", {"80/tcp": [binding("127.0.0.1")]}]) + "\n"
    for output in (a + b, b + a):
        assert read_ports(ADDRESSES + output, 22) == (PublishedPort(8080, "b", "127.0.0.1"),)


def test_the_list_is_bounded():
    output = printed(*(binding(ANY, str(port)) for port in range(8999, 8000, -1)))
    assert [port for _, port in dials(output)] == list(range(8001, 8001 + pages.MAX_PORTS))
