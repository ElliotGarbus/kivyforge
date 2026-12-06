"""``run -p ios --watch`` (run-watch-proposal.md §4.4, §4.5).

**Simulator.** The installed app is a folder on this Mac, and the simulator
does not check the code seal, so a send is a local copy into the installed
bundle's ``app/``: staged beside it, then swapped in, as on Android. A full
install replaces the bundle, and the sent files with it.

**iPhone.** The signed bundle cannot change, so each send copies a new
generation into the app's data container with ``devicectl``, and the Debug
bootstrap (``KIVYFORGE_LIVE_SYNC``) runs it in place of the bundled ``app/``.
Its ``MANIFEST`` names the install it was sent for and every file it holds;
``kivyforge_bootstrap.m`` states what it checks and why.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import tempfile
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
from .xcode import (
    CommandError,
    Device,
    SigningError,
    devicectl_install,
    run_command,
    simctl_install,
)

_INCOMING = "app.kivyforge-new"

#: Under the app's data container; kivyforge_bootstrap.m reads the same path.
LIVE_DIR = "Library/kivyforge-live"
MANIFEST_HEADER = "kivyforge-live 1"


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
    """The app's console, ``simctl`` or ``devicectl``, as a background child.

    It writes the app's output as ``run -p ios`` does. Both clients ignore
    SIGTERM; SIGINT ends the client and the app with it, at once; SIGKILL ends
    only the client and leaves the app running (measured on an iOS 27
    Simulator and an iPhone). A new session keeps the terminal's Ctrl-C from
    reaching it, so the watch chooses which.
    """

    def __init__(self, popen: Callable[..., _Process] = subprocess.Popen) -> None:
        self._popen = popen
        self._proc: _Process | None = None

    def launch(self, argv: list[str]) -> None:
        self.stop()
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


def simctl_console(udid: str, bundle_id: str) -> list[str]:
    return [
        "xcrun",
        "simctl",
        "launch",
        "--console",
        "--terminate-running-process",
        udid,
        bundle_id,
    ]


def devicectl_console(identifier: str, bundle_id: str) -> list[str]:
    return [
        "xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--console",
        "--terminate-existing",
        "--device",
        identifier,
        bundle_id,
    ]


class _IosLiveTarget:
    """What the simulator and iPhone targets share: config, inputs, Python."""

    def __init__(
        self,
        project_root: Path,
        *,
        version: ResolvedVersion | None,
        console: Console | None = None,
    ) -> None:
        self._root = project_root
        self._version = version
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

    def close(self) -> None:
        self._console.stop(keep_app=True)


class SimulatorLiveTarget(_IosLiveTarget):
    """One simulator's build-and-launch and send-and-restart, for the loop."""

    def __init__(
        self,
        project_root: Path,
        *,
        version: ResolvedVersion | None,
        udid: str,
        console: Console | None = None,
    ) -> None:
        super().__init__(project_root, version=version, console=console)
        self._udid = udid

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
        self._console.launch(simctl_console(self._udid, bundle_id))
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
        self._console.launch(simctl_console(self._udid, bundle_id))
        _echo_sent(files, size, bundle_id, start)


def _echo_sent(files: int, size: int, bundle_id: str, start: float) -> None:
    click.echo(
        f"[watch] sent {files} files ({max(1, round(size / 1024))} KB) and "
        f"restarted {bundle_id} in {time.monotonic() - start:.1f} s",
        err=True,
    )


# ---- iPhone ---------------------------------------------------------------- #


def installed_base(identifier: str, bundle_id: str) -> str:
    """The installed bundle's container folder name, which every install changes.

    devicectl reports the bundle as ``file:///private/var/containers/Bundle/
    Application/<UUID>/<name>.app/``; the app reads the same ``<UUID>`` from
    its own bundle path.
    """
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "apps.json"
        run_command(
            [
                "xcrun",
                "devicectl",
                "device",
                "info",
                "apps",
                "--device",
                identifier,
                "--bundle-id",
                bundle_id,
                "--json-output",
                str(out),
            ]
        )
        apps = json.loads(out.read_text(encoding="utf-8"))["result"]["apps"]
    if not apps or not apps[0].get("url"):
        raise ToolchainError(
            f"{bundle_id} is not installed on the device, so there is nothing "
            "to send its files to."
        )
    return Path(apps[0]["url"].removeprefix("file://").rstrip("/")).parent.name


