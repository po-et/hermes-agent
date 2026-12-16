"""Use the checkout's prepared interpreter: python -I -B probe.py base|fixed --repo CHECKOUT."""

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


NAMES = ("probe-alpha", "probe-beta")
CONNECTED = "connected"
FAILED = "failed"

NETWORK_GUARD = """\
import ipaddress
import socket

def check_host(host):
    if host in (None, '', 'localhost'):
        return
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise OSError('probe forbids non-loopback networking')

def checked_connect(operation):
    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_host(address[0])
        return operation(sock, address)
    return connect

socket.socket.connect = checked_connect(socket.socket.connect)
socket.socket.connect_ex = checked_connect(socket.socket.connect_ex)
getaddrinfo = socket.getaddrinfo

def local_getaddrinfo(host, *args, **kwargs):
    check_host(host)
    return getaddrinfo(host, *args, **kwargs)

socket.getaddrinfo = local_getaddrinfo
"""


def config(home, servers, *, multiplex=False):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": multiplex},
        "model": {"provider": "custom", "default": "isolated-probe", "base_url": "http://127.0.0.1:9/v1"},
        "updates": {"check": False},
        "auxiliary": {"title_generation": {"enabled": False}},
        "telemetry": {"shared_metrics": {"enabled": False, "send": False}},
        "mcp_servers": servers,
    }), encoding="utf-8")


def cli_rows(repo, env, artifacts, label):
    result = subprocess.run([sys.executable, "-m", "hermes_cli.main", "mcp", "list"],
                            cwd=repo, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=35, check=False)
    (artifacts / f"{label}.out").write_text(result.stdout, encoding="utf-8")
    (artifacts / f"{label}.err").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (label, "CLI exit", result.returncode)
    rows = {}
    for line in result.stdout.splitlines():
        plain = re.sub(r"\x1b\[[0-9;]*m", "", line).strip().lower()
        name = plain.split(maxsplit=1)[0] if plain else ""
        if name in NAMES:
            rows[name] = plain
    assert set(rows) == set(NAMES), (label, "CLI omitted a configured server", sorted(rows))
    displayed = {name: next((status for status in (CONNECTED, FAILED)
                             if re.search(rf"\b{status}\b", row)), "config-only")
                 for name, row in rows.items()}
    return displayed, "unavailable" in result.stdout.lower() or "unavailable" in result.stderr.lower()


async def read_owner_status(launch_home, profile, descriptor, expected):
    from tests.gateway.fixtures.local_recovery_probe import rpc
    from tests.gateway.test_normal_runtime_boot import control
    from websockets.asyncio.client import connect

    grant = control(launch_home, "session-ticket", {"profile_id": str(profile), "purpose": "interactive",
                                                   "instance_id": descriptor["instance_id"]})
    url = descriptor["api_origin"].replace("http:", "ws:", 1) + "/api/ws"
    assert ipaddress.ip_address(urlsplit(url).hostname).is_loopback, "owner must bind loopback"
    protocols = ["hermes-gateway-v1", "hermes-gateway-ticket." + grant["ticket"]]
    actual = {}
    async with connect(url, subprotocols=protocols, proxy=None, open_timeout=15) as socket:
        try:
            previous = None
            async with asyncio.timeout(45):
                while True:
                    answer = await rpc(socket, "mcp.servers.status")
                    assert "result" in answer, ("shared owner refused MCP status", answer.get("error", {}).get("code"))
                    rows = {row["name"]: row for row in answer["result"]["servers"] if row["name"] in NAMES}
                    actual = {name: row["status"] for name, row in rows.items()}
                    if actual != previous:
                        print("owner status", profile.name, actual, flush=True)
                        previous = actual
                    if actual == expected:
                        assert all(rows[name]["tools"] > 0 for name in rows if actual[name] == CONNECTED)
                        return actual
                    await asyncio.sleep(0.25)
        except TimeoutError:
            raise AssertionError((profile.name, "MCP state did not settle", actual, expected)) from None


