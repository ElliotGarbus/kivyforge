"""Assemble the Linux AppDir (linux-spec).

Orchestrates the stages: pick the assembly arch from the lock (+ ``--arch``),
stage the runtime + wheels, copy the app sources, render the icons + ``AppRun``
launcher + ``.desktop`` entry. Produces the layout documented in linux-spec:

    build/linux/<Name>.AppDir/
    ├── AppRun
    ├── <app_id>.desktop
    ├── <app_id>.png
    └── usr/{app, lib, python, share/icons/hicolor/...}
"""

from __future__ import annotations

import shutil
from pathlib import Path

import click

from kivyforge.artifacts.cache import ArtifactCache
from kivyforge.build_outcome import discard_note
from kivyforge.bundle import app_metadata, entry_launcher
from kivyforge.bundle.hostpython import pinned_compiler
from kivyforge.bundle.pycompile import (
    Candidate,
    PycompileError,
    byte_compile,
    compile_stdlib,
    no_interpreter,
    select_compiler,
)
from kivyforge.bundle.workdir import make_work_dir, swap_in
from kivyforge.config.model import Config
from kivyforge.host import host_runs_natively
from kivyforge.lock.host_python import HostPython
from kivyforge.report import diagnostics
from kivyforge.report.failures import reclassify

from . import AppDirError
from .desktop import validate_desktop_file, write_desktop_entry
from .host_libs import (
    bundled_host_libraries,
    host_library_message,
    host_library_summary,
)
from .icons import stage_icons
from .launcher import build_apprun
from .lock import LinuxLockfile
from .native_stage import stage_native_binaries
from .runtime_stage import stage_runtime
from .wheels_stage import stage_wheels

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")


def resolve_assembly_arch(locked: tuple[str, ...], arch: str | None) -> str:
    """The single arch to assemble for an ``--arch`` request.

    Linux ships one arch per AppImage, so this always resolves to exactly one.
    ``None`` -> the lock's first arch. An explicit arch not covered by the lock
    is an error.
    """
    if not locked:
        raise AppDirError("the lock covers no architectures; re-run `kivyforge lock`.")
    if arch is None:
        return locked[0]
    if arch not in locked:
        raise AppDirError(
            f"--arch {arch} is not in the lock (covers {', '.join(locked)}).\n"
            f"  Add {arch!r} to [tool.kivy.linux].archs and re-lock, or pick a "
            "locked arch."
        )
    return arch


def _setting_applies(value: bool | str, *, release: bool) -> bool:
    """A ``build_settings`` tri-state resolved for the build being produced."""
    if isinstance(value, bool):
        return value
    return release  # DESKTOP_RELEASE_ONLY


def _resolve_byte_compile(
    config: Config,
    *,
    staged_interpreter: Path,
    target_arch: str,
    python_version: str,
    release: bool,
    host_python: tuple[HostPython, ...] | None = None,
    no_cache: bool = False,
    echo=click.echo,
    note=discard_note,
) -> tuple[tuple[str, ...] | None, bool]:
    """Decide whether to byte-compile, and with which interpreter.

    Returns ``(compiler_argv_or_None, strip_source)``; ``None`` means do not
    byte-compile. ``byte_compile = true`` is read as "I insist", so a missing
    interpreter is an error; the default ``"release"`` degrades to shipping
    source with a warning rather than breaking a build the user never
    configured.

    A target arch this host runs compiles with its own staged runtime. One it
    can't (``aarch64`` built on x86_64) compiles with the host CPython the lock
    pins for this machine (*host_python*), never another.
    """
    settings = config.linux_required.build_settings
    if not _setting_applies(settings.byte_compile, release=release):
        return None, False
    native = host_runs_natively(target_arch)
    if not native:
        compiler = pinned_compiler(
            host_python,
            platform="linux",
            python_version=python_version,
            byte_compile=settings.byte_compile,
            table="tool.kivy.linux.build_settings",
            what="",
            error=AppDirError,
            echo=echo,
            note=note,
            no_cache=no_cache,
        )
        if compiler is None:
            return None, False
        return compiler, _setting_applies(settings.strip_source, release=release)
    searched: list[Candidate] = []
    compiler = select_compiler(
        staged_interpreter=staged_interpreter,
        native=native,
        python_version=python_version,
        searched=searched,
    )
    if compiler is None:
        table = "tool.kivy.linux.build_settings"
        missing = no_interpreter(python_version, table=table, searched=searched)
        if settings.byte_compile is True:
            raise AppDirError(missing.required(table), **missing.classification)
        echo(f"[stage] not byte-compiling: {missing.headline}.\n{missing.detail()}")
        note(
            diagnostics.BYTECOMPILE_NO_INTERP,
            f"not byte-compiling: {missing.headline}.",
        )
        return None, False
    strip = _setting_applies(settings.strip_source, release=release)
    return compiler, strip


