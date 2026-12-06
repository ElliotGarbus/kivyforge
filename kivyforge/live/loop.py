"""The ``run --watch`` loop (run-watch-proposal.md §4.1).

Build, install and launch once; then, on each settled change, either send the
app folder and restart the app or run a full build. The platform does the work
through a :class:`LiveTarget`; this module decides which, and keeps going when
a cycle fails, because a failed build or a crashed launch is the normal state
of an app being edited.

Everything printed here is progress, so stderr: the app's log, which the target
follows, is ``run``'s product and owns stdout (AGENTS.md).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import click

from kivyforge.report.failures import ClassifiedError

from .classify import APP, BUILD, WatchInputs, classify, syntax_errors
from .watch import Watcher

#: What a failed cycle may raise without ending the watch.
CYCLE_ERRORS: tuple[type[BaseException], ...] = (
    ClassifiedError,
    click.ClickException,
    OSError,
)


class LiveTarget(Protocol):
    """One platform's half of the loop."""

    def inputs(self) -> WatchInputs:
        """The app folder and build inputs, from the current config."""
        ...

    def target_python(self) -> tuple[int, int] | None:
        """The app's Python ``(major, minor)``, for the syntax check."""
        ...

    def build_and_launch(self) -> None:
        """Full build, install and launch, then follow the app's log."""
        ...

    def send_and_restart(self) -> None:
        """Send the staged app folder, restart the app, follow its log."""
        ...

    def close(self) -> None:
        """Stop following the log. The app keeps running."""
        ...


def _echo(message: str) -> None:
    click.echo(f"[watch] {message}", err=True)


def _describe(exc: BaseException) -> str:
    text = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.startswith("KF-") and code != "KF-ERROR":
        return f"{code}: {text}"
    return text


def _names(paths: list[Path], base: Path) -> str:
    shown = [Path(os.path.relpath(p, base)).as_posix() for p in paths[:3]]
    more = len(paths) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")


def run_watch(
    target: LiveTarget,
    project_root: Path,
    *,
    watcher_factory: Callable[..., Watcher] = Watcher,
    echo: Callable[[str], None] = _echo,
) -> None:
    """Run the loop until Ctrl-C.

    The first build and launch is not retried: until it succeeds there is no
    installed app to send to, so its failure ends ``run`` like any other.
    """
    try:
        target.build_and_launch()
        inputs = target.inputs()
        watcher = watcher_factory(inputs.roots)
        echo(
            f"watching {_names([inputs.app_dir], project_root)}/ and the build "
            "inputs; Ctrl-C to stop"
        )
        while True:
            kind, paths = classify(watcher.wait(), inputs)
            if kind is None:
                continue
            try:
                if kind == BUILD:
                    echo(f"{_names(paths, project_root)} changed: full build")
                    target.build_and_launch()
                    fresh = target.inputs()
                    if fresh != inputs:
                        inputs = fresh
                        watcher.set_roots(inputs.roots)
                else:
                    assert kind == APP
                    errors = syntax_errors(
                        paths, base=project_root, target_python=target.target_python()
                    )
                    if errors:
                        for line in errors:
                            echo(f"syntax error, not sent: {line}")
                        continue
                    echo(f"{_names(paths, project_root)} changed: sending the app")
                    target.send_and_restart()
            except CYCLE_ERRORS as exc:
                echo(f"failed: {_describe(exc)}")
                echo("waiting for the next change")
    except KeyboardInterrupt:
        echo("stopped watching; the app is still running")
    finally:
        target.close()
