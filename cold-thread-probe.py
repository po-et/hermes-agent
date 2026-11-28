"""Run as: <checkout Python> -I -B /path/to/probe.py base|fixed --repo /path/to/checkout."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile


DELAY_SECONDS = 18
REPLY = "SLOW-THREAD-OK"
OLD_ERROR = "codex app-server method 'thread/start' timed out after 15s"

FAKE_ENTRYPOINT = """\
import sys
import time
sys.path.insert(0, __CHECKOUT__)
from tests.fakes.providers.codex_app_server import FakeAppServer, main

thread_start = FakeAppServer._HANDLERS['thread/start']

def delayed_thread_start(server, request_id, params):
    server.record({'event': 'probe_delay_started', 'delay_s': __DELAY__})
    started = time.monotonic()
    time.sleep(__DELAY__)
    server.record({'event': 'probe_delay_completed', 'elapsed_s': time.monotonic() - started})
    return thread_start(server, request_id, params)

FakeAppServer._HANDLERS['thread/start'] = delayed_thread_start
raise SystemExit(main(sys.argv[1:]))
"""


def run_probe(repo, expected, artifacts):
    # Run the helper imports with the same isolated account as the child CLI.
    keep = {"PATH", "LANG", "LANGUAGE", "TZ", "TMPDIR"}
    clean_env = {key: value for key, value in os.environ.items()
                 if key in keep or key.startswith("LC_")}
    isolated_home = artifacts / "home"
    extra_env = {
        "CODEX_HOME": str(isolated_home / ".codex"),
        "XDG_CONFIG_HOME": str(isolated_home / ".config"),
        "XDG_STATE_HOME": str(isolated_home / ".local" / "state"),
        "XDG_CACHE_HOME": str(isolated_home / ".cache"),
        "XDG_DATA_HOME": str(isolated_home / ".local" / "share"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    os.environ.clear()
    os.environ.update(clean_env, HOME=str(isolated_home),
                      HERMES_HOME=str(isolated_home / ".hermes"), **extra_env)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    from tests.e2e.core.providers._native_helpers import make_home, run_chat
    from tests.fakes.providers.codex_app_server import FakeCodex

    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    session_source = repo / "agent" / "transports" / "codex_app_server_session.py"
    session_source_sha256 = hashlib.sha256(session_source.read_bytes()).hexdigest()
    fake = FakeCodex(artifacts, [{"steps": [{"kind": "message", "text": REPLY}]}])
    entrypoint = artifacts / "slow_codex.py"
    shim = FAKE_ENTRYPOINT.replace("__CHECKOUT__", repr(str(repo))).replace("__DELAY__", str(DELAY_SECONDS))
    entrypoint.write_text(shim, encoding="utf-8")
    fake_command = shlex.join([sys.executable, str(entrypoint), "--state-dir", str(fake.state_dir)])
    fake.bin.write_text(f'#!/bin/sh\nexec {fake_command} "$@"\n', encoding="utf-8")
    model = {"provider": "openai", "default": "gpt-5.5", "openai_runtime": "codex_app_server",
             "codex_bin": str(fake.bin)}
    home = make_home(artifacts, model, env_file={"OPENAI_API_KEY": "sk-fake-codex-e2e"})
    result = run_chat(home, "Run a fresh Codex turn.", env=extra_env, timeout=120)

    entries = fake.entries()
    methods = [entry["msg"]["method"] for entry in entries
               if entry.get("dir") == "in" and "method" in entry.get("msg", {})]
    elapsed_delays = [round(entry["elapsed_s"], 3) for entry in entries
                      if entry.get("event") == "probe_delay_completed"]
    wire_clean = not fake.violations() and not fake.ignored_fields()
    old_timeout_seen = OLD_ERROR in (result.stdout + result.stderr)
    response_count = result.stdout.count(REPLY)
    thread_starts = methods.count("thread/start")
    turn_starts = methods.count("turn/start")
    reached_start = (methods[:3] == ["initialize", "initialized", "thread/start"]
                     and any(entry.get("event") == "probe_delay_started" for entry in entries))
    if expected == "base":
        # Quiet-mode error status is informational. The wire and exact error are the oracle.
        matched = old_timeout_seen and turn_starts == 0 and response_count == 0
    else:
        matched = (result.returncode == 0 and not old_timeout_seen and thread_starts == 1
                   and turn_starts == 1 and response_count == 1 and len(elapsed_delays) == 1
                   and elapsed_delays[0] >= DELAY_SECONDS)

    passed = reached_start and wire_clean and matched
    if not passed:
        # The native helper uses a fresh synthetic home and allowlisted environment.
        # Keep only short diagnostics; never echo child configuration or the environment.
        from agent.redact import redact_sensitive_text
        diagnostic = (result.stderr + "\n" + result.stdout)[-3500:]
        diagnostic = redact_sensitive_text(diagnostic, force=True)
        diagnostic = re.sub(r"sk-[a-zA-Z0-9_-]+", "[redacted]", diagnostic)
        print(json.dumps({"cli_diagnostic": diagnostic, "observed_methods": methods[:12]}))
    print(json.dumps({
        "expected": expected, "head": head, "passed": passed, "cli_exit_code": result.returncode,
        "cli_elapsed_s": round(result.wall_s, 3), "delay_s": DELAY_SECONDS,
        "elapsed_delays_s": elapsed_delays, "thread_starts": thread_starts, "turn_starts": turn_starts,
        "handshake_and_delay_observed": reached_start, "wire_clean": wire_clean,
        "old_thread_start_timeout": old_timeout_seen, "response_count": response_count,
        "session_source_sha256": session_source_sha256, "artifacts": str(artifacts),
    }, sort_keys=True))
    return 0 if passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expected", choices=("base", "fixed"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    artifacts = Path(tempfile.mkdtemp(prefix=f"hermes-cold-start-{args.expected}-")).resolve()
    try:
        return run_probe(args.repo.resolve(), args.expected, artifacts)
    except (OSError, ImportError, subprocess.SubprocessError, ValueError) as exc:
        # Avoid emitting raw subprocess output or exception data.
        print(json.dumps({"expected": args.expected, "passed": False, "probe_error": type(exc).__name__,
                          "artifacts": str(artifacts)}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
