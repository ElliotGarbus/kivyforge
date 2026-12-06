"""Assemble the ABI-independent Python asset bundle (android/04 §asset bundle).

Layout under ``app/src/main/assets/_python_bundle/``:

- ``stdlib/``        — the runtime's pure-Python stdlib (no ``lib-dynload``,
  no ``__pycache__``, no ``*.gz`` — AGP auto-decompresses ``.gz`` assets,
  loadmodel findings §corrections #5; ``test``/``idlelib``/``turtledemo``
  excluded for size, matching the proven prototype).
- ``site-packages/`` — pure-Python content of the installed wheels (``.so``s
  and the ``.libs/``/``<dist>.libs/`` directories were hoisted into
  ``jniLibs``).
- ``app/``           — the user's ``app_dir`` payload, with the app's own
  ``<name>-<version>.dist-info`` in place of any development ``egg-info``
  (docs/design/dev/package-metadata-proposal.md).
- ``bootstrap/``     — the finder module, Kivy's ``_kivy_bootstrap`` contract
  module, the ``android`` package, and ``ext_manifest.json``.
- ``VERSION``        — content stamp; a changed bundle re-extracts on-device.

``byte_compile``/``strip_source`` (android/01 §build_settings) act on the
assembled tree just before the stamp is taken, so the stamp always describes
what actually ships.

**ABI-independent by construction, and verified so**: the bundle is assembled
from the canonical ABI (first in ``abis``); every other ABI's non-``.so``
site-packages payload must be byte-for-byte identical or the build fails
naming the path and both hashes (version skew is already rejected at lock
time; this catches content skew).
"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from kivyforge.artifacts.verify import sha256_file

# Imported as a module, not by name: ``assemble_bundle`` takes a *parameter*
# called ``byte_compile`` (the compiler argv), so a bare import would shadow.
from kivyforge.bundle import app_metadata as app_metadata_mod
from kivyforge.bundle import pycompile
from kivyforge.bundle.app_metadata import AppMetadata
from kivyforge.bundle.entry_launcher import LAUNCHER_MODULE

from .jnilibs import is_wheel_libs_dir

BUNDLE_DIRNAME = "_python_bundle"

_STDLIB_EXCLUDED_DIRS = {
    "__pycache__",
    "lib-dynload",
    "site-packages",
    "test",
    "idlelib",
    "turtledemo",
}


class BundleError(Exception):
    pass


@dataclass(frozen=True)
class AppPayload:
    """What becomes the bundle's ``app/`` folder, and how to stage it.

    One value serves both the full build (:func:`assemble_bundle`) and
    ``run --watch``, which stages the same folder and sends it to the installed
    app (run-watch-proposal.md §4.3), so the two cannot drift apart.
    """

    #: The user's ``app_dir``.
    src: Path
    entry_point: str = "main"
    #: The launcher for a ``module:function`` entry point, written beside it.
    launcher_source: str | None = None
    service_entry_points: Mapping[str, str] = field(default_factory=dict)
    app_metadata: AppMetadata | None = None

    def stage(self, dest: Path) -> None:
        """Copy the payload to *dest*, which must not exist yet."""
        _copy_app(
            self.src,
            dest,
            entry_point=self.entry_point,
            launcher_source=self.launcher_source,
            service_entry_points=dict(self.service_entry_points),
            app_metadata=self.app_metadata,
        )


def assemble_bundle(
    bundle_dir: Path,
    *,
    stdlib_src: Path,
    site_packages_by_abi: dict[str, Path],
    canonical_abi: str,
    app_src: Path,
    finder_source: str,
    kivy_bootstrap_source: str,
    ext_manifest_json: str,
    selftest_source: str = "",
    android_package_sources: dict[str, str] | None = None,
    entry_point: str = "main",
    launcher_source: str | None = None,
    service_entry_points: dict[str, str] | None = None,
    app_metadata: AppMetadata | None = None,
    byte_compile: tuple[str, ...] | None = None,
    strip_source: bool = False,
) -> str:
    """Assemble the bundle; returns the content stamp written to ``VERSION``.

    The app payload is copied once, after the per-ABI identity check, so it
    and *app_metadata* are shared by every ABI. *entry_point* is the app's
    module; *launcher_source*, for a ``module:function`` entry point, is the
    launcher written beside it (kivyforge/bundle/entry_launcher.py), which
    the activity then runs instead.
    """
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True)

    _copy_stdlib(stdlib_src, bundle_dir / "stdlib")
    canonical_sp = site_packages_by_abi[canonical_abi]
    _copy_pure(canonical_sp, bundle_dir / "site-packages")
    _assert_abi_identity(site_packages_by_abi, canonical_abi)
    AppPayload(
        app_src,
        entry_point=entry_point,
        launcher_source=launcher_source,
        service_entry_points=service_entry_points or {},
        app_metadata=app_metadata,
    ).stage(bundle_dir / "app")

    bootstrap = bundle_dir / "bootstrap"
    bootstrap.mkdir()
    (bootstrap / "_kivyforge_bootstrap.py").write_text(finder_source, encoding="utf-8")
    # Required, not optional: Kivy resolves the Activity by importing this
    # module, so an app built without it would start and then fail the moment
    # Kivy needed the Activity.
    (bootstrap / "_kivy_bootstrap.py").write_text(
        kivy_bootstrap_source, encoding="utf-8"
    )
    if selftest_source:
        (bootstrap / "_kivyforge_selftest.py").write_text(
            selftest_source, encoding="utf-8"
        )
    (bootstrap / "ext_manifest.json").write_text(ext_manifest_json, encoding="utf-8")
    # The android package. bootstrap/ is ahead of the app and site-packages on
    # sys.path, so this copy is the one every import of android gets.
    for rel, source in sorted((android_package_sources or {}).items()):
        path = bootstrap / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    if byte_compile is not None:
        _byte_compile(bundle_dir, compiler=byte_compile, strip_source=strip_source)

    stamp = _content_stamp(bundle_dir)
    (bundle_dir / "VERSION").write_text(stamp, encoding="utf-8")
    return stamp


def _byte_compile(
    bundle_dir: Path, *, compiler: tuple[str, ...], strip_source: bool
) -> None:
    """Compile the bundle's Python payload to ``.pyc`` in place (android/01).

    The mechanics live in :mod:`kivyforge.bundle.pycompile` (shared with the
    desktop backends); this only names the payload areas and translates the
    failure into a ``BundleError`` carrying the Android config key.

    Android compiles **all four** areas, stdlib included — unlike desktop,
    which leaves the stdlib alone. The payload is unpacked to app-private
    storage on first launch, so stripping stdlib source is what keeps the APK
    (and that unpack) small.

    Paths are stripped to be bundle-relative for the same reason ``_copy_pure``
    drops ``direct_url.json``: a ``.pyc`` records the path it was compiled from,
    so the default would both leak local host paths into the shipped APK and
    make the content stamp differ per machine.
    """
    trees = [
        bundle_dir / name for name in ("stdlib", "site-packages", "app", "bootstrap")
    ]
    try:
        pycompile.byte_compile(
            trees,
            compiler=compiler,
            strip_source=strip_source,
            stripdir=bundle_dir,
        )
    except pycompile.PycompileError as exc:
        raise BundleError(
            f"{exc}\n"
            "  Fix it, or set [tool.kivy.android.build_settings].byte_compile "
            "= false."
        ) from exc


def _copy_stdlib(src: Path, dest: Path) -> None:
    def ignore(directory: str, names: list[str]) -> list[str]:
        return [n for n in names if n in _STDLIB_EXCLUDED_DIRS or n.endswith(".gz")]

    shutil.copytree(src, dest, ignore=ignore)


def _copy_pure(src: Path, dest: Path) -> None:
    """Copy an installed site-packages tree minus native payload.

    ``dist-info/direct_url.json`` is dropped entirely: pip writes the install
    source into it (a per-ABI ``file:///`` URL for vendored wheels), which
    both breaks ABI identity by design and would leak local host paths into
    the shipped APK.

    ``bin/`` — pip's console-script launchers — is dropped for the same class
    of reason, and it is worth being explicit because the symptom is
    confusing. Nothing on Android can invoke a console script, and pip
    generates the launchers for the *host*: installing from Windows yields
    Windows ``.exe`` wrappers (``filetype.exe``, ``idna.exe``, …) inside an
    Android APK. They also embed the per-ABI target path, so they differ
    between slices and trip the ABI-identity assertion — which is how this was
    found: ``kivyforge build -p android`` across both ABIs failed with
    "ABI content skew in the pure-Python payload: 'bin/filetype.exe'".
    """

    def ignore(directory: str, names: list[str]) -> list[str]:
        out = [n for n in names if n == "__pycache__" or n.endswith(".so")]
        if Path(directory).name.endswith(".dist-info"):
            out += [n for n in names if n == "direct_url.json"]
        if Path(directory).resolve() == src.resolve():
            # top-level .libs/ and <dist>.libs/ were hoisted into jniLibs
            out += [n for n in names if is_wheel_libs_dir(n)]
            # host-generated console scripts; see the docstring
            out += [n for n in names if n == "bin"]
        return out

    if src.exists():
        shutil.copytree(src, dest, ignore=ignore)
    else:
        dest.mkdir(parents=True)


def _require_module(src: Path, entry_point: str, hint: str) -> None:
    """A dotted entry point must resolve to a module or package in ``app_dir``.

    ``pkg.start`` maps to a nested module; a package entry point is imported
    through its ``__init__.py``. Catching an unresolvable one here beats a black
    screen and an ImportError in logcat.
    """
    rel = "/".join(entry_point.split("."))
    if not (src / f"{rel}.py").is_file() and not (src / rel / "__init__.py").is_file():
        raise BundleError(f"entry point {rel}.py not found in {src.name}/ ({hint}).")


def _copy_app(
    src: Path,
    dest: Path,
    *,
    entry_point: str = "main",
    launcher_source: str | None = None,
    service_entry_points: dict[str, str],
    app_metadata: AppMetadata | None = None,
) -> None:
    if not src.is_dir():
        raise BundleError(
            f"[tool.kivy].app_dir does not exist or is not a directory: {src}"
        )
    _require_module(src, entry_point, "set [tool.kivy].entry_point")
    # A service whose entry point does not exist starts, comes up, and then dies
    # on the import in a separate process — where nothing is watching.
    for name, service_entry in sorted(service_entry_points.items()):
        _require_module(
            src,
            service_entry,
            f"set entry_point for [[tool.kivy.android.services]] {name!r}",
        )

    def ignore(directory: str, names: list[str]) -> list[str]:
        return [n for n in names if n == "__pycache__"]

    shutil.copytree(src, dest, ignore=ignore)
    # The app's own package metadata, in place of any development egg-info.
    app_metadata_mod.install(dest, app_metadata)
    # After the metadata, so top_level.txt does not list kivyforge's module;
    # before byte-compiling, so strip_source treats it like the app's own.
    if launcher_source is not None:
        (dest / f"{LAUNCHER_MODULE}.py").write_text(launcher_source, encoding="utf-8")


def _assert_abi_identity(
    site_packages_by_abi: dict[str, Path], canonical_abi: str
) -> None:
    """Every ABI's non-``.so`` payload must match the canonical ABI's exactly."""
    canonical = _pure_hashes(site_packages_by_abi[canonical_abi])
    for abi, sp in site_packages_by_abi.items():
        if abi == canonical_abi:
            continue
        other = _pure_hashes(sp)
        if other == canonical:
            continue
        for rel in sorted(set(canonical) | set(other)):
            a, b = canonical.get(rel), other.get(rel)
            if a != b:
                raise BundleError(
                    f"ABI content skew in the pure-Python payload: {rel!r} is "
                    f"{'missing' if a is None else a[:12] + '…'} for "
                    f"{canonical_abi} but "
                    f"{'missing' if b is None else b[:12] + '…'} for {abi}.\n"
                    f"  An ABI slice shipping different Python source/data at "
                    f"the same version cannot back a single shared bundle "
                    f"(android/04 §asset bundle)."
                )
        raise BundleError(  # pragma: no cover - loop above always raises
            f"ABI content skew between {canonical_abi} and {abi}"
        )


def _pure_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.exists():
        return out
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        parts = rel.parts
        # Mirrors _copy_pure's exclusions: anything not shipped must not be
        # compared either, or the assertion fails on files the bundle drops.
        if "__pycache__" in parts or parts[0] == "bin" or is_wheel_libs_dir(parts[0]):
            continue
        if path.suffix == ".so":
            continue
        # dist-info RECORD/WHEEL are per-ABI BY DESIGN (they list the wheel's
        # own files/tags, which include the ABI-specific .so names), so they
        # are exempt from the identity assertion; the canonical ABI's copies
        # ship in the bundle. Everything else in dist-info stays checked.
        if (
            len(parts) >= 2
            and parts[-2].endswith(".dist-info")
            and parts[-1] in ("RECORD", "WHEEL", "direct_url.json")
        ):
            continue
        out[rel.as_posix()] = sha256_file(path)
    return out


def _content_stamp(bundle_dir: Path) -> str:
    """A deterministic stamp over every (relpath, sha256) pair in the bundle."""
    digest = hashlib.sha256()
    for path in sorted(bundle_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(bundle_dir).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(sha256_file(path).encode("ascii"))
    return digest.hexdigest()[:16]
