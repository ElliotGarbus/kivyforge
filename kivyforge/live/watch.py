"""A polling file watcher (run-watch-proposal.md §4.2).

Polling, not OS file events: it needs no new dependency, it behaves the same on
every host, and the trees it scans (an ``app_dir`` and the few files the config
names) are small enough that a scan every half second costs nothing.
"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Iterable
from pathlib import Path

#: How often the trees are scanned.
POLL_SEC = 0.5
#: How long the trees must stay unchanged before a change is acted on, so an
#: editor that saves several files, or writes one in steps, is one cycle.
SETTLE_SEC = 0.3

_IGNORED_DIRS = frozenset(
    {"__pycache__", ".git", ".hg", ".svn", ".venv", "venv", "node_modules"}
)
# Editor backups, swap and lock files, and bytecode.
_IGNORED_SUFFIXES = (".pyc", ".pyo", ".swp", ".swo", ".swx", ".tmp", "~")

#: ``path -> (mtime_ns, size)`` for every watched file.
Snapshot = dict[Path, tuple[int, int]]


def ignored(name: str) -> bool:
    """Whether a file or directory found inside a watched tree is skipped.

    Dotfiles are skipped too: editors and tools keep their state in them. A
    root named explicitly (``pyproject.toml``, a config-named file) is always
    watched; this applies only to what a directory walk finds.
    """
    return (
        name in _IGNORED_DIRS
        or name.startswith(".")
        or name.endswith(_IGNORED_SUFFIXES)
    )


def snapshot(roots: Iterable[Path]) -> Snapshot:
    """Sizes and modification times of every file under *roots*.

    A root may be a file or a directory. One that does not exist is left out,
    so creating it later reads as a change.
    """
    out: Snapshot = {}
    for root in roots:
        try:
            st = root.stat()
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            out[root] = (st.st_mtime_ns, st.st_size)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not ignored(d)]
            for name in filenames:
                if ignored(name):
                    continue
                path = Path(dirpath, name)
                try:
                    st = path.stat()
                except OSError:  # deleted between the listing and the stat
                    continue
                out[path] = (st.st_mtime_ns, st.st_size)
    return out


def changed(old: Snapshot, new: Snapshot) -> set[Path]:
    """Paths added, removed or modified between two snapshots."""
    return {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}


class Watcher:
    """Wait for the next settled change under a set of roots.

    A change made while the caller is busy (sending, building) is not lost:
    the baseline is the snapshot taken when the last change was reported, so
    the next :meth:`wait` returns it at once.
    """

    def __init__(
        self,
        roots: Iterable[Path],
        *,
        poll: float = POLL_SEC,
        settle: float = SETTLE_SEC,
        sleep: Callable[[float], None] = time.sleep,
        scan: Callable[[Iterable[Path]], Snapshot] = snapshot,
    ) -> None:
        self._poll = poll
        self._settle = settle
        self._sleep = sleep
        self._scan = scan
        self.set_roots(roots)

    def set_roots(self, roots: Iterable[Path]) -> None:
        """Watch a new set of roots, from a fresh baseline.

        Without the fresh baseline, every file under a root added here would
        read as a change.
        """
        self._roots = tuple(roots)
        self._last = self._scan(self._roots)

    def wait(self) -> set[Path]:
        """Block until something changes and then settles; return what changed."""
        while True:
            now = self._scan(self._roots)
            found = changed(self._last, now)
            if found:
                break
            self._sleep(self._poll)
        while True:
            self._sleep(self._settle)
            later = self._scan(self._roots)
            more = changed(now, later)
            if not more:
                break
            found |= more
            now = later
        self._last = now
        return found
