"""adb / emulator integration (android/06 §run).

Device selection: an explicit ``--serial`` wins; else the single connected
device; else boot the named (or only) AVD and wait for ``sys.boot_completed``.
All paths resolve tools from the detected SDK so no PATH setup is required.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

_EXE = ".exe" if os.name == "nt" else ""
BOOT_TIMEOUT_SEC = 300
EMULATOR_LOG_TAIL_LINES = 20


def _sdk_root() -> Path | None:
    from .doctor import RealAndroidProbe

    return RealAndroidProbe().sdk_root()


class AdbError(Exception):
    pass


class ToolNotFoundError(AdbError):
    """An SDK tool (adb, emulator) is neither in the SDK nor on PATH.

    Its own class so a caller for whom the tool is optional can tell "not
    installed" from "installed and failed": the emulator package is optional
    for anyone who runs only on a phone.
    """


def sdk_tool(name: str, *, subdir: str) -> str:
    sdk = _sdk_root()
    if sdk is not None:
        candidate = sdk / subdir / f"{name}{_EXE}"
        if candidate.exists():
            return str(candidate)
    import shutil as _shutil

    tool = _shutil.which(name)
    if tool is None:
        # Name the directory actually searched. "looked in the SDK" is not
        # actionable when the SDK root came from an ANDROID_HOME pointing
        # somewhere unexpected — which is the usual cause, and is invisible
        # unless the resolved path is printed.
        if sdk is None:
            where = (
                "no Android SDK found (ANDROID_HOME and ANDROID_SDK_ROOT are "
                "unset, and no SDK is in the default location)"
            )
        else:
            source = next(
                (
                    f"${v}"
                    for v in ("ANDROID_HOME", "ANDROID_SDK_ROOT")
                    if os.environ.get(v)
                ),
                "the default SDK location",
            )
            where = f"not in {sdk / subdir} (SDK root from {source})"
        raise ToolNotFoundError(
            f"{name} not found: {where}, and not on PATH.\n"
            f"  Fix: point ANDROID_HOME at an SDK containing {subdir}/{name}"
            f"{_EXE}, or run `kivyforge doctor -p android` for the full "
            "environment report."
        )
    return tool


def adb(*args: str, serial: str | None = None, check: bool = True) -> str:
    cmd = [sdk_tool("adb", subdir="platform-tools")]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    # adb relays device output as UTF-8 (logcat carries whatever apps logged).
    # Decoding with the Windows locale codec fails inside subprocess's reader
    # thread, which leaves stdout as None instead of raising.
    proc = subprocess.run(
        cmd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
    )
    if check and proc.returncode != 0:
        raise AdbError(f"adb {' '.join(args)} failed:\n{proc.stderr or proc.stdout}")
    return proc.stdout


def shell_stdin(serial: str, args: list[str], data: bytes) -> None:
    """Run a device command with *data* as its stdin, byte for byte.

    ``adb shell -T`` (no pty) carries stdin without translating line endings,
    so it can carry a tar, and its shell protocol (API 24+, kivyforge's floor)
    waits for the device command and returns its exit status. ``adb exec-in``
    does neither: it returns while the command is still writing, and always
    with 0. *args* are quoted for the device's shell, which adb hands them to.
    """
    import shlex

    cmd = [
        sdk_tool("adb", subdir="platform-tools"),
        "-s",
        serial,
        "shell",
        "-T",
        *(shlex.quote(a) for a in args),
    ]
    proc = subprocess.run(cmd, input=data, capture_output=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace")
        raise AdbError(f"adb shell {' '.join(args)} failed:\n{detail}")


def connected_devices() -> list[str]:
    out = adb("devices")
    devices = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) == 2 and parts[1] == "device":
            devices.append(parts[0])
    return devices


def unready_devices() -> list[tuple[str, str]]:
    """``(serial, state)`` for each device adb lists but cannot use.

    :func:`connected_devices` leaves these out, so on their own they look like
    "nothing attached". A phone whose "Allow USB debugging?" prompt was never
    accepted shows as ``unauthorized``; naming it is the whole diagnosis.
    """
    out = adb("devices")
    unready = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        # Linux adds a sentence for missing udev access: "no permissions (...)".
        if len(parts) >= 2 and parts[1] != "device":
            unready.append((parts[0], " ".join(parts[1:]).split(" (")[0]))
    return unready


def _unready_note() -> str:
    """A sentence naming devices adb sees but cannot use, or ``""``.

    Only ever part of an error message, so a failure to ask is not reported:
    the error being raised is the one that matters.
    """
    try:
        unready = unready_devices()
    except AdbError:
        return ""
    if not unready:
        return ""
    listed = ", ".join(f"{serial} ({state})" for serial, state in unready)
    return (
        f" adb lists {listed}: unlock the phone and accept its "
        '"Allow USB debugging?" prompt, or unplug and reconnect it.'
    )


_PHONE_FIX = (
    "  Fix: connect a phone with USB debugging on and accept its "
    '"Allow USB debugging?" prompt; `adb devices` must list it as `device`.'
)


def available_avds() -> list[str]:
    emulator = sdk_tool("emulator", subdir="emulator")
    proc = subprocess.run(
        [emulator, "-list-avds"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def emulator_log_path(avd: str) -> Path:
    """Where :func:`boot_emulator` sends ``avd``'s console output.

    A temp directory rather than the project's build dir: device selection runs
    before a project is necessarily generated, and ``run --serial``-less smoke
    runs from outside one. The emulator outlives kivyforge and keeps writing
    here, so the file is also the place to look after a later crash.
    """
    return Path(tempfile.gettempdir()) / "kivyforge" / f"emulator-{avd}.log"


def _log_tail(path: Path, lines: int = EMULATOR_LOG_TAIL_LINES) -> str:
    """The last ``lines`` lines of ``path``, indented, safe to print anywhere.

    The emulator writes whatever its host libraries print, so the text is made
    cp1252-encodable here: it ends up in an error message, and an unencodable
    character there would crash the print on a redirected Windows stream.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "    (the log could not be read)"
    tail = [line.rstrip() for line in text.splitlines() if line.strip()][-lines:]
    if not tail:
        return "    (the emulator wrote nothing)"
    joined = "\n".join(f"    {line}" for line in tail)
    return joined.encode("cp1252", errors="replace").decode("cp1252")


def boot_emulator(avd: str) -> str:
    """Boot ``avd`` headless-friendly; return the emulator serial once booted.

    The emulator's output goes to :func:`emulator_log_path` rather than being
    discarded: when it cannot start (a missing host library, a locked AVD, no
    hypervisor) it says why there and exits at once, and without the log all
    that is left is a boot timeout five minutes later that names no cause.
    """
    before = set(connected_devices())
    emulator = sdk_tool("emulator", subdir="emulator")
    log_path = emulator_log_path(avd)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(log_path, "wb")
    except OSError as exc:
        raise AdbError(f"cannot write the emulator log {log_path}: {exc}") from exc
    with log:
        proc = subprocess.Popen(
            [emulator, "-avd", avd, "-no-boot-anim", "-no-audio"],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    deadline = time.monotonic() + BOOT_TIMEOUT_SEC
    serial: str | None = None
    while time.monotonic() < deadline:
        new = [d for d in connected_devices() if d not in before]
        if new:
            serial = new[0]
            booted = adb(
                "shell",
                "getprop",
                "sys.boot_completed",
                serial=serial,
                check=False,
            ).strip()
            if booted == "1":
                return serial
        elif proc.poll() is not None:
            # Gone with no device to show for it: nothing more will happen, so
            # waiting out the timeout would only hide the reason.
            when = "after its device appeared" if serial else "before a device appeared"
            raise AdbError(
                f"emulator {avd!r} exited (status {proc.returncode}) {when}. "
                f"Last lines of its output:\n{_log_tail(log_path)}\n"
                f"  Full log: {log_path}"
            )
        time.sleep(2)
    raise AdbError(
        f"emulator {avd!r} did not finish booting within "
        f"{BOOT_TIMEOUT_SEC}s (serial: {serial or 'never appeared'}). "
        f"Last lines of its output:\n{_log_tail(log_path)}\n"
        f"  Full log: {log_path}"
    )


def resolve_device(
    *,
    prefer_emulator: bool = False,
    require_physical: bool = False,
    serial: str | None = None,
    avd: str | None = None,
) -> str:
    """android/06 selection rules -> a ready adb serial.

    ``require_physical`` is ``run --device``: never fall back to booting an
    emulator, because silently testing on an AVD is the opposite of what the
    user asked for.
    """
    if serial:
        if serial not in connected_devices():
            raise AdbError(
                f"--serial {serial!r} is not a connected device "
                f"(adb devices: {', '.join(connected_devices()) or 'none'})."
            )
        return serial
    devices = connected_devices()
    if require_physical or not prefer_emulator:
        physical = [d for d in devices if not d.startswith("emulator-")]
        if len(physical) == 1:
            return physical[0]
        if len(physical) > 1:
            raise AdbError(
                f"multiple devices attached ({', '.join(physical)}); pass --serial."
            )
        if require_physical:
            attached = ", ".join(devices) or "none"
            raise AdbError(
                "--device asks for a physical device, but adb sees none "
                f"(attached: {attached}).{_unready_note()} Enable USB debugging "
                "and authorize this host, or drop --device to use an emulator."
            )
    emulators = [d for d in devices if d.startswith("emulator-")]
    if emulators:
        return emulators[0]
    try:
        avds = available_avds()
    except ToolNotFoundError:
        if prefer_emulator or avd is not None:
            # An emulator was asked for, so its absence is the problem.
            raise
        # Auto-selection only reached for an emulator because no phone was
        # found. "emulator not found" would send someone who never uses one
        # to install it, when what is wrong is the phone.
        raise AdbError(
            "no device attached, and no emulator to fall back to (the SDK's "
            f"emulator package is not installed).{_unready_note()}\n"
            f"{_PHONE_FIX}\n"
            "  Add --device to use only a physical device; kivyforge then "
            "never looks for an emulator."
        ) from None
    if avd is None:
        if not avds:
            raise AdbError(
                f"no device attached and no AVD exists.{_unready_note()}\n"
                f"{_PHONE_FIX}\n"
                "  Or create an AVD (Android Studio Device Manager or "
                "avdmanager) to run on an emulator."
            )
        avd = avds[0]
    elif avd not in avds:
        raise AdbError(f"AVD {avd!r} not found (available: {', '.join(avds)}).")
    return boot_emulator(avd)


# The two ABIs kivyforge builds for, keyed by the Android ABI names adb reports.
_ABI_FROM_ANDROID = {"arm64-v8a": "arm64_v8a", "x86_64": "x86_64"}


def device_abi(serial: str) -> str | None:
    """The kivyforge ABI name for ``serial``'s preferred supported ABI.

    Asking the target beats inferring it: an arm64 emulator on Apple Silicon and
    an arm64 phone want the same ABI as an x86_64 AVD does not, and installing
    the wrong one only fails later, as ``INSTALL_FAILED_NO_MATCHING_ABIS``.
    Returns ``None`` when the device reports nothing kivyforge builds for (a
    32-bit-only device), leaving the caller to decide.
    """
    out = adb(
        "shell", "getprop", "ro.product.cpu.abilist", serial=serial, check=False
    ).strip()
    if not out:
        out = adb(
            "shell", "getprop", "ro.product.cpu.abi", serial=serial, check=False
        ).strip()
    for reported in out.split(","):
        mapped = _ABI_FROM_ANDROID.get(reported.strip())
        if mapped:
            return mapped
    return None


def host_abi() -> str:
    """The ABI an emulator runs at native speed on this host.

    The fallback for :func:`device_abi`, and what android/06 documents for
    ``run --emulator``: x86_64 system images on an x86_64 host, arm64 ones on an
    arm64 host such as Apple Silicon.
    """
    import platform

    return (
        "arm64_v8a" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    )


def install_apk(serial: str, apk: Path) -> None:
    adb("install", "-r", str(apk), serial=serial)


def launch(serial: str, package: str, activity: str) -> None:
    """Start the app with the intent the home-screen launcher sends.

    The action and category are what make a later tap on the app icon resume
    the running activity. Android matches that tap against the task's root
    intent; a bare ``-n`` component intent does not match ``MAIN``/
    ``LAUNCHER``, so Android stacks a second ``PythonActivity`` in the task.
    SDL allows one activity per process, so that second one finishes and
    ``System.exit``s, and the app cold-starts instead of resuming, which
    defeats any pause/resume testing done with ``run``.
    """
    adb(
        "shell",
        "am",
        "start",
        "-a",
        "android.intent.action.MAIN",
        "-c",
        "android.intent.category.LAUNCHER",
        "-n",
        f"{package}/{activity}",
        serial=serial,
    )


def force_stop(serial: str, package: str) -> None:
    adb("shell", "am", "force-stop", package, serial=serial, check=False)


def pidof(serial: str, package: str) -> str | None:
    """The app's process id, or ``None`` while it is not running."""
    pid = adb("shell", "pidof", "-s", package, serial=serial, check=False).strip()
    return pid if pid.isdigit() else None


def logcat_dump(serial: str, pid: str | None = None) -> str:
    """The device log so far; with ``pid``, only that process's lines."""
    args = ["logcat", "-d"] + (["--pid", pid] if pid else [])
    return adb(*args, serial=serial)


def logcat_follow(serial: str, pid: str) -> subprocess.Popen[str]:
    """Stream one process's log as it is written, until the caller stops it.

    ``--pid`` (API 24, kivyforge's floor) is what keeps other apps out. Without
    ``-b``, logcat reads the main, system and crash buffers, so the app's own
    ``AndroidRuntime`` crash report is included.
    """
    return subprocess.Popen(
        [
            sdk_tool("adb", subdir="platform-tools"),
            "-s",
            serial,
            "logcat",
            "--pid",
            pid,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        # UTF-8 for the same reason as adb() above.
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )


def logcat_clear(serial: str) -> None:
    adb("logcat", "-c", serial=serial, check=False)
