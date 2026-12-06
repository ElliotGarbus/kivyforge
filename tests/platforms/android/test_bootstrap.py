"""Bootstrap template rendering + the invoke0 contract gate (android/05)."""

from __future__ import annotations

import re

import pytest

from kivyforge.platforms.android.bootstrap.contract import (
    COMPATIBLE_PYJNIUS,
    INVOKE0_CONTRACT_VERSION,
    INVOKE0_JNI_SIGNATURE,
    ContractError,
    check_invoke0_signature,
    check_pyjnius_contract,
    check_sdl_generation,
    check_sdl_glue_contract,
    pyjnius_extensions,
    sdl_library_name,
    sdl_version_from_glue,
    sdl_version_from_library,
)
from kivyforge.platforms.android.bootstrap.render import (
    TEMPLATES_DIR,
    RenderError,
    androidtest_files,
    finder_source,
    kivy_bootstrap_source,
    python_stem,
    render_bootstrap,
    selftest_source,
)


def _by_path(files):
    return {f.relpath: f.content for f in files}


class TestRender:
    def test_diff_clean_against_templates(self):
        """Rendering with the sdl=2 / py3.14 parameters reproduces the template
        sources byte-for-byte (substitution with those values is a no-op) — the
        templates are the source of truth, extracted from the proven prototype
        plus the Kivy-compat shims Phase 5 proved on-device."""
        files = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))
        for relpath, template in [
            (
                "java/org/kivy/android/PythonActivity.java",
                TEMPLATES_DIR / "java/org/kivy/android/PythonActivity.java",
            ),
            (
                "java/org/renpy/android/Hardware.java",
                TEMPLATES_DIR / "java/org/renpy/android/Hardware.java",
            ),
            (
                "java/org/jnius/NativeInvocationHandler.java",
                TEMPLATES_DIR / "java/org/jnius/NativeInvocationHandler.java",
            ),
            ("cpp/main.c", TEMPLATES_DIR / "cpp/main.c"),
            ("cpp/CMakeLists.txt", TEMPLATES_DIR / "cpp/CMakeLists.txt"),
        ]:
            assert files[relpath] == template.read_text(encoding="utf-8"), relpath

    def test_kivy_compat_shim_included(self):
        files = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))
        # Kivy's metrics.py autoclasses org.renpy.android.Hardware at startup.
        assert "java/org/renpy/android/Hardware.java" in files
        assert "getDPI" in files["java/org/renpy/android/Hardware.java"]
        # PythonActivity exposes the mActivity static Kivy reaches through.
        assert (
            "public static PythonActivity mActivity"
            in files["java/org/kivy/android/PythonActivity.java"]
        )

    def test_full_sdl2_glue_included(self):
        files = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))
        assert "java/org/libsdl/app/SDLActivity.java" in files
        assert "java/org/libsdl/app/SDL.java" in files
        # The stock (unpatched) glue: onCreate must load libraries itself —
        # the p4a-patched variant that omits this never starts SDL_main
        # (loadmodel findings #1).
        assert "loadLibraries" in files["java/org/libsdl/app/SDLActivity.java"]

    def test_python_stem_substitution(self):
        files = _by_path(render_bootstrap(sdl=2, python_version="3.15.0"))
        activity = files["java/org/kivy/android/PythonActivity.java"]
        assert '"python3.15",' in activity
        assert '"python3.14",' not in activity

    def test_entry_point_substitution(self):
        """A configured entry_point must reach the device: the activity exports
        it as KF_ENTRY_POINT and the launcher imports that, so a project whose
        launch module is not main.py starts instead of failing on import."""
        files = _by_path(
            render_bootstrap(sdl=2, python_version="3.14.6", entry_point="myapp.start")
        )
        activity = files["java/org/kivy/android/PythonActivity.java"]
        assert 'ENTRY_POINT = "myapp.start";' in activity
        assert 'ENTRY_POINT = "main";' not in activity
        assert "PythonBundle.setEnvironment(this, bundleDir, ENTRY_POINT)" in activity
        assert (
            'Os.setenv("KF_ENTRY_POINT", entryPoint, true);'
            in files["java/org/kivy/android/PythonBundle.java"]
        )

    def test_bundle_stamp_is_removed_first_and_written_last(self):
        """A matching stamp makes the next start skip the unpack, so it may only
        exist over a complete bundle. Unpacked with everything else, it landed
        midway, and a test runner force-stopping the app during the unpack left
        a stamped, half-written bundle: Python then failed to import encodings
        on every start until the app was reinstalled."""
        bundle = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))[
            "java/org/kivy/android/PythonBundle.java"
        ]
        unpack = bundle[bundle.index('Log.i(TAG, "unpacking bundle...");') :]
        order = [
            "stamp.delete();",
            "deleteRecursive(target);",
            'extractAssetDir(ctx, "_python_bundle", ctx.getFilesDir(), "_python_bundle/VERSION");',
            "new FileOutputStream(stamp)",
            '"bundle unpacked in "',
        ]
        positions = [unpack.index(step) for step in order]
        assert positions == sorted(positions)
        assert "if (subPath.equals(skip)) continue;" in bundle

    def test_bundle_stamp_includes_the_installed_apk(self):
        """Every install unpacks again, even of identical content: otherwise
        files ``run --watch`` sent would survive a reinstall of the bundle they
        replaced (run-watch-proposal.md 4.5)."""
        bundle = _by_path(render_bootstrap(sdl=3, python_version="3.14.6"))[
            "java/org/kivy/android/PythonBundle.java"
        ]
        unpack = bundle[bundle.index("private static File unpackLocked") :]
        assert "new File(ctx.getApplicationInfo().sourceDir)" in unpack
        assert '+ " " + apk.getPath() + " " + apk.lastModified();' in unpack
        assert "if (have.equals(wanted))" in unpack

    @pytest.mark.parametrize(
        ("fullscreen", "literal"), [(True, "true"), (False, "false")]
    )
    def test_fullscreen_substitution(self, fullscreen, literal):
        """Kivy (2.3.1 and 3.0) creates a fullscreen SDL window on Android only
        when P4A_IS_WINDOWED is "False"; a theme alone is undone by
        SDLActivity.onCreate, so this constant is what hides the system bars."""
        activity = _by_path(
            render_bootstrap(sdl=3, python_version="3.14.6", fullscreen=fullscreen)
        )["java/org/kivy/android/PythonActivity.java"]
        assert f"private static final boolean FULLSCREEN = {literal};" in activity
        assert (
            'Os.setenv("P4A_IS_WINDOWED", FULLSCREEN ? "False" : "True", true);'
            in activity
        )

    def test_orientation_substitution(self):
        """Without KIVY_ORIENTATION, SDL requests FULL_USER for Kivy's resizable
        window and the app rotates whatever the manifest declares."""
        activity = _by_path(
            render_bootstrap(
                sdl=2, python_version="3.14.6", orientation_hint="LandscapeLeft"
            )
        )["java/org/kivy/android/PythonActivity.java"]
        assert 'ORIENTATION = "LandscapeLeft";' in activity
        assert 'Os.setenv("KIVY_ORIENTATION", ORIENTATION, true);' in activity

    @pytest.mark.parametrize("bad", ['Portrait"; evil()', "Portrait\n", ""])
    def test_orientation_injection_rejected(self, bad):
        with pytest.raises(RenderError, match="orientation"):
            render_bootstrap(sdl=2, python_version="3.14.6", orientation_hint=bad)

    @pytest.mark.parametrize(("sdl", "literal"), [(2, "true"), (3, "false")])
    def test_only_generation_2_pads_for_the_system_bars(self, sdl, literal):
        """Kivy 2.3.1 cannot report a safe area, so its content is padded clear
        of the bars; Kivy 3 apps stay edge-to-edge and use kivy.mobile."""
        activity = _by_path(render_bootstrap(sdl=sdl, python_version="3.14.6"))[
            "java/org/kivy/android/PythonActivity.java"
        ]
        assert f"private static final boolean PAD_SYSTEM_BARS = {literal};" in activity
        assert "if (PAD_SYSTEM_BARS && Build.VERSION.SDK_INT >= 30)" in activity

    def test_launcher_imports_the_configured_entry_point(self):
        main_c = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))[
            "cpp/main.c"
        ]
        assert "os.environ.get('KF_ENTRY_POINT')" in main_c
        # The old hardcoded import ignored [tool.kivy].entry_point entirely.
        assert "import main\\n" not in main_c

    def test_entry_point_is_run_as_main(self):
        """Pins the Android half of the entry_point contract (common/01 §
        entry_point). Android now runs entry_point as `__main__` via
        `runpy.run_module`, matching Linux/macOS/Windows/iOS (see each
        platform's own `test_runs_entry_as_main` /
        `test_the_launcher_never_names_a_source_file` /
        `test_entry_point_is_run_as_main` on iOS) — unifying what used to be a
        real, documented cross-platform split (roadmap.md, 2026-09-21/22;
        credit to PR #1 for catching the iOS half first). This is the exact
        shape of silent-behavior-drift bug this repo has been bitten by
        before: a future refactor of main.c must change this assertion
        deliberately, in the same commit as the entry_point docs, not as an
        unnoticed side effect.
        """
        main_c = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))[
            "cpp/main.c"
        ]
        assert (
            "runpy.run_module(os.environ.get('KF_ENTRY_POINT') or 'main',\\n" in main_c
        )
        assert "run_name='__main__', alter_sys=True" in main_c
        assert "import os, runpy, traceback" in main_c
        assert "importlib.import_module" not in main_c

    @pytest.mark.parametrize(
        "bad", ['main"; evil()', "main\nimport os", "main\n", "1main", "pkg..mod", ""]
    )
    def test_entry_point_injection_rejected(self, bad):
        # The value lands inside a Java string literal in a generated source.
        with pytest.raises(RenderError, match="entry_point"):
            render_bootstrap(sdl=2, python_version="3.14.6", entry_point=bad)

    def test_sdl3_renders_its_own_glue(self):
        files = _by_path(render_bootstrap(sdl=3, python_version="3.14.6"))
        # SDL3 ships three classes SDL2 does not; rendering the SDL2 set for an
        # sdl = 3 project would compile and then misbehave at runtime.
        for name in ("SDLDummyEdit", "SDLInputConnection", "SDLSensorManager"):
            assert f"java/org/libsdl/app/{name}.java" in files, name
        assert "loadLibraries" in files["java/org/libsdl/app/SDLActivity.java"]

    def test_sdl3_activity_loads_the_sdl3_family(self):
        activity = _by_path(render_bootstrap(sdl=3, python_version="3.14.6"))[
            "java/org/kivy/android/PythonActivity.java"
        ]
        assert '"SDL3", "SDL3_image", "SDL3_mixer", "SDL3_ttf",' in activity
        # Scoped to getLibraries(): the class docstring legitimately names both
        # generations when explaining that the family is substituted.
        match = re.search(r"return new String\[\] \{[^}]*\}", activity)
        assert match is not None
        libraries = match.group(0)
        assert "SDL2" not in libraries

    def test_generations_do_not_leak_into_each_other(self):
        sdl2 = _by_path(render_bootstrap(sdl=2, python_version="3.14.6"))
        sdl3 = _by_path(render_bootstrap(sdl=3, python_version="3.14.6"))
        assert "SDLDummyEdit" not in " ".join(sdl2)
        # The glue and the shipped libSDL*.so are a matched pair: SDLActivity
        # compares its compiled-in version against nativeGetVersion() and
        # aborts onCreate silently on a mismatch, so the wrong generation's
        # glue is a black screen with nothing in logcat.
        assert "SDL_MAJOR_VERSION = 2" in sdl2["java/org/libsdl/app/SDLActivity.java"]
        assert "SDL_MAJOR_VERSION = 3" in sdl3["java/org/libsdl/app/SDLActivity.java"]

    def test_sdl3_glue_matches_its_recorded_revision(self):
        glue = sdl_version_from_glue(
            (TEMPLATES_DIR / "sdl3/org/libsdl/app/SDLActivity.java").read_text(
                encoding="utf-8"
            )
        )
        revision = (TEMPLATES_DIR / "sdl3" / "SDL_REVISION.txt").read_text(
            encoding="utf-8"
        )
        major, minor, patch = (
            line.split()[-1] for line in revision.strip().splitlines()
        )
        assert glue == f"{major}.{minor}.{patch}"

    def test_python_stem(self):
        assert python_stem("3.14.6") == "python3.14"
        assert python_stem("3.15.0") == "python3.15"
        with pytest.raises(RenderError):
            python_stem("not-a-version")

    def test_finder_source_is_the_proven_module(self):
        source = finder_source()
        assert "KivyforgeExtensionFinder" in source
        assert "def install(manifest_path, native_dir):" in source
        assert "sys.meta_path.insert(0, finder)" in source

    def test_kivy_bootstrap_source_satisfies_the_contract(self):
        source = kivy_bootstrap_source()
        # Kivy discovers the module by name and calls exactly this.
        assert "def get_activity():" in source
        assert "org.kivy.android.PythonActivity" in source
        # Kivy must never be imported from the bootstrap: doing so would fix
        # Kivy's KIVY_* config before the app's main.py could set it.
        assert "import kivy" not in source
        # The Activity is recreated on rotation and after process death, so it
        # has to be read per call rather than stashed at import.
        assert "return _activity_class.mActivity" in source
        # The optional hook Kivy calls at its first frame, which ends the splash.
        assert "def remove_presplash():" in source
        compile(source, "_kivy_bootstrap.py", "exec")

    @pytest.mark.parametrize("present", [True, False])
    def test_remove_presplash_releases_the_live_activity(self, monkeypatch, present):
        import sys
        import types
        from unittest import mock

        activity = mock.MagicMock(name="activity") if present else None
        jnius = types.ModuleType("jnius")
        jnius.autoclass = lambda _name: types.SimpleNamespace(  # type: ignore[attr-defined]
            mActivity=activity
        )
        monkeypatch.setitem(sys.modules, "jnius", jnius)
        namespace: dict[str, object] = {}
        exec(kivy_bootstrap_source(), namespace)
        remove_presplash = namespace["remove_presplash"]
        assert callable(remove_presplash)
        assert remove_presplash() is None
        if activity is not None:
            activity.removePresplash.assert_called_once_with()

    @pytest.mark.parametrize("sdl", [2, 3])
    def test_activity_holds_the_splash_until_released(self, sdl):
        """Android drops the splash at the window's first draw, seconds before
        Kivy renders; the activity must skip draws until Kivy releases it."""
        activity = _by_path(render_bootstrap(sdl=sdl, python_version="3.14.6"))[
            "java/org/kivy/android/PythonActivity.java"
        ]
        assert "public void removePresplash() {" in activity
        assert "private static volatile boolean splashReleased = false;" in activity
        assert "addOnPreDrawListener(" in activity
        assert "if (!splashReleased) {\n                            return false;" in (
            activity
        )
        # Held whether or not a splash is configured: unconfigured, API 31+
        # still shows the default splash, which beats a black window.
        onCreate = activity[activity.index("protected void onCreate(") :]
        onCreate = onCreate[: onCreate.index("\n    }\n")]
        assert "holdSplash();" in onCreate
        assert re.search(r"SPLASH_TIMEOUT_MS = \d{5,};", activity)
        # androidx's SplashScreen would be the obvious route, and a dependency.
        assert "import androidx" not in activity

    def test_selftest_releases_the_splash_and_checks_the_member(self):
        source = selftest_source()
        assert "_kivy_bootstrap.remove_presplash()" in source
        assert '"removePresplash",' in source

    def test_selftest_asserts_the_kivy_contract_on_device(self):
        # A unit test of the staging code cannot catch a bundle that starts and
        # then fails when Kivy first asks for the Activity; the on-device
        # self-test is what does.
        source = selftest_source()
        assert "import _kivy_bootstrap" in source
        assert "KIVY_CONTRACT_OK" in source
        java = "\n".join(f.content for f in androidtest_files())
        assert "KIVY_CONTRACT_OK" in java, "the marker must be asserted on-device"

    def test_selftest_source_is_inert_and_complete(self):
        source = selftest_source()
        # Exercises both load-bearing mechanisms + writes the result markers
        # the instrumented test polls.
        assert "import _ssl" in source and "import jnius" in source
        assert "PythonJavaClass" in source
        assert "SELFTEST_ALL_OK" in source and "SELFTEST_DONE" in source
        # Compiles cleanly (no syntax errors in the shipped module).
        compile(source, "_kivyforge_selftest.py", "exec")

    def test_selftest_expects_the_generated_app_metadata(self):
        """Layer 4 of docs/design/dev/package-metadata-proposal.md: every
        emulator job's contract test checks the app finds what kivyforge
        wrote, so the expected values are rendered in."""
        from kivyforge.bundle.app_metadata import AppMetadata
        from kivyforge.config.model import EntryPoint

        metadata = AppMetadata(
            name="Hello-App",
            version="1.0rc1",
            entry_points=(
                EntryPoint("myapp.plugins", "Zed", "myapp:Zed"),
                EntryPoint("console_scripts", "hello", "myapp:main"),
            ),
            main_module="main",
        )
        source = selftest_source(metadata)
        namespace: dict = {}
        exec(compile(source, "_kivyforge_selftest.py", "exec"), namespace)
        assert namespace["EXPECTED_APP_METADATA"] == {
            "name": "Hello-App",
            "version": "1.0rc1",
            "entry_points": [
                ["console_scripts", "hello", "myapp:main"],
                ["myapp.plugins", "Zed", "myapp:Zed"],
            ],
        }
        assert "APP_METADATA_OK" in source
        java = "\n".join(f.content for f in androidtest_files())
        assert "APP_METADATA_OK" in java, "the marker must be asserted on-device"

    def test_selftest_without_generated_metadata_expects_none(self):
        namespace: dict = {}
        exec(compile(selftest_source(None), "selftest", "exec"), namespace)
        assert namespace["EXPECTED_APP_METADATA"] is None

    def test_selftest_expects_the_configured_launcher(self):
        """The running activity is the one the manifest launched; checking its
        class on the device catches a merge that kept the base launcher."""
        source = selftest_source(launcher="org.example.app.MainActivity")
        namespace: dict = {}
        exec(compile(source, "_kivyforge_selftest.py", "exec"), namespace)
        assert namespace["EXPECTED_LAUNCHER"] == "org.example.app.MainActivity"
        assert "LAUNCHER_OK" in source
        java = "\n".join(f.content for f in androidtest_files())
        assert "LAUNCHER_OK" in java, "the marker must be asserted on-device"

    def test_selftest_without_a_launcher_expects_none(self):
        namespace: dict = {}
        exec(compile(selftest_source(), "selftest", "exec"), namespace)
        assert namespace["EXPECTED_LAUNCHER"] is None

    def test_the_contract_test_launches_whatever_the_manifest_names(self):
        """A fixed `new Intent(ctx, PythonActivity.class)` starts the base class
        directly, skipping a configured subclass; the package's launch intent
        is the one the launcher would fire. The base class is still named, as
        the type the launched activity must be."""
        (java,) = (f.content for f in androidtest_files())
        assert "getLaunchIntentForPackage" in java
        assert "new Intent(ctx," not in java
        assert "isAssignableFrom" in java

    def test_androidtest_generated(self):
        files = {f.relpath: f.content for f in androidtest_files()}
        ((path, content),) = files.items()
        assert path == (
            "androidTest/java/org/kivyforge/test/KivyforgeContractTest.java"
        )
        assert "kivyforge_selftest" in content
        assert "EXT_OK" in content and "PROXY_OK" in content

    @pytest.mark.parametrize("sdl", [2, 3])
    def test_no_generated_java_needs_api_26(self, sdl):
        """java.nio.file arrived in API 26 and min_sdk is 24. Lint's NewApi is
        not in the release gate, so on Android 7 a call to it surfaced only as
        a NoSuchMethodError: every relaunch of every app crashed."""
        from kivyforge.config.model import AndroidService
        from kivyforge.platforms.android.generate.services import (
            render_service_contract_test,
        )

        service = AndroidService(name="Worker", entry_point="worker")
        files = [
            *render_bootstrap(sdl=sdl, python_version="3.14.6"),
            *androidtest_files(),
            *render_service_contract_test((service,)),
        ]
        java = [f for f in files if f.relpath.endswith(".java")]
        assert java
        offenders = [
            f.relpath
            for f in java
            if "import java.nio.file" in f.content or ".toPath()" in f.content
        ]
        assert offenders == []

    def test_sdl_license_travels_with_the_glue(self):
        assert (TEMPLATES_DIR / "sdl2" / "LICENSE-SDL.txt").is_file()
        revision = (TEMPLATES_DIR / "sdl2" / "SDL_REVISION.txt").read_text()
        assert "SDL_MAJOR_VERSION" in revision


