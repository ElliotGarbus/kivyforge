"""``run -p ios --watch`` on a simulator (run-watch-proposal.md §4.4, PR 2).

A simulator's installed app is a folder on this Mac, and the simulator does
not check the code seal, so a send is a local copy into the installed
bundle's ``app/``: staged beside it, then swapped in, as on Android. A full
install replaces the bundle, and the sent files with it, so nothing can
outlive a newer build (§4.5).
"""

from __future__ import annotations

import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import click

from kivyforge.bundle import app_metadata
from kivyforge.cli._common import ToolchainError
from kivyforge.config.model import Config, ResolvedVersion
from kivyforge.live.classify import WatchInputs, watch_inputs
from kivyforge.live.loop import run_watch
from kivyforge.report import failures

from . import cli as ios_cli
from .staging import _APP_COPY_IGNORE
from .xcode import CommandError, SigningError, run_command, simctl_install

_INCOMING = "app.kivyforge-new"


def stage_app(config: Config, project_root: Path, dest: Path) -> None:
    """Write into *dest* what a debug build puts in the bundle's ``app/``.

    Xcode copies ``app_dir`` (Copy Bundle Resources), then the Build Python
    script puts the generated package metadata in place of any development
    egg-info; :func:`app_metadata.install` is that same replacement.
    """
    src = project_root / config.kivy.app_dir
    if not src.is_dir():
        raise ToolchainError(
            f"[tool.kivy].app_dir does not exist or is not a directory: {src}"
        )
    shutil.copytree(src, dest, ignore=_APP_COPY_IGNORE)
    app_metadata.install(dest, app_metadata.for_build(config))


def app_container(udid: str, bundle_id: str) -> Path:
    """The installed ``.app`` folder; it moves with every install."""
    proc = run_command(["xcrun", "simctl", "get_app_container", udid, bundle_id, "app"])
    return Path(proc.stdout.strip())


def send(config: Config, project_root: Path, bundle: Path) -> tuple[int, int]:
    """Replace ``bundle/app`` with the app as staged now; return files, bytes.

    Staged beside ``app/`` first, so a staging failure leaves the installed
    app as it was.
    """
    incoming = bundle / _INCOMING
    target = bundle / "app"
    try:
        if incoming.exists():
            shutil.rmtree(incoming)
        stage_app(config, project_root, incoming)
        sizes = [p.stat().st_size for p in incoming.rglob("*") if p.is_file()]
        if target.exists():
            shutil.rmtree(target)
        incoming.rename(target)
    except OSError as exc:
        raise ToolchainError(
            failures.os_failure(f"copy the app into {bundle.name}", exc)
        ) from exc
    return len(sizes), sum(sizes)


class _Process(Protocol):
    def poll(self) -> int | None: ...
    def send_signal(self, sig: int) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


class Console:
    """The app's console: ``simctl launch --console``, as a background child.

    It writes the app's output as ``run -p ios`` does. The client ignores
    SIGTERM; SIGINT ends it and the app with it, at once; SIGKILL ends only
    the client and leaves the app running. A new session keeps the terminal's
    Ctrl-C from reaching it, so the watch chooses which.
    """

    def __init__(self, popen: Callable[..., _Process] = subprocess.Popen) -> None:
        self._popen = popen
        self._proc: _Process | None = None

    def launch(self, udid: str, bundle_id: str) -> None:
        self.stop()
        argv = [
            "xcrun",
            "simctl",
            "launch",
            "--console",
            "--terminate-running-process",
            udid,
            bundle_id,
        ]
        try:
            self._proc = self._popen(
                argv, stdin=subprocess.DEVNULL, start_new_session=True
            )
        except OSError as exc:
            raise ToolchainError(
                f"could not run xcrun: {exc}",
                **failures.spawn_failure("xcrun", exc),
            ) from exc

    def stop(self, *, keep_app: bool = False) -> None:
        """Stop the console and, unless *keep_app*, the app."""
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        if keep_app:
            proc.kill()
        else:
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class SimulatorLiveTarget:
    """One simulator's build-and-launch and send-and-restart, for the loop."""

    def __init__(
        self,
        project_root: Path,
        *,
        version: ResolvedVersion | None,
        udid: str,
        console: Console | None = None,
    ) -> None:
        self._root = project_root
        self._version = version
        self._udid = udid
        self._console = console or Console()

    def _config(self) -> Config:
        return ios_cli.load_run_config(self._root, self._version)

    def inputs(self) -> WatchInputs:
        config = self._config()
        return watch_inputs(
            self._root,
            app_dir=config.kivy.app_dir,
            overlay=config.ios_required,
            lock_name="pylock.ios.toml",
        )

    def target_python(self) -> tuple[int, int] | None:
        version = self._config().ios_required.python_version
        if not version:
            return None
        major, minor = version.split(".")[:2]
        return int(major), int(minor)

    def build_and_launch(self) -> None:
        config = self._config()
        bundle_id = config.ios_required.bundle_id
        try:
            app, _ = ios_cli.build_for_run(
                config, self._root, target="simulator", destination=self._udid
            )
            self._console.stop()
            run_command(simctl_install(self._udid, app))
        except (CommandError, SigningError) as exc:
            raise ToolchainError.wrap(exc) from exc
        self._console.launch(self._udid, bundle_id)
        click.echo(f"[watch] launched {bundle_id}", err=True)

    def send_and_restart(self) -> None:
        config = self._config()
        bundle_id = config.ios_required.bundle_id
        start = time.monotonic()
        try:
            bundle = app_container(self._udid, bundle_id)
            self._console.stop()
            # Without a console (a launch failed), the app may still run; and
            # not running is fine: it may have exited or crashed.
            run_command(
                ["xcrun", "simctl", "terminate", self._udid, bundle_id], check=False
            )
        except CommandError as exc:
            raise ToolchainError.wrap(exc) from exc
        files, size = send(config, self._root, bundle)
        self._console.launch(self._udid, bundle_id)
        click.echo(
            f"[watch] sent {files} files ({max(1, round(size / 1024))} KB) and "
            f"restarted {bundle_id} in {time.monotonic() - start:.1f} s",
            err=True,
        )

    def close(self) -> None:
        self._console.stop(keep_app=True)


def ios_watch(
    project_root: Path,
    *,
    version: ResolvedVersion | None,
    destination: str | None,
) -> None:
    """``run -p ios --watch`` on a simulator: build, launch, then watch."""
    ios_cli.load_run_config(project_root, version)  # fail on config first
    try:
        device = ios_cli.open_simulator(destination)
    except CommandError as exc:
        raise ToolchainError.wrap(exc) from exc
    click.echo(f"[run] simulator {device.name} ({device.udid})", err=True)
    run_watch(
        SimulatorLiveTarget(project_root, version=version, udid=device.udid),
        project_root,
    )
