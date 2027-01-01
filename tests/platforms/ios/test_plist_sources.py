"""Phase 5 — Info.plist, entitlements, privacy, main.m/main_config.h."""

from __future__ import annotations

import plistlib

import pytest

from kivyforge.config import load_config_from_text
from kivyforge.config.model import ResolvedVersion
from kivyforge.config.version import with_version
from kivyforge.platforms.ios.entitlements import write_entitlements
from kivyforge.platforms.ios.plist import build_info_plist, write_info_plist
from kivyforge.platforms.ios.privacy import STUB_MANIFEST, write_privacy_manifest
from kivyforge.platforms.ios.sources import (
    NativeModule,
    render_main_config_h,
    render_native_modules_h,
    write_sources,
)


class TestInfoPlist:
    def test_managed_keys(self, config):
        plist = build_info_plist(config)
        assert "UILaunchStoryboardName" not in plist
        assert "UIRequiresFullScreen" not in plist
        assert plist["CFBundleName"] == "touchtracer"
        assert plist["CFBundleDisplayName"] == "Touch Tracer"
        assert plist["CFBundleIdentifier"] == "org.kivy.touchtracer"
        assert plist["CFBundleShortVersionString"] == "1.2.3"
        assert plist["CFBundleVersion"] == "7"
        assert plist["MinimumOSVersion"] == "16.0"

    def test_short_version_is_the_resolved_one_as_given(self, config):
        built = with_version(config, ResolvedVersion("1.2.4.dev1+gabc", "backend"))
        assert (
            build_info_plist(built)["CFBundleShortVersionString"] == "1.2.4.dev1+gabc"
        )

    def test_sdl3_scene_manifest_always_present(self, config):
        plist = build_info_plist(config)
        manifest = plist["UIApplicationSceneManifest"]
        assert manifest["UIApplicationSupportsMultipleScenes"] is False
        configs = manifest["UISceneConfigurations"][
            "UIWindowSceneSessionRoleApplication"
        ]
        assert len(configs) == 1
        assert configs[0]["UISceneConfigurationName"] == "SDLSceneConfiguration"
        assert configs[0]["UISceneDelegateClassName"] == "SDLUIKitSceneDelegate"

    @pytest.mark.parametrize(
        "key,value",
        [
            ("LSRequiresIPhoneOS", "false"),
            ("CFBundlePackageType", '"BNDL"'),
            ("CFBundleInfoDictionaryVersion", '"7.0"'),
        ],
    )
    def test_managed_keys_rejected_in_info_plist(self, key, value):
        from kivyforge.config.errors import ConfigError

        with pytest.raises(ConfigError, match=key):
            load_config_from_text(
                "[project]\nname='a'\nversion='1'\n[tool.kivy]\napp_dir='src'\n"
                "[tool.kivy.ios]\nschema_version=1\nbundle_id='o.x.a'\n"
                "[tool.kivy.ios.python]\nversion='3.15.0'\n"
                f"[tool.kivy.ios.info_plist]\n{key} = {value}"
            )

    def test_indirect_input_events_overridable(self, make_config):
        cfg = make_config(
            "\n[tool.kivy.ios.info_plist]\n"
            "UIApplicationSupportsIndirectInputEvents = false"
        )
        plist = build_info_plist(cfg)
        assert plist["UIApplicationSupportsIndirectInputEvents"] is False

    def test_launch_storyboard_user_override_wins(self, make_config):
        cfg = make_config(
            '\n[tool.kivy.ios.splash]\nbackground = "#ffffff"\n'
            '\n[tool.kivy.ios.info_plist]\nUILaunchStoryboardName = "Custom"'
        )
        plist = build_info_plist(cfg)
        assert plist["UILaunchStoryboardName"] == "Custom"

    def test_orientation_iphone_respects_config(self, config):
        plist = build_info_plist(config)
        assert plist["UISupportedInterfaceOrientations"] == [
            "UIInterfaceOrientationPortrait",
            "UIInterfaceOrientationLandscapeLeft",
        ]

    def test_orientation_ipad_always_all_four(self, config):
        plist = build_info_plist(config)
        assert plist["UISupportedInterfaceOrientations~ipad"] == [
            "UIInterfaceOrientationPortrait",
            "UIInterfaceOrientationPortraitUpsideDown",
            "UIInterfaceOrientationLandscapeLeft",
            "UIInterfaceOrientationLandscapeRight",
        ]

    def test_launch_storyboard_when_splash_configured(self, make_config):
        cfg = make_config('\n[tool.kivy.ios.splash]\nbackground = "#ffffff"')
        plist = build_info_plist(cfg)
        assert plist["UILaunchStoryboardName"] == "LaunchScreen"

    def test_status_bar_left_alone_by_default(self, config):
        assert "UIStatusBarHidden" not in build_info_plist(config)

    def test_fullscreen_hides_the_status_bar_at_launch(self, make_config):
        cfg = make_config(ios="fullscreen = true")
        assert build_info_plist(cfg)["UIStatusBarHidden"] is True

    def test_user_status_bar_key_wins_over_fullscreen(self, make_config):
        cfg = make_config(
            "\n[tool.kivy.ios.info_plist]\nUIStatusBarHidden = false",
            ios="fullscreen = true",
        )
        assert build_info_plist(cfg)["UIStatusBarHidden"] is False

    def test_info_plist_merge_user_keys(self, make_config):
        cfg = make_config(
            '\n[tool.kivy.ios.info_plist]\nNSCameraUsageDescription = "scan QR"'
        )
        plist = build_info_plist(cfg)
        assert plist["NSCameraUsageDescription"] == "scan QR"

    def test_write_roundtrip(self, config, tmp_path):
        path = write_info_plist(config, tmp_path / "App-Info.plist")
        with open(path, "rb") as f:
            data = plistlib.load(f)
        assert data["CFBundleIdentifier"] == "org.kivy.touchtracer"


