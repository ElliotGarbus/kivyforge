"""The polling watcher behind ``run --watch`` (run-watch-proposal.md §4.2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from kivyforge.live.watch import Watcher, changed, ignored, snapshot


@pytest.mark.parametrize(
    "name",
    ["__pycache__", ".git", ".venv", "venv", "x.pyc", "x.swp", "x~", ".#x", ".hidden"],
)
def test_ignored(name):
    assert ignored(name)


@pytest.mark.parametrize("name", ["main.py", "main.kv", "data.json", "icon.png"])
def test_not_ignored(name):
    assert not ignored(name)


def test_snapshot_walks_dirs_skipping_ignored_and_keeps_named_files(tmp_path):
    app = tmp_path / "src"
    (app / "pkg" / "__pycache__").mkdir(parents=True)
    (app / "main.py").write_text("x")
    (app / "pkg" / "mod.py").write_text("y")
    (app / "pkg" / "__pycache__" / "mod.cpython-314.pyc").write_text("z")
    (app / ".editorconfig").write_text("z")
    # A dotfile named as a root is watched: only a walk skips it.
    named = tmp_path / ".config.toml"
    named.write_text("a")

    snap = snapshot([app, named, tmp_path / "missing.toml"])

    assert set(snap) == {app / "main.py", app / "pkg" / "mod.py", named}


def test_changed_reports_added_removed_and_modified():
    a, b, c = Path("a"), Path("b"), Path("c")
    old = {a: (1, 1), b: (1, 1)}
    new = {a: (2, 1), c: (1, 1)}
    assert changed(old, new) == {a, b, c}
    assert changed(old, dict(old)) == set()


class _Scans:
    """A scan that returns prepared snapshots in order, then the last forever."""

    def __init__(self, *snaps):
        self.snaps = list(snaps)

    def __call__(self, roots):
        return self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]


def _watcher(*snaps):
    sleeps: list[float] = []
    watcher = Watcher(
        [Path("root")], poll=0.5, settle=0.3, sleep=sleeps.append, scan=_Scans(*snaps)
    )
    return watcher, sleeps


def test_wait_returns_once_the_change_settles():
    a, b = Path("a"), Path("b")
    base = {a: (1, 1)}
    edit_a = {a: (2, 1)}
    edit_ab = {a: (2, 1), b: (1, 1)}
    # baseline, quiet, a changed, b changed while settling, then quiet.
    watcher, sleeps = _watcher(base, base, edit_a, edit_ab, edit_ab)

    assert watcher.wait() == {a, b}
    assert sleeps == [0.5, 0.3, 0.3]


def test_a_change_made_while_busy_is_returned_by_the_next_wait():
    a = Path("a")
    one, two = {a: (1, 1)}, {a: (2, 1)}
    three = {a: (3, 1)}
    watcher, _ = _watcher(one, two, two, three, three)
    assert watcher.wait() == {a}
    # The caller was busy while a changed again: no sleep before it is seen.
    assert watcher.wait() == {a}


def test_set_roots_takes_a_fresh_baseline(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (new / "already.py").write_text("x")
    watcher = Watcher([old], sleep=lambda s: None)
    watcher.set_roots([old, new])
    (new / "edited.py").write_text("y")
    # Only the real edit, not every file under the root added above.
    assert watcher.wait() == {new / "edited.py"}
