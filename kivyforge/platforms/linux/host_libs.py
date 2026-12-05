"""Libraries an AppImage must take from the host, never bundle (issue #246).

Kivy 3's ``gstplayer`` video provider loads the host's GStreamer, and that
GStreamer loads the host's GLib. A GLib, GIO, GObject or GStreamer library in
the AppDir (most likely brought by some wheel) sits ahead of the host's on the
library path, so the process ends up with two copies of GLib and video breaks
at run time. Nothing in kivyforge's own staging bundles them; this is the
check that a wheel did not either.
"""

from __future__ import annotations

import re
from pathlib import Path

from .elftools import is_elf

# Matched against the file name. Both spellings occur: the soname as built
# (``libglib-2.0.so.0``) and auditwheel's rename, which hashes the part before
# the first dot (``libglib-2-1a2b3c4d.0.so.0``). gthread is part of GLib too.
_HOST_ONLY = re.compile(
    r"^lib(?:glib|gio|gobject|gmodule|gthread)-2[.-]"  # GLib
    r"|^libgst"  # GStreamer
)


def bundled_host_libraries(appdir: Path) -> list[str]:
    """Posix paths under *appdir* of ELF files that must come from the host.

    Symlinks are skipped (their target is reported instead), as are non-ELF
    files, so a Python module that merely shares a prefix is never flagged.
    """
    found: list[str] = []
    for path in sorted(appdir.rglob("lib*")):
        if _HOST_ONLY.match(path.name) and is_elf(path):
            found.append(path.relative_to(appdir).as_posix())
    return found


def host_library_message(libraries: list[str]) -> str:
    """The warning for :func:`bundled_host_libraries`'s result."""
    listed = "\n".join(f"    {lib}" for lib in libraries)
    return (
        "the AppDir bundles GLib/GStreamer libraries that must come from the "
        f"host:\n{listed}\n"
        "  The host's GStreamer loads the host's GLib; a second copy in the "
        "bundle clashes with it, so video playback can fail at run time.\n"
        "  Fix: the path names the wheel that brought it in; use a build of "
        "that package without it, or drop the dependency if the app does not "
        "need it."
    )
