"""The ``run --watch`` loop, driven by a fake target and a scripted watcher."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from kivyforge.live.classify import WatchInputs
from kivyforge.live.loop import run_watch
from kivyforge.live.watch import Watcher
from kivyforge.report.failures import ClassifiedError


class _Stop(Exception):
    """Ends the scripted watcher's sequence (the real one never ends)."""


class _ScriptedWatcher(Watcher):
    def __init__(self, changes):  # no polling state: wait() is scripted
        self.changes = list(changes)
        self.roots_set: list[tuple[Path, ...]] = []

    def __call__(self, roots):  # used as the factory
        return self

    def wait(self):
        if not self.changes:
            raise KeyboardInterrupt
        change = self.changes.pop(0)
        if isinstance(change, BaseException):
            raise change
        return change

    def set_roots(self, roots):
        self.roots_set.append(tuple(roots))


class _FakeTarget:
    def __init__(self, root: Path, *, fail=None):
        self.root = root
        self.calls: list[str] = []
        self.fail = dict(fail or {})
        self.inputs_value = WatchInputs(
            app_dir=root / "src", build_paths=(root / "pyproject.toml",)
        )

    def _maybe_fail(self, name):
        self.calls.append(name)
        failures = self.fail.get(name)
        if failures:
            raise failures.pop(0)

    def inputs(self):
        return self.inputs_value

    def target_python(self):
        return sys.version_info[0], sys.version_info[1]

    def build_and_launch(self):
        self._maybe_fail("build")

    def send_and_restart(self):
        self._maybe_fail("send")

    def close(self):
        self.calls.append("close")


def _run(target, changes, root):
    lines: list[str] = []
    watcher = _ScriptedWatcher(changes)
    run_watch(target, root, watcher_factory=watcher, echo=lines.append)
    return lines, watcher


def test_app_change_sends_and_build_input_rebuilds(tmp_path):
    target = _FakeTarget(tmp_path)
    main = tmp_path / "src" / "main.py"
    lines, _ = _run(
        target,
        [{main}, {tmp_path / "pyproject.toml"}, {tmp_path / "README.md"}],
        tmp_path,
    )
    assert target.calls == ["build", "send", "build", "close"]
    assert any("src/main.py changed: sending the app" in line for line in lines)
    assert any("pyproject.toml changed: full build" in line for line in lines)
    assert lines[-1] == "stopped watching; the app is still running"


def test_a_syntax_error_is_reported_and_nothing_is_sent(tmp_path):
    (tmp_path / "src").mkdir()
    bad = tmp_path / "src" / "main.py"
    bad.write_text("def broken(:\n")
    target = _FakeTarget(tmp_path)
    lines, _ = _run(target, [{bad}], tmp_path)
    assert target.calls == ["build", "close"]
    assert any(
        line.startswith("syntax error, not sent: src/main.py:1") for line in lines
    )


def test_a_failed_cycle_keeps_watching(tmp_path):
    main = tmp_path / "src" / "main.py"
    target = _FakeTarget(
        tmp_path,
        fail={"send": [ClassifiedError("device gone", code="KF-DEMO")]},
    )
    lines, _ = _run(target, [{main}, {main}], tmp_path)
    assert target.calls == ["build", "send", "send", "close"]
    assert "failed: KF-DEMO: device gone" in lines
    assert "waiting for the next change" in lines


def test_a_failed_first_build_ends_the_run(tmp_path):
    target = _FakeTarget(tmp_path, fail={"build": [ClassifiedError("no lock")]})
    with pytest.raises(ClassifiedError, match="no lock"):
        _run(target, [], tmp_path)
    assert target.calls == ["build", "close"]


def test_new_build_inputs_after_a_build_are_watched(tmp_path):
    target = _FakeTarget(tmp_path)

    def rebuild():
        target.calls.append("build")
        if target.calls.count("build") == 1:
            return  # the first launch; the icon is added to the config later
        target.inputs_value = WatchInputs(
            app_dir=tmp_path / "src",
            build_paths=(tmp_path / "icon.png", tmp_path / "pyproject.toml"),
        )

    target.build_and_launch = rebuild
    _, watcher = _run(target, [{tmp_path / "pyproject.toml"}], tmp_path)
    assert watcher.roots_set == [
        (tmp_path / "src", tmp_path / "icon.png", tmp_path / "pyproject.toml")
    ]
