"""Hosted compatibility probe for Doctor beside a retained model provider.

Run with the prepared checkout's dependency interpreter and the checkout path.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

WARM = "warm-snapshot-probe"
CHECKED = "doctor-enumeration-probe"


def write_plugin(path: Path, name: str, code: str) -> None:
    path.mkdir(parents=True)
    (path / "plugin.yaml").write_text(f"name: {name}\nkind: model-provider\n", encoding="utf-8")
    (path / "__init__.py").write_text(code, encoding="utf-8")


def file_tree(path: Path) -> dict[str, bytes]:
    return {str(file.relative_to(path)): file.read_bytes()
            for file in path.rglob("*") if file.is_file() and file.name != "owner.lock"}


def deny_network(*args, **kwargs):
    raise OSError("Warm Doctor probe forbids network access")


def verify(checkout: Path, root: Path) -> None:
    assert sys.flags.isolated and sys.dont_write_bytecode
    home, scratch = root / "home", root / "scratch"
    assert Path(tempfile.gettempdir()).resolve() == scratch
    sys.path.insert(0, str(checkout))
    socket.create_connection = socket.socket.connect = socket.socket.connect_ex = deny_network
    socket.getaddrinfo = deny_network

    from hermes_cli.plugin_dev import doctor_plugin
    from hermes_constants import get_default_hermes_root, get_process_hermes_home
    from providers import get_provider_profile, plugin_reload

    assert Path(plugin_reload.__file__).resolve() == checkout / "providers" / "plugin_reload.py"
    assert get_process_hermes_home().resolve() == get_default_hermes_root().resolve() == home
    (home / "config.yaml").write_text("plugins:\n  isolation: in-process\n", encoding="utf-8")
    installed = home / "plugins" / WARM
    write_plugin(installed, WARM, f"""\
from providers import register_provider
from providers.base import ProviderProfile

class WarmProfile(ProviderProfile):
    def create_client(self, *, access):
        from .lazy import value
        return value

register_provider(WarmProfile(name={WARM!r}, auth_type="external_process", process_command="unused"))
""")
    lazy = installed / "lazy.py"
    lazy.write_text("value = 'original frozen value'\n", encoding="utf-8")
    profile = get_provider_profile(WARM)
    assert profile is not None, "warm provider did not load"
    package = sys.modules[type(profile).__module__]
    lazy_module = package.__name__ + ".lazy"
    frozen = Path(package.__file__).resolve().parent
    frozen_root = plugin_reload._snapshot_root
    assert frozen_root is not None and frozen_root.is_relative_to(home)
    assert frozen.is_relative_to(frozen_root) and frozen != installed
    assert lazy_module not in sys.modules
    assert (frozen / "lazy.py").read_bytes() == lazy.read_bytes()

    lazy.write_text("value = 'modified installed value, must not load'\n", encoding="utf-8")
    before_frozen = file_tree(frozen_root)
    owner_lock = frozen_root / "owner.lock"
    owner_lock_before = owner_lock.stat()
    before_installed = file_tree(installed)
    subject = root / CHECKED
    write_plugin(subject, CHECKED, f"""\
import os
from pathlib import Path
from providers import list_providers, register_provider
from providers.base import ProviderProfile

staged = Path(os.environ["HERMES_HOME"]).resolve()
assert staged.parent == Path(os.environ["TMPDIR"]).resolve()
assert staged.name.startswith("hermes-plugin-doctor-")
assert all(profile.name != {WARM!r} for profile in list_providers())
register_provider(ProviderProfile(name={CHECKED!r}, auth_type="external_process", process_command="unused"))
""")
    before_subject = file_tree(subject)
    report = doctor_plugin(subject)
    assert report.ok, report.format_text()
    assert report.registered_providers == (CHECKED,), report.format_text()
    assert not list(scratch.glob("hermes-plugin-doctor-*")), "Doctor staging directory survived"
    assert get_process_hermes_home().resolve() == home
    assert file_tree(frozen_root) == before_frozen, "Doctor changed another provider's snapshot root"
    assert os.path.samestat(owner_lock_before, owner_lock.stat())
    assert file_tree(installed) == before_installed
    assert file_tree(subject) == before_subject
    assert sys.modules.get(package.__name__) is package and lazy_module not in sys.modules
    assert profile.create_client(access=None) == "original frozen value"
    assert Path(sys.modules[lazy_module].__file__).resolve() == frozen / "lazy.py"
    print(json.dumps({"doctor_ok": True, "doctor_provider": CHECKED, "staging_removed": True,
                      "warm_snapshot_unchanged": True, "retained_lazy_value": "original frozen value"}))


def launch(checkout: Path) -> None:
    root = Path(tempfile.mkdtemp(prefix="hermes-warm-doctor-", dir=os.environ.get("RUNNER_TEMP"))).resolve()
    home, scratch, bundled = (root / name for name in ("home", "scratch", "bundled"))
    for path in (home, scratch, bundled):
        path.mkdir(mode=0o700)
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR") if name in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               HERMES_HOME=str(home), HERMES_BUNDLED_PLUGINS=str(bundled), HERMES_ENABLE_PROJECT_PLUGINS="0",
               HERMES_DISABLE_LAZY_INSTALLS="1", TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch),
               XDG_CONFIG_HOME=str(home), XDG_CACHE_HOME=str(home), XDG_DATA_HOME=str(home),
               XDG_STATE_HOME=str(home))
    subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker",
                    str(checkout), str(root)], cwd=root, env=env, timeout=60, check=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        verify(Path(sys.argv[2]), Path(sys.argv[3]))
    elif len(sys.argv) == 2:
        launch(Path(sys.argv[1]).resolve(strict=True))
    else:
        raise SystemExit("Usage: python warm_probe.py CHECKOUT_PATH")
