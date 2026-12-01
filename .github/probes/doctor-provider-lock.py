"""Windows public-CLI oracle for Hermes #161902. Run as: python repro.py baseline|fixed."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def expected_lock_error(output):
    # Rich may wrap in the middle of a long Windows temp path.
    finding = output.split("ERROR:", 1)[-1].split("registrations:", 1)[0]
    joined = "".join(line.strip() for line in finding.splitlines())
    return all(text in joined for text in (
        "unexpected validation failure: PermissionError: [WinError 32]",
        "hermes-plugin-doctor-", "owner.lock",
    ))


def check_case(root, enumerate_first, mode):
    case = root / ("enumerate" if enumerate_first else "control")
    home, temp, plugin = case / "home", case / "temp", case / "probe"
    for path in (home, temp, plugin):
        path.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: probe\nkind: model-provider\n", encoding="utf-8")
    (plugin / "__init__.py").write_text(
        "from providers import list_providers, register_provider\n"
        "from providers.base import ProviderProfile\n"
        + ("list_providers()\n" if enumerate_first else "")
        + 'register_provider(ProviderProfile(name="probe", auth_type="external_process", '
          'process_command="probe"))\n',
        encoding="utf-8",
    )
    env = dict(os.environ, HERMES_HOME=str(home), TMP=str(temp), TEMP=str(temp),
               TMPDIR=str(temp), PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_COLOR="1")
    result = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "plugins", "doctor", str(plugin), "--ci"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", timeout=180,
    )
    print(f"[{case.name}] rc={result.returncode}\n{result.stdout}", flush=True)
    registrations = result.stdout.partition("registrations:")[2]
    if " ".join(registrations.split()) != "0 tool(s), 0 hook(s), provider(s): probe":
        raise AssertionError("Doctor should register only the intended plugin")
    if mode == "baseline" and enumerate_first:
        if result.returncode == 0 or not expected_lock_error(result.stdout):
            raise AssertionError("expected the registered plugin to fail on Doctor's snapshot owner.lock")
    else:
        if result.returncode or "OK: runtime discovery, manifest parsing, import, and registration passed" not in result.stdout:
            raise AssertionError("Doctor should accept this plugin")
        leftovers = list(temp.glob("hermes-plugin-doctor-*"))
        if leftovers:
            raise AssertionError(f"Doctor left temporary homes behind: {leftovers}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("baseline", "fixed"))
    mode = parser.parse_args().mode
    if sys.platform != "win32":
        parser.error("requires Windows file-lock semantics")
    root = Path(tempfile.mkdtemp(prefix="provider-doctor-probe-", dir=os.environ["RUNNER_TEMP"]))
    check_case(root, False, mode)
    check_case(root, True, mode)
    print(f"{mode}: all public-CLI expectations met")