def write_manifest(generation: Path, base: str) -> tuple[int, int]:
    """Write ``generation/MANIFEST`` for ``generation/app``; return files, bytes."""
    app = generation / "app"
    entries = sorted(
        (p.relative_to(app).as_posix(), p.stat().st_size)
        for p in app.rglob("*")
        if p.is_file()
    )
    lines = [MANIFEST_HEADER, f"base {base}"]
    lines += [f"{size} {rel}" for rel, size in entries]
    # Bytes, not text: the bootstrap splits on "\n" only.
    (generation / "MANIFEST").write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return len(entries), sum(size for _, size in entries)


def devicectl_copy_to(
    identifier: str, bundle_id: str, source: Path, destination: str
) -> list[str]:
    return [
        "xcrun",
        "devicectl",
        "device",
        "copy",
        "to",
        "--device",
        identifier,
        "--domain-type",
        "appDataContainer",
        "--domain-identifier",
        bundle_id,
        "--source",
        str(source),
        "--destination",
        destination,
    ]


class DeviceLiveTarget(_IosLiveTarget):
    """One iPhone's build-and-launch and send-and-restart, for the loop."""

    def __init__(
        self,
        project_root: Path,
        *,
        version: ResolvedVersion | None,
        destination: str | None,
        console: Console | None = None,
        clock=time.time_ns,
    ) -> None:
        super().__init__(project_root, version=version, console=console)
        self._destination = destination
        self._device: Device | None = None
        self._base: str | None = None
        self._clock = clock

    def build_and_launch(self) -> None:
        config = self._config()
        bundle_id = config.ios_required.bundle_id
        try:
            app, device = ios_cli.build_for_run(
                config, self._root, target="device", destination=self._destination
            )
            assert device is not None  # build_for_run resolves it for "device"
            if self._device is None:
                click.echo(
                    f"[run] device {device.name} ({device.identifier})", err=True
                )
            self._device = device
            self._console.stop(keep_app=True)  # see send_and_restart
            run_command(devicectl_install(device.identifier, app))
            # Read once per install: only an install changes it.
            self._base = installed_base(device.identifier, bundle_id)
        except (CommandError, SigningError) as exc:
            raise ToolchainError.wrap(exc) from exc
        self._console.launch(devicectl_console(device.identifier, bundle_id))
        click.echo(f"[watch] launched {bundle_id}", err=True)

    def send_and_restart(self) -> None:
        device, base = self._device, self._base
        assert device is not None and base is not None  # set by the first build
        config = self._config()
        bundle_id = config.ios_required.bundle_id
        start = time.monotonic()
        # A new, never-reused name: devicectl cannot delete, and does not
        # overwrite a file inside a folder it copies. Fixed width, so the
        # bootstrap's sort by name is a sort by time.
        name = f"g{self._clock():020d}"
        with tempfile.TemporaryDirectory() as tmp:
            generation = Path(tmp) / name
            stage_app(config, self._root, generation / "app")
            files, size = write_manifest(generation, base)
            # Copied while the app still runs: a failed copy leaves it as it was.
            try:
                run_command(
                    devicectl_copy_to(
                        device.identifier, bundle_id, generation, f"{LIVE_DIR}/{name}"
                    )
                )
            except CommandError as exc:
                raise ToolchainError.wrap(exc) from exc
        # Not SIGINT, as on the simulator: devicectl passes it to the app,
        # where Python raises KeyboardInterrupt and every restart printed a
        # traceback. --terminate-existing ends the app instead.
        self._console.stop(keep_app=True)
        self._console.launch(devicectl_console(device.identifier, bundle_id))
        _echo_sent(files, size, bundle_id, start)


def ios_watch(
    project_root: Path,
    *,
    version: ResolvedVersion | None,
    target: str,
    destination: str | None,
) -> None:
    """``run -p ios --watch``: build, launch, then watch."""
    ios_cli.load_run_config(project_root, version)  # fail on config first
    if target == "device":
        # The device is chosen by the first build, which signs for it.
        run_watch(
            DeviceLiveTarget(project_root, version=version, destination=destination),
            project_root,
        )
        return
    try:
        device = ios_cli.open_simulator(destination)
    except CommandError as exc:
        raise ToolchainError.wrap(exc) from exc
    click.echo(f"[run] simulator {device.name} ({device.udid})", err=True)
    run_watch(
        SimulatorLiveTarget(project_root, version=version, udid=device.udid),
        project_root,
    )