class TestEntitlements:
    def test_none_when_absent(self, config, tmp_path):
        assert write_entitlements(config, tmp_path / "x.entitlements") is None

    def test_written_when_present(self, make_config, tmp_path):
        cfg = make_config(
            '\n[tool.kivy.ios.entitlements]\n"aps-environment" = "development"'
        )
        path = write_entitlements(cfg, tmp_path / "x.entitlements")
        assert path is not None
        with open(path, "rb") as f:
            data = plistlib.load(f)
        assert data["aps-environment"] == "development"

    def test_stale_file_removed_when_config_dropped(self, config, tmp_path):
        # A prior build wrote an entitlements file; the config table is now gone,
        # so the stale file must be deleted (not left referenced in the bundle).
        path = tmp_path / "x.entitlements"
        path.write_bytes(b"<plist/>")
        assert write_entitlements(config, path) is None
        assert not path.exists()


class TestPrivacy:
    def test_stub_written(self, config, tmp_path):
        path = write_privacy_manifest(config, tmp_path / "PrivacyInfo.xcprivacy")
        with open(path, "rb") as f:
            data = plistlib.load(f)
        assert data == STUB_MANIFEST

    def test_copies_user_source(self, make_config, tmp_path):
        src = tmp_path / "custom.xcprivacy"
        with open(src, "wb") as f:
            plistlib.dump({"NSPrivacyTracking": True}, f)
        cfg = make_config(
            '\n[tool.kivy.ios.privacy_manifest]\nsource = "custom.xcprivacy"'
        )
        path = write_privacy_manifest(
            cfg, tmp_path / "PrivacyInfo.xcprivacy", project_root=tmp_path
        )
        with open(path, "rb") as f:
            data = plistlib.load(f)
        assert data["NSPrivacyTracking"] is True


class TestMainConfigHeader:
    def test_defines(self, config):
        header = render_main_config_h(config)
        assert '#define APP_DIR            "app"' in header
        assert '#define ENTRY_POINT        "main"' in header
        assert '#define PYTHON_MAJOR_MINOR "3.15"' in header

    def test_entry_point_dotted(self):
        cfg = load_config_from_text(
            "[project]\nname='a'\nversion='1'\n[tool.kivy]\napp_dir='src'\n"
            "entry_point='pkg.start'\n[tool.kivy.ios]\nschema_version=1\n"
            "bundle_id='o.x.a'\n[tool.kivy.ios.python]\nversion='3.14.1'"
        )
        header = render_main_config_h(cfg)
        assert 'ENTRY_POINT        "pkg.start"' in header
        assert 'PYTHON_MAJOR_MINOR "3.14"' in header

    @pytest.mark.parametrize(
        "line, value",
        [("", "0"), ("fullscreen = false", "0"), ("fullscreen = true", "1")],
    )
    def test_fullscreen(self, make_config, line, value):
        header = render_main_config_h(make_config(ios=line))
        assert f"#define FULLSCREEN         {value}\n" in header

    def test_fullscreen_reaches_kivy_before_python_starts(self, config, tmp_path):
        """Kivy reads IOS_IS_WINDOWED when it creates the window, and what it
        does when the variable is missing depends on the Kivy version, so the
        bootstrap must always set it."""
        main_m, _ = write_sources(config, tmp_path)
        assert "FULLSCREEN);" in main_m.read_text()
        bootstrap = (tmp_path / "kivyforge_bootstrap.m").read_text()
        # Both kivyforge_main variants (SDL and no-SDL) store it.
        assert bootstrap.count("_g_args.fullscreen     = fullscreen;") == 2
        line = 'setenv("IOS_IS_WINDOWED", _g_args.fullscreen ? "False" : "True", 1);'
        assert bootstrap.index(line) < bootstrap.index(
            "Py_InitializeFromConfig(&config)"
        )


