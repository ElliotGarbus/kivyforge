"""``kivyforge run -p android --watch`` (run-watch-proposal.md §4.4).

A debug APK is debuggable, so ``run-as`` can write the code the app extracted
to ``files/_python_bundle/app/``. A change to the app's own files is staged the
way the build stages it (:func:`..cli.app_payload`), streamed to the device as
a tar, and swapped in for the extracted folder; then the app restarts. Nothing
in the app listens for it, and the same commands work over USB, wireless
debugging and the emulator.
"""

from __future__ import annotations

import io
import secrets
import shlex
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import click

from kivyforge.cli._common import PROGRESS_ONLY_EVENTS
from kivyforge.config.model import AndroidConfig, Config, ResolvedVersion
from kivyforge.config.version import with_version
from kivyforge.live.classify import WatchInputs, watch_inputs
from kivyforge.live.loop import run_watch

from . import AndroidBuildError
from . import adb as adb_mod
from . import cli as android_cli
from .stage.bundle import BUNDLE_DIRNAME, BundleError

#: ``run-as`` starts in the app's data directory, so this is relative to it.
_BUNDLE = f"files/{BUNDLE_DIRNAME}"
#: Where the new folder is extracted before it replaces ``app``.
_INCOMING = "app.kivyforge-new"
#: A file sent last in the tar. ``adb shell -T`` already returns tar's exit
#: status; the marker is the second check, that the extracted folder is the
#: one this send wrote, before the app's folder is replaced by it.
SYNC_MARKER = ".kivyforge-sync"
#: Kivy's home on Android is inside the app folder (``.kivy``: config, logs).
#: The swap carries it over, so a send does not reset the app's settings.
_KIVY_HOME = ".kivy"


class NotDebuggable(AndroidBuildError):
    """``run-as`` refused: the installed app is not a debuggable build."""


def refuse_compiled_debug(android: AndroidConfig) -> None:
    """``--watch`` sends source, so the debug build must ship source too.

    With ``byte_compile`` or ``strip_source`` applying to debug builds, the
    sent folder would differ from the one the build installs.
    """
    settings = android.build_settings
    for key in ("byte_compile", "strip_source"):
        if android_cli._setting_applies(getattr(settings, key), release=False):
            raise AndroidBuildError(
                f"--watch sends the app's source, but "
                f"[tool.kivy.android.build_settings].{key} applies to debug "
                "builds, so the sent files would differ from what the build "
                f'installs.\n  Fix: set {key} = "release" (the default), or run '
                "without --watch."
            )


def payload_tar(src: Path, token: str) -> bytes:
    """A tar of the folder at *src*, with the arrival marker last."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path in sorted(src.rglob("*")):
            info = tar.gettarinfo(str(path), arcname=path.relative_to(src).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if info.isreg():
                with path.open("rb") as fh:
                    tar.addfile(info, fh)
            else:
                tar.addfile(info)
        marker = token.encode("ascii")
        info = tarfile.TarInfo(SYNC_MARKER)
        info.size = len(marker)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(marker))
    return buf.getvalue()


def _run_as(device: str, package: str, script: str) -> str:
    # adb joins its arguments into one device command line, so the script is
    # quoted for the device's shell.
    return adb_mod.adb(
        "shell", "run-as", package, "sh", "-c", shlex.quote(script), serial=device
    )


def check_run_as(device: str, package: str) -> None:
    """Fail clearly when ``run-as`` cannot write the app's files."""
    try:
        _run_as(device, package, f"test -d {_BUNDLE}")
    except adb_mod.AdbError as exc:
        text = str(exc)
        if "not debuggable" in text:
            raise NotDebuggable(
                f"{package} on {device} is not a debuggable build, so --watch "
                "cannot send files to it.\n  Fix: run --watch without --release; "
                "it installs the debug build."
            ) from exc
        raise AndroidBuildError(
            f"cannot reach {package}'s files with run-as on {device}:\n{text}"
        ) from exc


def send(device: str, package: str, folder: Path) -> tuple[int, int]:
    """Replace the app's extracted ``app/`` with *folder*.

    Returns ``(files, bytes)`` sent. The app must not be running: a live
    process could import from a half-swapped folder.
    """
    token = secrets.token_hex(8)
    data = payload_tar(folder, token)
    files = sum(1 for p in folder.rglob("*") if p.is_file())
    try:
        _run_as(
            device,
            package,
            f"umask 077 && cd {_BUNDLE} && rm -rf {_INCOMING} && mkdir {_INCOMING}",
        )
        adb_mod.shell_stdin(
            device,
            ["run-as", package, "tar", "-x", "-C", f"{_BUNDLE}/{_INCOMING}"],
            data,
        )
        _run_as(
            device,
            package,
            f"umask 077 && cd {_BUNDLE}"
            f' && test "$(cat {_INCOMING}/{SYNC_MARKER})" = {token}'
            f" && rm {_INCOMING}/{SYNC_MARKER}"
            f" && {{ if [ -d app/{_KIVY_HOME} ]; then"
            f" mv app/{_KIVY_HOME} {_INCOMING}/{_KIVY_HOME}; fi; }}"
            f" && rm -rf app && mv {_INCOMING} app",
        )
    except adb_mod.AdbError as exc:
        raise AndroidBuildError(
            f"sending the app folder to {package} on {device} failed; the app "
            f"still has its previous files.\n{exc}"
        ) from exc
    return files, len(data)


