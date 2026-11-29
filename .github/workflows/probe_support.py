"""Verify #161351: run the prepared Python with -I -B evening-count-probe.py --repo CHECKOUT."""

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


FILTERED, LAZY, FAILED = "probe-filtered", "probe-cached", "probe-failed"
NAMES = {FILTERED, LAZY, FAILED}
LAZY_TTL_MS = 600_000
ROW = re.compile(r"(?P<filter>0 selected|all)\s+(?P<state>connected|lazy|failed|unavailable)\s+"
                 r"(?:✓\s+)?enabled$")

LAZY_SERVER = """\
import json
import os
import sys

with open(sys.argv[1], 'a', encoding='utf-8') as log:
    log.write(f'server {os.getpid()}\\n')
ttl_ms = int(sys.argv[2])
tool = {'name': 'parity_canary', 'description': 'Return a local probe value.',
        'inputSchema': {'type': 'object', 'properties': {}}}
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    method = request.get('method')
    reply = {'jsonrpc': '2.0', 'id': request['id']}
    if method == 'initialize':
        reply['result'] = {'protocolVersion': request['params']['protocolVersion'],
                           'capabilities': {'tools': {}}, 'serverInfo': {'name': 'ttl-canary', 'version': '1'}}
    elif method == 'tools/list':
        reply['result'] = {'tools': [tool], 'ttlMs': ttl_ms}
        with open(sys.argv[3], 'a', encoding='utf-8') as log:
            log.write(json.dumps({'method': method, 'ttlMs': reply['result']['ttlMs']}) + '\\n')
    elif method == 'ping':
        reply['result'] = {}
    elif method == 'tools/call':
        reply['result'] = {'content': [{'type': 'text', 'text': 'cache-canary'}]}
    else:
        reply['error'] = {'code': -32601, 'message': 'Method not found'}
    print(json.dumps(reply), flush=True)
"""

NETWORK_GUARD = """\
import ipaddress
import socket

def check(host):
    if host in (None, '', 'localhost'):
        return
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local:
        raise OSError('probe forbids non-loopback networking')

def connect_only_locally(operation):
    def guarded(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check(address[0])
        return operation(sock, address)
    return guarded

socket.socket.connect = connect_only_locally(socket.socket.connect)
socket.socket.connect_ex = connect_only_locally(socket.socket.connect_ex)
getaddrinfo = socket.getaddrinfo

def local_getaddrinfo(host, *args, **kwargs):
    check(host)
    return getaddrinfo(host, *args, **kwargs)

socket.getaddrinfo = local_getaddrinfo
"""


def prepare(repo, root):
    home = root / "user" / ".hermes"
    home.mkdir(mode=0o700, parents=True)
    support = root / "support"
    support.mkdir()
    (support / "sitecustomize.py").write_text(NETWORK_GUARD, encoding="utf-8")
    server = repo / "tests/e2e/core/parity/fixture_mcp_server.py"
    assert server.is_file(), "missing upstream stdio canary"
    pid_log = root / "lazy-pid.log"
    ttl_log = root / "lazy-wire-ttl.jsonl"
    # The stock canary omits ttlMs. MCP 2.x defaults absence to 0, and this checkout
    # persists that default as an immediately expired entry. Send an explicit wire TTL.
    lazy_server = support / "lazy_server.py"
    lazy_server.write_text(LAZY_SERVER, encoding="utf-8")
    good = {"command": sys.executable, "args": [str(server)]}
    no_utilities = {"resources": False, "prompts": False}
    servers = {
        FILTERED: {**good, "tools": {**no_utilities, "include": []}},
        LAZY: {"command": sys.executable, "args": [str(lazy_server), str(pid_log), str(LAZY_TTL_MS), str(ttl_log)],
               "tools": no_utilities, "lazy": True},
        FAILED: {"command": str(support / "missing-server")},
    }
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": False},
        "model": {"provider": "custom", "default": "count-probe", "base_url": "http://127.0.0.1:9/v1"},
        "auxiliary": {"title_generation": {"enabled": False}},
        "updates": {"check": False},
        "telemetry": {"shared_metrics": {"enabled": False, "send": False}},
        "mcp_servers": servers,
    }), encoding="utf-8")
    user = home.parent
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TZ", "TMPDIR") if key in os.environ}
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               XDG_CONFIG_HOME=str(user / ".config"), XDG_STATE_HOME=str(user / ".local/state"),
               XDG_CACHE_HOME=str(user / ".cache"), XDG_DATA_HOME=str(user / ".local/share"),
               PYTHONPATH=os.pathsep.join((str(support), str(repo))), PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1", NO_COLOR="1", TERM="dumb",
               OPENAI_API_KEY="loopback-test-only", OPENAI_BASE_URL="http://127.0.0.1:9/v1",
               HERMES_DISABLE_LAZY_INSTALLS="1", AWS_EC2_METADATA_DISABLED="true", NO_GCE_CHECK="true")
    os.environ.clear()
    os.environ.update(env)
    return home, env, pid_log, ttl_log


