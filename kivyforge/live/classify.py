"""Which changes can be sent to the running app, and which need a build.

run-watch-proposal.md §4.2: a change under ``app_dir`` is sent and the app
restarts; a change to ``pyproject.toml``, the lock, or any file the platform's
config names needs a full build; anything else in the project is ignored.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

#: The change touches only the app's own files: send them and restart.
APP = "app"
#: The change touches a build input: run a full build and install.
BUILD = "build"


@dataclass(frozen=True)
class WatchInputs:
    """What one platform's watch looks at, as resolved absolute paths."""

    app_dir: Path
    #: Files and directories whose change needs a full build.
    build_paths: tuple[Path, ...]

    @property
    def roots(self) -> tuple[Path, ...]:
        return (self.app_dir, *self.build_paths)


def config_paths(overlay: object, project_root: Path) -> list[Path]:
    """Every existing path that a string anywhere in *overlay* names.

    A generic walk, rather than a list of keys, so a path-valued key added to
    the overlay later is watched without anyone remembering to add it here.
    A string that names no existing path (a package name, a colour, a URL) is
    skipped by the existence check.
    """
    found: list[Path] = []

    def visit(value: object) -> None:
        if isinstance(value, str):
            if not value or "://" in value or "\n" in value:
                return
            path = Path(value)
            if not path.is_absolute():
                path = project_root / path
            try:
                if path.exists():
                    found.append(path)
            except (OSError, ValueError):  # not a path at all
                return
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            for f in dataclasses.fields(value):
                visit(getattr(value, f.name))
        elif isinstance(value, (tuple, list)):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)

    visit(overlay)
    return found


def watch_inputs(
    project_root: Path, *, app_dir: str, overlay: object, lock_name: str
) -> WatchInputs:
    """The app folder and the build inputs for one platform.

    A config value naming ``app_dir`` itself, or a folder that holds it (``.``),
    is left out: it would turn every edit to the app into a full build.
    """
    root = project_root.resolve()
    app = (root / app_dir).resolve()
    build = {root / "pyproject.toml", root / lock_name}
    for path in config_paths(overlay, root):
        resolved = path.resolve()
        if resolved == app or resolved in app.parents:
            continue
        build.add(resolved)
    return WatchInputs(app_dir=app, build_paths=tuple(sorted(build)))


def classify(
    changed: Iterable[Path], inputs: WatchInputs
) -> tuple[str | None, list[Path]]:
    """``(BUILD | APP | None, the paths that decided it)``.

    A build input wins even inside ``app_dir``: a file both the app folder and
    an ``include_files`` entry carry must reach the device the way a build
    puts it there.
    """
    paths = sorted(changed)
    build = [
        p
        for p in paths
        if any(p == b or p.is_relative_to(b) for b in inputs.build_paths)
    ]
    if build:
        return BUILD, build
    app = [p for p in paths if p.is_relative_to(inputs.app_dir)]
    if app:
        return APP, app
    return None, []


def syntax_errors(
    paths: Iterable[Path], *, base: Path, target_python: tuple[int, int] | None
) -> list[str]:
    """``file:line: message`` for each changed ``.py`` that does not compile.

    Checked with this interpreter, so only when it is at least the app's Python:
    an older host would reject syntax the device accepts (``except A, B:`` on
    3.14), and a false error would block a valid send. A newer host may accept
    what the device rejects; the app's own traceback then reports it.
    """
    if target_python is None or sys.version_info[:2] < target_python:
        return []
    errors: list[str] = []
    for path in paths:
        if path.suffix != ".py" or not path.is_file():
            continue
        try:
            source = path.read_bytes()
        except OSError:
            continue
        try:
            compile(source, str(path), "exec", dont_inherit=True)
        except SyntaxError as exc:
            rel = os.path.relpath(path, base)
            errors.append(f"{Path(rel).as_posix()}:{exc.lineno}: {exc.msg}")
        except ValueError as exc:  # null bytes
            rel = os.path.relpath(path, base)
            errors.append(f"{Path(rel).as_posix()}: {exc}")
    return errors