class TestNativeModulesHeader:
    """§7.7 inittab seam — packages may implement a Python module natively."""

    def test_empty_table_is_the_normal_case(self):
        header = render_native_modules_h()
        assert "{NULL, NULL}" in header
        # No entries and no extern declarations when nothing was contributed.
        assert "extern PyObject *" not in header
        assert header.count("{") == header.count("}")

    def test_entries_and_externs(self):
        header = render_native_modules_h(
            [
                NativeModule("web_views", "PyInit_WebViews"),
                NativeModule("py_core_location", "PyInit_PyCoreLocation"),
            ]
        )
        assert "extern PyObject *PyInit_WebViews(void);" in header
        assert '{"web_views", PyInit_WebViews},' in header
        assert '{"py_core_location", PyInit_PyCoreLocation},' in header
        # Terminator always last so the bootstrap loop stops.
        assert header.index('{"py_core_location"') < header.index("{NULL, NULL}")

    def test_python_name_need_not_match_init_symbol(self):
        # PyWebViews the package, WebViews the Swift type, web_views the module.
        header = render_native_modules_h([NativeModule("web_views", "PyInit_WebViews")])
        assert '{"web_views", PyInit_WebViews}' in header

    def test_write_sources_emits_the_header(self, config, tmp_path):
        write_sources(config, tmp_path)
        emitted = (tmp_path / "kivyforge_native_modules.h").read_text()
        assert "KIVYFORGE_NATIVE_MODULES_H" in emitted
        # The bootstrap includes it unconditionally, so it must always exist.
        bootstrap = (tmp_path / "kivyforge_bootstrap.m").read_text()
        assert '#include "kivyforge_native_modules.h"' in bootstrap

    def test_registration_precedes_interpreter_init(self, config, tmp_path):
        write_sources(config, tmp_path)
        bootstrap = (tmp_path / "kivyforge_bootstrap.m").read_text()
        # PyImport_AppendInittab is only honoured before Py_InitializeFromConfig.
        assert bootstrap.index("kivyforge_register_native_modules()") < bootstrap.index(
            "Py_InitializeFromConfig(&config)"
        )

    def test_entry_point_is_run_as_main(self, config, tmp_path):
        """Pins the iOS half of the entry_point contract (common/01 §
        entry_point). iOS now runs entry_point as `__main__` via
        `runpy.run_module`, matching Linux/macOS/Windows/Android (see each
        platform's own `test_runs_entry_as_main` /
        `test_the_launcher_never_names_a_source_file` /
        `test_entry_point_is_run_as_main` on Android) — unifying what used to
        be a real, documented cross-platform split (roadmap.md,
        2026-09-21/22; credit to PR #1 (kengoon) for catching this for iOS
        first). This is the exact shape of silent-behavior-drift bug this
        repo has been bitten by before: a future change to
        kivyforge_bootstrap.m must change this assertion deliberately, in the
        same commit as the entry_point docs, not as an unnoticed side effect.
        """
        write_sources(config, tmp_path)
        bootstrap = (tmp_path / "kivyforge_bootstrap.m").read_text()
        assert (
            'PyObject_CallMethod(runpy, "run_module", "sOsO",\n'
            '                               name, Py_None, "__main__", Py_True)'
            in bootstrap
        )
        assert "PyImport_ImportModule(_g_args.entry_module)" not in bootstrap

    def test_requires_sdl_flag_fails_the_build_when_headers_are_missing(
        self, config, tmp_path
    ):
        """KIVYFORGE_REQUIRES_SDL=1 (set by buildsettings.py when SDL3.xcframework
        is staged — see tests/platforms/ios/test_buildsettings.py) must gate a
        compile-time #error here, not merely a runtime fallback. Credit: PR #1
        (kengoon). Pinned so a future edit can't silently drop the guard while
        leaving the macro plumbed through on the Python side.
        """
        write_sources(config, tmp_path)
        bootstrap = (tmp_path / "kivyforge_bootstrap.m").read_text()
        assert (
            "#if defined(KIVYFORGE_REQUIRES_SDL) && "
            "!__has_include(<SDL3/SDL_main.h>)" in bootstrap
        )
        assert "#error" in bootstrap