def cli_rows(repo, env, root, stage):
    result = subprocess.run([sys.executable, "-m", "hermes_cli.main", "mcp", "list"], cwd=repo, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=35, check=False)
    (root / f"{stage}.out").write_text(result.stdout, encoding="utf-8")
    (root / f"{stage}.err").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (stage, "CLI exit", result.returncode)
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert re.search(r"Tools\s+Gateway\s+Config", text, re.IGNORECASE), (stage, "unexpected CLI headings")
    rows = {}
    for line in text.lower().splitlines():
        words = line.split()
        if words and words[0] in NAMES:
            match = ROW.search(line.rstrip())
            assert match, (stage, "unexpected CLI row", line)
            rows[words[0]] = {"gateway": match.group("state"), "config_filter": match.group("filter")}
    assert rows.keys() == NAMES, (stage, "missing configured server", rows)
    return rows


async def owner_status(home, descriptor, expected):
    from tests.gateway.fixtures.local_recovery_probe import rpc, websocket

    assert ipaddress.ip_address(urlsplit(descriptor["api_origin"]).hostname).is_loopback
    actual = {}
    async with websocket(home, descriptor, proxy=None, open_timeout=15) as socket:
        try:
            async with asyncio.timeout(45):
                while True:
                    response = await rpc(socket, "mcp.servers.status")
                    assert "result" in response, ("owner status refused", response.get("error", {}).get("code"))
                    actual = {row["name"]: (row["status"], row["tools"]) for row in response["result"]["servers"]
                              if row["name"] in NAMES}
                    if actual == expected:
                        return actual
                    await asyncio.sleep(0.25)
        except TimeoutError:
            raise AssertionError(("owner did not report expected status/count", actual, expected)) from None


def run_probe(repo, root):
    home, env, pid_log, ttl_log = prepare(repo, root)
    sys.path.insert(0, str(repo))
    sys.dont_write_bytecode = True
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from tests.gateway.fixtures.local_recovery_probe import daemon

    filters = {FILTERED: "0 selected", LAZY: "all", FAILED: "all"}
    offline = cli_rows(repo, env, root, "offline")
    assert offline == {name: {"gateway": "unavailable", "config_filter": value}
                       for name, value in filters.items()}, offline
    assert discover_gateway_endpoint(home, timeout=2).endpoint is None and not (home / "gateway.lock").exists()
    assert not pid_log.exists(), "offline CLI spawned the canary"

    warm = {FILTERED: ("connected", 0), LAZY: ("lazy", 1), FAILED: ("failed", 0)}
    cold = {**warm, LAZY: ("connected", 1)}
    with daemon(repo, home, env, barrier=False) as (first, descriptor):
        primed = asyncio.run(owner_status(home, descriptor, cold))
        spawned = pid_log.read_text(encoding="utf-8").splitlines()
        assert len(spawned) == 1 and spawned[0].startswith("server "), spawned
        wire = [json.loads(line) for line in ttl_log.read_text(encoding="utf-8").splitlines()]
        assert wire and all(row == {"method": "tools/list", "ttlMs": LAZY_TTL_MS} for row in wire), wire
        cache = json.loads((home / "cache" / "mcp_schema_cache.json").read_text(encoding="utf-8"))
        assert [tool["name"] for tool in cache[LAZY]["tools"]] == ["parity_canary"]
        ttl = cache[LAZY].get("ttl_ms")
        assert ttl == LAZY_TTL_MS, ("owner did not store the explicit tools/list TTL", ttl)
        print(json.dumps({"cold_owner": primed, "lazy_wire_ttl_ms": wire[0]["ttlMs"],
                          "lazy_cache_ttl_ms": ttl}), flush=True)
    (root / "cold-owner.log").write_bytes((home / "restart.log").read_bytes())

    with daemon(repo, home, env, barrier=False) as (second, descriptor):
        assert second.pid != first.pid
        live = asyncio.run(owner_status(home, descriptor, warm))
        cli = cli_rows(repo, env, root, "live")
        expected = {name: {"gateway": state, "config_filter": filters[name]} for name, (state, _) in live.items()}
        assert cli == expected, ("CLI gateway status or config filter", cli, expected)
        assert pid_log.read_text(encoding="utf-8").splitlines() == spawned, "lazy canary spawned on cache hit"
    return {"cold_owner": primed, "warm_owner": live, "cli": cli, "offline": offline,
            "owner_pids": [first.pid, second.pid], "lazy_cache_ttl_ms": ttl, "lazy_new_spawns": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    repo = args.repo.resolve()
    root = Path(tempfile.mkdtemp(prefix="hm-count-")).resolve()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    digest = hashlib.sha256((repo / "hermes_cli/mcp_config.py").read_bytes()).hexdigest()
    print(json.dumps({"head": head, "mcp_config_sha256": digest, "artifacts": str(root)}), flush=True)
    result = run_probe(repo, root)
    print(json.dumps({"passed": True, "head": head, **result}, sort_keys=True))


if __name__ == "__main__":
    main()