class LogFollower:
    """Echo one app process's log to stdout in the background."""

    def __init__(self) -> None:
        self._proc = None
        self._thread: threading.Thread | None = None

    def start(self, device: str, pid: str) -> None:
        self.stop()
        proc = adb_mod.logcat_follow(device, pid)
        self._proc = proc

        def pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                # The app's log is run's product, so stdout (AGENTS.md).
                click.echo(line, nl=False)

        self._thread = threading.Thread(target=pump, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None


class AndroidLiveTarget:
    """The Android half of :func:`kivyforge.live.loop.run_watch`."""

    def __init__(
        self,
        project_root: Path,
        *,
        version: ResolvedVersion | None,
        device: str,
        abi: str,
        follower: LogFollower | None = None,
    ) -> None:
        self._root = project_root
        self._version = version
        self._device = device
        self._abi = abi
        self._follower = follower or LogFollower()
        self._checked_run_as = False

    def _config(self) -> Config:
        config, _ = android_cli._load_config_only(self._root)
        return with_version(config, self._version)

    def inputs(self) -> WatchInputs:
        config = self._config()
        return watch_inputs(
            self._root,
            app_dir=config.kivy.app_dir,
            overlay=config.android_required,
            lock_name="pylock.android.toml",
        )

    def target_python(self) -> tuple[int, int] | None:
        android = self._config().android_required
        if android.python is None:
            return None
        major, minor = android.python.version.split(".")[:2]
        return int(major), int(minor)

    def build_and_launch(self) -> None:
        self._follower.stop()
        android_cli.android_build(
            self._root,
            version=self._version,
            debug=True,
            fmt="apk",
            abi=self._abi,
            events=PROGRESS_ONLY_EVENTS,
        )
        config = self._config()
        android = config.android_required
        apk = android_cli._debug_output(
            android_cli.project_dir_for(self._root, config), "apk"
        )
        try:
            adb_mod.install_apk(self._device, apk)
            pid = android_cli.launch_and_wait(adb_mod, self._device, android)
            if not self._checked_run_as:
                check_run_as(self._device, android.package)
                self._checked_run_as = True
        except adb_mod.AdbError as exc:
            raise AndroidBuildError(str(exc)) from exc
        click.echo(f"[watch] launched {android.package} (pid {pid})", err=True)
        self._follower.start(self._device, pid)

    def send_and_restart(self) -> None:
        config = self._config()
        android = config.android_required
        refuse_compiled_debug(android)
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="kivyforge-watch-") as tmp:
            folder = Path(tmp) / "app"
            try:
                android_cli.app_payload(config, self._root).stage(folder)
            except BundleError as exc:
                raise AndroidBuildError(str(exc)) from exc
            self._follower.stop()
            adb_mod.force_stop(self._device, android.package)
            files, size = send(self._device, android.package, folder)
        try:
            pid = android_cli.launch_and_wait(adb_mod, self._device, android)
        except adb_mod.AdbError as exc:
            raise AndroidBuildError(str(exc)) from exc
        click.echo(
            f"[watch] sent {files} files ({size // 1024} KB) and restarted "
            f"{android.package} (pid {pid}) in {time.monotonic() - started:.1f} s",
            err=True,
        )
        self._follower.start(self._device, pid)

    def close(self) -> None:
        self._follower.stop()


@android_cli.user_facing
def android_watch(
    project_root: Path,
    *,
    version: ResolvedVersion | None,
    abi: str | None = None,
    serial: str | None = None,
    avd: str | None = None,
    prefer_emulator: bool = False,
    require_physical: bool = False,
) -> None:
    """``run -p android --watch``: build and launch, then follow each save."""
    config, _lock = android_cli._load(project_root, version, no_verify_lock=False)
    android = config.android_required
    refuse_compiled_debug(android)
    try:
        device = adb_mod.resolve_device(
            prefer_emulator=prefer_emulator,
            require_physical=require_physical,
            serial=serial,
            avd=avd,
        )
    except adb_mod.AdbError as exc:
        raise AndroidBuildError(str(exc)) from exc
    click.echo(f"[run] device {device}", err=True)
    target = AndroidLiveTarget(
        project_root,
        version=version,
        device=device,
        abi=abi or android_cli._abi_for_device(device, android),
    )
    run_watch(target, project_root)
