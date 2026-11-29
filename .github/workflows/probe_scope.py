"""Compare a successful, separate MCP test connection with an unchanged failed owner."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import probe_support as support


def run(mode):
    repo = Path.cwd()
    root = Path(tempfile.mkdtemp(prefix="hm-mcp-scope-"))
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    home, env, _ = support.prepare(repo, root)
    path = home / "config.yaml"
    config = json.loads(path.read_text())
    server = support.FAILED
    support.NAMES = {server}
    entry = config["mcp_servers"][server]
    config["mcp_servers"] = {server: entry}
    path.write_text(json.dumps(config))
    sys.path.insert(0, str(repo))
    from tests.gateway.fixtures.local_recovery_probe import daemon

    with daemon(repo, home, env, barrier=False) as (owner, descriptor):
        expected = {server: ("failed", 0)}
        before = asyncio.run(support.owner_status(home, descriptor, expected))
        executable = Path(entry["command"])
        fixture = repo / "tests/e2e/core/parity/fixture_mcp_server.py"
        executable.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(fixture)!r}, run_name='__main__')\n")
        executable.chmod(0o700)
        result = subprocess.run([sys.executable, "-m", "hermes_cli.main", "mcp", "test", server],
                                cwd=repo, env=env, capture_output=True, text=True, timeout=45, check=False)
        assert result.returncode == 0, ("probe exit", result.returncode, result.stdout[-500:])
        assert "Connected" in result.stdout and "parity_canary" in result.stdout, "canary not discovered"
        after = asyncio.run(support.owner_status(home, descriptor, expected))
        assert owner.poll() is None and after == before
        assert "failed" in support.cli_rows(repo, env, root, "after-probe")[server]["gateway"]
        explained = "separate connection" in result.stdout and "hermes mcp list" in result.stdout
        assert explained == (mode == "fixed"), (mode, "scope guidance", explained)
        print(json.dumps({"source": head, "mode": mode, "before": before, "after": after,
                          "probe_exit": result.returncode, "discovered": "parity_canary", "scope_explained": explained}))


if __name__ == "__main__":
    run(sys.argv[1])
