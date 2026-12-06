"""``run -p android --watch``: staging, sending and restarting, with adb faked."""

from __future__ import annotations

import io
import shlex
import tarfile
import textwrap
from pathlib import Path

import pytest

from kivyforge.config import load_config_from_text
from kivyforge.platforms.android import AndroidBuildError, live
from kivyforge.platforms.android import adb as adb_mod
from kivyforge.platforms.android import cli as android_cli

PYPROJECT = textwrap.dedent(
    """
    [project]
    name = "watchdemo"
    version = "1.0.0"

    [tool.kivy]
    app_dir = "src"
    entry_point = "demo.app:main"

    [tool.kivy.android]
    schema_version = 1
    package = "org.example.watchdemo"

    [tool.kivy.android.python]
    version = "3.14.6"
    {settings}
    """
)


def _project(tmp_path: Path, settings: str = "") -> Path:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT.format(settings=settings))
    pkg = tmp_path / "src" / "demo"
    (pkg / "__pycache__").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "app.py").write_text("def main():\n    pass\n")
    (pkg / "__pycache__" / "app.cpython-314.pyc").write_bytes(b"stale")
    (tmp_path / "src" / "main.kv").write_text("Label:\n")
    return tmp_path


def _config(root: Path):
    return load_config_from_text(
        (root / "pyproject.toml").read_text(), require_ios=False, require_android=True
    )


# --- the staged folder ----------------------------------------------------- #


def test_app_payload_stages_what_the_build_ships(tmp_path):
    """The launcher and the app's own metadata travel with the sent folder."""
    root = _project(tmp_path)
    dest = tmp_path / "out"
    android_cli.app_payload(_config(root), root).stage(dest)

    names = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    assert "demo/app.py" in names and "main.kv" in names
    assert any(n.startswith("watchdemo-1.0.0.dist-info/") for n in names)
    assert any(n.endswith(".py") and "/" not in n for n in names)  # the launcher
    assert not any("__pycache__" in n for n in names)


def test_payload_tar_holds_the_folder_and_ends_with_the_marker(tmp_path):
    src = tmp_path / "app"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "mod.py").write_text("x = 1\n")
    (src / "main.py").write_text("print(1)\n")

    data = live.payload_tar(src, "abc123")

    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = tar.getmembers()
        assert [m.name for m in members] == [
            "main.py",
            "pkg",
            "pkg/mod.py",
            live.SYNC_MARKER,
        ]
        assert all(m.uid == 0 and m.uname == "" for m in members)
        marker = tar.extractfile(members[-1])
        assert marker is not None and marker.read() == b"abc123"


# --- sending ---------------------------------------------------------------- #


class _FakeAdb:
    def __init__(self, monkeypatch, *, fail_on: str | None = None):
        self.calls: list[tuple] = []
        self.fail_on = fail_on
        monkeypatch.setattr(adb_mod, "adb", self.adb)
        monkeypatch.setattr(adb_mod, "shell_stdin", self.shell_stdin)

    def adb(self, *args, serial=None, check=True):
        self.calls.append(("adb", serial, args))
        if self.fail_on and any(self.fail_on in a for a in args):
            raise adb_mod.AdbError(f"adb {' '.join(args)} failed:\nboom")
        return ""

    def shell_stdin(self, serial, args, data):
        self.calls.append(("stdin", serial, tuple(args), data))

    def scripts(self) -> list[str]:
        out = []
        for call in self.calls:
            if call[0] == "adb":
                args = call[2]
                assert args[:5] == ("shell", "run-as", "org.x", "sh", "-c")
                # One argument, quoted for the device's shell.
                out.append(shlex.split(args[5])[0])
        return out