class TestContract:
    def test_contract_version(self):
        assert INVOKE0_CONTRACT_VERSION == 1
        assert "1.7" in str(COMPATIBLE_PYJNIUS)

    @pytest.mark.parametrize(
        "version", ["1.7.0", "1.7.1", "1.8.0", "1.9.0", "1.10.0", "2.0.0"]
    )
    def test_in_range(self, version):
        # No ceiling (#113): a new release must not need a kivyforge release.
        check_pyjnius_contract(version)  # must not raise

    @pytest.mark.parametrize("version", ["1.6.1", "1.5.0"])
    def test_below_floor(self, version):
        with pytest.raises(ContractError, match="invoke0"):
            check_pyjnius_contract(version)

    def test_garbage_version(self):
        with pytest.raises(ContractError, match="not a valid version"):
            check_pyjnius_contract("not-a-version")


class TestInvoke0Signature:
    """The version is only a floor; the wheel's binary is what is verified."""

    def test_signature_matches_the_template(self):
        java = TEMPLATES_DIR / "java" / "org" / "jnius" / "NativeInvocationHandler.java"
        assert "native Object invoke0(Object proxy, Method method, Object[] args);" in (
            java.read_text()
        )
        assert INVOKE0_JNI_SIGNATURE == (
            b"(Ljava/lang/Object;Ljava/lang/reflect/Method;[Ljava/lang/Object;)"
            b"Ljava/lang/Object;"
        )

    def test_binary_with_signature_passes(self, tmp_path):
        so = tmp_path / "jnius.cpython-313-aarch64-linux-android.so"
        so.write_bytes(b"\x7fELF\x00invoke0\x00" + INVOKE0_JNI_SIGNATURE + b"\x00")
        check_invoke0_signature(so)  # must not raise

    def test_binary_without_signature_fails(self, tmp_path):
        so = tmp_path / "jnius.so"
        so.write_bytes(b"\x7fELF\x00invoke0\x00(Ljava/lang/Object;)V\x00")
        with pytest.raises(ContractError, match="invoke0"):
            check_invoke0_signature(so)

    def test_unreadable_binary_is_not_a_failure(self, tmp_path):
        check_invoke0_signature(tmp_path / "missing.so")  # must not raise

    def test_finds_extension_in_site_packages(self, tmp_path):
        assert pyjnius_extensions(tmp_path) == []
        (tmp_path / "jnius").mkdir()
        (tmp_path / "jnius" / "__init__.py").write_text("")
        so = tmp_path / "jnius" / "jnius.cpython-313-aarch64-linux-android.so"
        so.write_bytes(b"x")
        assert pyjnius_extensions(tmp_path) == [so]