def run_probe(repo, artifacts, mode):
    sys.path.insert(0, str(repo))
    sys.dont_write_bytecode = True
    user = artifacts / "user"
    home = user / ".hermes"
    secondary = home / "profiles" / "work"
    support = artifacts / "support"
    support.mkdir()
    (support / "sitecustomize.py").write_text(NETWORK_GUARD, encoding="utf-8")
    server = repo / "tests/e2e/core/parity/fixture_mcp_server.py"
    assert server.is_file()
    good = {"command": sys.executable, "args": [str(server)]}
    bad = {"command": str(support / "missing-server")}
    # Same config names, deliberately opposite verified state in the two served homes.
    config(home, dict(zip(NAMES, (good, bad))), multiplex=True)
    config(secondary, dict(zip(NAMES, (bad, good))))

    keep = ("PATH", "LANG", "TZ", "TMPDIR", "RUNNER_TEMP")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               XDG_CONFIG_HOME=str(user / ".config"), XDG_STATE_HOME=str(user / ".local/state"),
               XDG_CACHE_HOME=str(user / ".cache"), XDG_DATA_HOME=str(user / ".local/share"),
               PYTHONPATH=os.pathsep.join((str(support), str(repo))), PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1", NO_COLOR="1", TERM="dumb",
               OPENAI_API_KEY="loopback-test-only", OPENAI_BASE_URL="http://127.0.0.1:9/v1",
               HERMES_DISABLE_LAZY_INSTALLS="1", AWS_EC2_METADATA_DISABLED="true", NO_GCE_CHECK="true")
    os.environ.clear()
    os.environ.update(env)
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from tests.gateway.fixtures.local_recovery_probe import daemon

    offline_before = discover_gateway_endpoint(home, timeout=2)
    offline, unavailable = cli_rows(repo, env, artifacts, "no-owner")
    offline_after = discover_gateway_endpoint(home, timeout=2)
    assert offline_before.endpoint is None and offline_after.endpoint is None, "offline CLI started an owner"
    assert not (home / "gateway.lock").exists(), "offline CLI left a gateway lock"
    assert set(offline.values()) == {"config-only"}, ("offline CLI claimed live status", offline)
    assert unavailable == (mode == "fixed"), ("offline CLI availability", unavailable)

    reports = {}
    with daemon(repo, home, env, barrier=False) as (owner, descriptor):
        assert str(secondary) in {row["profile_id"] for row in descriptor["served_profiles"]}, "secondary not served"
        for name, profile, expected in (("default", home, dict(zip(NAMES, (CONNECTED, FAILED)))),
                                        ("work", secondary, dict(zip(NAMES, (FAILED, CONNECTED))))):
            live = asyncio.run(read_owner_status(home, profile, descriptor, expected))
            cli, unavailable = cli_rows(repo, {**env, "HERMES_HOME": str(profile)}, artifacts, name)
            assert owner.poll() is None, "shared owner exited during CLI read"
            assert not unavailable, (name, "CLI lost its ready owner's status")
            want = live if mode == "fixed" else dict.fromkeys(NAMES, "config-only")
            assert cli == want, (name, "CLI disagreed with probe expectation", cli, want)
            reports[name] = {"owner_status": live, "cli_status": cli}
    return {"pid": owner.pid, "profiles": reports, "offline": offline_after.state}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("base", "fixed"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    repo = args.repo.resolve()
    artifacts = Path(tempfile.mkdtemp(prefix="hm-mcp-list-")).resolve()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    source = repo / "hermes_cli" / "mcp_config.py"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    print(json.dumps({"mode": args.mode, "head": head, "mcp_config_sha256": digest,
                      "artifacts": str(artifacts)}), flush=True)
    report = run_probe(repo, artifacts, args.mode)
    print(json.dumps({"passed": True, "mode": args.mode, "head": head, **report}, sort_keys=True))


if __name__ == "__main__":
    main()
