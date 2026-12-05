"""adb/emulator device-selection logic against a fake adb layer (android/06)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from kivyforge.platforms.android import adb as adb_mod


@pytest.fixture
def fake_adb(monkeypatch):
    """Replace connected_devices / available_avds / boot_emulator with fakes.

    ``state["avds"] = None`` stands for an SDK without the emulator package.
    """
    state = {"devices": [], "unready": [], "avds": [], "booted": None}

    monkeypatch.setattr(adb_mod, "connected_devices", lambda: list(state["devices"]))
    monkeypatch.setattr(adb_mod, "unready_devices", lambda: list(state["unready"]))

    def _avds():
        if state["avds"] is None:
            raise adb_mod.ToolNotFoundError("emulator not found: test")
        return list(state["avds"])

    monkeypatch.setattr(adb_mod, "available_avds", _avds)

    def _boot(avd):
        serial = f"emulator-{5554 + len(state['devices'])}"
        state["devices"].append(serial)
        state["booted"] = avd
        return serial

    monkeypatch.setattr(adb_mod, "boot_emulator", _boot)
    return state


class TestResolveDevice:
    def test_explicit_serial(self, fake_adb):
        fake_adb["devices"] = ["emulator-5554", "ABC123"]
        assert adb_mod.resolve_device(serial="ABC123") == "ABC123"

    def test_explicit_serial_absent_errors(self, fake_adb):
        fake_adb["devices"] = ["emulator-5554"]
        with pytest.raises(adb_mod.AdbError, match="not a connected device"):
            adb_mod.resolve_device(serial="NOPE")

    def test_single_physical_device_auto(self, fake_adb):
        fake_adb["devices"] = ["ABC123"]
        assert adb_mod.resolve_device() == "ABC123"

    def test_multiple_physical_requires_serial(self, fake_adb):
        fake_adb["devices"] = ["ABC123", "DEF456"]
        with pytest.raises(adb_mod.AdbError, match="multiple devices"):
            adb_mod.resolve_device()

    def test_existing_emulator_reused(self, fake_adb):
        fake_adb["devices"] = ["emulator-5554"]
        assert adb_mod.resolve_device(prefer_emulator=True) == "emulator-5554"

    def test_boots_named_avd_when_none_connected(self, fake_adb):
        fake_adb["avds"] = ["Pixel_API_35", "kivyforge_x86_64"]
        result = adb_mod.resolve_device(prefer_emulator=True, avd="kivyforge_x86_64")
        assert result == "emulator-5554"
        assert fake_adb["booted"] == "kivyforge_x86_64"

    def test_boots_first_avd_when_unspecified(self, fake_adb):
        fake_adb["avds"] = ["OnlyAvd"]
        adb_mod.resolve_device(prefer_emulator=True)
        assert fake_adb["booted"] == "OnlyAvd"

    def test_unknown_avd_errors(self, fake_adb):
        fake_adb["avds"] = ["Real"]
        with pytest.raises(adb_mod.AdbError, match="not found"):
            adb_mod.resolve_device(avd="Ghost")

    def test_no_device_no_avd_errors(self, fake_adb):
        with pytest.raises(adb_mod.AdbError, match="no device attached"):
            adb_mod.resolve_device()

    def test_no_avd_error_names_an_unauthorized_phone(self, fake_adb):
        fake_adb["unready"] = [("ABC123", "unauthorized")]
        with pytest.raises(adb_mod.AdbError, match=r"ABC123 \(unauthorized\)"):
            adb_mod.resolve_device()


class TestNoEmulatorPackage:
    """An SDK without the emulator package, as kept by someone who only ever
    runs on a phone. When auto-selection finds no phone, the problem is the
    phone, not the missing emulator."""

    def test_names_the_missing_device_not_the_emulator(self, fake_adb):
        fake_adb["avds"] = None
        with pytest.raises(adb_mod.AdbError) as exc:
            adb_mod.resolve_device()
        message = str(exc.value)
        assert not isinstance(exc.value, adb_mod.ToolNotFoundError)
        assert message.startswith("no device attached")
        assert "emulator package is not installed" in message
        assert "Allow USB debugging?" in message
        assert "--device" in message
        assert "emulator not found" not in message

    def test_names_an_unauthorized_phone(self, fake_adb):
        fake_adb["avds"] = None
        fake_adb["unready"] = [("ABC123", "unauthorized")]
        with pytest.raises(adb_mod.AdbError, match=r"ABC123 \(unauthorized\)"):
            adb_mod.resolve_device()

    def test_a_running_emulator_is_still_used(self, fake_adb):
        fake_adb["avds"] = None
        fake_adb["devices"] = ["emulator-5554"]
        assert adb_mod.resolve_device() == "emulator-5554"

    def test_emulator_asked_for_reports_the_missing_emulator(self, fake_adb):
        fake_adb["avds"] = None
        with pytest.raises(adb_mod.ToolNotFoundError, match="emulator not found"):
            adb_mod.resolve_device(prefer_emulator=True)

    def test_avd_asked_for_reports_the_missing_emulator(self, fake_adb):
        fake_adb["avds"] = None
        with pytest.raises(adb_mod.ToolNotFoundError, match="emulator not found"):
            adb_mod.resolve_device(avd="Pixel_API_35")


class TestRequirePhysical:
    """`run --device` asks for hardware; quietly booting an AVD instead is the
    opposite of what was asked."""

    def test_picks_the_single_physical_device(self, fake_adb):
        fake_adb["devices"] = ["emulator-5554", "ABC123"]
        assert adb_mod.resolve_device(require_physical=True) == "ABC123"

    def test_never_falls_back_to_an_emulator(self, fake_adb):
        fake_adb["devices"] = ["emulator-5554"]
        fake_adb["avds"] = ["Pixel_API_35"]
        with pytest.raises(adb_mod.AdbError, match="adb sees none"):
            adb_mod.resolve_device(require_physical=True)
        assert fake_adb["booted"] is None

    def test_never_boots_an_avd(self, fake_adb):
        fake_adb["avds"] = ["Pixel_API_35"]
        with pytest.raises(adb_mod.AdbError, match="Enable USB debugging"):
            adb_mod.resolve_device(require_physical=True)
        assert fake_adb["booted"] is None

    def test_still_defers_to_an_explicit_serial(self, fake_adb):
        fake_adb["devices"] = ["ABC123"]
        assert (
            adb_mod.resolve_device(require_physical=True, serial="ABC123") == "ABC123"
        )

    def test_multiple_physical_still_requires_serial(self, fake_adb):
        fake_adb["devices"] = ["ABC123", "DEF456"]
        with pytest.raises(adb_mod.AdbError, match="multiple devices"):
            adb_mod.resolve_device(require_physical=True)

    def test_names_an_unauthorized_phone(self, fake_adb):
        fake_adb["unready"] = [("ABC123", "unauthorized")]
        with pytest.raises(adb_mod.AdbError, match=r"ABC123 \(unauthorized\)"):
            adb_mod.resolve_device(require_physical=True)

    def test_needs_no_emulator_package(self, fake_adb):
        fake_adb["avds"] = None
        with pytest.raises(adb_mod.AdbError, match="adb sees none"):
            adb_mod.resolve_device(require_physical=True)


class TestDeviceAbi:
    def _getprop(self, monkeypatch, values):
        """Fake `adb shell getprop <name>` off a {name: value} map."""

        def fake_adb(*args, **kw):
            return values.get(args[-1], "")

        monkeypatch.setattr(adb_mod, "adb", fake_adb)

    def test_prefers_the_first_supported_entry_of_abilist(self, monkeypatch):
        self._getprop(
            monkeypatch,
            {"ro.product.cpu.abilist": "arm64-v8a,armeabi-v7a,armeabi"},
        )
        assert adb_mod.device_abi("ABC123") == "arm64_v8a"

    def test_x86_64_emulator(self, monkeypatch):
        self._getprop(monkeypatch, {"ro.product.cpu.abilist": "x86_64,x86,arm64-v8a"})
        assert adb_mod.device_abi("emulator-5554") == "x86_64"

    def test_falls_back_to_the_single_abi_prop(self, monkeypatch):
        """Very old images populate ro.product.cpu.abi only."""
        self._getprop(monkeypatch, {"ro.product.cpu.abi": "arm64-v8a"})
        assert adb_mod.device_abi("ABC123") == "arm64_v8a"

    def test_none_when_nothing_kivyforge_builds_for(self, monkeypatch):
        self._getprop(monkeypatch, {"ro.product.cpu.abilist": "armeabi-v7a,armeabi"})
        assert adb_mod.device_abi("ABC123") is None

    def test_none_when_the_device_answers_nothing(self, monkeypatch):
        self._getprop(monkeypatch, {})
        assert adb_mod.device_abi("ABC123") is None


class TestHostAbi:
    @pytest.mark.parametrize(
        ("machine", "expected"),
        [
            ("x86_64", "x86_64"),
            ("AMD64", "x86_64"),
            ("arm64", "arm64_v8a"),
            ("aarch64", "arm64_v8a"),
        ],
    )
    def test_maps_the_host_machine(self, monkeypatch, machine, expected):
        import platform as platform_mod

        monkeypatch.setattr(platform_mod, "machine", lambda: machine)
        assert adb_mod.host_abi() == expected


class TestParsing:
    def test_connected_devices_parses_adb_output(self, monkeypatch):
        out = (
            "List of devices attached\n"
            "emulator-5554\tdevice\n"
            "ABC123\tdevice\n"
            "OFFLINE1\toffline\n"
            "\n"
        )
        monkeypatch.setattr(adb_mod, "adb", lambda *a, **k: out)
        assert adb_mod.connected_devices() == ["emulator-5554", "ABC123"]

    def test_unready_devices_lists_what_connected_devices_leaves_out(self, monkeypatch):
        out = (
            "List of devices attached\n"
            "ABC123\tdevice\n"
            "DEF456\tunauthorized\n"
            "GHI789\toffline\n"
            "JKL012\tno permissions (missing udev rules? user is in the "
            "plugdev group); see [http://developer.android.com/tools/device.html]\n"
            "\n"
        )
        monkeypatch.setattr(adb_mod, "adb", lambda *a, **k: out)
        assert adb_mod.unready_devices() == [
            ("DEF456", "unauthorized"),
            ("GHI789", "offline"),
            ("JKL012", "no permissions"),
        ]

    def test_unready_note_is_empty_when_adb_cannot_answer(self, monkeypatch):
        def boom():
            raise adb_mod.AdbError("adb devices failed")

        monkeypatch.setattr(adb_mod, "unready_devices", boom)
        assert adb_mod._unready_note() == ""


class TestSdkTool:
    def test_found_in_sdk_root(self, tmp_path, monkeypatch):
        tool_dir = tmp_path / "platform-tools"
        tool_dir.mkdir()
        exe_name = f"adb{adb_mod._EXE}"
        (tool_dir / exe_name).write_text("x", encoding="utf-8")
        monkeypatch.setattr(adb_mod, "_sdk_root", lambda: tmp_path)
        assert adb_mod.sdk_tool("adb", subdir="platform-tools") == str(
            tool_dir / exe_name
        )

    def test_falls_back_to_path_when_missing_from_sdk(self, tmp_path, monkeypatch):
        monkeypatch.setattr(adb_mod, "_sdk_root", lambda: tmp_path)
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/adb")
        assert adb_mod.sdk_tool("adb", subdir="platform-tools") == "/usr/bin/adb"

    def test_falls_back_to_path_when_no_sdk_root(self, monkeypatch):
        monkeypatch.setattr(adb_mod, "_sdk_root", lambda: None)
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/adb")
        assert adb_mod.sdk_tool("adb", subdir="platform-tools") == "/usr/bin/adb"

    def test_raises_when_nowhere_to_be_found(self, monkeypatch):
        monkeypatch.setattr(adb_mod, "_sdk_root", lambda: None)
        monkeypatch.setattr("shutil.which", lambda name: None)
        with pytest.raises(adb_mod.ToolNotFoundError, match="not found"):
            adb_mod.sdk_tool("adb", subdir="platform-tools")


class TestSdkRoot:
    def test_delegates_to_real_probe(self, monkeypatch, tmp_path):
        from kivyforge.platforms.android.doctor import RealAndroidProbe

        monkeypatch.setattr(RealAndroidProbe, "sdk_root", lambda self: tmp_path)
        assert adb_mod._sdk_root() == tmp_path


class TestAdbFunction:
    def _stub_tool(self, monkeypatch):
        monkeypatch.setattr(adb_mod, "sdk_tool", lambda name, *, subdir: "adb")

    def test_success_returns_stdout(self, monkeypatch):
        self._stub_tool(monkeypatch)
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

        monkeypatch.setattr(adb_mod.subprocess, "run", fake_run)
        assert adb_mod.adb("devices") == "ok\n"
        assert captured["cmd"] == ["adb", "devices"]

    def test_serial_inserted_before_args(self, monkeypatch):
        self._stub_tool(monkeypatch)
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(adb_mod.subprocess, "run", fake_run)
        adb_mod.adb("shell", "echo", "hi", serial="ABC123")
        assert captured["cmd"] == ["adb", "-s", "ABC123", "shell", "echo", "hi"]

    def test_nonzero_exit_raises_when_checked(self, monkeypatch):
        self._stub_tool(monkeypatch)

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no device")

        monkeypatch.setattr(adb_mod.subprocess, "run", fake_run)
        with pytest.raises(adb_mod.AdbError, match="no device"):
            adb_mod.adb("shell", "true")

    def test_nonzero_exit_ignored_when_unchecked(self, monkeypatch):
        self._stub_tool(monkeypatch)

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="partial", stderr="")

        monkeypatch.setattr(adb_mod.subprocess, "run", fake_run)
        assert adb_mod.adb("shell", "true", check=False) == "partial"

    def test_device_output_is_decoded_as_utf8(self, monkeypatch):
        """logcat relays whatever apps logged. Decoded with the Windows locale
        codec, an arrow made subprocess return stdout=None and crashed `run`."""
        monkeypatch.setattr(adb_mod, "sdk_tool", lambda *a, **k: sys.executable)
        code = r"import sys; sys.stdout.buffer.write(b'\xe2\x86\x92 \x81')"
        assert adb_mod.adb("-c", code) == "\u2192 \ufffd"


class TestAvailableAvds:
    def test_parses_and_strips_blank_lines(self, monkeypatch):
        monkeypatch.setattr(adb_mod, "sdk_tool", lambda name, *, subdir: "emulator")

        def fake_run(cmd, capture_output, text, stdin=None):
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Pixel_API_35\n\nkivyforge_x86_64\n  \n", stderr=""
            )

        monkeypatch.setattr(adb_mod.subprocess, "run", fake_run)
        assert adb_mod.available_avds() == ["Pixel_API_35", "kivyforge_x86_64"]


class _FakeEmulator:
    """A stand-in for the emulator process: writes ``output`` to the stdout it
    was given, then reports ``exit_code`` (``None`` keeps it running)."""

    def __init__(self, output: bytes = b"", exit_code: int | None = None):
        self.output = output
        self.returncode = exit_code
        self.kwargs: dict = {}

    def popen(self, cmd, **kwargs):
        self.kwargs = kwargs
        kwargs["stdout"].write(self.output)
        return self

    def poll(self):
        return self.returncode


class TestBootEmulator:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(adb_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(adb_mod, "sdk_tool", lambda name, *, subdir: "emulator")
        self.log = tmp_path / "logs" / "emulator-kivyforge_x86_64.log"
        monkeypatch.setattr(adb_mod, "emulator_log_path", lambda avd: self.log)

    def _emulator(self, monkeypatch, output=b"", exit_code=None):
        fake = _FakeEmulator(output, exit_code)
        monkeypatch.setattr(adb_mod.subprocess, "Popen", fake.popen)
        return fake

    def test_returns_serial_once_booted(self, monkeypatch):
        fake = self._emulator(monkeypatch)
        devices_seq = iter([[], ["emulator-5554"], ["emulator-5554"]])
        monkeypatch.setattr(
            adb_mod,
            "connected_devices",
            lambda: next(devices_seq, ["emulator-5554"]),
        )
        monkeypatch.setattr(adb_mod, "adb", lambda *a, **k: "1")
        assert adb_mod.boot_emulator("kivyforge_x86_64") == "emulator-5554"
        assert fake.kwargs["stderr"] is subprocess.STDOUT
        assert fake.kwargs["stdin"] is subprocess.DEVNULL

    def test_waits_for_boot_completed_before_returning(self, monkeypatch):
        self._emulator(monkeypatch)
        # First call captures the pre-boot device set (empty); every call after
        # that sees the new emulator serial already attached.
        calls = {"n": 0}

        def fake_connected():
            calls["n"] += 1
            return [] if calls["n"] == 1 else ["emulator-5554"]

        monkeypatch.setattr(adb_mod, "connected_devices", fake_connected)
        boot_calls = iter(["0", "0", "1"])
        monkeypatch.setattr(adb_mod, "adb", lambda *a, **k: next(boot_calls))
        assert adb_mod.boot_emulator("kivyforge_x86_64") == "emulator-5554"

    def test_output_goes_to_the_log(self, monkeypatch):
        self._emulator(monkeypatch, b"INFO | Booting\n")
        monkeypatch.setattr(adb_mod, "connected_devices", lambda: [])
        monkeypatch.setattr(adb_mod, "BOOT_TIMEOUT_SEC", 0)
        with pytest.raises(adb_mod.AdbError):
            adb_mod.boot_emulator("kivyforge_x86_64")
        assert self.log.read_bytes() == b"INFO | Booting\n"

    def test_early_exit_fails_at_once_with_the_log_tail(self, monkeypatch):
        """WSL2 without libpulse0: the emulator exits immediately, and the old
        code waited out the full timeout to report "serial: never appeared"."""
        self._emulator(
            monkeypatch,
            b"INFO | starting\n"
            b"qemu-system-x86_64: error while loading shared libraries: "
            b"libpulse.so.0: cannot open shared object file\n",
            exit_code=127,
        )
        monkeypatch.setattr(adb_mod, "connected_devices", lambda: [])
        ticks = iter(range(1000))
        monkeypatch.setattr(adb_mod.time, "monotonic", lambda: next(ticks))
        with pytest.raises(adb_mod.AdbError) as exc:
            adb_mod.boot_emulator("kivyforge_x86_64")
        message = str(exc.value)
        assert "exited (status 127) before a device appeared" in message
        assert "libpulse.so.0" in message
        assert str(self.log) in message
        # Failed on the first poll rather than spinning towards the timeout.
        assert next(ticks) < 5

    def test_exit_after_the_device_appeared_also_fails_fast(self, monkeypatch):
        fake = self._emulator(monkeypatch, b"FATAL | crashed\n")
        seq = iter([[], ["emulator-5554"]])
        monkeypatch.setattr(adb_mod, "connected_devices", lambda: next(seq, []))

        def not_booted(*a, **k):
            fake.returncode = 1  # dies while still booting
            return "0"

        monkeypatch.setattr(adb_mod, "adb", not_booted)
        with pytest.raises(adb_mod.AdbError, match="after its device appeared"):
            adb_mod.boot_emulator("kivyforge_x86_64")

    def test_never_booting_times_out_naming_the_log(self, monkeypatch):
        self._emulator(monkeypatch, b"INFO | waiting for the guest\n")
        monkeypatch.setattr(adb_mod, "connected_devices", lambda: [])
        ticks = iter(range(0, 10_000, 100))
        monkeypatch.setattr(adb_mod.time, "monotonic", lambda: next(ticks))
        with pytest.raises(adb_mod.AdbError) as exc:
            adb_mod.boot_emulator("kivyforge_x86_64")
        message = str(exc.value)
        assert "did not finish booting within 300s (serial: never appeared)" in message
        assert "waiting for the guest" in message
        assert f"Full log: {self.log}" in message

    def test_log_tail_is_cp1252_safe_and_bounded(self, tmp_path):
        log = tmp_path / "e.log"
        lines = [f"line {i}" for i in range(50)] + ["arrow → here"]
        log.write_text("\n".join(lines), encoding="utf-8")
        tail = adb_mod._log_tail(log)
        tail.encode("cp1252")  # would raise on an unencodable character
        assert "line 30" not in tail and "line 31" in tail
        assert "arrow ? here" in tail

    def test_log_tail_when_empty_or_missing(self, tmp_path):
        empty = tmp_path / "empty.log"
        empty.write_bytes(b"")
        assert "wrote nothing" in adb_mod._log_tail(empty)
        assert "could not be read" in adb_mod._log_tail(tmp_path / "nope.log")

    def test_unwritable_log_is_an_adb_error(self, monkeypatch, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_bytes(b"")
        monkeypatch.setattr(
            adb_mod, "emulator_log_path", lambda avd: blocker / "sub" / "e.log"
        )
        monkeypatch.setattr(adb_mod, "connected_devices", lambda: [])
        with pytest.raises(adb_mod.AdbError, match="cannot write the emulator log"):
            adb_mod.boot_emulator("kivyforge_x86_64")

    def test_default_log_path_is_per_avd_under_temp(self, monkeypatch, tmp_path):
        monkeypatch.undo()  # the autouse stub replaced emulator_log_path
        monkeypatch.setattr(adb_mod.tempfile, "gettempdir", lambda: str(tmp_path))
        assert adb_mod.emulator_log_path("pixel") == (
            tmp_path / "kivyforge" / "emulator-pixel.log"
        )


class TestDeviceCommands:
    def test_install_apk(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            adb_mod, "adb", lambda *a, **k: captured.update(args=a, kw=k)
        )
        apk = Path("/tmp/app.apk")
        adb_mod.install_apk("ABC123", apk)
        assert captured["args"] == ("install", "-r", str(apk))
        assert captured["kw"] == {"serial": "ABC123"}

    def test_launch(self, monkeypatch):
        """The launcher's own MAIN/LAUNCHER intent, not a bare ``-n``: with a
        bare component intent as the task's root, a later icon tap stacks a
        second activity, which SDL answers by exiting the process."""
        captured = {}
        monkeypatch.setattr(
            adb_mod, "adb", lambda *a, **k: captured.update(args=a, kw=k)
        )
        adb_mod.launch("ABC123", "org.example.app", ".MainActivity")
        assert captured["args"] == (
            "shell",
            "am",
            "start",
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.LAUNCHER",
            "-n",
            "org.example.app/.MainActivity",
        )
        assert captured["kw"] == {"serial": "ABC123"}

    def test_force_stop(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            adb_mod, "adb", lambda *a, **k: captured.update(args=a, kw=k)
        )
        adb_mod.force_stop("ABC123", "org.example.app")
        assert captured["args"] == ("shell", "am", "force-stop", "org.example.app")
        assert captured["kw"] == {"serial": "ABC123", "check": False}

    def test_logcat_dump(self, monkeypatch):
        monkeypatch.setattr(adb_mod, "adb", lambda *a, **k: "log output")
        assert adb_mod.logcat_dump("ABC123") == "log output"

    def test_logcat_dump_for_one_process(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(adb_mod, "adb", lambda *a, **k: captured.update(args=a))
        adb_mod.logcat_dump("ABC123", pid="4242")
        assert captured["args"] == ("logcat", "-d", "--pid", "4242")

    @pytest.mark.parametrize(
        "out, pid", [("4242\n", "4242"), ("", None), ("pidof: not found\n", None)]
    )
    def test_pidof(self, monkeypatch, out, pid):
        captured = {}

        def fake(*a, **k):
            captured.update(args=a, kw=k)
            return out

        monkeypatch.setattr(adb_mod, "adb", fake)
        assert adb_mod.pidof("ABC123", "org.example.app") == pid
        assert captured["args"] == ("shell", "pidof", "-s", "org.example.app")
        # Not running is an answer, not a failure.
        assert captured["kw"] == {"serial": "ABC123", "check": False}

    def test_logcat_follow_streams_one_process(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(adb_mod, "sdk_tool", lambda name, subdir: "adb")
        monkeypatch.setattr(
            adb_mod.subprocess,
            "Popen",
            lambda cmd, **kw: captured.update(cmd=cmd, kw=kw) or "proc",
        )
        assert adb_mod.logcat_follow("ABC123", "4242") == "proc"
        assert captured["cmd"] == ["adb", "-s", "ABC123", "logcat", "--pid", "4242"]
        # Never interactive, and decoded the way adb relays app output.
        assert captured["kw"]["stdin"] is adb_mod.subprocess.DEVNULL
        assert captured["kw"]["encoding"] == "utf-8"

    def test_logcat_clear(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            adb_mod, "adb", lambda *a, **k: captured.update(args=a, kw=k)
        )
        adb_mod.logcat_clear("ABC123")
        assert captured["args"] == ("logcat", "-c")
        assert captured["kw"] == {"serial": "ABC123", "check": False}
