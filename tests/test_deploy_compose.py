"""The two compose files, read as text.

Docker is not needed here, and neither is a YAML parser: these tests only check that the lines
which hold each container down are still in the file. CI is where Compose itself reads both
files. What this catches is the quiet edit, a hardening line dropped while something else was
being changed, which Compose would accept without a word.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

DEPLOY = Path(__file__).parent.parent / "deploy"
EXPORTER = DEPLOY / "exporter" / "compose.yaml"
SERVER = DEPLOY / "server" / "compose.yaml"

# What every container in this project runs under, whatever else it does.
HELD_DOWN = (
    "read_only: true",
    "cap_drop: [ALL]",
    'security_opt: ["no-new-privileges:true"]',
    "pids_limit: 128",
)


def services(compose_file: Path) -> dict[str, str]:
    """Each service's block of the file, without comments."""
    text = re.sub(r"(^|\s)#.*", "", compose_file.read_text())
    body = re.search(r"^services:\n(.*?)(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL)
    assert body is not None
    blocks = re.split(r"^  ([\w-]+):\n", body.group(1), flags=re.MULTILINE)
    return dict(zip(blocks[1::2], blocks[2::2], strict=True))


def binds(service: str) -> list[str]:
    """Each bind mount in a service block, as its own piece of text."""
    return [
        mount
        for mount in re.split(r"^      - ", service, flags=re.MULTILINE)
        if "type: bind" in mount
    ]


ALL_SERVICES = [
    pytest.param(EXPORTER, "export", id="export"),
    pytest.param(SERVER, "mcp-server", id="mcp-server"),
    pytest.param(SERVER, "caddy", id="caddy"),
]


def test_the_files_hold_the_services_these_tests_know_about() -> None:
    assert list(services(EXPORTER)) == ["export"]
    assert list(services(SERVER)) == ["mcp-server", "caddy"]


@pytest.mark.parametrize(("compose_file", "name"), ALL_SERVICES)
def test_every_container_is_held_down(compose_file: Path, name: str) -> None:
    service = services(compose_file)[name]

    for line in HELD_DOWN:
        assert line in service, f"{name} has lost: {line}"
    # A fixed user that is not root, and ceilings on processor time and on memory with no
    # swap beyond it.
    assert re.search(r'^    user: "1000[12]:1000[12]"$', service, re.MULTILINE)
    assert re.search(r"^    cpus: 0\.\d+$", service, re.MULTILINE)
    limit = re.search(r"^    mem_limit: (\d+m)$", service, re.MULTILINE)
    assert limit is not None
    assert f"memswap_limit: {limit.group(1)}" in service
    assert "privileged" not in service and "cap_add" not in service


@pytest.mark.parametrize(("compose_file", "name"), ALL_SERVICES)
def test_a_mistyped_path_is_an_error_not_a_new_directory(compose_file: Path, name: str) -> None:
    mounts = binds(services(compose_file)[name])

    assert mounts
    for mount in mounts:
        assert "create_host_path: false" in mount


def test_the_export_job_has_the_lowest_priority_and_no_network() -> None:
    export = services(EXPORTER)["export"]

    assert "cpu_shares: 2" in export
    assert "network_mode: none" in export
    # The website's data is read and never written. The one writable mount is the output.
    site_data = export[export.index("source: site-data") :].split("      - ")[0]
    assert "read_only: true" in site_data
    writable = [mount for mount in binds(export) if "read_only: true" not in mount]
    assert len(writable) == 1 and "target: /out" in writable[0]


def test_the_server_reads_its_data_and_publishes_no_port() -> None:
    server = services(SERVER)["mcp-server"]

    assert not re.search(r"^    ports:", server, re.MULTILINE)
    (data,) = binds(server)
    assert "target: /data" in data and "read_only: true" in data


def test_the_health_check_starts_no_python() -> None:
    """A new Python process every few seconds was most of what the idle server cost."""
    server = services(SERVER)["mcp-server"]
    check = server[server.index("healthcheck:") :]

    assert "- bash" in check and "python" not in check
    assert "/dev/tcp/127.0.0.1/8000" in check
    assert '"$$code" = 200' in check  # a single dollar sign would be Compose's to fill in


def test_the_proxy_publishes_one_port_and_mounts_nothing_writable() -> None:
    proxy = services(SERVER)["caddy"]

    assert re.findall(r'^      - "([^"]+)"$', proxy, re.MULTILINE) == ["443:8443/tcp"]
    for mount in binds(proxy):
        assert "read_only: true" in mount
    # Pinned by tag and by digest, so a restart cannot pick up a different image.
    assert re.search(r"^    image: caddy:[\d.]+-alpine@sha256:[0-9a-f]{64}$", proxy, re.MULTILINE)


def test_the_server_example_gives_compose_every_value_it_requires() -> None:
    """CI checks compose.yaml against .env.example, and Compose stops at an empty ${NAME:?}."""
    required = set(re.findall(r"\$\{([A-Z_]+):\?\}", SERVER.read_text()))
    example: dict[str, str] = {}
    for line in (SERVER.parent / ".env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            example[name] = value

    assert {"MCP_DATA_DIR", "MCP_CERTS_DIR", "MCP_HOSTNAME"} <= required
    assert sorted(name for name in required if not example.get(name)) == []
    # Sign-in is all three values or none, and the example as copied must start.
    assert not [name for name in example if name.startswith("ATD_AUTH_")]