def test_send_extracts_aside_then_swaps_keeping_kivy_home(tmp_path, monkeypatch):
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "main.py").write_text("print(1)\n")
    fake = _FakeAdb(monkeypatch)

    files, size = live.send("SER", "org.x", folder)

    prepare, swap = fake.scripts()
    assert prepare.startswith(
        "umask 077 && cd files/_python_bundle && rm -rf app.kivyforge-new"
    )
    exec_call = next(c for c in fake.calls if c[0] == "stdin")
    assert exec_call[1] == "SER"
    assert exec_call[2] == (
        "run-as",
        "org.x",
        "tar",
        "-x",
        "-C",
        "files/_python_bundle/app.kivyforge-new",
    )
    with tarfile.open(fileobj=io.BytesIO(exec_call[3])) as tar:
        marker = tar.extractfile(live.SYNC_MARKER)
        assert marker is not None
        token = marker.read().decode()
    # The swap happens only once the marker proves the whole tar arrived.
    assert f'test "$(cat app.kivyforge-new/.kivyforge-sync)" = {token}' in swap
    assert "mv app/.kivy app.kivyforge-new/.kivy" in swap
    assert swap.endswith("rm -rf app && mv app.kivyforge-new app")
    assert (files, size) == (1, len(exec_call[3]))


def test_a_failed_swap_says_the_app_keeps_its_files(tmp_path, monkeypatch):
    folder = tmp_path / "app"
    folder.mkdir()
    _FakeAdb(monkeypatch, fail_on="mv app.kivyforge-new app")
    with pytest.raises(AndroidBuildError, match="still has its previous files"):
        live.send("SER", "org.x", folder)


def test_run_as_refused_on_a_release_build(monkeypatch):
    def refuse(*args, serial=None, check=True):
        raise adb_mod.AdbError("run-as: package not debuggable: org.x")

    monkeypatch.setattr(adb_mod, "adb", refuse)
    with pytest.raises(live.NotDebuggable, match="not a debuggable build"):
        live.check_run_as("SER", "org.x")


def test_run_as_other_failure_is_reported(monkeypatch):
    def fail(*args, serial=None, check=True):
        raise adb_mod.AdbError("run-as: unknown package: org.x")

    monkeypatch.setattr(adb_mod, "adb", fail)
    with pytest.raises(AndroidBuildError, match="unknown package") as exc:
        live.check_run_as("SER", "org.x")
    assert not isinstance(exc.value, live.NotDebuggable)


# --- what --watch refuses ---------------------------------------------------- #


@pytest.mark.parametrize("key", ["byte_compile", "strip_source"])
def test_compiled_debug_builds_are_refused(tmp_path, key):
    root = _project(tmp_path, f"\n[tool.kivy.android.build_settings]\n{key} = true\n")
    with pytest.raises(AndroidBuildError, match=f"build_settings].{key}"):
        live.refuse_compiled_debug(_config(root).android_required)


def test_default_build_settings_are_accepted(tmp_path):
    live.refuse_compiled_debug(_config(_project(tmp_path)).android_required)


# --- one send cycle ---------------------------------------------------------- #


class _Follower(live.LogFollower):
    def __init__(self, calls):
        super().__init__()
        self.calls = calls

    def start(self, device, pid):
        self.calls.append(("follow", pid))

    def stop(self):
        self.calls.append(("stop",))


def test_send_and_restart_stops_the_app_before_swapping(tmp_path, monkeypatch):
    root = _project(tmp_path)
    calls: list[tuple] = []
    monkeypatch.setattr(
        adb_mod, "force_stop", lambda device, package: calls.append(("force_stop",))
    )

    def fake_send(device, package, folder):
        assert (folder / "main.kv").is_file()
        calls.append(("send", package))
        return 3, 2048

    monkeypatch.setattr(live, "send", fake_send)
    monkeypatch.setattr(
        android_cli,
        "launch_and_wait",
        lambda adb, device, android: calls.append(("launch",)) or "4242",
    )
    target = live.AndroidLiveTarget(
        root, version=None, device="SER", abi="arm64_v8a", follower=_Follower(calls)
    )

    target.send_and_restart()

    assert calls == [
        ("stop",),
        ("force_stop",),
        ("send", "org.example.watchdemo"),
        ("launch",),
        ("follow", "4242"),
    ]


def test_inputs_and_python_come_from_the_current_config(tmp_path):
    root = _project(tmp_path)
    target = live.AndroidLiveTarget(root, version=None, device="SER", abi="arm64_v8a")
    inputs = target.inputs()
    assert inputs.app_dir == (root / "src").resolve()
    assert (root / "pyproject.toml").resolve() in inputs.build_paths
    assert target.target_python() == (3, 14)
