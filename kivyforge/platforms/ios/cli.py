"""iOS build/run/package/open/status logic (specs 05/06).

Extracted from the shared ``cli`` verbs so all iOS-specific behavior lives behind
the iOS backend, symmetric with ``platforms/macos/cli.py`` and
``platforms/linux/cli.py``. The verb modules stay thin dispatchers.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
from collections.abc import Callable
from pathlib import Path

import click

from kivyforge.artifacts import include_files
from kivyforge.artifacts.collect import CollectError, collect_artifacts
from kivyforge.artifacts.download import DownloadError
from kivyforge.artifacts.verify import HashMismatch
from kivyforge.artifacts.wheels import BuildSlice, WheelSelectionError
from kivyforge.build_outcome import (
    ArtifactKind,
    BuildEvents,
    BuildOutcome,
    OutcomeBuilder,
)
from kivyforge.bundle.workdir import copy_in
from kivyforge.cli._common import (
    ECHO_EVENTS,
    LOCKFILE_NAME,
    PROGRESS_ONLY_EVENTS,
    ToolchainError,
    lockfile_path,
)
from kivyforge.config import ConfigError, load_config
from kivyforge.config.icons import IconSourceError
from kivyforge.config.model import VALID_SIMULATOR_ARCHS, Config, ResolvedVersion
from kivyforge.config.version import with_version
from kivyforge.lock import LockError, is_in_sync
from kivyforge.report import diagnostics, failures
from kivyforge.status import BuildArtifact, LockState, LockStatus, StatusReport

from .entitlements import preflight_profile
from .includes import verify_app, verify_ipa
from .legacy_module import find_legacy_ios_imports
from .lock import KivyUnsupported, check_kivy_supported, load
from .materialize import materialize_project
from .staging import StagingError, create_staging
from .xcode import (
    CommandError,
    Device,
    SigningError,
    SimulatorDevice,
    XcodeBuild,
    archive_command,
    build_command,
    default_simulator_arch,
    devicectl_install,
    devicectl_launch,
    devicectl_list,
    export_command,
    export_options_plist,
    open_command,
    preflight_signing,
    product_app_path,
    resolve_device_destination,
    resolve_simulator_destination,
    run_command,
    run_foreground,
    show_simulator,
    show_simulator_command,
    simctl_install,
    simctl_launch,
    simctl_list,
)
from .xcode.commands import SIGNING_IDENTITY_ENV, resolve_signing_identity

# ---- build --------------------------------------------------------------- #


def ios_build(
    project_root: Path,
    *,
    version: ResolvedVersion | None = None,
    target: str | None,
    arch: str | None,
    no_verify_lock: bool,
    no_cache: bool,
    team_id: str | None,
    signing_identity: str | None,
    export_method: str,
    events: BuildEvents = ECHO_EVENTS,
) -> BuildOutcome:
    """Download artifacts, generate the Xcode project, and optionally build it."""
    outcome = OutcomeBuilder(events.on_artifact)
    # Signing pre-flight runs before any artifact work so --device/--release
    # fail fast on a missing team_id (spec 05 step 7).
    config = with_version(_load_config(project_root / "pyproject.toml"), version)
    resolved_team_id: str | None = None
    if target is not None:
        try:
            resolved_team_id = preflight_signing(config, target, team_id_flag=team_id)
            preflight_profile(config, project_root, target)
        except SigningError as exc:
            raise ToolchainError.wrap(exc) from exc

    prepare_build(
        config,
        project_root,
        target=target,
        arch=arch,
        no_verify_lock=no_verify_lock,
        no_cache=no_cache,
        team_id=resolved_team_id,
        events=events,
    )
    xb = XcodeBuild.from_config(config, project_root)
    outcome.add(xb.staging.relative_to(project_root), ArtifactKind.PROJECT)

    if target is None:
        events.on_line(
            "Project ready. Open it with `kivyforge open` or build with "
            "`kivyforge build --simulator`."
        )
        return outcome.finish()

    try:
        ipa = _xcodebuild_step7(
            xb,
            config,
            target=target,
            arch=arch,
            team_id_flag=team_id,
            signing_identity_flag=signing_identity,
            export_method=export_method,
            events=events,
            outcome=outcome,
        )
    except CommandError as exc:
        raise _tool_failure(exc, events) from exc
    except SigningError as exc:
        raise ToolchainError.wrap(exc) from exc
    if ipa is not None:
        # build --release keeps its .ipa in the Xcode project; only package
        # copies it to dist/ (dist-artifacts-proposal, Q3).
        outcome.add(ipa.relative_to(project_root), ArtifactKind.IPA)
    return outcome.finish()


def _tool_failure(exc: CommandError, events: BuildEvents) -> ToolchainError:
    """Split a failed build tool into its log (progress) and a summary (the error).

    xcodebuild's transcript can run to megabytes. It is build log, so it goes to
    stderr with the rest of the progress; the error a --json consumer reads says
    what failed, not everything it printed on the way.
    """
    if exc.output:
        events.on_progress(exc.output.rstrip())
    tool = Path(exc.argv[0]).name if exc.argv else "command"
    actions = [a for a in ("build", "archive", "-exportArchive") if a in exc.argv]
    task = actions[0].lstrip("-") if actions else ""
    return ToolchainError(
        f"{tool}{' ' + actions[0] if actions else ''} failed "
        f"(exit {exc.returncode}); its output is above.",
        **failures.build_tool_failed(tool, task),
    )


def prepare_build(
    config,
    project_root: Path,
    *,
    target: str | None,
    arch: str | None,
    no_verify_lock: bool,
    no_cache: bool,
    team_id: str | None = None,
    events: BuildEvents = ECHO_EVENTS,
) -> BuildSlice:
    """Run build steps 1-6 (drift, artifact collection, project generation).

    Shared by ``kivyforge build`` and ``kivyforge run``. A bare ``toolchain
    build`` (no target) collects both the device and simulator pip-deps slices
    so the generated project builds either Xcode destination without re-running
    the toolchain; a targeted build collects only its slice. Returns the primary
    slice (the targeted one, or the device slice for a bare build).

    Prints ``Generated`` but records nothing: whether the project is a product
    depends on the verb, so the caller decides.
    """
    lock = _load_lock(project_root)
    if not no_verify_lock and not is_in_sync(lock, config, "ios"):
        raise ToolchainError(
            f"{LOCKFILE_NAME} is out of date with pyproject.toml.\n"
            "  Run `kivyforge lock` to regenerate it (or pass --no-verify-lock "
            "to build against the stale lock anyway).",
            **failures.LOCK_DRIFT,
        )
    # The same check `lock` ran before writing, for a lock written by hand or
    # by an older kivyforge: a 2.x pin would otherwise fail in wheel selection.
    try:
        check_kivy_supported(lock.packages, lockfile=LOCKFILE_NAME)
    except KivyUnsupported as exc:
        raise ToolchainError.wrap(exc) from exc

    # A warning, not a refusal: the import may be guarded and the app run fine.
    legacy = find_legacy_ios_imports(project_root / config.kivy.app_dir, project_root)
    if legacy is not None:
        events.on_progress(f"[build] warning: {legacy.message}.\n  {legacy.hint}")
        events.note(
            diagnostics.IOS_LEGACY_IOS_MODULE,
            f"{legacy.message}. {legacy.hint}",
            legacy.context,
        )

    build_slices = _resolve_slices(target, arch, config.ios.deployment_target)
    tags = ", ".join(s.platform_tag for s in build_slices)
    # Only `kivyforge package` (target="release") gets byte-compiled/stripped
    # app sources + pip-deps; `build`/`run` always keep readable .py, matching
    # every other platform's release-only default.
    release = target == "release"
    try:
        layout = create_staging(
            config,
            project_root,
            release=release,
            python_version=lock.python_xcframework.version if release else None,
            host_python=lock.host_python,
            no_cache=no_cache,
            echo=events.on_progress,
            note=events.note,
        )
        events.on_progress(f"Collecting artifacts for {tags} ...")
        collect_artifacts(
            lock,
            layout,
            build_slices=build_slices,
            project_root=project_root,
            no_cache=no_cache,
            release=release,
            build_settings=config.ios.python_build_settings,
            echo=events.on_progress,
            note=events.note,
        )
        materialize_project(
            config,
            project_root,
            layout=layout,
            python_version=lock.python_xcframework.version,
            last_upgrade_check=_xcode_last_upgrade_check(),
            swift_packages=lock.swift_packages,
            xcframeworks=lock.xcframeworks,
            team_id=team_id,
            include_pins=None if no_verify_lock else lock.include_files,
        )
    except (CollectError, WheelSelectionError) as exc:
        raise ToolchainError.wrap(exc) from exc
    except (DownloadError, HashMismatch) as exc:
        raise ToolchainError(str(exc)) from exc
    except IconSourceError as exc:
        raise ToolchainError.wrap(exc) from exc
    except StagingError as exc:
        raise ToolchainError.wrap(exc) from exc
    except OSError as exc:
        # The staging tree, Frameworks/ and pip-deps/ are kivyforge's own
        # writes, any of which the filesystem can refuse. Left bare, a traceback.
        raise ToolchainError(
            failures.os_failure("generate the Xcode project", exc)
        ) from exc

    staging = project_root / f"{config.app_slug}-ios"
    events.on_line(f"Generated {staging.relative_to(project_root)}")
    return build_slices[0]


def _xcodebuild_step7(
    xb: XcodeBuild,
    config,
    *,
    target: str,
    arch: str | None,
    team_id_flag: str | None,
    signing_identity_flag: str | None,
    export_method: str,
    events: BuildEvents,
    outcome: OutcomeBuilder,
) -> Path | None:
    """Run xcodebuild for *target*; return the exported ``.ipa`` for a release.

    A simulator or device build records its ``.app`` here. A release's ``.ipa``
    is returned for the caller to record: ``build --release`` records it as
    is, while ``package`` records only its copy in ``dist/ios/``. Recording it
    here would name the in-tree ``.ipa`` even when that copy then fails, since
    a recorded artifact is reported at once.
    """
    auto_signing = config.ios.signing.auto_signing
    if target in ("simulator", "device"):
        # Effective signing identity: --signing-identity → env → pyproject.
        # The pyproject default ("Apple Development") is meant for exactly this
        # case — a device debug build.
        identity = resolve_signing_identity(config, identity_flag=signing_identity_flag)
        # Re-resolved here (already done once by the caller for prepare_build)
        # to pass on the xcodebuild command line — see build_command's
        # docstring for why the .pbxproj's baked DEVELOPMENT_TEAM is not
        # enough once a Swift Package with a signable target is involved.
        device_team_id = (
            preflight_signing(config, "device", team_id_flag=team_id_flag)
            if target == "device"
            else None
        )
        sim_arch = arch if target == "simulator" else None
        # Pinned to the project-local DerivedData, as `run` does, so the .app
        # has a project-relative path instead of landing in Xcode's global cache.
        derived_data = xb.build_dir / "DerivedData"
        events.on_progress(f"xcodebuild build ({target}) ...")
        run_command(
            build_command(
                xb,
                target,
                arch=sim_arch,
                derived_data_path=derived_data,
                signing_identity=identity,
                team_id=device_team_id,
                allow_provisioning_updates=auto_signing and target == "device",
            )
        )
        app = _require_product(product_app_path(derived_data, xb.scheme, target), xb)
        _verify_includes(verify_app, config, xb, app)
        rel = app.relative_to(xb.project_root)
        events.on_line(f"Built {rel}")
        outcome.add(rel, ArtifactKind.APP)
        return None

    # --release: archive, then export a signed .ipa (spec 05 step 7).
    # Only an *explicit* --signing-identity flag or KIVYFORGE_SIGNING_IDENTITY
    # env var applies here — the pyproject default is for --device debug builds
    # and would force the wrong certificate type (Development) onto what needs
    # to be a Distribution-signed archive/export (see archive_command).
    release_identity = signing_identity_flag or os.environ.get(SIGNING_IDENTITY_ENV)
    resolved_team_id = preflight_signing(config, "release", team_id_flag=team_id_flag)
    if resolved_team_id is None:
        # preflight_signing only returns None for --simulator; unreachable here.
        raise SigningError(
            "code signing required for --release, but no team_id is set."
        )
    try:
        xb.build_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolchainError(
            failures.os_failure("create the release build folder", exc)
        ) from exc
    events.on_progress("xcodebuild archive ...")
    run_command(
        archive_command(
            xb,
            signing_identity=release_identity,
            team_id=resolved_team_id,
            allow_provisioning_updates=auto_signing,
        )
    )
    if config.ios.include_files:
        archived = xb.archive_path / "Products" / "Applications" / f"{xb.scheme}.app"
        _verify_includes(verify_app, config, xb, _require_product(archived, xb))

    options = export_options_plist(
        method=export_method,
        team_id=resolved_team_id,
        upload_symbols=config.ios.signing.upload_symbols,
        signing_identity=release_identity,
    )
    options_path = xb.build_dir / "ExportOptions.plist"
    try:
        with open(options_path, "wb") as fh:
            plistlib.dump(options, fh)
    except OSError as exc:
        raise ToolchainError(
            failures.os_failure(f"write {options_path.name}", exc)
        ) from exc

    events.on_progress("xcodebuild -exportArchive ...")
    run_command(
        export_command(xb, options_path, allow_provisioning_updates=auto_signing)
    )
    ipa = _require_product(xb.ipa_path, xb)
    _verify_includes(verify_ipa, config, xb, ipa)
    events.on_line(f"Exported {ipa.relative_to(xb.project_root)}")
    return ipa


def _verify_includes(
    check: Callable[[Config, Path, Path], None],
    config: Config,
    xb: XcodeBuild,
    product: Path,
) -> None:
    """The product holds every include as staged, or the run fails (exit 5)."""
    try:
        check(config, xb.project_root, product)
    except include_files.IncludeFilesError as exc:
        raise ToolchainError.wrap(exc) from exc
    except OSError as exc:
        raise ToolchainError(
            failures.os_failure(f"read {product.name} to check include_files", exc)
        ) from exc


def _require_product(path: Path, xb: XcodeBuild) -> Path:
    """Confirm xcodebuild actually produced the product we are about to announce."""
    if not path.exists():
        raise ToolchainError(
            "xcodebuild reported success but no product is at "
            f"{path.relative_to(xb.project_root)}.\n"
            "  Check the scheme's build settings (PRODUCT_NAME, the export "
            "method) and file a kivyforge issue if they are the generated defaults.",
            **failures.ARTIFACT_MISSING,
        )
    return path


_SIMULATOR_ARCH_CHOICES = tuple(sorted(VALID_SIMULATOR_ARCHS))


def _resolve_slices(
    target: str | None, arch: str | None, deployment_target: str
) -> list[BuildSlice]:
    """Slices to collect for *target*.

    A bare ``kivyforge build`` (``target is None``) collects both device and
    simulator so the "ready to open" project builds either Xcode destination —
    Xcode's default destination is usually a simulator, so collecting only the
    device slice would make the very first in-Xcode build fail. A targeted build
    collects only the slice it is about to build.

    The simulator slice defaults to the host's native arch (``--arch`` overrides).
    The lock pins only ``VALID_SIMULATOR_ARCHS`` (arm64), so both an explicit
    ``--arch`` and the host default are checked against it here, before any
    artifact is collected: the shared ``--arch`` Choice is a union across
    platforms, and an Intel host defaults to ``x86_64``, and either would
    otherwise fail deep in wheel selection.
    """
    valid = ", ".join(_SIMULATOR_ARCH_CHOICES)
    if arch is not None and arch not in _SIMULATOR_ARCH_CHOICES:
        raise ToolchainError(
            f"--arch {arch} is not an iOS simulator arch.\n"
            f"  The simulator slice is {valid} only; pass --arch {valid} "
            "or omit --arch."
        )
    sim_arch = arch or default_simulator_arch()
    if target in (None, "simulator") and sim_arch not in _SIMULATOR_ARCH_CHOICES:
        raise ToolchainError(
            f"this host's simulator arch is {sim_arch}, but kivyforge pins only "
            f"the {valid} simulator slice.\n"
            "  Build for a device (--device) or on an Apple Silicon Mac.",
            **failures.HOST_INCAPABLE,
        )
    if target is None:
        return [
            BuildSlice("device", "arm64", deployment_target),
            BuildSlice("simulator", sim_arch, deployment_target),
        ]
    return [_resolve_slice(target, arch, deployment_target)]


def _resolve_slice(
    target: str | None, arch: str | None, deployment_target: str
) -> BuildSlice:
    if target == "simulator":
        return BuildSlice(
            "simulator", arch or default_simulator_arch(), deployment_target
        )
    # device or release builds target device/arm64.
    return BuildSlice("device", "arm64", deployment_target)


def _xcode_last_upgrade_check() -> str | None:
    """LastUpgradeCheck for the installed Xcode (e.g. Xcode 26.5 -> "2650").

    Setting the generated project's ``LastUpgradeCheck`` to the running Xcode's
    version suppresses the "Update to recommended settings" banner. Returns
    ``None`` when Xcode can't be queried, in which case the generator falls back
    to its built-in constant.
    """
    from kivyforge.doctor.probe import RealProbe

    version = RealProbe().xcode_version()
    return _encode_last_upgrade_check(version) if version else None


def _encode_last_upgrade_check(version: str) -> str | None:
    """Encode an Xcode version string ("26.5", "16.2.1") as Xcode's integer
    LastUpgradeCheck code (major*100 + minor*10 + patch), or ``None``.
    """
    match = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", version)
    if match is None:
        return None
    major, minor, patch = (int(match.group(i) or 0) for i in (1, 2, 3))
    return str(major * 100 + minor * 10 + patch)


def _load_config(pyproject: Path):
    try:
        return load_config(pyproject)
    except ConfigError as exc:
        raise ToolchainError(exc.format()) from exc


def _load_lock(project_root: Path):
    path = lockfile_path(project_root)
    if not path.is_file():
        raise ToolchainError(
            f"no {LOCKFILE_NAME} found. Run `kivyforge lock` first.",
            **failures.LOCK_MISSING,
        )
    try:
        return load(path)
    except LockError as exc:
        raise ToolchainError(str(exc), **failures.LOCK_UNREADABLE) from exc


# ---- run ----------------------------------------------------------------- #


def ios_run(
    project_root: Path,
    *,
    version: ResolvedVersion | None = None,
    target: str,
    destination: str | None,
    no_build: bool,
) -> None:
    """Build (unless --no-build), install, and launch the app."""
    config = load_run_config(project_root, version)
    xb = XcodeBuild.from_config(config, project_root)

    try:
        device: Device | None = None
        if no_build:
            app = built_app(xb, target)
        else:
            app, device = build_for_run(
                config, project_root, target=target, destination=destination
            )
        bundle_id = config.ios_required.bundle_id
        if target == "simulator":
            _run_simulator(destination, app, bundle_id)
        else:
            _run_device(
                device or resolve_device_destination(destination), app, bundle_id
            )
    except SigningError as exc:
        raise ToolchainError.wrap(exc) from exc
    except CommandError as exc:
        raise ToolchainError.wrap(exc) from exc


def load_run_config(project_root: Path, version: ResolvedVersion | None) -> Config:
    """``pyproject.toml`` as ``run`` builds it, with the resolved version."""
    try:
        config = load_config(project_root / "pyproject.toml")
    except ConfigError as exc:
        raise ToolchainError(exc.format()) from exc
    return with_version(config, version)


def built_app(xb: XcodeBuild, target: str) -> Path:
    """The ``.app`` the last ``run`` build left in DerivedData."""
    app = product_app_path(xb.build_dir / "DerivedData", xb.scheme, target)
    if not app.exists():
        raise ToolchainError(
            f"built app not found at {app}.\n"
            "  Run without --no-build, or open the project in Xcode and build "
            "once to populate DerivedData."
        )
    return app


def build_for_run(
    config: Config,
    project_root: Path,
    *,
    target: str,
    destination: str | None,
) -> tuple[Path, Device | None]:
    """Build the ``.app`` that ``run`` installs; return it and, for a device, it.

    Raises :class:`SigningError` and :class:`CommandError` unwrapped: the
    caller wraps them, once, at its own boundary.
    """
    xb = XcodeBuild.from_config(config, project_root)
    device: Device | None = None
    resolved_team_id: str | None = None
    if target == "device":
        resolved_team_id = preflight_signing(config, "device")
        # run signs via its own xcodebuild invocation rather than going
        # through ios_build, so the profile checks must repeat here.
        # --no-build installs an already-signed .app: nothing to pre-empt.
        preflight_profile(config, project_root, "device")
        # Chosen before the build, so the build signs for this phone.
        device = resolve_device_destination(destination)
    prepare_build(
        config,
        project_root,
        target=target,
        arch=None,
        no_verify_lock=False,
        no_cache=False,
        team_id=resolved_team_id,
        events=PROGRESS_ONLY_EVENTS,
    )
    click.echo(f"xcodebuild build ({target}) ...", err=True)
    run_command(
        build_command(
            xb,
            target,
            derived_data_path=xb.build_dir / "DerivedData",
            signing_identity=resolve_signing_identity(config)
            if target == "device"
            else None,
            team_id=resolved_team_id,
            allow_provisioning_updates=(
                config.ios_required.signing.auto_signing and target == "device"
            ),
            device_udid=device.udid if device is not None else None,
        )
    )
    app = built_app(xb, target)
    _verify_includes(verify_app, config, xb, app)
    return app, device


def ios_list_devices() -> None:
    for builder in (simctl_list, devicectl_list):
        proc = run_command(builder(), check=False)
        if proc.stdout:
            click.echo(proc.stdout)


def _run_simulator(destination: str | None, app: Path, bundle_id: str) -> None:
    device = open_simulator(destination)
    label = f"{device.name} ({device.udid})"
    click.echo(f"Installing on simulator {label} ...", err=True)
    run_command(simctl_install(device.udid, app))
    click.echo(f"Launching {bundle_id} ...", err=True)
    run_foreground(simctl_launch(device.udid, bundle_id))


def open_simulator(destination: str | None) -> SimulatorDevice:
    """The simulator ``run`` targets, booted and, if kivyforge booted it, shown."""
    device = resolve_simulator_destination(destination)
    label = f"{device.name} ({device.udid})"
    # Progress, so stderr: stdout belongs to the app console launched below,
    # which is `run`'s product (AGENTS.md).
    if device.state == "Booted":
        # Whatever booted it (Xcode, an IDE panel that docks the screen, an
        # earlier run) owns how it is shown; a window here would duplicate it.
        show = shlex.join(show_simulator_command(device.udid))
        click.echo(
            f"Simulator {label} was already running, so no window was opened "
            f"for it. To show it: {show}",
            err=True,
        )
    elif not show_simulator(device.udid):
        click.echo(
            f"Warning: could not open a window for simulator {label}; the app "
            "will run, but nothing shows it. Open Device Hub (Xcode 27) or "
            "Simulator (earlier Xcode) and select the device.",
            err=True,
        )
    return device


def _run_device(device: Device, app: Path, bundle_id: str) -> None:
    label = f"{device.name} ({device.identifier})"
    click.echo(f"Installing on device {label} ...", err=True)
    run_command(devicectl_install(device.identifier, app))
    click.echo(f"Launching {bundle_id} ...", err=True)
    run_foreground(devicectl_launch(device.identifier, bundle_id))


# ---- package ------------------------------------------------------------- #


def ios_package(
    project_root: Path,
    *,
    version: ResolvedVersion | None = None,
    team_id: str | None,
    signing_identity: str | None,
    export_method: str,
    no_verify_lock: bool,
    no_cache: bool,
    events: BuildEvents = ECHO_EVENTS,
) -> BuildOutcome:
    """Build the release archive and export a signed ``.ipa``.

    Only the ``.ipa`` is recorded: the generated project and the ``.xcarchive``
    are intermediates of ``package``, however visible the former's line is.
    """
    outcome = OutcomeBuilder(events.on_artifact)
    config = with_version(_load_config(project_root / "pyproject.toml"), version)
    try:
        # Resolve before prepare_build so the generated .xcodeproj carries the
        # right DEVELOPMENT_TEAM the first time — _xcodebuild_step7 resolves
        # again for the export step, which is harmless (same three sources,
        # same answer) but the project must already have it before archiving.
        resolved_team_id = preflight_signing(config, "release", team_id_flag=team_id)
        preflight_profile(config, project_root, "release")
        prepare_build(
            config,
            project_root,
            target="release",
            arch=None,
            no_verify_lock=no_verify_lock,
            no_cache=no_cache,
            team_id=resolved_team_id,
            events=events,
        )
        xb = XcodeBuild.from_config(config, project_root)
        ipa = _xcodebuild_step7(
            xb,
            config,
            target="release",
            arch=None,
            team_id_flag=team_id,
            signing_identity_flag=signing_identity,
            export_method=export_method,
            events=events,
            outcome=outcome,
        )
    except CommandError as exc:
        raise _tool_failure(exc, events) from exc
    except SigningError as exc:
        raise ToolchainError.wrap(exc) from exc
    assert ipa is not None  # a release always exports one, or raises
    # Copied, not moved: the .xcarchive's dSYMs and the export stay in the
    # Xcode project. Only the copy is this verb's product.
    published = _dist_output(project_root, config, export_method)
    try:
        copy_in(ipa, published)
    except OSError as exc:
        folder = published.parent.relative_to(project_root).as_posix()
        raise ToolchainError(
            failures.os_failure(f"copy {ipa.name} into {folder}", exc)
        ) from exc
    rel = published.relative_to(project_root)
    events.on_line(f"Packaged {rel}")
    outcome.add(rel, ArtifactKind.IPA)
    return outcome.finish()


def _dist_output(project_root: Path, config, export_method: str) -> Path:
    """Where ``package`` puts its ``.ipa``: ``dist/ios/<slug>-<ver>[-<method>]``.

    The export method changes the provisioning inside the ``.ipa``, so an ad-hoc
    and an App Store export of one version are different files. App Store, the
    default, is unqualified.
    """
    qualifier = "" if export_method == "app-store" else f"-{export_method}"
    version = config.version_required.filename_part
    return project_root / "dist" / "ios" / f"{config.app_slug}-{version}{qualifier}.ipa"


# ---- open ---------------------------------------------------------------- #


def ios_open(project_root: Path, *, events: BuildEvents = ECHO_EVENTS) -> Path:
    """Open ``<app>-ios/<app>.xcodeproj`` in Xcode; return the project opened."""
    try:
        config = load_config(project_root / "pyproject.toml")
    except ConfigError as exc:
        raise ToolchainError(exc.format()) from exc

    slug = config.app_slug
    xcodeproj = project_root / f"{slug}-ios" / f"{slug}.xcodeproj"
    if not xcodeproj.exists():
        raise ToolchainError(
            f"{xcodeproj.name} does not exist yet.\n"
            "  Run `kivyforge build` first to generate the Xcode project."
        )
    try:
        run_command(open_command(xcodeproj))
    except CommandError as exc:
        raise ToolchainError.wrap(exc) from exc
    events.on_line(f"Opening {xcodeproj.relative_to(project_root)} in Xcode ...")
    return xcodeproj


# ---- status -------------------------------------------------------------- #


def ios_status(project_root: Path) -> StatusReport:
    """Gather app identity, Python version, lock sync, and build state."""
    pyproject = project_root / "pyproject.toml"
    try:
        config = load_config(pyproject)
    except ConfigError as exc:
        raise ToolchainError(exc.format()) from exc

    ios = config.ios_required
    build_dir = project_root / f"{config.app_slug}-ios" / "build" / "DerivedData"
    # Two slices, because a green simulator build says nothing about the device
    # one -- signing and provisioning only apply to the latter.
    slices = (
        (f"simulator ({default_simulator_arch()})", "simulator"),
        ("device", "device"),
    )
    return StatusReport(
        platform="ios",
        app_name=config.display_name,
        app_id=ios.bundle_id,
        python_version=ios.python_version or "(unset)",
        lock=_lock_status(project_root, config),
        artifacts=tuple(
            BuildArtifact.probe(
                product_app_path(build_dir, config.app_slug, target), label
            )
            for label, target in slices
        ),
    )


def _lock_status(project_root: Path, config: Config) -> LockStatus:
    # No -p: iOS is the default target, and the shorter command is the one the
    # iOS docs have always shown.
    relock = "kivyforge lock"
    lockfile = project_root / LOCKFILE_NAME
    if not lockfile.is_file():
        return LockStatus(LockState.MISSING, relock)
    try:
        lock = load(lockfile)
    except LockError:
        return LockStatus(LockState.UNREADABLE, relock)
    in_sync = include_files.lock_current(lock, config, "ios", project_root)
    return LockStatus(LockState.IN_SYNC if in_sync else LockState.OUT_OF_DATE, relock)
