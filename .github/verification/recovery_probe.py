"""Use the checkout's Python: python -I -B cli_probe.py base|fixed --repo /checkout."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit


MODEL = "hermes-recovery-diagnostic-probe"
PROMPT = "Say only hello for this diagnostic turn."
API_KEY = "sk-hermes-diagnostic-fake-key-never-print"
BODY_MARKER = "probe-provider-payload-metadata-do-not-print"
DAILY_BUCKET = "free-models-per-day-high-balance"
QUOTA_MESSAGE = (
    '[openrouter/recursive/flint-v1.0:free] [429]: '
    '{"error":{"message":"Rate limit exceeded: ' + DAILY_BUCKET + '.","code":429}}'
)
CAPACITY_MESSAGE = "Provider overloaded; try again shortly."
DETAIL = re.compile(r"upstream.*(?:rate.limit|429)|rate.limit.*upstream", re.I)
WAIT = re.compile(r"Provider (?:temporarily )?unavailable.*retrying automatically.*\bcycle 1/1\b", re.I)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
DIAGNOSTIC = re.compile(
    r"error|exception|traceback|warn|failed|refused|not found|unavailable|retry|cycle|"
    r"endpoint|api.mode|provider|responses|completions|model|gateway|HTTP [345]\d\d",
    re.I,
)
INFERENCE_ROUTES = {
    "/chat/completions": "chat-completions", "/v1/chat/completions": "chat-completions",
    "/v1/v1/chat/completions": "chat-completions",
    "/responses": "responses", "/v1/responses": "responses", "/v1/v1/responses": "responses",
    "/messages": "anthropic-messages", "/v1/messages": "anthropic-messages",
    "/v1/v1/messages": "anthropic-messages",
}
MODELS_ROUTES = {"/models", "/v1/models", "/v1/v1/models"}
DISCOVERY_ROUTES = {"/api/show", "/api/tags", "/api/version", "/api/v1/models", "/v1/props", "/props", "/version"}


def safe_diagnostics(output, project, repo):
    output = ANSI.sub("", output)
    for literal in (API_KEY, BODY_MARKER, str(project.parent), str(repo)):
        output = output.replace(literal, "[redacted]")
    output = re.sub(r"http[s]?://[^\s'\"\x60]+", "[endpoint]", output)
    output = re.sub(r"(?:/[^\s/:'\"]+){2,}", "[path]", output)
    output = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[redacted]", output)
    output = re.sub(r"(?i)(authorization|x-api-key|api[_ -]?key)\s*[:=]\s*\S+", r"\1=[redacted]", output)
    output = re.sub(r"\{\s*[\"'](?:error|message|metadata)[\"']\s*:.*", "[provider payload]", output)
    return [line.strip()[:260] for line in output.splitlines() if DIAGNOSTIC.search(line)][-10:]


def includes_prompt(row):
    if not isinstance(row, dict) or row.get("role") != "user":
        return False
    content = row.get("content")
    if isinstance(content, list):
        return any(PROMPT in (part.get("text") or "") for part in content if isinstance(part, dict))
    return isinstance(content, str) and PROMPT in content


class Provider(ThreadingHTTPServer):
    def __init__(self, message):
        super().__init__(("127.0.0.1", 0), Handler)
        self.message = message
        self.calls = []
        self.routes = []
        self.unexpected_requests = 0

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server_port}/v1"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if status == 503:
            # Unlike zero, one second is a usable Retry-After in the Hermes ladder.
            self.send_header("Retry-After", "1")
        self.end_headers()
        self.wfile.write(body)

    def sampled_path(self):
        path = urlsplit(self.path).path
        if len(self.server.routes) < 25:
            self.server.routes.append({
                "method": self.command,
                "path": "/".join(
                    part if re.fullmatch(r"[\w.-]{0,64}", part) else "[redacted]"
                    for part in path.split("/")
                ).replace(API_KEY, "[redacted]"),
            })
        return path

    def do_GET(self):
        path = self.sampled_path()
        if path in MODELS_ROUTES:
            self.respond(200, {
                "object": "list",
                "data": [{"id": MODEL, "object": "model", "context_length": 131072}],
            })
            return
        if path not in DISCOVERY_ROUTES:
            self.server.unexpected_requests += 1
        self.respond(404, {"error": {"message": "Unexpected probe request"}})

    def do_POST(self):
        path = self.sampled_path()
        family = INFERENCE_ROUTES.get(path)
        if family is None:
            if path not in DISCOVERY_ROUTES:
                self.server.unexpected_requests += 1
            self.respond(404, {"error": {"message": "Unexpected probe request"}})
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        messages = payload.get("input", []) if family == "responses" else payload.get("messages", [])
        prompt_matches = (
            PROMPT in messages if isinstance(messages, str) else any(includes_prompt(row) for row in messages)
        )
        self.server.calls.append({
            "family": family,
            "stream": payload.get("stream") is True,
            "model_matches": payload.get("model") == MODEL,
            "prompt_matches": prompt_matches,
            "synthetic_auth_matches": (
                self.headers.get("Authorization") == f"Bearer {API_KEY}"
                or (family == "anthropic-messages" and self.headers.get("x-api-key") == API_KEY)
            ),
            "sdk_retry": self.headers.get("x-stainless-retry-count"),
        })
        error = {
            "message": self.server.message,
            "type": "overloaded_error" if family == "anthropic-messages" else "server_error",
            "code": "server_error",
            "metadata": {"probe_only": BODY_MARKER, "api_key": API_KEY},
        }
        envelope = {"error": error}
        if family == "anthropic-messages":
            envelope["type"] = "error"
        self.respond(503, envelope)


def setup_home(root, base_url, repo):
    home = root / "home"
    hermes_home = home / ".hermes"
    project = root / "project"
    hermes_home.mkdir(parents=True)
    project.mkdir()
    config = {
        "model": {
            "provider": "custom",
            "default": MODEL,
            "base_url": base_url,
            "api_mode": "chat_completions",
            "context_length": 131072,
        },
        "agent": {"api_max_retries": 1, "auto_recovery_cycles": 1},
        "display": {"streaming": False},
        "updates": {"check": False},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "auxiliary": {"title_generation": {"enabled": False}},
        "telemetry": {"shared_metrics": {"enabled": False, "send": False, "offer_version": 2}},
    }
    # JSON is a YAML subset. These files are created in a disposable, isolated profile.
    (hermes_home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    (hermes_home / ".env").write_text(f"OPENAI_API_KEY={API_KEY}\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "HERMES_HOME": str(hermes_home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "CODEX_HOME": str(home / ".codex"),
        "PATH": os.environ.get("PATH", os.defpath),
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "COLUMNS": "220",
        "PYTHONPATH": str(repo),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": str(home / ".aws/config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(home / ".aws/credentials"),
        "NO_GCE_CHECK": "true",
    }
    return project, env


def run_case(name, message, expected, repo, root):
    with Provider(message) as server:
        project, env = setup_home(root / name, server.base_url, repo)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "hermes_cli.main", "chat", "-q", PROMPT],
                cwd=project, env=env, capture_output=True, text=True, encoding="utf-8",
                errors="replace", stdin=subprocess.DEVNULL, timeout=75, check=False,
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)
        calls = list(server.calls)
        routes = list(server.routes)
        unexpected_requests = server.unexpected_requests

    # This is the user-visible CLI stream. Logger messages are not evidence for a wait notice.
    output = ANSI.sub("", completed.stdout)
    lines = output.splitlines()
    wait_lines = list(dict.fromkeys(line.strip() for line in lines if WAIT.search(line)))
    terminal_lines = [line for line in lines if "API failed after" in line]
    stream_pattern = [call["stream"] for call in calls]
    families = {call["family"] for call in calls}
    # The unmodified CLI makes two streaming calls with a nonstreaming detail probe in between.
    # This loopback server is unauthenticated. Auth header presence is only an observation.
    wire_ok = (
        families == {"chat-completions"} and stream_pattern == [True, False, True]
        and all(
            call["model_matches"] and call["prompt_matches"]
            and call["sdk_retry"] == "0"
            for call in calls
        )
    )
    terminal_summary = DAILY_BUCKET if name == "wrapped-quota" else CAPACITY_MESSAGE
    expected_daily = expected == "fixed" and name == "wrapped-quota"
    wait_has_quota = any(DETAIL.search(line) for line in wait_lines)
    wait_hides_payload = all(
        marker not in line for line in wait_lines
        for marker in (BODY_MARKER, API_KEY, DAILY_BUCKET, '{"error":')
    )
    checks = {
        "one_distinct_wait_notice": len(wait_lines) == 1,
        "wait_classifies_quota_as_expected": wait_has_quota == expected_daily,
        "wait_visible_before_terminal_error": bool(wait_lines and terminal_lines)
            and output.index(wait_lines[0]) < output.index(terminal_lines[0]),
        "final_advice_matches_provider": ("after the upstream quota resets" in output) == expected_daily
            and ("it looks temporarily unavailable" in output) != expected_daily,
        "wait_has_no_raw_payload_or_key": wait_hides_payload,
        "terminal_keeps_existing_provider_summary": any(terminal_summary in line for line in terminal_lines),
        "sole_ladder_cycle_exhausted": "Automatic recovery gave up after 1 cycles" in output,
        "wire_has_two_model_attempts": wire_ok,
        "only_expected_http_routes": unexpected_requests == 0,
    }
    # Emit only bounded diagnostics, never raw bodies, query strings, or auth values.
    return {
        "case": name,
        "checks": checks,
        "cli_exit_code": completed.returncode,
        "completion_posts": len(calls),
        "streaming_requests": stream_pattern,
        "inference_families": sorted(families),
        "sdk_retry_counts": [call["sdk_retry"] for call in calls],
        "model_matches": [call["model_matches"] for call in calls],
        "prompt_matches": [call["prompt_matches"] for call in calls],
        "synthetic_auth_matches": [call["synthetic_auth_matches"] for call in calls],
        "sampled_http_routes": routes,
        "unexpected_http_requests": unexpected_requests,
        "wait_has_quota_detail": wait_has_quota,
        "wait_notices": len(wait_lines),
        "cli_stdout": safe_diagnostics(completed.stdout, project, repo),
        "cli_stderr": safe_diagnostics(completed.stderr, project, repo),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expected", choices=("base", "fixed"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    repo = args.repo.resolve()
    try:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        scratch = Path(tempfile.mkdtemp(prefix=f"hermes-recovery-{args.expected}-"))
        results = [
            run_case("wrapped-quota", QUOTA_MESSAGE, args.expected, repo, scratch),
            run_case("ordinary-capacity", CAPACITY_MESSAGE, args.expected, repo, scratch),
        ]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(json.dumps({"expected": args.expected, "passed": False, "probe_error": type(exc).__name__}))
        return 1

    equal_attempt_counts = results[0]["completion_posts"] == results[1]["completion_posts"]
    passed = equal_attempt_counts and all(all(result["checks"].values()) for result in results)
    print(json.dumps({
        "expected": args.expected,
        "head": head,
        "passed": passed,
        "request_counts_match_across_cases": equal_attempt_counts,
        "cases": results,
    }, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
