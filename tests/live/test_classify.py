"""Which saved changes are sent and which need a build (run-watch-proposal.md §4.2)."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from kivyforge.live.classify import (
    APP,
    BUILD,
    WatchInputs,
    classify,
    config_paths,
    syntax_errors,
    watch_inputs,
)


@dataclass(frozen=True)
class _Icons:
    source: str | None = None
    background: str = "#FFFFFF"


@dataclass(frozen=True)
class _Overlay:
    package: str = "org.example.app"
    icons: _Icons = field(default_factory=_Icons)
    jars: tuple[str, ...] = ()
    gradle_properties: dict[str, object] = field(default_factory=dict)
    include: str = ""


def _project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n")
    (tmp_path / "art").mkdir()
    (tmp_path / "art" / "icon.png").write_bytes(b"png")
    (tmp_path / "libs").mkdir()
    (tmp_path / "libs" / "x.jar").write_bytes(b"jar")
    return tmp_path


def test_config_paths_finds_every_existing_path_the_overlay_names(tmp_path):
    root = _project(tmp_path)
    overlay = _Overlay(
        icons=_Icons(source="art/icon.png"),
        jars=("libs/x.jar", "https://example.org/y.jar", "libs/missing.jar"),
        gradle_properties={"org.gradle.jvmargs": "-Xmx2g"},
    )
    assert config_paths(overlay, root) == [root / "art/icon.png", root / "libs/x.jar"]


def test_watch_inputs_never_treats_the_app_folder_as_a_build_input(tmp_path):
    root = _project(tmp_path)
    # "." and "src" both name folders holding the app: every edit would build.
    overlay = _Overlay(icons=_Icons(source="art/icon.png"), include=".")
    inputs = watch_inputs(
        root, app_dir="src", overlay=overlay, lock_name="pylock.android.toml"
    )
    resolved = root.resolve()
    assert inputs.app_dir == resolved / "src"
    assert inputs.build_paths == (
        resolved / "art" / "icon.png",
        resolved / "pylock.android.toml",
        resolved / "pyproject.toml",
    )
    inputs = watch_inputs(
        root, app_dir="src", overlay=_Overlay(include="src"), lock_name="l.toml"
    )
    assert resolved / "src" not in inputs.build_paths


def _inputs(root: Path) -> WatchInputs:
    return WatchInputs(
        app_dir=root / "src",
        build_paths=(root / "pyproject.toml", root / "src" / "included"),
    )


def test_app_change_is_sent(tmp_path):
    inputs = _inputs(tmp_path)
    main = tmp_path / "src" / "main.py"
    assert classify({main}, inputs) == (APP, [main])


def test_build_input_wins_over_app_files(tmp_path):
    inputs = _inputs(tmp_path)
    main = tmp_path / "src" / "main.py"
    pyproject = tmp_path / "pyproject.toml"
    included = tmp_path / "src" / "included" / "data.bin"
    assert classify({main, pyproject}, inputs) == (BUILD, [pyproject])
    # Inside app_dir, but an include_files source: the build places it.
    assert classify({included}, inputs) == (BUILD, [included])


def test_anything_else_is_ignored(tmp_path):
    assert classify({tmp_path / "README.md"}, _inputs(tmp_path)) == (None, [])


def _host() -> tuple[int, int]:
    return sys.version_info[0], sys.version_info[1]


def test_syntax_errors_name_file_and_line(tmp_path):
    good = tmp_path / "good.py"
    bad = tmp_path / "pkg" / "bad.py"
    bad.parent.mkdir()
    good.write_text("x = 1\n")
    bad.write_text("x = 1\ndef broken(:\n")
    kv = tmp_path / "main.kv"
    kv.write_text("not python at all (\n")

    errors = syntax_errors([good, bad, kv], base=tmp_path, target_python=_host())

    assert len(errors) == 1
    assert errors[0].startswith("pkg/bad.py:2: ")


def test_syntax_check_is_skipped_when_the_host_python_is_older(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("def broken(:\n")
    newer = (sys.version_info[0], sys.version_info[1] + 1)
    assert syntax_errors([bad], base=tmp_path, target_python=newer) == []
    assert syntax_errors([bad], base=tmp_path, target_python=None) == []