def build_appdir(
    config: Config,
    lock: LinuxLockfile,
    project_root: Path,
    *,
    arch: str | None = None,
    staging_dir: Path | None = None,
    no_cache: bool = False,
    cache: ArtifactCache | None = None,
    release: bool = False,
    echo=click.echo,
    note=discard_note,
) -> Path:
    """Build the AppDir tree and return its path."""
    target_arch = resolve_assembly_arch(lock.archs, arch)
    cache = cache or ArtifactCache()
    staging_dir = staging_dir or (project_root / "build" / "linux")
    appdir = staging_dir / f"{config.display_name}.AppDir"

    # Assemble into a temp tree and swap it in only on success, so a failure
    # mid-assembly (e.g. a transient runtime/wheel fetch error) leaves the
    # previous, working AppDir untouched instead of a half-written one;
    # swap_in keeps the same promise if the swap itself is refused.
    staging_dir.mkdir(parents=True, exist_ok=True)
    work = make_work_dir(staging_dir, prefix=f".{appdir.name}.tmp-")
    try:
        (work / "usr").mkdir(parents=True)

        echo(
            f"Staging CPython {lock.python_runtime.version} runtime ({target_arch}) ..."
        )
        stage_runtime(
            lock.python_runtime,
            target_arch,
            work / "usr" / "python",
            project_root=project_root,
            cache=cache,
            no_cache=no_cache,
        )

        echo(f"Installing {len(lock.packages)} locked packages ...")
        stage_wheels(
            lock.packages,
            target_arch,
            work / "usr" / "lib",
            project_root=project_root,
            cache=cache,
            no_cache=no_cache,
        )

        if lock.native_binaries:
            echo(f"Staging {len(lock.native_binaries)} native binaries ...")
            stage_native_binaries(
                lock,
                work / "usr",
                project_root=project_root,
                cache=cache,
                no_cache=no_cache,
            )

        _copy_app_sources(config, project_root, work / "usr" / "app")

        # After every staging step that can carry native code (runtime, wheels,
        # native binaries, the app's own files). A warning, not a failure: the
        # wheel that brought the library may need it, and an app that plays no
        # video may never notice.
        host_only = bundled_host_libraries(work)
        if host_only:
            echo(f"[stage] warning: {host_library_message(host_only)}")
            note(
                diagnostics.LINUX_HOST_LIBRARY_BUNDLED,
                host_library_summary(host_only),
                {"libraries": ", ".join(host_only)},
            )

        compiler, strip_source = _resolve_byte_compile(
            config,
            staged_interpreter=work / "usr" / "python" / "bin" / "python3",
            target_arch=target_arch,
            python_version=lock.python_runtime.version,
            release=release,
            host_python=lock.host_python,
            no_cache=no_cache,
            echo=echo,
            note=note,
        )
        if compiler is not None:
            with_what = " ".join(compiler) if compiler else "this interpreter"
            echo(
                f"[stage] byte-compiling the Python payload with {with_what}"
                + (" (.pyc only)" if strip_source else "")
            )
            try:
                byte_compile(
                    [work / "usr" / "app", work / "usr" / "lib"],
                    compiler=compiler,
                    strip_source=strip_source,
                    stripdir=work,
                )
                compile_stdlib(
                    work / "usr" / "python",
                    compiler=compiler,
                    stripdir=work,
                    echo=echo,
                )
            except PycompileError as exc:
                raise AppDirError(
                    f"{exc}\n  Fix it, or set "
                    "[tool.kivy.linux.build_settings].byte_compile = false.",
                    **reclassify(exc),
                ) from exc

        stage_icons(config, project_root, work)

        build_apprun(
            work / "AppRun",
            entry_point=entry_launcher.main_module(config.kivy),
            app_id=config.linux_required.app_id,
            has_native_binaries=bool(lock.native_binaries),
        )
        desktop_path = work / f"{config.linux_required.app_id}.desktop"
        write_desktop_entry(config, desktop_path)
        validate_desktop_file(desktop_path)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise

    swap_in(work, appdir)
    return appdir


def _copy_app_sources(config: Config, project_root: Path, dest: Path) -> None:
    src = (project_root / config.kivy.app_dir).resolve()
    if not src.is_dir():
        raise AppDirError(
            f"[tool.kivy].app_dir points to {config.kivy.app_dir!r}, which is not "
            f"a directory under {project_root}."
        )
    # A dotted entry_point (e.g. "pkg.start") maps to a nested source file
    # (src/pkg/start.py), matching the shared app_dir/entry_point layout.
    missing = entry_launcher.missing_entry_module(src, config.kivy)
    if missing is not None:
        raise AppDirError(
            entry_launcher.missing_entry_message(
                config.kivy.app_dir, config.kivy, missing
            )
        )
    shutil.copytree(src, dest, ignore=_IGNORE)
    # The app's own package metadata, in place of any development egg-info.
    app_metadata.install(dest, app_metadata.for_build(config))
    # After the metadata, so top_level.txt does not list kivyforge's module.
    entry_launcher.write_launcher(dest, config.kivy)