class TestSdlGlueContract:
    """SDLActivity aborts onCreate silently when its compiled-in version does
    not match libSDL2.so — a black screen with nothing in logcat. The build
    must catch that instead (regression: the templates carried 2.30.11 glue
    while the first-party wheel shipped a 2.32.10 libSDL2.so)."""

    def _so(self, tmp_path, revision: bytes):
        so = tmp_path / "libSDL2.so"
        so.write_bytes(b"\x7fELF" + b"\x00" * 32 + revision + b"\x00padding")
        return so

    def test_shipped_glue_matches_its_recorded_revision(self):
        """The vendored glue and SDL_REVISION.txt must not drift apart."""
        glue = sdl_version_from_glue(
            (TEMPLATES_DIR / "sdl2/org/libsdl/app/SDLActivity.java").read_text(
                encoding="utf-8"
            )
        )
        revision = (TEMPLATES_DIR / "sdl2" / "SDL_REVISION.txt").read_text(
            encoding="utf-8"
        )
        major, minor, patch = (
            line.split()[-1] for line in revision.strip().splitlines()
        )
        assert glue == f"{major}.{minor}.{patch}"

    def test_matching_versions_pass(self, tmp_path):
        java = (
            "int SDL_MAJOR_VERSION = 2;\n"
            "int SDL_MINOR_VERSION = 32;\n"
            "int SDL_MICRO_VERSION = 10;\n"
        )
        so = self._so(tmp_path, b"release-2.32.10-0-g5d2495703")
        check_sdl_glue_contract(java_source=java, so_path=so)  # must not raise

    def test_mismatch_names_both_versions(self, tmp_path):
        java = (
            "int SDL_MAJOR_VERSION = 2;\n"
            "int SDL_MINOR_VERSION = 30;\n"
            "int SDL_MICRO_VERSION = 11;\n"
        )
        so = self._so(tmp_path, b"release-2.32.10-0-g5d2495703")
        with pytest.raises(ContractError) as excinfo:
            check_sdl_glue_contract(java_source=java, so_path=so)
        message = str(excinfo.value)
        assert "2.30.11" in message and "2.32.10" in message
        # The message has to name the symptom, or the next person debugs a
        # black screen from scratch.
        assert "black screen" in message

    def test_unstamped_library_is_not_a_build_failure(self, tmp_path):
        java = "int SDL_MAJOR_VERSION = 2;\nint SDL_MINOR_VERSION = 32;\nint SDL_MICRO_VERSION = 10;\n"
        so = self._so(tmp_path, b"no version here")
        assert sdl_version_from_library(so) is None
        check_sdl_glue_contract(java_source=java, so_path=so)  # must not raise

    def test_missing_library_is_not_a_build_failure(self, tmp_path):
        assert sdl_version_from_library(tmp_path / "absent.so") is None

    def test_non_stock_glue_is_rejected(self):
        with pytest.raises(ContractError, match="no SDL_MAJOR"):
            sdl_version_from_glue("class SDLActivity {}")

    def test_sdl3_glue_is_checked_against_libsdl3(self, tmp_path):
        """The gate must not be SDL2-only: an SDL3 project's glue is compared
        against libSDL3.so, whose revision stamp has the same shape."""
        java = (
            "int SDL_MAJOR_VERSION = 3;\n"
            "int SDL_MINOR_VERSION = 2;\n"
            "int SDL_MICRO_VERSION = 4;\n"
        )
        so = tmp_path / "libSDL3.so"
        so.write_bytes(b"\x7fELF" + b"\x00" * 8 + b"release-3.2.10-0-gabc" + b"\x00")
        with pytest.raises(ContractError) as excinfo:
            check_sdl_glue_contract(java_source=java, so_path=so)
        assert "libSDL3.so" in str(excinfo.value)


