"""GLib/GStreamer libraries an AppImage must take from the host (issue #246)."""

from __future__ import annotations

import pytest

from kivyforge.platforms.linux.host_libs import (
    bundled_host_libraries,
    host_library_message,
    host_library_summary,
)

_ELF = b"\x7fELF\x02\x01\x01" + b"\x00" * 57


def _elf(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_ELF)
    return path


class TestBundledHostLibraries:
    @pytest.mark.parametrize(
        "name",
        [
            "libglib-2.0.so.0",
            "libgio-2.0.so.0.8000.0",
            "libgobject-2.0.so.0",
            "libgmodule-2.0.so.0",
            "libgthread-2.0.so.0",
            "libgstreamer-1.0.so.0",
            "libgstvideo-1.0.so.0",
            # auditwheel hashes the part before the first dot.
            "libglib-2-1a2b3c4d.0.so.0",
            "libgobject-2-deadbeef.0.so.0.7400.6",
            "libgstreamer-1-0a1b2c3d.0.so.0",
        ],
    )
    def test_flags_glib_and_gstreamer(self, tmp_path, name):
        _elf(tmp_path / "usr" / "lib" / "somepkg.libs" / name)
        assert bundled_host_libraries(tmp_path) == [f"usr/lib/somepkg.libs/{name}"]

    @pytest.mark.parametrize(
        "name",
        [
            "libssl.so.3",
            "libpython3.14.so.1.0",
            "libSDL3.so.0",
            "libglibmm-2.68.so.1",  # the C++ binding, not GLib itself
            "libgif.so.7",
            "libgiomm-2.68.so.1",
        ],
    )
    def test_leaves_other_libraries_alone(self, tmp_path, name):
        _elf(tmp_path / "usr" / "lib" / name)
        assert bundled_host_libraries(tmp_path) == []

    def test_non_elf_with_a_matching_name_is_not_flagged(self, tmp_path):
        """A Python module or a text file that shares the prefix is not a library."""
        target = tmp_path / "usr" / "lib" / "gi" / "libglib-2.0.py"
        target.parent.mkdir(parents=True)
        target.write_text("# not a library\n")
        assert bundled_host_libraries(tmp_path) == []

    @pytest.mark.requires_symlinks
    def test_a_symlink_reports_its_target_once(self, tmp_path):
        real = _elf(tmp_path / "usr" / "lib" / "libglib-2.0.so.0.8000.0")
        (tmp_path / "usr" / "lib" / "libglib-2.0.so.0").symlink_to(real.name)
        assert bundled_host_libraries(tmp_path) == ["usr/lib/libglib-2.0.so.0.8000.0"]

    def test_results_are_sorted_and_cover_the_whole_tree(self, tmp_path):
        _elf(tmp_path / "usr" / "lib" / "b.libs" / "libgstapp-1.0.so.0")
        _elf(tmp_path / "usr" / "bin" / "libgio-2.0.so.0")
        _elf(tmp_path / "usr" / "app" / "libgobject-2.0.so.0")
        assert bundled_host_libraries(tmp_path) == [
            "usr/app/libgobject-2.0.so.0",
            "usr/bin/libgio-2.0.so.0",
            "usr/lib/b.libs/libgstapp-1.0.so.0",
        ]


def test_message_lists_every_library_and_a_fix():
    msg = host_library_message(["usr/lib/a.libs/libglib-2.0.so.0", "usr/lib/libgst.so"])
    assert "usr/lib/a.libs/libglib-2.0.so.0" in msg
    assert "usr/lib/libgst.so" in msg
    assert "Fix:" in msg
    # The source can be a wheel, a native binary or the app, not only a wheel.
    assert "usr/bin" in msg and "usr/app" in msg


def test_summary_counts_and_has_no_trailing_colon():
    one = host_library_summary(["usr/bin/libglib-2.0.so.0"])
    two = host_library_summary(["a", "b"])
    assert one.endswith("1 GLib/GStreamer library that must come from the host")
    assert "2 GLib/GStreamer libraries" in two
    assert not one.endswith(":")
