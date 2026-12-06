"""``run -p ios --watch`` on a simulator: staging, the swap and the restart."""

from __future__ import annotations

import json
import signal
import subprocess
import textwrap
from pathlib import Path

import pytest

from kivyforge.cli._common import ToolchainError
from kivyforge.config import load_config_from_text
from kivyforge.platforms.ios import live

PYPROJECT = textwrap.dedent(
    """
    [project]
    name = "watchdemo"
    version = "1.0.0"

    [tool.kivy]
    app_dir = "src"
    entry_point = "main"

    [tool.kivy.ios]
    schema_version = 1
    bundle_id = "org.example.watchdemo"
    deployment_target = "16.0"

    [tool.kivy.ios.python]
    version = "3.15.0"
    """
)


def _project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    src = tmp_path / "src"
    (src / "__pycache__").mkdir(parents=True)
    (src / "main.py").write_text("print('hi')\n")
    (src / "main.kv").write_text("Label:\n")
    (src / "__pycache__" / "main.cpython-315.pyc").write_bytes(b"stale")
    (src / "watchdemo.egg-info").mkdir()
    (src / "watchdemo.egg-info" / "PKG-INFO").write_text("Name: watchdemo\n")
    return tmp_path


def _config(root: Path):
    return load_config_from_text((root / "pyproject.toml").read_text())