class TestSdlGenerationGate:
    """kivy_generation and the wheel's SDL family must agree. A mismatch is not
    something the glue can report: SDLActivity's static initializer calls
    loadLibrary("SDL3"), so the process dies before any of its code runs."""

    def test_matching_generation_passes(self):
        check_sdl_generation(generation=2, staged=["libSDL2.so", "libSDL2_image.so"])
        check_sdl_generation(generation=3, staged=["libSDL3.so"])

    def test_generation_mismatch_is_actionable(self):
        with pytest.raises(ContractError) as excinfo:
            check_sdl_generation(generation=3, staged=["libSDL2.so"])
        message = str(excinfo.value)
        assert "libSDL3.so" in message and "libSDL2.so" in message
        assert "kivy_generation" in message

    def test_no_sdl_staged_is_not_a_failure(self):
        # A project without Kivy stages no SDL at all; nothing to compare.
        check_sdl_generation(generation=2, staged=["libpython3.14.so"])

    def test_family_members_do_not_satisfy_the_core(self):
        with pytest.raises(ContractError):
            check_sdl_generation(generation=2, staged=["libSDL3.so", "libSDL2_ttf.so"])

    def test_library_name(self):
        assert sdl_library_name(2) == "libSDL2.so"
        assert sdl_library_name(3) == "libSDL3.so"