def _files(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


# --- the staged folder ----------------------------------------------------- #


def test_stage_app_matches_what_the_build_puts_in_the_bundle(tmp_path):
    """Xcode's copy of app_dir, with generated metadata for the egg-info."""
    root = _project(tmp_path)
    dest = tmp_path / "out"
    live.stage_app(_config(root), root, dest)

    names = _files(dest)
    assert {"main.py", "main.kv"} <= names
    assert any(n.startswith("watchdemo-1.0.0.dist-info/") for n in names)
    assert not any("egg-info" in n or "__pycache__" in n for n in names)


def test_stage_app_needs_the_app_dir(tmp_path):
    root = _project(tmp_path)
    config = load_config_from_text(PYPROJECT.replace('"src"', '"missing"'))
    with pytest.raises(ToolchainError, match="app_dir does not exist"):
        live.stage_app(config, root, tmp_path / "out")


# --- sending --------------------------------------------------------------- #


def _bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "Bundle" / "watchdemo.app"
    (bundle / "app").mkdir(parents=True)
    (bundle / "app" / "deleted.py").write_text("gone = True\n")
    (bundle / "Info.plist").write_text("plist")
    return bundle


def test_send_replaces_the_bundled_app_folder(tmp_path):
    root = _project(tmp_path)
    bundle = _bundle(tmp_path)

    files, size = live.send(_config(root), root, bundle)

    assert "deleted.py" not in _files(bundle / "app")
    assert (bundle / "app" / "main.py").read_text() == "print('hi')\n"
    assert (bundle / "Info.plist").read_text() == "plist"  # the rest is untouched
    assert not (bundle / "app.kivyforge-new").exists()
    assert files == len(_files(bundle / "app")) and size > 0


def test_a_failed_staging_leaves_the_installed_app(tmp_path):
    root = _project(tmp_path)
    bundle = _bundle(tmp_path)
    config = load_config_from_text(PYPROJECT.replace('"src"', '"missing"'))

    with pytest.raises(ToolchainError):
        live.send(config, root, bundle)

    assert _files(bundle / "app") == {"deleted.py"}


# --- the console ------------------------------------------------------------ #


class _Proc:
    def __init__(self, calls):
        self.calls = calls
        self.running = True

    def poll(self):
        return None if self.running else 0

    def send_signal(self, sig):
        self.calls.append(signal.Signals(sig).name)
        self.running = False

    def kill(self):
        self.calls.append("kill")
        self.running = False

    def wait(self, timeout=None):
        return 0


def test_console_launches_in_its_own_session_and_stops(tmp_path):
    calls: list = []

    def popen(argv, **kw):
        calls.append((argv, kw))
        return _Proc(calls)

    console = live.Console(popen=popen)
    console.launch(live.simctl_console("UDID", "org.x"))
    # A relaunch ends the previous one, app too.
    console.launch(live.simctl_console("UDID", "org.x"))
    console.stop(keep_app=True)  # Ctrl-C: SIGKILL leaves the app running

    argv, kw = calls[0]
    assert argv == [
        "xcrun",
        "simctl",
        "launch",
        "--console",
        "--terminate-running-process",
        "UDID",
        "org.x",
    ]
    # Ctrl-C in the terminal must reach the watch, not the console.
    assert kw["start_new_session"] is True
    assert kw["stdin"] is subprocess.DEVNULL
    # SIGTERM would be ignored, and leave the watch waiting.
    assert [c for c in calls if isinstance(c, str)] == ["SIGINT", "kill"]


def test_console_that_will_not_start_is_a_spawn_failure():
    def popen(argv, **kw) -> _Proc:
        raise FileNotFoundError("xcrun")

    with pytest.raises(ToolchainError, match="could not run xcrun") as exc:
        live.Console(popen=popen).launch(live.simctl_console("UDID", "org.x"))
    assert exc.value.exit_code == 3


# --- one send cycle ---------------------------------------------------------- #


class _Console(live.Console):
    def __init__(self, calls):
        super().__init__()
        self.calls = calls

    def launch(self, argv):
        self.calls.append(("launch", argv[1], argv[-1]))

    def stop(self, *, keep_app=False):
        self.calls.append(("stop", keep_app))


def test_send_and_restart_stops_the_app_before_swapping(tmp_path, monkeypatch):
    root = _project(tmp_path)
    bundle = _bundle(tmp_path)
    calls: list[tuple] = []
    monkeypatch.setattr(live, "app_container", lambda udid, bundle_id: bundle)

    def run_command(argv, check=True):
        calls.append(("run", tuple(argv[2:])))

    monkeypatch.setattr(live, "run_command", run_command)
    real_send = live.send
    monkeypatch.setattr(
        live,
        "send",
        lambda config, project_root, b: (
            calls.append(("send",)) or real_send(config, project_root, b)
        ),
    )
    target = live.SimulatorLiveTarget(
        root, version=None, udid="UDID", console=_Console(calls)
    )

    target.send_and_restart()

    assert calls == [
        ("stop", False),
        ("run", ("terminate", "UDID", "org.example.watchdemo")),
        ("send",),
        ("launch", "simctl", "org.example.watchdemo"),
    ]
    assert (bundle / "app" / "main.py").exists()


def test_inputs_and_python_come_from_the_current_config(tmp_path):
    root = _project(tmp_path)
    target = live.SimulatorLiveTarget(root, version=None, udid="UDID")
    inputs = target.inputs()
    assert inputs.app_dir == (root / "src").resolve()
    assert (root / "pyproject.toml").resolve() in inputs.build_paths
    assert (root / "pylock.ios.toml").resolve() in inputs.build_paths
    assert target.target_python() == (3, 15)


def test_close_leaves_the_app_running(tmp_path):
    calls: list[tuple] = []
    target = live.SimulatorLiveTarget(
        _project(tmp_path), version=None, udid="UDID", console=_Console(calls)
    )
    target.close()
    assert calls == [("stop", True)]


# --- iPhone ------------------------------------------------------------------ #


def _devicectl_json(argv, payload):
    out = Path(argv[argv.index("--json-output") + 1])
    out.write_text(json.dumps(payload))


def test_installed_base_is_the_bundle_container_folder(monkeypatch):
    url = (
        "file:///private/var/containers/Bundle/Application/"
        "F4F6FA27-E2E6-4098-8758-5AB198F64893/watchdemo.app/"
    )
    monkeypatch.setattr(
        live,
        "run_command",
        lambda argv: _devicectl_json(argv, {"result": {"apps": [{"url": url}]}}),
    )
    base = live.installed_base("DEV", "org.example.watchdemo")
    assert base == "F4F6FA27-E2E6-4098-8758-5AB198F64893"


def test_installed_base_needs_the_app_installed(monkeypatch):
    monkeypatch.setattr(
        live,
        "run_command",
        lambda argv: _devicectl_json(argv, {"result": {"apps": []}}),
    )
    with pytest.raises(ToolchainError, match="not installed"):
        live.installed_base("DEV", "org.example.watchdemo")


def test_manifest_names_the_install_and_every_file(tmp_path):
    """The format kivyforge_bootstrap.m parses: header, base, size and path."""
    generation = tmp_path / "g1"
    (generation / "app" / "pkg").mkdir(parents=True)
    # Bytes: write_text would turn "\n" into "\r\n" on Windows.
    (generation / "app" / "main.py").write_bytes(b"x = 1\n")
    (generation / "app" / "pkg" / "data file.txt").write_bytes(b"abc")

    files, size = live.write_manifest(generation, "BASE-UUID")

    assert (generation / "MANIFEST").read_bytes().decode().split("\n")[:-1] == [
        "kivyforge-live 1",
        "base BASE-UUID",
        "6 main.py",
        "3 pkg/data file.txt",
    ]
    assert (files, size) == (2, 9)


def _device_target(root, calls, clock=lambda: 42):
    target = live.DeviceLiveTarget(
        root, version=None, destination=None, console=_Console(calls), clock=clock
    )
    target._device = live.Device(
        identifier="DEV",
        name="iPhone",
        platform="iOS",
        tunnel_state="connected",
        pairing_state="paired",
    )
    target._base = "BASE-UUID"
    return target


def test_device_send_copies_a_new_generation_then_relaunches(tmp_path, monkeypatch):
    root = _project(tmp_path)
    calls: list[tuple] = []
    copied: dict[str, str] = {}

    def run_command(argv):
        source = Path(argv[argv.index("--source") + 1])
        copied["manifest"] = (source / "MANIFEST").read_text()
        copied["main"] = (source / "app" / "main.py").read_text()
        calls.append(("copy", argv[argv.index("--destination") + 1]))

    monkeypatch.setattr(live, "run_command", run_command)

    _device_target(root, calls).send_and_restart()

    # Copied while the old app still runs. Then only the console client is
    # stopped (SIGINT would reach the app as KeyboardInterrupt), and
    # --terminate-existing ends the app.
    assert calls == [
        ("copy", "Library/kivyforge-live/g00000000000000000042"),
        ("stop", True),
        ("launch", "devicectl", "org.example.watchdemo"),
    ]
    assert copied["manifest"].startswith("kivyforge-live 1\nbase BASE-UUID\n")
    assert copied["main"] == "print('hi')\n"


def test_a_failed_device_copy_leaves_the_app_running(tmp_path, monkeypatch):
    root = _project(tmp_path)
    calls: list[tuple] = []

    def run_command(argv):
        raise live.CommandError(argv, 1, "device locked")

    monkeypatch.setattr(live, "run_command", run_command)
    with pytest.raises(ToolchainError, match="device locked"):
        _device_target(root, calls).send_and_restart()
    assert calls == []  # no stop, no relaunch


def test_generation_names_sort_by_time(tmp_path, monkeypatch):
    """The bootstrap picks the newest generation by sorting names."""
    root = _project(tmp_path)
    names: list[str] = []
    monkeypatch.setattr(
        live,
        "run_command",
        lambda argv: names.append(argv[argv.index("--destination") + 1]),
    )
    for clock in (9, 10, 1_700_000_000_000_000_000):
        _device_target(root, [], clock=lambda c=clock: c).send_and_restart()
    assert names == sorted(names)
    assert len({len(n) for n in names}) == 1


def test_bootstrap_reads_what_the_host_writes():
    """The host and kivyforge_bootstrap.m agree on the folder and the header."""
    from importlib.resources import files

    source = (
        files("kivyforge.platforms.ios")
        .joinpath("templates/kivyforge_bootstrap.m")
        .read_text(encoding="utf-8")
    )
    assert live.LIVE_DIR == "Library/kivyforge-live"
    assert "NSLibraryDirectory" in source
    assert '@"kivyforge-live"' in source
    assert f'@"{live.MANIFEST_HEADER}"' in source
    assert '@"base "' in source


def test_device_relaunch_ends_the_previous_app():
    """--terminate-existing ends the app: its console is stopped with SIGKILL,
    because devicectl hands SIGINT to the app as KeyboardInterrupt."""
    argv = live.devicectl_console("DEV", "org.x")
    assert "--terminate-existing" in argv and "--console" in argv
    assert argv[-1] == "org.x"
