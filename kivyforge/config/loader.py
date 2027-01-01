"""Load and validate a kivyforge ``pyproject.toml`` (spec 01).

Implements the spec's validation rules. tomllib surfaces line numbers for
*syntax* errors; for *semantic* errors we report the dotted key path plus a
best-effort source line located by scanning the raw text.
"""

from __future__ import annotations

import dataclasses
import difflib
import keyword
import posixpath
import re
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlparse

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .errors import ConfigError
from .keys import UnknownKey, find_unknown_keys, overlay_suggestion
from .model import (
    ANDROID_BOOTSTRAP_ACTIVITY,
    ANDROID_BOOTSTRAP_NAMESPACES,
    ANDROID_MIN_SDK_FLOOR,
    ANDROID_NDK_VERSIONS,
    ANDROID_RELEASE_ONLY,
    ANDROID_VERSION_CODE_CEILING,
    CONDITIONAL_BUILD_SETTINGS,
    DEFAULT_ANDROID_ABIS,
    DEFAULT_ANDROID_BASE_THEME,
    DEFAULT_ANDROID_KEY_PASSWORD_ENV,
    DEFAULT_ANDROID_KIVY_GENERATION,
    DEFAULT_ANDROID_MIN_SDK,
    DEFAULT_ANDROID_NDK,
    DEFAULT_ANDROID_STORE_PASSWORD_ENV,
    DEFAULT_ANDROID_TARGET_SDK,
    DEFAULT_BUILD_BACKEND,
    DEFAULT_DEPLOYMENT_TARGET,
    DEFAULT_DESKTOP_CATEGORIES,
    DEFAULT_ENTRY_POINT,
    DEFAULT_LINUX_ARCHS,
    DEFAULT_MACOS_ARCHS,
    DEFAULT_SIMULATOR_ARCHS,
    DEFAULT_WINDOWS_ARCHS,
    DEFAULT_WINDOWS_STORE_SCOPE,
    DEFAULT_WINDOWS_TIMESTAMP_URL,
    DESKTOP_RELEASE_ONLY,
    FREEDESKTOP_MAIN_CATEGORIES,
    MANAGED_ANDROID_ACTIVITY_ATTRS,
    MANAGED_ANDROID_APPLICATION_ATTRS,
    MANAGED_INFO_PLIST_KEYS,
    MANAGED_MACOS_INFO_PLIST_KEYS,
    RESERVED_ANDROID_GRADLE_PROPERTIES,
    RESERVED_BUILD_SETTINGS,
    SUPPORTED_ANDROID_SCHEMA_VERSION,
    SUPPORTED_IOS_SCHEMA_VERSION,
    SUPPORTED_LINUX_SCHEMA_VERSION,
    SUPPORTED_MACOS_SCHEMA_VERSION,
    SUPPORTED_WINDOWS_SCHEMA_VERSION,
    USES_PERMISSION_FLAGS_MIN_COMPILE_SDK,
    VALID_ANDROID_ABIS,
    VALID_ANDROID_DEBUG_SYMBOLS,
    VALID_ANDROID_KIVY_GENERATIONS,
    VALID_FOREGROUND_SERVICE_TYPES,
    VALID_INTENT_DATA_KEYS,
    VALID_LINUX_ARCHS,
    VALID_MACOS_ARCHS,
    VALID_ORIENTATIONS,
    VALID_SIMULATOR_ARCHS,
    VALID_SWIFT_REQUIREMENT_KINDS,
    VALID_USES_PERMISSION_FLAGS,
    VALID_WINDOWS_ARCHS,
    VALID_WINDOWS_STORE_SCOPES,
    WINDOWS_APP_ID_MAX_LENGTH,
    AndroidActivity,
    AndroidArchiveDep,
    AndroidBuildSettings,
    AndroidConfig,
    AndroidFeature,
    AndroidGradleConfig,
    AndroidIconConfig,
    AndroidIntentFilter,
    AndroidManifestConfig,
    AndroidNotification,
    AndroidPermissions,
    AndroidProguardConfig,
    AndroidPythonConfig,
    AndroidService,
    AndroidSigningConfig,
    AndroidSplashConfig,
    AndroidSrcConfig,
    AndroidUsesPermission,
    Author,
    AutoVersionCode,
    Config,
    DeclaredVersion,
    DesktopBuildSettings,
    DesktopConfig,
    DynamicVersion,
    EntryPoint,
    IconConfig,
    IncludeFile,
    IosConfig,
    KivyMeta,
    LinuxConfig,
    MacosConfig,
    MacosSigningConfig,
    NativeBinaryDep,
    PackageIndex,
    ProjectMeta,
    SigningConfig,
    SplashConfig,
    StaticVersion,
    SwiftPackageDep,
    WindowsConfig,
    WindowsSigningConfig,
    XcframeworkDep,
    foreign_namespace_attr,
    qualified_permission,
)
from .version import android_auto_version_code, normalized


def _is_absolute_source(value: str) -> bool:
    """True if ``value`` is absolute under POSIX *or* Windows rules.

    Repo-relative sources/paths in ``pyproject.toml`` must stay portable, so a
    path that is absolute on any host is rejected everywhere. This is host
    independent on purpose: ``os.path.isabs`` changed on Windows in Python 3.13
    (a leading ``/`` is no longer "absolute"), which would otherwise let
    ``"/abs/x"`` slip through the loader on Windows only.
    """
    return PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()


def _posix_normpath(value: str) -> str:
    """Normalize ``value`` under POSIX semantics, treating ``\\`` as a separator.

    ``os.path.normpath`` produces backslash-separated results on Windows that
    ``PurePosixPath`` will not split, so an escaping ``..\\..\\x`` would evade the
    parts check on Windows. Normalizing to forward slashes keeps the escape and
    ``.`` checks host independent.
    """
    return posixpath.normpath(value.replace("\\", "/"))


def read_pyproject_text(path: str | Path) -> str:
    """``pyproject.toml`` as text, without a leading byte-order mark.

    tomllib rejects a BOM, and some editors and PowerShell's ``-Encoding utf8``
    write one, so every reader goes through here.
    """
    return Path(path).read_text(encoding="utf-8-sig")


def load_config(
    path: str | Path,
    *,
    require_ios: bool = True,
    require_macos: bool = False,
    require_linux: bool = False,
    require_windows: bool = False,
    require_android: bool = False,
) -> Config:
    """Parse and validate ``pyproject.toml`` at ``path``.

    ``require_ios`` / ``require_macos`` / ``require_linux`` / ``require_windows``
    / ``require_android`` enforce the presence of the respective
    ``[tool.kivy.<platform>]`` overlay. A platform verb requires its own overlay;
    contexts that only inspect the cross-platform tables set them all False.
    """
    path = Path(path)
    text = read_pyproject_text(path)
    return load_config_from_text(
        text,
        require_ios=require_ios,
        require_macos=require_macos,
        require_linux=require_linux,
        require_windows=require_windows,
        require_android=require_android,
        project_root=path.parent,
    )


def load_declared_version(path: str | Path) -> tuple[DeclaredVersion, str | None]:
    """Only what resolving the version needs: its declaration and the
    setuptools-scm ``version_file``.

    The verbs that build resolve before dispatching to a backend, which loads
    and validates the whole file itself; reading just ``[project]`` here keeps
    that validation in one place.
    """
    text = read_pyproject_text(Path(path))
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc
    project = _parse_project(raw, _LineFinder(text))
    return project.version, _scm_version_file(raw)


def load_declared_project(path: str | Path) -> tuple[ProjectMeta, str | None]:
    """``[project]`` and ``[tool.kivy].app_dir``, for what a verb checks first.

    ``build``, ``package`` and ``run`` check the app's metadata declaration
    before any backend runs (docs/design/dev/package-metadata-proposal.md 2.3,
    2.4); like :func:`load_declared_version`, this leaves validating the rest
    to the backend. ``app_dir`` is ``None`` when it is not a string.
    """
    text = read_pyproject_text(Path(path))
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc
    project = _parse_project(raw, _LineFinder(text))
    tool = raw.get("tool")
    kivy = tool.get("kivy") if isinstance(tool, dict) else None
    app_dir = kivy.get("app_dir") if isinstance(kivy, dict) else None
    return project, app_dir if isinstance(app_dir, str) and app_dir else None


def load_config_from_text(
    text: str,
    *,
    require_ios: bool = True,
    require_macos: bool = False,
    require_linux: bool = False,
    require_windows: bool = False,
    require_android: bool = False,
    project_root: Path | None = None,
) -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        # tomllib embeds the line in the message; surface it directly.
        raise ConfigError(f"invalid TOML: {exc}") from exc

    finder = _LineFinder(text)
    project = _parse_project(raw, finder)
    _reject_unknown_keys(raw, finder)
    kivy = _parse_kivy(raw, finder, project)
    ios = _parse_ios(raw, finder, project, project_root=project_root)
    macos = _parse_macos(raw, finder, project, project_root=project_root)
    linux = _parse_linux(raw, finder, project, project_root=project_root)
    windows = _parse_windows(raw, finder, project, project_root=project_root)
    android = _parse_android(raw, finder, project, project_root=project_root)

    overlays = raw["tool"]["kivy"]
    if ios is not None:
        ios = _with_sources(ios, overlays.get("ios"), finder, platform="ios", kivy=kivy)
    if macos is not None:
        macos = _with_sources(
            macos, overlays.get("macos"), finder, platform="macos", kivy=kivy
        )
    if linux is not None:
        linux = _with_sources(
            linux, overlays.get("linux"), finder, platform="linux", kivy=kivy
        )
    if windows is not None:
        windows = _with_sources(
            windows, overlays.get("windows"), finder, platform="windows", kivy=kivy
        )
    if android is not None:
        android = _with_sources(
            android, overlays.get("android"), finder, platform="android", kivy=kivy
        )

    if ios is None and require_ios:
        raise ConfigError(
            "missing [tool.kivy.ios] table",
            key_path="tool.kivy.ios",
            hint=_overlay_hint(
                raw,
                "ios",
                "add a [tool.kivy.ios] overlay; [tool.kivy] alone is not a "
                "buildable iOS target. Run `kivyforge init`.",
            ),
        )
    if macos is None and require_macos:
        raise ConfigError(
            "missing [tool.kivy.macos] table",
            key_path="tool.kivy.macos",
            hint=_overlay_hint(
                raw,
                "macos",
                "add a [tool.kivy.macos] overlay; [tool.kivy] alone is not a "
                "buildable macOS target.",
            ),
        )
    if linux is None and require_linux:
        raise ConfigError(
            "missing [tool.kivy.linux] table",
            key_path="tool.kivy.linux",
            hint=_overlay_hint(
                raw,
                "linux",
                "add a [tool.kivy.linux] overlay; [tool.kivy] alone is not a "
                "buildable Linux target.",
            ),
        )
    if windows is None and require_windows:
        raise ConfigError(
            "missing [tool.kivy.windows] table",
            key_path="tool.kivy.windows",
            hint=_overlay_hint(
                raw,
                "windows",
                "add a [tool.kivy.windows] overlay; [tool.kivy] alone is not a "
                "buildable Windows target.",
            ),
        )
    if android is None and require_android:
        raise ConfigError(
            "missing [tool.kivy.android] table",
            key_path="tool.kivy.android",
            hint=_overlay_hint(
                raw,
                "android",
                "add a [tool.kivy.android] overlay; [tool.kivy] alone is not a "
                "buildable Android target. Run `kivyforge init`.",
            ),
        )

    return Config(
        project=project,
        kivy=kivy,
        ios=ios,
        macos=macos,
        linux=linux,
        windows=windows,
        android=android,
    )


def _scm_version_file(raw: dict) -> str | None:
    """setuptools-scm's ``version_file`` (or its deprecated ``write_to``).

    Read only to warn when a build's version did not come from the backend, so
    the file was not rewritten (``KF-VERSION-FILE-NOT-REFRESHED``). Other
    plugins declare such files in their own tables and formats; they are not
    read (docs/design/dev/dynamic-version-proposal.md section 3.9).
    """
    tool = raw.get("tool")
    scm = tool.get("setuptools_scm") if isinstance(tool, dict) else None
    if not isinstance(scm, dict):
        return None
    for key in ("version_file", "write_to"):
        value = scm.get(key)
        if isinstance(value, str) and value:
            return value
    return None


# --------------------------------------------------------------------------- #
# Unknown keys under [tool.kivy]
# --------------------------------------------------------------------------- #
_UNKNOWN_KEY_HINT = (
    "kivyforge does not read this key, so it would have no effect. Check the "
    "spelling, or upgrade kivyforge if the key comes from a newer release."
)


def _overlay_hint(raw: dict, platform: str, hint: str) -> str:
    tool = raw.get("tool")
    kivy = tool.get("kivy") if isinstance(tool, dict) else None
    guess = overlay_suggestion(kivy, platform)
    if guess is None:
        return hint
    return f"found [tool.kivy.{guess}]; rename it to [tool.kivy.{platform}]."


def _reject_unknown_keys(raw: dict, finder: _LineFinder) -> None:
    tool = raw.get("tool")
    kivy = tool.get("kivy") if isinstance(tool, dict) else None
    if not isinstance(kivy, dict):
        return
    unknown = find_unknown_keys(kivy)
    if not unknown:
        return
    if len(unknown) == 1:
        (entry,) = unknown
        suggestion = entry.suggestion
        if suggestion:
            hint = f"did you mean {suggestion!r}? {_UNKNOWN_KEY_HINT}"
        else:
            hint = (
                f"{_UNKNOWN_KEY_HINT} Valid keys in [{entry.table}]: "
                f"{', '.join(entry.known)}."
            )
        raise ConfigError(
            f"unknown key {entry.key!r} in [{entry.table}]",
            key_path=entry.key_path,
            line=finder.unknown_key_line(entry),
            hint=hint,
        )
    lines = [f"{len(unknown)} unknown keys under [tool.kivy]:"]
    for entry in unknown:
        line = finder.unknown_key_line(entry)
        where = f" (line {line})" if line is not None else ""
        suggestion = entry.suggestion
        guess = f"; did you mean {suggestion!r}?" if suggestion else ""
        lines.append(f"  {entry.key!r} in [{entry.table}]{where}{guess}")
    raise ConfigError("\n".join(lines), hint=_UNKNOWN_KEY_HINT)


# --------------------------------------------------------------------------- #
# [project]
# --------------------------------------------------------------------------- #
def _parse_project(raw: dict, finder: _LineFinder) -> ProjectMeta:
    project = raw.get("project")
    if not isinstance(project, dict):
        raise ConfigError(
            "missing [project] table (PEP 621)",
            key_path="project",
            hint="every kivyforge app needs a [project] table with at least "
            "name and version.",
        )

    name = project.get("name")
    if not name or not isinstance(name, str):
        raise ConfigError(
            "missing or empty [project].name",
            key_path="project.name",
            line=finder.line("project"),
        )
    if not _PROJECT_NAME.fullmatch(name):
        raise ConfigError(
            f"[project].name {name!r} is not a valid project name",
            key_path="project.name",
            line=finder.line("name"),
            hint="use ASCII letters and digits, with '.', '_' or '-' only between "
            "them, as the packaging spec requires and every build backend "
            "enforces; kivyforge writes the name into the app's metadata.",
        )
    version = _parse_project_version(raw, project, finder)

    deps = project.get("dependencies", [])
    if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
        raise ConfigError(
            "[project].dependencies must be a list of PEP 508 strings",
            key_path="project.dependencies",
        )

    authors: list[Author] = []
    for entry in project.get("authors", []) or []:
        if isinstance(entry, dict):
            authors.append(Author(name=entry.get("name"), email=entry.get("email")))

    return ProjectMeta(
        name=name,
        version=version,
        description=project.get("description"),
        requires_python=project.get("requires-python"),
        dependencies=tuple(deps),
        authors=tuple(authors),
        entry_points=_parse_entry_points(project, finder),
        # Checked to be a list of strings by _parse_project_version.
        dynamic=tuple(project.get("dynamic", [])),
        build_backend=_build_backend(raw),
    )


#: A valid project name (the name-normalization spec), matched case-blind.
_PROJECT_NAME = re.compile(
    r"[A-Z0-9]|[A-Z0-9][A-Z0-9._-]*[A-Z0-9]", re.IGNORECASE | re.ASCII
)

#: A valid entry point group: dot-separated words (the entry-points spec).
_ENTRY_POINT_GROUP = re.compile(r"\w+(\.\w+)*")

#: ``[project]`` tables that are entry point groups, and those groups' names.
_SCRIPT_TABLES = (("scripts", "console_scripts"), ("gui-scripts", "gui_scripts"))


def _build_backend(raw: dict) -> str:
    build_system = raw.get("build-system")
    backend = (
        build_system.get("build-backend") if isinstance(build_system, dict) else None
    )
    if not isinstance(backend, str) or not backend:
        return DEFAULT_BUILD_BACKEND
    return backend


def _parse_entry_points(project: dict, finder: _LineFinder) -> tuple[EntryPoint, ...]:
    """``scripts``, ``gui-scripts`` and ``entry-points``, checked as backends do.

    kivyforge writes these into the app's ``entry_points.txt``
    (docs/design/dev/package-metadata-proposal.md 2.1), so the rules the
    pyproject and entry-points specs give, and every backend enforces, are
    config errors here too.
    """
    found: list[EntryPoint] = []
    for key, group in _SCRIPT_TABLES:
        if key in project:
            line = finder.table_line("project", key) or finder.line(key)
            found += _entry_point_table(project[key], group, key, line, finder)
    groups = project.get("entry-points")
    if groups is None:
        return tuple(found)
    line = finder.line("entry-points") or finder.table_line(
        "project", "entry-points", prefix=True
    )
    if not isinstance(groups, dict):
        raise ConfigError(
            "[project.entry-points] must be a table of entry point groups",
            key_path="project.entry-points",
            line=line,
        )
    for group, entries in groups.items():
        where = f"entry-points.{group}"
        group_line = finder.table_line("project", "entry-points", group) or line
        for key, name in _SCRIPT_TABLES:
            if group == name:
                raise ConfigError(
                    f"[project.entry-points.{group}] is not allowed",
                    key_path=f"project.{where}",
                    line=group_line,
                    hint=f"declare these in [project.{key}]: the pyproject spec "
                    f"reserves the {group} group for it.",
                )
        if not _ENTRY_POINT_GROUP.fullmatch(group):
            raise ConfigError(
                f"entry point group {group!r} is not a valid group name",
                key_path=f"project.{where}",
                line=group_line,
                hint="a group is words of letters, digits and underscores joined "
                'by dots, such as "myapp.plugins".',
            )
        found += _entry_point_table(entries, group, where, group_line, finder)
    return tuple(found)


def _entry_point_table(
    entries: object, group: str, where: str, line: int | None, finder: _LineFinder
) -> list[EntryPoint]:
    key_path = f"project.{where}"
    if not isinstance(entries, dict):
        raise ConfigError(
            f'[project.{where}] must be a table of name = "module:object" strings',
            key_path=key_path,
            line=line,
        )
    out: list[EntryPoint] = []
    for name, value in entries.items():
        name_line = finder.key_line(name, after=line) or line
        if isinstance(value, dict):
            raise ConfigError(
                f"[project.{where}.{name}] is a sub-table, and entry point groups "
                "do not nest",
                key_path=key_path,
                line=finder.table_line(
                    "project", "entry-points", group, name, prefix=True
                )
                or name_line,
                hint="quote a dotted group name, so it is one group: "
                f'[project.entry-points."{group}.{name}"].',
            )
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"entry point {name!r} in [project.{where}] must be a non-empty "
                'string such as "module:object"',
                key_path=key_path,
                line=name_line,
            )
        problem = _entry_point_name_problem(name)
        if problem is None and ("\n" in value or "\r" in value):
            problem = "has a line break in its value"
        if problem is not None:
            raise ConfigError(
                f"entry point name {name!r} in [project.{where}] {problem}",
                key_path=key_path,
                line=name_line,
                hint="a name may hold any character but '=', may not start "
                "with '[' or start or end with whitespace (the entry-points "
                "spec), and entry_points.txt cannot hold a line break.",
            )
        out.append(EntryPoint(group=group, name=name, value=value))
    return out


def _entry_point_name_problem(name: str) -> str | None:
    if "=" in name:
        return "contains '='"
    if name.startswith("["):
        return "starts with '['"
    if name != name.strip():
        return "starts or ends with whitespace"
    if "\n" in name or "\r" in name:
        return "contains a line break"
    return None


#: ``[project]`` keys kivyforge reads besides ``version``. Listed in ``dynamic``,
#: each would parse as absent -- no dependencies, no description -- so a lock or
#: an artifact would be silently wrong instead of the project failing to load.
_UNRESOLVABLE_DYNAMIC = (
    "name",
    "dependencies",
    "authors",
    "description",
    "requires-python",
)


def _parse_project_version(
    raw: dict, project: dict, finder: _LineFinder
) -> StaticVersion | DynamicVersion:
    dynamic = project.get("dynamic", [])
    if not isinstance(dynamic, list) or not all(isinstance(d, str) for d in dynamic):
        raise ConfigError(
            "[project].dynamic must be a list of field names",
            key_path="project.dynamic",
            line=finder.line("dynamic"),
        )
    for key in _UNRESOLVABLE_DYNAMIC:
        if key in dynamic:
            raise ConfigError(
                f"[project].{key} is listed in dynamic, which kivyforge does "
                "not support",
                key_path="project.dynamic",
                line=finder.line("dynamic"),
                hint=f"kivyforge reads [project].{key} itself; set it "
                'statically. Only "version" may be dynamic.',
            )

    version = project.get("version")
    if "version" in dynamic:
        if version is not None:
            raise ConfigError(
                "[project].version is set and also listed in dynamic",
                key_path="project.version",
                line=finder.line("version"),
                hint="PEP 621 allows one or the other: remove the version, or "
                'remove "version" from dynamic.',
            )
        return DynamicVersion(backend=_build_backend(raw))

    if not version or not isinstance(version, str):
        raise ConfigError(
            "missing or empty [project].version",
            key_path="project.version",
            line=finder.line("project"),
            hint='set version = "1.0.0", or list "version" in [project].dynamic '
            "to take it from the build backend (setuptools-scm, hatch-vcs, ...).",
        )
    return StaticVersion(
        normalized(
            version,
            what="[project].version",
            key_path="project.version",
            line=finder.line("version"),
        )
    )


# --------------------------------------------------------------------------- #
# [tool.kivy]
# --------------------------------------------------------------------------- #
def _parse_kivy(raw: dict, finder: _LineFinder, project: ProjectMeta) -> KivyMeta:
    tool = raw.get("tool", {})
    kivy = tool.get("kivy") if isinstance(tool, dict) else None
    if not isinstance(kivy, dict):
        raise ConfigError(
            "missing [tool.kivy] table",
            key_path="tool.kivy",
            hint="run `kivyforge init` to scaffold it.",
        )

    app_dir = _validate_app_dir(kivy.get("app_dir"), finder)

    if "entry_point" in kivy:
        entry_point, entry_function = _validate_entry_point(kivy["entry_point"], finder)
        entry_origin = "[tool.kivy].entry_point"
    else:
        entry_point, entry_function, entry_origin = _gui_script_entry_point(
            project, finder
        )

    orientation = kivy.get("orientation", ["portrait"])
    _validate_orientation(orientation, finder)

    indexes = _parse_indexes(kivy, finder)
    sources = _parse_sources(
        kivy, finder, key_path="tool.kivy.sources", indexes=indexes
    )

    return KivyMeta(
        app_dir=app_dir,
        display_name=kivy.get("display_name"),
        entry_point=entry_point,
        orientation=tuple(orientation),
        entry_function=entry_function,
        entry_origin=entry_origin,
        indexes=indexes,
        sources=tuple(sorted(sources.items())),
    )


#: Index names: letters, digits, ``.``, ``_`` and ``-`` (#86, as uv's).
_INDEX_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _parse_indexes(kivy: dict, finder: _LineFinder) -> tuple[PackageIndex, ...]:
    """``[[tool.kivy.index]]``: named package indexes (#86)."""
    raw = kivy.get("index", [])
    line = finder.line("[[tool.kivy.index]]") or finder.line("index")
    if not isinstance(raw, list) or not all(isinstance(e, dict) for e in raw):
        raise ConfigError(
            "[[tool.kivy.index]] must be an array of tables, each with a name "
            "and a url",
            key_path="tool.kivy.index",
            line=line,
        )
    out: list[PackageIndex] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        key_path = f"tool.kivy.index[{i}]"
        name = entry.get("name")
        if not isinstance(name, str) or not _INDEX_NAME_RE.match(name):
            raise ConfigError(
                f"[[tool.kivy.index]] entry {i + 1} needs a name made of "
                "letters, digits, '.', '_' and '-'",
                key_path=f"{key_path}.name",
                line=line,
            )
        if name.lower() == "pypi":
            raise ConfigError(
                "'pypi' is a reserved index name: it always means "
                "https://pypi.org/simple/, so you can pin a package to it "
                "without declaring it",
                key_path=f"{key_path}.name",
                line=line,
            )
        if name in seen:
            raise ConfigError(
                f"two [[tool.kivy.index]] entries are named {name!r}",
                key_path=f"{key_path}.name",
                line=line,
            )
        seen.add(name)
        url = entry.get("url")
        if not isinstance(url, str):
            raise ConfigError(
                f"index {name!r} needs a url",
                key_path=f"{key_path}.url",
                line=line,
            )
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigError(
                f"index {name!r} has url {url!r}; it must be an http:// or "
                "https:// simple-index URL",
                key_path=f"{key_path}.url",
                line=line,
            )
        if parsed.username or parsed.password:
            raise ConfigError(
                f"index {name!r} has a username or password in its url. The url "
                "is written into the lock file, so it cannot carry credentials",
                key_path=f"{key_path}.url",
                line=line,
            )
        explicit = entry.get("explicit", False)
        if not isinstance(explicit, bool):
            raise ConfigError(
                f"index {name!r}: explicit must be true or false",
                key_path=f"{key_path}.explicit",
                line=line,
            )
        out.append(PackageIndex(name=name, url=url, explicit=explicit))
    return tuple(out)


def _parse_sources(
    table: dict,
    finder: _LineFinder,
    *,
    key_path: str,
    indexes: tuple[PackageIndex, ...],
) -> dict[str, str]:
    """A ``sources`` table: package name to ``{ index = "<name>" }`` (#86)."""
    raw = table.get("sources", {})
    line = finder.table_line(*key_path.split(".")) or finder.line("sources")
    if not isinstance(raw, dict):
        raise ConfigError(
            f'[{key_path}] must be a table of package = {{ index = "NAME" }}',
            key_path=key_path,
            line=line,
        )
    names = ["pypi", *(i.name for i in indexes)]
    out: dict[str, str] = {}
    for package, value in raw.items():
        where = f"{key_path}.{package}"
        if isinstance(value, dict):
            unsupported = [k for k in value if k != "index"]
            if unsupported:
                raise ConfigError(
                    f"[{key_path}] {package} uses {unsupported[0]!r}; kivyforge "
                    'takes only { index = "NAME" }. It locks prebuilt wheels '
                    "from indexes and find_links, never from git, a URL or a "
                    "source path, and a platform's own sources table takes the "
                    "place of uv's marker",
                    key_path=where,
                    line=line,
                )
            index = value.get("index")
        else:
            index = None
        if not isinstance(index, str):
            raise ConfigError(
                f'[{key_path}] {package} must be {{ index = "NAME" }}',
                key_path=where,
                line=line,
            )
        if index not in names:
            close = difflib.get_close_matches(index, names, n=1)
            raise ConfigError(
                f"[{key_path}] pins {package} to index {index!r}, which is not "
                "declared in [[tool.kivy.index]] and is not 'pypi'",
                key_path=where,
                line=line,
                hint=f"did you mean {close[0]!r}?" if close else None,
            )
        out[_canonical_name(package)] = index
    return out


def _with_sources(
    overlay, table: object, finder: _LineFinder, *, platform: str, kivy: KivyMeta
):
    """``overlay`` with its effective ``indexes`` and ``sources`` (#86).

    The shared pins overlaid name by name with the overlay's own; the
    non-explicit named indexes, plus the explicit ones those pins name. Kept
    precise because both are lock inputs: a pin for one platform must not stale
    another platform's lock.
    """
    own = _parse_sources(
        table if isinstance(table, dict) else {},
        finder,
        key_path=f"tool.kivy.{platform}.sources",
        indexes=kivy.indexes,
    )
    pins = {**dict(kivy.sources), **own}
    named = set(pins.values())
    indexes = tuple(i for i in kivy.indexes if not i.explicit or i.name in named)
    return dataclasses.replace(
        overlay, indexes=indexes, sources=tuple(sorted(pins.items()))
    )


def _canonical_name(name: str) -> str:
    """PEP 503 normalization, as the lock compares package names."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _validate_app_dir(app_dir: object, finder: _LineFinder) -> str:
    # Rule 6: app_dir is required and must name a subdirectory.
    if app_dir is None:
        raise ConfigError(
            "missing required [tool.kivy].app_dir",
            key_path="tool.kivy.app_dir",
            hint='set app_dir to a subdirectory such as "src".',
        )
    if not isinstance(app_dir, str) or app_dir.strip() == "":
        raise ConfigError(
            "[tool.kivy].app_dir must be a non-empty string",
            key_path="tool.kivy.app_dir",
            line=finder.line("app_dir"),
        )
    if app_dir == "." or _posix_normpath(app_dir) == ".":
        raise ConfigError(
            'app_dir = "." (project root) is not allowed',
            key_path="tool.kivy.app_dir",
            line=finder.line("app_dir"),
            hint="keep app code in a subdirectory (e.g. src/) so the bundle "
            "excludes .git/, .venv/, and the <app>-ios/ build output.",
        )
    if _is_absolute_source(app_dir):
        raise ConfigError(
            "app_dir must be relative, not an absolute path",
            key_path="tool.kivy.app_dir",
            line=finder.line("app_dir"),
        )
    parts = PurePosixPath(_posix_normpath(app_dir)).parts
    if parts and parts[0] == "..":
        raise ConfigError(
            "app_dir must not escape the project directory",
            key_path="tool.kivy.app_dir",
            line=finder.line("app_dir"),
        )
    return app_dir


def _validate_entry_point(
    entry_point: object, finder: _LineFinder
) -> tuple[str, str | None]:
    """Rule 5: a (dotted) module, optionally ``:object.attr`` -- (module, object).

    Without the ``:`` the module runs as ``__main__``, as it always has; with
    it, the object is called as an installed script calls it (issue #68).
    """
    if not isinstance(entry_point, str) or entry_point == "":
        raise ConfigError(
            "[tool.kivy].entry_point must be a non-empty string",
            key_path="tool.kivy.entry_point",
            line=finder.line("entry_point"),
        )
    module, _, function = entry_point.partition(":")
    if not _is_dotted_identifier(module) or (
        ":" in entry_point and not _is_dotted_identifier(function)
    ):
        raise ConfigError(
            f"entry_point {entry_point!r} is not a valid dotted Python identifier, "
            "optionally followed by :function",
            key_path="tool.kivy.entry_point",
            line=finder.line("entry_point"),
            hint='e.g. "main" to run src/main.py as __main__, or "pkg.app:main" '
            "to call main() from src/pkg/app.py.",
        )
    return module, (function if ":" in entry_point else None)


def _is_dotted_identifier(text: str) -> bool:
    return all(p.isidentifier() and not keyword.iskeyword(p) for p in text.split("."))


#: An object reference's optional extras, which a script ignores (the
#: entry-points spec: consumers "may then ignore them").
_EXTRAS = re.compile(r"\s*\[[^\]]*\]\s*$")


def script_entry_point(value: str) -> str:
    """A script's object reference as ``entry_point`` takes it.

    The spec lets a reference carry extras and spaces around the colon
    (``"pkg.app : main [gui]"``); ``entry_point`` takes neither. Used for the
    suggestion in a config error and by ``kivyforge init``.
    """
    return "".join(_EXTRAS.sub("", value).split())


def _gui_script_entry_point(
    project: ProjectMeta, finder: _LineFinder
) -> tuple[str, str | None, str]:
    """With no ``entry_point``: the only ``[project.gui-scripts]`` entry.

    ``[project.scripts]`` is a console script, which no kivyforge app is, so it
    is never read. Without gui-scripts the default ``main`` holds, as before.
    """
    gui_scripts = [e for e in project.entry_points if e.group == "gui_scripts"]
    line = finder.table_line("project", "gui-scripts") or finder.line("gui-scripts")
    example = script_entry_point(gui_scripts[0].value) if gui_scripts else ""
    hint = (
        "set [tool.kivy].entry_point to the one kivyforge should start, e.g. "
        f'entry_point = "{example}"'
    )
    if gui_scripts and "gui-scripts" in project.dynamic:
        raise ConfigError(
            "[project].dynamic lists gui-scripts, so the build backend may add "
            "entries kivyforge cannot see, and [tool.kivy].entry_point is not set",
            key_path="tool.kivy.entry_point",
            line=line,
            hint=hint + ".",
        )
    if not gui_scripts:
        return DEFAULT_ENTRY_POINT, None, "[tool.kivy].entry_point"
    if len(gui_scripts) > 1:
        names = ", ".join(e.name for e in gui_scripts)
        raise ConfigError(
            f"[project.gui-scripts] has {len(gui_scripts)} entries ({names}) and "
            "[tool.kivy].entry_point is not set",
            key_path="tool.kivy.entry_point",
            line=line,
            hint=hint + "; an app starts one entry point.",
        )
    entry = gui_scripts[0]
    origin = f"[project.gui-scripts] {entry.name}"
    reference = _EXTRAS.sub("", entry.value)
    module, colon, function = (p.strip() for p in reference.partition(":"))
    if not colon:
        raise ConfigError(
            f"{origin} = {entry.value!r} names a module, not a function",
            key_path="project.gui-scripts",
            line=finder.key_line(entry.name, after=line) or line,
            hint="a script names the function it calls (module:function, the "
            "entry-points spec). To run the module as __main__ instead, set "
            f'[tool.kivy].entry_point = "{module}".',
        )
    if not _is_dotted_identifier(module) or not _is_dotted_identifier(function):
        raise ConfigError(
            f"{origin} = {entry.value!r} is not a valid module:function reference",
            key_path="project.gui-scripts",
            line=finder.key_line(entry.name, after=line) or line,
            hint='e.g. "pkg.app:main" to call main() from pkg/app.py.',
        )
    return module, function, origin


def _validate_orientation(orientation: object, finder: _LineFinder) -> None:
    # Rule 7: orientation values must be within the allowed set.
    if not isinstance(orientation, list) or not orientation:
        raise ConfigError(
            "[tool.kivy].orientation must be a non-empty list",
            key_path="tool.kivy.orientation",
            line=finder.line("orientation"),
        )
    bad = [o for o in orientation if o not in VALID_ORIENTATIONS]
    if bad:
        raise ConfigError(
            f"invalid orientation value(s): {', '.join(map(str, bad))}",
            key_path="tool.kivy.orientation",
            line=finder.line("orientation"),
            hint=f"allowed: {', '.join(sorted(VALID_ORIENTATIONS))}.",
        )


# --------------------------------------------------------------------------- #
# [tool.kivy.ios]
# --------------------------------------------------------------------------- #
def _parse_ios(
    raw: dict,
    finder: _LineFinder,
    project: ProjectMeta,
    *,
    project_root: Path | None = None,
) -> IosConfig | None:
    tool = raw.get("tool", {})
    kivy = tool.get("kivy", {}) if isinstance(tool, dict) else {}
    ios = kivy.get("ios") if isinstance(kivy, dict) else None
    if ios is None:
        return None
    if not isinstance(ios, dict):
        raise ConfigError("[tool.kivy.ios] must be a table", key_path="tool.kivy.ios")

    # Rule 3: schema_version required + supported.
    schema_version = ios.get("schema_version")
    if schema_version is None:
        raise ConfigError(
            "missing required [tool.kivy.ios].schema_version",
            key_path="tool.kivy.ios.schema_version",
        )
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        raise ConfigError(
            "[tool.kivy.ios].schema_version must be an integer",
            key_path="tool.kivy.ios.schema_version",
            line=finder.line("schema_version"),
        )
    if schema_version > SUPPORTED_IOS_SCHEMA_VERSION:
        raise ConfigError(
            f"[tool.kivy.ios].schema_version {schema_version} is newer than this "
            f"kivyforge understands (max {SUPPORTED_IOS_SCHEMA_VERSION})",
            key_path="tool.kivy.ios.schema_version",
            line=finder.line("schema_version"),
            hint="upgrade kivyforge.",
        )
    if schema_version < 1:
        raise ConfigError(
            f"unsupported [tool.kivy.ios].schema_version {schema_version}",
            key_path="tool.kivy.ios.schema_version",
            line=finder.line("schema_version"),
        )

    # Rule 4: bundle_id required.
    bundle_id = ios.get("bundle_id")
    if not bundle_id or not isinstance(bundle_id, str):
        raise ConfigError(
            "missing required [tool.kivy.ios].bundle_id",
            key_path="tool.kivy.ios.bundle_id",
            hint='e.g. bundle_id = "org.example.myapp".',
        )
    # A bundle identifier is a UTI: only alphanumerics, hyphen, and period are
    # allowed.  Catch invalid characters (commonly an underscore copied from a
    # Python package name) here rather than as a cryptic Xcode build failure.
    if not re.fullmatch(r"[A-Za-z0-9.-]+", bundle_id):
        raise ConfigError(
            f"invalid character in [tool.kivy.ios].bundle_id {bundle_id!r}",
            key_path="tool.kivy.ios.bundle_id",
            line=finder.line("bundle_id"),
            hint=(
                "bundle identifiers may contain only letters, digits, hyphen "
                "(-), and period (.). Replace underscores with hyphens, e.g. "
                '"org.example.hello-world".'
            ),
        )

    build = ios.get("build", 1)
    if not isinstance(build, int) or isinstance(build, bool):
        raise ConfigError(
            "[tool.kivy.ios].build must be an integer",
            key_path="tool.kivy.ios.build",
            line=finder.line("build"),
        )

    deployment_target = ios.get("deployment_target", DEFAULT_DEPLOYMENT_TARGET)
    if not isinstance(deployment_target, str):
        raise ConfigError(
            "[tool.kivy.ios].deployment_target must be a string",
            key_path="tool.kivy.ios.deployment_target",
            line=finder.line("deployment_target"),
        )

    simulator_archs = _parse_simulator_archs(ios, finder)

    fullscreen = _require_bool(
        ios.get("fullscreen", False),
        key_path="tool.kivy.ios.fullscreen",
        field="fullscreen",
        finder=finder,
    )

    extra_index_urls = ios.get("extra_index_urls", [])
    if not isinstance(extra_index_urls, list) or not all(
        isinstance(u, str) for u in extra_index_urls
    ):
        raise ConfigError(
            "[tool.kivy.ios].extra_index_urls must be a list of strings",
            key_path="tool.kivy.ios.extra_index_urls",
            line=finder.line("extra_index_urls"),
        )

    find_links = _parse_find_links(ios, finder, project_root=project_root)
    exclude = _parse_exclude(ios, finder)

    python_version = _parse_python_version(ios)
    _check_requires_python(project, python_version, finder)

    icons = _parse_icons(ios)
    splash = _parse_splash(ios)
    xcframeworks = _parse_xcframeworks(ios, finder)
    swift_packages = _parse_swift_packages(ios, finder)
    signing = _parse_signing(ios, finder)
    info_plist = _parse_info_plist(ios, finder)
    build_settings = _parse_build_settings(ios, finder)
    python_build_settings = _parse_ios_python_build_settings(ios, finder)
    privacy_source = _parse_privacy(ios)
    entitlements = _parse_entitlements(ios)
    _check_conditional_build_settings(
        build_settings,
        # The same conditions managed_settings() emits these under.
        managed={
            "ASSETCATALOG_COMPILER_APPICON_NAME": bool(icons.source),
            "CODE_SIGN_ENTITLEMENTS": bool(entitlements),
        },
        finder=finder,
    )
    include_files = _parse_include_files(
        ios, platform="ios", root_name=".app", project_root=project_root
    )

    return IosConfig(
        schema_version=schema_version,
        bundle_id=bundle_id,
        build=build,
        deployment_target=deployment_target,
        simulator_archs=simulator_archs,
        fullscreen=fullscreen,
        extra_index_urls=tuple(extra_index_urls),
        find_links=tuple(find_links),
        exclude=tuple(exclude),
        python_version=python_version,
        icons=icons,
        splash=splash,
        xcframeworks=tuple(xcframeworks),
        swift_packages=tuple(swift_packages),
        entitlements=entitlements,
        signing=signing,
        privacy_manifest_source=privacy_source,
        info_plist=info_plist,
        build_settings=build_settings,
        python_build_settings=python_build_settings,
        include_files=tuple(include_files),
    )


# --------------------------------------------------------------------------- #
# [tool.kivy.macos]
# --------------------------------------------------------------------------- #
def _parse_macos(
    raw: dict,
    finder: _LineFinder,
    project: ProjectMeta,
    *,
    project_root: Path | None = None,
) -> MacosConfig | None:
    tool = raw.get("tool", {})
    kivy = tool.get("kivy", {}) if isinstance(tool, dict) else {}
    macos = kivy.get("macos") if isinstance(kivy, dict) else None
    if macos is None:
        return None
    if not isinstance(macos, dict):
        raise ConfigError(
            "[tool.kivy.macos] must be a table", key_path="tool.kivy.macos"
        )

    schema_version = _parse_platform_schema_version(
        macos,
        finder,
        key_path="tool.kivy.macos.schema_version",
        supported=SUPPORTED_MACOS_SCHEMA_VERSION,
    )

    bundle_id = macos.get("bundle_id")
    if not bundle_id or not isinstance(bundle_id, str):
        raise ConfigError(
            "missing required [tool.kivy.macos].bundle_id",
            key_path="tool.kivy.macos.bundle_id",
            hint='e.g. bundle_id = "org.example.myapp".',
        )
    if not re.fullmatch(r"[A-Za-z0-9.-]+", bundle_id):
        raise ConfigError(
            f"invalid character in [tool.kivy.macos].bundle_id {bundle_id!r}",
            key_path="tool.kivy.macos.bundle_id",
            line=finder.line("bundle_id"),
            hint=(
                "bundle identifiers may contain only letters, digits, hyphen "
                "(-), and period (.). Replace underscores with hyphens, e.g. "
                '"org.example.hello-world".'
            ),
        )

    build = macos.get("build", 1)
    if not isinstance(build, int) or isinstance(build, bool):
        raise ConfigError(
            "[tool.kivy.macos].build must be an integer",
            key_path="tool.kivy.macos.build",
            line=finder.line("build"),
        )

    minimum_system_version = macos.get("minimum_system_version")
    if minimum_system_version is not None and not isinstance(
        minimum_system_version, str
    ):
        raise ConfigError(
            "[tool.kivy.macos].minimum_system_version must be a string",
            key_path="tool.kivy.macos.minimum_system_version",
            line=finder.line("minimum_system_version"),
        )

    archs = _parse_macos_archs(macos, finder)

    extra_index_urls = macos.get("extra_index_urls", [])
    if not isinstance(extra_index_urls, list) or not all(
        isinstance(u, str) for u in extra_index_urls
    ):
        raise ConfigError(
            "[tool.kivy.macos].extra_index_urls must be a list of strings",
            key_path="tool.kivy.macos.extra_index_urls",
            line=finder.line("extra_index_urls"),
        )

    find_links = _parse_platform_find_links(
        macos,
        finder,
        key_path="tool.kivy.macos.find_links",
        project_root=project_root,
    )
    exclude = _parse_platform_exclude(macos, finder, key_path="tool.kivy.macos.exclude")

    python_version = _parse_platform_python_version(
        macos, key_path="tool.kivy.macos.python"
    )
    _check_requires_python_generic(
        project,
        python_version,
        finder,
        key_path="tool.kivy.macos.python.version",
    )

    icons = _parse_platform_icons(macos, key_path="tool.kivy.macos.icons")
    entitlements = _parse_macos_entitlements(macos)
    signing = _parse_macos_signing(macos, finder)
    _check_macos_entitlements_notarizable(entitlements, signing, finder)
    binaries = _parse_native_binaries(macos, "macos", finder)
    swift_packages = _parse_swift_packages(macos, finder, platform="macos")
    build_settings = _parse_desktop_build_settings(
        macos.get("build_settings"), "tool.kivy.macos.build_settings", finder
    )
    include_files = _parse_include_files(
        macos,
        platform="macos",
        root_name="bundle's Contents/",
        project_root=project_root,
        allowed_roots=MACOS_INCLUDE_ROOTS,
    )
    info_plist = _parse_info_plist(
        macos, finder, platform="macos", managed=MANAGED_MACOS_INFO_PLIST_KEYS
    )

    return MacosConfig(
        schema_version=schema_version,
        bundle_id=bundle_id,
        build=build,
        minimum_system_version=minimum_system_version,
        archs=archs,
        extra_index_urls=tuple(extra_index_urls),
        find_links=tuple(find_links),
        exclude=tuple(exclude),
        python_version=python_version,
        icons=icons,
        entitlements=entitlements,
        signing=signing,
        binaries=tuple(binaries),
        swift_packages=tuple(swift_packages),
        build_settings=build_settings,
        include_files=tuple(include_files),
        info_plist=info_plist,
    )


def _parse_macos_entitlements(macos: dict) -> dict[str, object]:
    ent = macos.get("entitlements")
    if ent is None:
        return {}
    if not isinstance(ent, dict):
        raise ConfigError(
            "[tool.kivy.macos.entitlements] must be a table",
            key_path="tool.kivy.macos.entitlements",
        )
    return dict(ent)


def _check_macos_entitlements_notarizable(
    entitlements: dict[str, object],
    signing: MacosSigningConfig,
    finder: _LineFinder,
) -> None:
    """Reject ``get-task-allow: true`` when Developer ID signing is configured.

    Apple's notary service always rejects a submission carrying this
    entitlement ("The executable requests the com.apple.security.get-task-
    allow entitlement.") — see "Resolving common notarization issues". It's
    only meaningful for local-debug (ad-hoc) builds, which never receive
    ``[tool.kivy.macos.entitlements]`` (see ``sign_bundle_adhoc``), so this is
    only checked once Developer ID signing is configured.
    """
    if not signing.configured:
        return
    key = "com.apple.security.get-task-allow"
    if entitlements.get(key) is True:
        raise ConfigError(
            f"[tool.kivy.macos.entitlements] sets {key!r} to true, but "
            "Developer ID signing is configured",
            key_path=f"tool.kivy.macos.entitlements.{key}",
            line=finder.line(key),
            hint="notarization always rejects this entitlement; remove it (or "
            "set it to false) before packaging for distribution.",
        )


def _parse_macos_signing(macos: dict, finder: _LineFinder) -> MacosSigningConfig:
    signing = macos.get("signing")
    if signing is None:
        return MacosSigningConfig()
    if not isinstance(signing, dict):
        raise ConfigError(
            "[tool.kivy.macos.signing] must be a table",
            key_path="tool.kivy.macos.signing",
        )
    for key in ("identity", "team_id", "notary_profile"):
        value = signing.get(key, "")
        if not isinstance(value, str):
            raise ConfigError(
                f"[tool.kivy.macos.signing].{key} must be a string",
                key_path=f"tool.kivy.macos.signing.{key}",
                line=finder.line(key),
            )
    return MacosSigningConfig(
        identity=signing.get("identity", ""),
        team_id=signing.get("team_id", ""),
        notary_profile=signing.get("notary_profile", ""),
    )


def _parse_macos_archs(macos: dict, finder: _LineFinder) -> tuple[str, ...]:
    raw = macos.get("archs")
    if raw is None:
        return DEFAULT_MACOS_ARCHS
    line = finder.line("archs")
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise ConfigError(
            "[tool.kivy.macos].archs must be a list of strings",
            key_path="tool.kivy.macos.archs",
            line=line,
        )
    if not raw:
        raise ConfigError(
            "[tool.kivy.macos].archs must not be empty",
            key_path="tool.kivy.macos.archs",
            line=line,
            hint='"arm64" is the only supported macOS arch.',
        )
    if "x86_64" in raw:
        raise ConfigError(
            "[tool.kivy.macos].archs no longer supports x86_64; kivyforge builds "
            "arm64-only macOS apps",
            key_path="tool.kivy.macos.archs",
            line=line,
            hint=(
                'set archs = ["arm64"] (or drop the key — arm64 is the default). '
                "macOS 27 stops installing on Intel hardware and macOS 28 removes "
                "Rosetta, so an x86_64 slice is one nothing can run or validate. "
                "universal2 *wheels* are still resolved normally — this is the "
                "build target, not the wheel tag."
            ),
        )
    unknown = [a for a in raw if a not in VALID_MACOS_ARCHS]
    if unknown:
        valid = ", ".join(sorted(VALID_MACOS_ARCHS))
        raise ConfigError(
            f"unknown macOS arch(es) {unknown} in [tool.kivy.macos].archs",
            key_path="tool.kivy.macos.archs",
            line=line,
            hint=f"valid values are: {valid}.",
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for arch in raw:
        if arch not in seen:
            seen.add(arch)
            ordered.append(arch)
    return tuple(ordered)


# --------------------------------------------------------------------------- #
# [tool.kivy.linux]
# --------------------------------------------------------------------------- #
def _parse_linux(
    raw: dict,
    finder: _LineFinder,
    project: ProjectMeta,
    *,
    project_root: Path | None = None,
) -> LinuxConfig | None:
    tool = raw.get("tool", {})
    kivy = tool.get("kivy", {}) if isinstance(tool, dict) else {}
    linux = kivy.get("linux") if isinstance(kivy, dict) else None
    if linux is None:
        return None
    if not isinstance(linux, dict):
        raise ConfigError(
            "[tool.kivy.linux] must be a table", key_path="tool.kivy.linux"
        )

    schema_version = _parse_platform_schema_version(
        linux,
        finder,
        key_path="tool.kivy.linux.schema_version",
        supported=SUPPORTED_LINUX_SCHEMA_VERSION,
    )

    app_id = linux.get("app_id")
    if not app_id or not isinstance(app_id, str):
        raise ConfigError(
            "missing required [tool.kivy.linux].app_id",
            key_path="tool.kivy.linux.app_id",
            hint='e.g. app_id = "org.example.myapp".',
        )
    # app_id names the <app_id>.desktop file, Icon= key, and StartupWMClass;
    # restrict it to a valid .desktop basename (mirrors macOS bundle_id).
    if not re.fullmatch(r"[A-Za-z0-9.-]+", app_id):
        raise ConfigError(
            f"invalid character in [tool.kivy.linux].app_id {app_id!r}",
            key_path="tool.kivy.linux.app_id",
            line=finder.line("app_id"),
            hint=(
                "app_id may contain only letters, digits, hyphen (-), and period "
                '(.). Replace underscores with hyphens, e.g. "org.example.hello".'
            ),
        )

    glibc_floor = linux.get("glibc_floor")
    if glibc_floor is not None and not isinstance(glibc_floor, str):
        raise ConfigError(
            "[tool.kivy.linux].glibc_floor must be a string",
            key_path="tool.kivy.linux.glibc_floor",
            line=finder.line("glibc_floor"),
        )

    archs = _parse_linux_archs(linux, finder)

    extra_index_urls = linux.get("extra_index_urls", [])
    if not isinstance(extra_index_urls, list) or not all(
        isinstance(u, str) for u in extra_index_urls
    ):
        raise ConfigError(
            "[tool.kivy.linux].extra_index_urls must be a list of strings",
            key_path="tool.kivy.linux.extra_index_urls",
            line=finder.line("extra_index_urls"),
        )

    find_links = _parse_platform_find_links(
        linux,
        finder,
        key_path="tool.kivy.linux.find_links",
        project_root=project_root,
    )
    exclude = _parse_platform_exclude(linux, finder, key_path="tool.kivy.linux.exclude")

    python_version = _parse_platform_python_version(
        linux, key_path="tool.kivy.linux.python"
    )
    _check_requires_python_generic(
        project,
        python_version,
        finder,
        key_path="tool.kivy.linux.python.version",
    )

    icons = _parse_platform_icons(linux, key_path="tool.kivy.linux.icons")
    desktop = _parse_desktop(linux, finder)
    binaries = _parse_native_binaries(linux, "linux", finder)
    build_settings = _parse_desktop_build_settings(
        linux.get("build_settings"), "tool.kivy.linux.build_settings", finder
    )

    return LinuxConfig(
        schema_version=schema_version,
        app_id=app_id,
        glibc_floor=glibc_floor,
        archs=archs,
        extra_index_urls=tuple(extra_index_urls),
        find_links=tuple(find_links),
        exclude=tuple(exclude),
        python_version=python_version,
        icons=icons,
        desktop=desktop,
        binaries=tuple(binaries),
        build_settings=build_settings,
    )


def _parse_linux_archs(linux: dict, finder: _LineFinder) -> tuple[str, ...]:
    raw = linux.get("archs")
    if raw is None:
        return DEFAULT_LINUX_ARCHS
    line = finder.line("archs")
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise ConfigError(
            "[tool.kivy.linux].archs must be a list of strings",
            key_path="tool.kivy.linux.archs",
            line=line,
        )
    if not raw:
        raise ConfigError(
            "[tool.kivy.linux].archs must not be empty",
            key_path="tool.kivy.linux.archs",
            line=line,
            hint='supported: "x86_64", "aarch64".',
        )
    unknown = [a for a in raw if a not in VALID_LINUX_ARCHS]
    if unknown:
        valid = ", ".join(sorted(VALID_LINUX_ARCHS))
        raise ConfigError(
            f"unsupported Linux arch(es) {unknown} in [tool.kivy.linux].archs",
            key_path="tool.kivy.linux.archs",
            line=line,
            hint=f"supported: {valid}.",
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for arch in raw:
        if arch not in seen:
            seen.add(arch)
            ordered.append(arch)
    return tuple(ordered)


def _parse_desktop(linux: dict, finder: _LineFinder) -> DesktopConfig:
    desktop = linux.get("desktop")
    if desktop is None:
        return DesktopConfig()
    if not isinstance(desktop, dict):
        raise ConfigError(
            "[tool.kivy.linux.desktop] must be a table",
            key_path="tool.kivy.linux.desktop",
        )
    raw = desktop.get("categories")
    if raw is None:
        return DesktopConfig()
    if not isinstance(raw, list) or not all(isinstance(c, str) and c for c in raw):
        raise ConfigError(
            "[tool.kivy.linux.desktop].categories must be a list of non-empty strings",
            key_path="tool.kivy.linux.desktop.categories",
            line=finder.line("categories"),
        )
    # Categories must be freedesktop *main* categories (linux-spec); reject typos
    # here so an invalid value never ships in a .desktop that breaks menu/search
    # integration (also enforced by desktop-file-validate at build/package time).
    unknown = [c for c in raw if c not in FREEDESKTOP_MAIN_CATEGORIES]
    if unknown:
        valid = ", ".join(sorted(FREEDESKTOP_MAIN_CATEGORIES))
        raise ConfigError(
            f"invalid [tool.kivy.linux.desktop].categories value(s): "
            f"{', '.join(unknown)}",
            key_path="tool.kivy.linux.desktop.categories",
            line=finder.line("categories"),
            hint=f"use freedesktop main categories: {valid}.",
        )
    return DesktopConfig(categories=tuple(raw) or DEFAULT_DESKTOP_CATEGORIES)


# --------------------------------------------------------------------------- #
# [tool.kivy.windows]
# --------------------------------------------------------------------------- #
def _parse_windows(
    raw: dict,
    finder: _LineFinder,
    project: ProjectMeta,
    *,
    project_root: Path | None = None,
) -> WindowsConfig | None:
    tool = raw.get("tool", {})
    kivy = tool.get("kivy", {}) if isinstance(tool, dict) else {}
    windows = kivy.get("windows") if isinstance(kivy, dict) else None
    if windows is None:
        return None
    if not isinstance(windows, dict):
        raise ConfigError(
            "[tool.kivy.windows] must be a table", key_path="tool.kivy.windows"
        )

    schema_version = _parse_platform_schema_version(
        windows,
        finder,
        key_path="tool.kivy.windows.schema_version",
        supported=SUPPORTED_WINDOWS_SCHEMA_VERSION,
    )

    app_id = _validate_windows_app_id(windows.get("app_id"), finder)
    archs = _parse_windows_archs(windows, finder)

    extra_index_urls = windows.get("extra_index_urls", [])
    if not isinstance(extra_index_urls, list) or not all(
        isinstance(u, str) for u in extra_index_urls
    ):
        raise ConfigError(
            "[tool.kivy.windows].extra_index_urls must be a list of strings",
            key_path="tool.kivy.windows.extra_index_urls",
            line=finder.line("extra_index_urls"),
        )

    find_links = _parse_platform_find_links(
        windows,
        finder,
        key_path="tool.kivy.windows.find_links",
        project_root=project_root,
    )
    exclude = _parse_platform_exclude(
        windows, finder, key_path="tool.kivy.windows.exclude"
    )

    python_version = _parse_platform_python_version(
        windows, key_path="tool.kivy.windows.python"
    )
    _check_requires_python_generic(
        project,
        python_version,
        finder,
        key_path="tool.kivy.windows.python.version",
    )

    icons = _parse_platform_icons(windows, key_path="tool.kivy.windows.icons")
    signing = _parse_windows_signing(windows, finder)
    binaries = _parse_native_binaries(windows, "windows", finder)
    build_settings = _parse_desktop_build_settings(
        windows.get("build_settings"), "tool.kivy.windows.build_settings", finder
    )

    return WindowsConfig(
        schema_version=schema_version,
        app_id=app_id,
        archs=archs,
        extra_index_urls=tuple(extra_index_urls),
        find_links=tuple(find_links),
        exclude=tuple(exclude),
        python_version=python_version,
        icons=icons,
        signing=signing,
        binaries=tuple(binaries),
        build_settings=build_settings,
    )


def _validate_windows_app_id(app_id: object, finder: _LineFinder) -> str:
    # app_id is the Windows AppUserModelID. Enforce only Microsoft's *hard*
    # constraints — no spaces, ≤128 characters (windows-spec). Pascal-case /
    # period-delimited style is a doctor WARNING, not a config-time error, and
    # hyphens are allowed. This is a different identifier from the Linux
    # reverse-DNS app_id and the macOS bundle_id, so it does not mirror theirs.
    if not app_id or not isinstance(app_id, str):
        raise ConfigError(
            "missing required [tool.kivy.windows].app_id",
            key_path="tool.kivy.windows.app_id",
            hint='e.g. app_id = "Example.MyApp" (AppUserModelID).',
        )
    if " " in app_id:
        raise ConfigError(
            f"[tool.kivy.windows].app_id {app_id!r} must not contain spaces",
            key_path="tool.kivy.windows.app_id",
            line=finder.line("app_id"),
            hint="an AppUserModelID may not contain spaces; use a compact "
            'identifier such as "Example.MyApp".',
        )
    if len(app_id) > WINDOWS_APP_ID_MAX_LENGTH:
        raise ConfigError(
            f"[tool.kivy.windows].app_id is {len(app_id)} characters; the "
            f"AppUserModelID maximum is {WINDOWS_APP_ID_MAX_LENGTH}",
            key_path="tool.kivy.windows.app_id",
            line=finder.line("app_id"),
        )
    return app_id


def _parse_windows_archs(windows: dict, finder: _LineFinder) -> tuple[str, ...]:
    raw = windows.get("archs")
    if raw is None:
        return DEFAULT_WINDOWS_ARCHS
    line = finder.line("archs")
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise ConfigError(
            "[tool.kivy.windows].archs must be a list of strings",
            key_path="tool.kivy.windows.archs",
            line=line,
        )
    if not raw:
        raise ConfigError(
            "[tool.kivy.windows].archs must not be empty",
            key_path="tool.kivy.windows.archs",
            line=line,
            hint='only "amd64" is supported this phase.',
        )
    # arm64: the "win-arm64 is planned" hint + the amd64-only validation relax
    # automatically once VALID_WINDOWS_ARCHS gains "arm64". See arm64-windows.md §1.
    unknown = [a for a in raw if a not in VALID_WINDOWS_ARCHS]
    if unknown:
        valid = ", ".join(sorted(VALID_WINDOWS_ARCHS))
        raise ConfigError(
            f"unsupported Windows arch(es) {unknown} in [tool.kivy.windows].archs",
            key_path="tool.kivy.windows.archs",
            line=line,
            hint=f"only {valid} is supported this phase (win-arm64 is planned).",
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for arch in raw:
        if arch not in seen:
            seen.add(arch)
            ordered.append(arch)
    return tuple(ordered)


def _parse_windows_signing(windows: dict, finder: _LineFinder) -> WindowsSigningConfig:
    signing = windows.get("signing")
    if signing is None:
        return WindowsSigningConfig()
    if not isinstance(signing, dict):
        raise ConfigError(
            "[tool.kivy.windows.signing] must be a table",
            key_path="tool.kivy.windows.signing",
        )
    for key in ("thumbprint", "timestamp_url", "store_scope"):
        value = signing.get(key, "")
        if not isinstance(value, str):
            raise ConfigError(
                f"[tool.kivy.windows.signing].{key} must be a string",
                key_path=f"tool.kivy.windows.signing.{key}",
                line=finder.line(key),
            )
    store_scope = signing.get("store_scope", DEFAULT_WINDOWS_STORE_SCOPE)
    if store_scope not in VALID_WINDOWS_STORE_SCOPES:
        valid = ", ".join(sorted(VALID_WINDOWS_STORE_SCOPES))
        raise ConfigError(
            f"[tool.kivy.windows.signing].store_scope {store_scope!r} is invalid",
            key_path="tool.kivy.windows.signing.store_scope",
            line=finder.line("store_scope"),
            hint=f"valid values are: {valid}.",
        )
    return WindowsSigningConfig(
        thumbprint=signing.get("thumbprint", ""),
        timestamp_url=signing.get("timestamp_url", DEFAULT_WINDOWS_TIMESTAMP_URL),
        store_scope=store_scope,
    )


# --------------------------------------------------------------------------- #
# [tool.kivy.android]  (android/01, validation rules 1-22)
# --------------------------------------------------------------------------- #

_JAVA_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _parse_android(
    raw: dict,
    finder: _LineFinder,
    project: ProjectMeta,
    *,
    project_root: Path | None = None,
) -> AndroidConfig | None:
    tool = raw.get("tool", {})
    kivy = tool.get("kivy", {}) if isinstance(tool, dict) else {}
    android = kivy.get("android") if isinstance(kivy, dict) else None
    if android is None:
        return None
    if not isinstance(android, dict):
        raise ConfigError(
            "[tool.kivy.android] must be a table", key_path="tool.kivy.android"
        )

    schema_version = _parse_platform_schema_version(
        android,
        finder,
        key_path="tool.kivy.android.schema_version",
        supported=SUPPORTED_ANDROID_SCHEMA_VERSION,
    )
    package = _validate_android_package(android.get("package"), finder)
    build = _parse_android_build_counter(android, finder)
    version_code = _parse_android_version_code(android, finder, project, build=build)
    min_sdk, target_sdk, compile_sdk = _parse_android_sdk_levels(android, finder)
    kivy_generation = _parse_android_kivy_generation(android, finder)
    ndk = _parse_android_ndk(android, finder)
    abis = _parse_android_abis(android, finder)

    extra_index_urls = android.get("extra_index_urls", [])
    if not isinstance(extra_index_urls, list) or not all(
        isinstance(u, str) for u in extra_index_urls
    ):
        raise ConfigError(
            "[tool.kivy.android].extra_index_urls must be a list of strings",
            key_path="tool.kivy.android.extra_index_urls",
            line=finder.line("extra_index_urls"),
        )

    find_links = _parse_platform_find_links(
        android,
        finder,
        key_path="tool.kivy.android.find_links",
        project_root=project_root,
    )
    exclude = _parse_platform_exclude(
        android, finder, key_path="tool.kivy.android.exclude"
    )

    base_theme = android.get("base_theme", DEFAULT_ANDROID_BASE_THEME)
    if not isinstance(base_theme, str) or not base_theme.strip():
        raise ConfigError(
            "[tool.kivy.android].base_theme must be a non-empty string",
            key_path="tool.kivy.android.base_theme",
            line=finder.line("base_theme"),
        )
    fullscreen = _require_bool(
        android.get("fullscreen", False),
        key_path="tool.kivy.android.fullscreen",
        field="fullscreen",
        finder=finder,
    )
    main_activity = _parse_android_main_activity(android, finder)

    python = _parse_android_python(android, finder)
    _check_requires_python_generic(
        project,
        python.version,
        finder,
        key_path="tool.kivy.android.python.version",
    )

    permissions = _parse_android_permissions(
        android, finder, min_sdk=min_sdk, compile_sdk=compile_sdk
    )
    icons = _parse_android_icons(android, finder)
    splash = _parse_android_splash(android, finder)
    aars = _parse_android_archives(android, "aars", finder)
    jars = _parse_android_archives(android, "jars", finder)
    gradle = _parse_android_gradle(android, finder)
    include_files = _parse_include_files(
        android,
        platform="android",
        root_name="generated project",
        project_root=project_root,
    )
    src = _parse_android_src(android, finder, project_root=project_root)
    services = _parse_android_services(android, finder)
    activities = _parse_android_activities(android, finder)
    intent_filters = _parse_android_intent_filters(android, finder)
    manifest = _parse_android_manifest(android, finder)
    signing = _parse_android_signing(android, finder)
    gradle_properties = _parse_android_gradle_properties(android, finder)
    proguard = _parse_android_proguard(android, finder, project_root=project_root)
    build_settings = _parse_android_build_settings(android, finder)

    return AndroidConfig(
        schema_version=schema_version,
        package=package,
        version_code=version_code,
        build=build,
        min_sdk=min_sdk,
        target_sdk=target_sdk,
        compile_sdk=compile_sdk,
        kivy_generation=kivy_generation,
        ndk=ndk,
        abis=abis,
        extra_index_urls=tuple(extra_index_urls),
        find_links=tuple(find_links),
        exclude=tuple(exclude),
        base_theme=base_theme,
        fullscreen=fullscreen,
        main_activity=main_activity,
        python=python,
        permissions=permissions,
        icons=icons,
        splash=splash,
        aars=tuple(aars),
        jars=tuple(jars),
        gradle=gradle,
        include_files=tuple(include_files),
        src=src,
        services=tuple(services),
        activities=tuple(activities),
        intent_filters=tuple(intent_filters),
        manifest=manifest,
        signing=signing,
        gradle_properties=gradle_properties,
        proguard=proguard,
        build_settings=build_settings,
    )


def _validate_android_package(package: object, finder: _LineFinder) -> str:
    # Rule 4: the applicationId — >= 2 dot-separated Java-identifier segments.
    if not package or not isinstance(package, str):
        raise ConfigError(
            "missing required [tool.kivy.android].package",
            key_path="tool.kivy.android.package",
            hint='e.g. package = "org.example.myapp" (the Android applicationId).',
        )
    segments = package.split(".")
    if len(segments) < 2 or not all(_JAVA_IDENT_RE.match(s) for s in segments):
        raise ConfigError(
            f"[tool.kivy.android].package {package!r} is not a valid Android "
            "package name",
            key_path="tool.kivy.android.package",
            line=finder.line("package"),
            hint="use >= 2 dot-separated Java-identifier segments, e.g. "
            '"org.example.myapp".',
        )
    return package


def _parse_android_main_activity(android: dict, finder: _LineFinder) -> str | None:
    # Rule 22: a fully qualified top-level class outside the bootstrap's
    # packages; the default spelled out means the default.
    raw = android.get("main_activity")
    if raw is None or raw == ANDROID_BOOTSTRAP_ACTIVITY:
        return None
    key_path = "tool.kivy.android.main_activity"
    line = finder.line("main_activity")
    package = android.get("package") or "org.example.myapp"
    segments = raw.split(".") if isinstance(raw, str) else []
    if len(segments) < 2 or not all(_JAVA_IDENT_RE.match(s) for s in segments):
        if isinstance(raw, str) and raw.startswith("."):
            hint = (
                "write the full class name: kivyforge writes the manifest, so "
                "nothing resolves the leading-dot shorthand. e.g. "
                f'main_activity = "{package}{raw}".'
            )
        else:
            hint = f'e.g. main_activity = "{package}.MainActivity".'
        raise ConfigError(
            f"[tool.kivy.android].main_activity {raw!r} is not a fully qualified "
            "Java class name",
            key_path=key_path,
            line=line,
            hint=hint,
        )
    if "$" in raw:
        # The manifest names a nested class Outer$Inner and Java source names
        # it Outer.Inner, so the compile-time check could not name the class
        # the manifest launches.
        raise ConfigError(
            f"[tool.kivy.android].main_activity {raw!r} names a nested class",
            key_path=key_path,
            line=line,
            hint="the launcher must be a top-level class, e.g. "
            f'main_activity = "{package}.MainActivity".',
        )
    for namespace in ANDROID_BOOTSTRAP_NAMESPACES:
        if segments[: namespace.count(".") + 1] == namespace.split("."):
            raise ConfigError(
                f"[tool.kivy.android].main_activity {raw!r} is in {namespace}, "
                "a package the generated bootstrap owns",
                key_path=key_path,
                line=line,
                hint="put your subclass of org.kivy.android.PythonActivity in "
                f'your app\'s own package, e.g. "{package}.MainActivity".',
            )
    return raw


def _parse_android_build_counter(android: dict, finder: _LineFinder) -> int:
    build = android.get("build", 0)
    if isinstance(build, bool) or not isinstance(build, int) or not 0 <= build <= 99:
        raise ConfigError(
            "[tool.kivy.android].build must be an integer in 0-99",
            key_path="tool.kivy.android.build",
            line=finder.line("build"),
            hint='build is the re-upload counter used only when version_code = "auto".',
        )
    return build


def _parse_android_version_code(
    android: dict, finder: _LineFinder, project: ProjectMeta, *, build: int
) -> int | AutoVersionCode:
    # Rule 20: a positive integer used verbatim, or "auto" derived from
    # [project].version as MAJOR*1_000_000 + MINOR*10_000 + PATCH*100 + build.
    raw = android.get("version_code", 1)
    line = finder.line("version_code")
    if isinstance(raw, bool):
        raw = None  # bool is an int subclass; force the type error below
    if isinstance(raw, int):
        if raw < 1:
            raise ConfigError(
                "[tool.kivy.android].version_code must be a positive integer",
                key_path="tool.kivy.android.version_code",
                line=line,
            )
        if raw > ANDROID_VERSION_CODE_CEILING:
            raise ConfigError(
                f"[tool.kivy.android].version_code {raw} exceeds Google Play's "
                f"ceiling of {ANDROID_VERSION_CODE_CEILING:,}",
                key_path="tool.kivy.android.version_code",
                line=line,
            )
        return raw
    if raw == "auto":
        auto = AutoVersionCode(build=build, line=line)
        # A static version can be checked now, so doctor and lock keep reporting
        # a pre-release one as they always have. A dynamic version has no value
        # until a build resolves it; the code is computed then, from whatever
        # version that build uses (an override included).
        if isinstance(project.version, StaticVersion):
            android_auto_version_code(project.version.value, auto)
        return auto
    raise ConfigError(
        "[tool.kivy.android].version_code must be a positive integer or the "
        'string "auto"',
        key_path="tool.kivy.android.version_code",
        line=line,
    )


def _parse_android_sdk_levels(
    android: dict, finder: _LineFinder
) -> tuple[int, int, int]:
    # Rule 8: min_sdk >= 24; target_sdk >= min_sdk; compile_sdk >= target_sdk.
    def _level(key: str, default: int) -> int:
        value = android.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(
                f"[tool.kivy.android].{key} must be an integer",
                key_path=f"tool.kivy.android.{key}",
                line=finder.line(key),
            )
        return value

    min_sdk = _level("min_sdk", DEFAULT_ANDROID_MIN_SDK)
    target_sdk = _level("target_sdk", DEFAULT_ANDROID_TARGET_SDK)
    compile_sdk = _level("compile_sdk", target_sdk)
    if min_sdk < ANDROID_MIN_SDK_FLOOR:
        raise ConfigError(
            f"[tool.kivy.android].min_sdk {min_sdk} is below the floor of "
            f"{ANDROID_MIN_SDK_FLOOR}",
            key_path="tool.kivy.android.min_sdk",
            line=finder.line("min_sdk"),
            hint="API 24 is the first level with RUNPATH and the python.org "
            "runtime / android wheel-tag floor (android/01 §min_sdk).",
        )
    if target_sdk < min_sdk:
        raise ConfigError(
            f"[tool.kivy.android].target_sdk {target_sdk} is below min_sdk {min_sdk}",
            key_path="tool.kivy.android.target_sdk",
            line=finder.line("target_sdk"),
        )
    if compile_sdk < target_sdk:
        raise ConfigError(
            f"[tool.kivy.android].compile_sdk {compile_sdk} is below target_sdk "
            f"{target_sdk}",
            key_path="tool.kivy.android.compile_sdk",
            line=finder.line("compile_sdk"),
        )
    return min_sdk, target_sdk, compile_sdk


def _parse_android_kivy_generation(android: dict, finder: _LineFinder) -> int:
    # Rule 9.
    generation = android.get("kivy_generation", DEFAULT_ANDROID_KIVY_GENERATION)
    if isinstance(generation, bool) or generation not in VALID_ANDROID_KIVY_GENERATIONS:
        raise ConfigError(
            f"[tool.kivy.android].kivy_generation must be 2 or 3, got {generation!r}",
            key_path="tool.kivy.android.kivy_generation",
            line=finder.line("kivy_generation"),
            hint="kivy_generation = 2 targets Kivy 2.3.1 (SDL2); "
            "kivy_generation = 3 targets Kivy 3.0 (SDL3).",
        )
    return generation


def _parse_android_ndk(android: dict, finder: _LineFinder) -> int:
    # A major version only (issue #227); the table maps it to a full version.
    major = android.get("ndk", DEFAULT_ANDROID_NDK)
    # type() rather than isinstance(): bool is an int, and 28.0 == 28.
    if type(major) is not int or major not in ANDROID_NDK_VERSIONS:
        supported = ", ".join(str(m) for m in sorted(ANDROID_NDK_VERSIONS))
        raise ConfigError(
            f"[tool.kivy.android].ndk must be one of {supported}, got {major!r}",
            key_path="tool.kivy.android.ndk",
            line=finder.line("ndk"),
            hint=f"give the NDK major version as an integer, such as "
            f"ndk = {DEFAULT_ANDROID_NDK}; leave it unset for the default "
            f"({DEFAULT_ANDROID_NDK}).",
        )
    return major


def _parse_android_abis(android: dict, finder: _LineFinder) -> tuple[str, ...]:
    # Rule 10: non-empty subset of the 64-bit ABI set.
    raw = android.get("abis")
    if raw is None:
        return DEFAULT_ANDROID_ABIS
    line = finder.line("abis")
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise ConfigError(
            "[tool.kivy.android].abis must be a list of strings",
            key_path="tool.kivy.android.abis",
            line=line,
        )
    if not raw:
        raise ConfigError(
            "[tool.kivy.android].abis must not be empty",
            key_path="tool.kivy.android.abis",
            line=line,
        )
    unknown = [a for a in raw if a not in VALID_ANDROID_ABIS]
    if unknown:
        thirty_two = [a for a in unknown if a in ("armeabi_v7a", "armeabi-v7a", "x86")]
        hint = (
            "the python.org Android runtime is 64-bit only, so 32-bit ABIs are "
            "rejected permanently (android/01 §ABIs)."
            if thirty_two
            else 'valid ABIs are "arm64_v8a" and "x86_64" (wheel-tag spelling).'
        )
        raise ConfigError(
            f"unsupported Android ABI(s) {unknown} in [tool.kivy.android].abis",
            key_path="tool.kivy.android.abis",
            line=line,
            hint=hint,
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for abi in raw:
        if abi not in seen:
            seen.add(abi)
            ordered.append(abi)
    return tuple(ordered)


def _parse_android_python(android: dict, finder: _LineFinder) -> AndroidPythonConfig:
    # Rule 11: [tool.kivy.android.python].version is required.
    version = _parse_platform_python_version(
        android, key_path="tool.kivy.android.python"
    )
    if version is None:
        raise ConfigError(
            "missing required [tool.kivy.android.python].version",
            key_path="tool.kivy.android.python.version",
            hint="pin the python.org Android embeddable-package version, "
            'e.g. version = "3.14.6".',
        )
    return AndroidPythonConfig(version=version)


def _validate_android_relpath(
    value: object, *, key_path: str, finder: _LineFinder, key: str
) -> str:
    """A repo-relative, non-escaping path field (icons, splash, src, ...)."""
    if not isinstance(value, str) or not value:
        raise ConfigError(
            f"{key_path} must be a non-empty string path",
            key_path=key_path,
            line=finder.line(key),
        )
    if _is_absolute_source(value):
        raise ConfigError(
            f"{key_path} must be repo-relative, not absolute: {value!r}",
            key_path=key_path,
            line=finder.line(key),
        )
    normalized = _posix_normpath(value)
    if normalized == ".." or normalized.startswith("../"):
        raise ConfigError(
            f"{key_path} escapes the project directory: {value!r}",
            key_path=key_path,
            line=finder.line(key),
        )
    return value


_USES_PERMISSION_KEYS = ("name", "max_sdk_version", "uses_permission_flags")


def _parse_android_permissions(
    android: dict, finder: _LineFinder, *, min_sdk: int, compile_sdk: int
) -> AndroidPermissions:
    table = android.get("permissions")
    if table is None:
        return AndroidPermissions()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.permissions] must be a table",
            key_path="tool.kivy.android.permissions",
        )
    uses_raw = table.get("uses", [])
    if not isinstance(uses_raw, list):
        raise ConfigError(
            "[tool.kivy.android.permissions].uses must be a list of permission "
            "names or { name = ... } tables",
            key_path="tool.kivy.android.permissions.uses",
            line=finder.line("uses"),
        )
    uses = _dedupe_uses_permissions(
        [
            _parse_uses_permission(
                entry, i, finder, min_sdk=min_sdk, compile_sdk=compile_sdk
            )
            for i, entry in enumerate(uses_raw)
        ],
        finder,
    )
    features_raw = table.get("features", [])
    if not isinstance(features_raw, list):
        raise ConfigError(
            "[tool.kivy.android.permissions].features must be a list of tables",
            key_path="tool.kivy.android.permissions.features",
            line=finder.line("features"),
        )
    features: list[AndroidFeature] = []
    for i, entry in enumerate(features_raw):
        key_path = f"tool.kivy.android.permissions.features[{i}]"
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ConfigError(
                f"{key_path} must be a table with a string `name`",
                key_path=key_path,
            )
        required = entry.get("required", True)
        if not isinstance(required, bool):
            raise ConfigError(
                f"{key_path}.required must be a bool", key_path=f"{key_path}.required"
            )
        features.append(AndroidFeature(name=entry["name"], required=required))
    auto_features = table.get("auto_features", True)
    if not isinstance(auto_features, bool):
        raise ConfigError(
            "[tool.kivy.android.permissions].auto_features must be a bool",
            key_path="tool.kivy.android.permissions.auto_features",
            line=finder.line("auto_features"),
        )
    return AndroidPermissions(
        uses=uses, features=tuple(features), auto_features=auto_features
    )


def _parse_uses_permission(
    entry: object, index: int, finder: _LineFinder, *, min_sdk: int, compile_sdk: int
) -> AndroidUsesPermission:
    key_path = f"tool.kivy.android.permissions.uses[{index}]"
    line = finder.line("uses")
    if isinstance(entry, str):
        if not entry.strip():
            raise ConfigError(
                f"{key_path} must be a non-empty permission name",
                key_path=key_path,
                line=line,
            )
        return AndroidUsesPermission(name=entry)
    if not isinstance(entry, dict):
        raise ConfigError(
            f"{key_path} must be a permission name or a {{ name = ... }} table, "
            f"not {type(entry).__name__}",
            key_path=key_path,
            line=line,
        )
    for key in entry:
        if key not in _USES_PERMISSION_KEYS:
            close = difflib.get_close_matches(key, _USES_PERMISSION_KEYS, n=1)
            raise ConfigError(
                f"{key_path} has unknown key {key!r}",
                key_path=f"{key_path}.{key}",
                line=line,
                hint=(
                    f"did you mean {close[0]!r}?"
                    if close
                    else f"valid keys: {', '.join(_USES_PERMISSION_KEYS)}"
                ),
            )
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(
            f"{key_path}.name must be a non-empty string",
            key_path=f"{key_path}.name",
            line=line,
        )
    max_sdk = entry.get("max_sdk_version")
    if max_sdk is not None:
        if isinstance(max_sdk, bool) or not isinstance(max_sdk, int) or max_sdk < 1:
            raise ConfigError(
                f"{key_path}.max_sdk_version must be a positive integer (an API level)",
                key_path=f"{key_path}.max_sdk_version",
                line=line,
            )
        if max_sdk < min_sdk:
            raise ConfigError(
                f"{key_path}.max_sdk_version {max_sdk} is below min_sdk {min_sdk}, "
                f"so no device this app installs on would be granted {name}",
                key_path=f"{key_path}.max_sdk_version",
                line=line,
                hint="remove the entry, or lower min_sdk if older devices need it.",
            )
    flags = entry.get("uses_permission_flags")
    if flags is not None:
        if not isinstance(flags, str) or not flags:
            raise ConfigError(
                f"{key_path}.uses_permission_flags must be a non-empty string",
                key_path=f"{key_path}.uses_permission_flags",
                line=line,
            )
        unknown = sorted(set(flags.split("|")) - VALID_USES_PERMISSION_FLAGS)
        if unknown:
            raise ConfigError(
                f"{key_path}.uses_permission_flags has unknown flag(s): "
                f"{', '.join(unknown)} (valid: "
                f"{', '.join(sorted(VALID_USES_PERMISSION_FLAGS))})",
                key_path=f"{key_path}.uses_permission_flags",
                line=line,
            )
        if compile_sdk < USES_PERMISSION_FLAGS_MIN_COMPILE_SDK:
            raise ConfigError(
                f"{key_path}.uses_permission_flags needs compile_sdk >= "
                f"{USES_PERMISSION_FLAGS_MIN_COMPILE_SDK} "
                "(android:usesPermissionFlags is an API "
                f"{USES_PERMISSION_FLAGS_MIN_COMPILE_SDK} attribute); compile_sdk "
                f"is {compile_sdk}",
                key_path=f"{key_path}.uses_permission_flags",
                line=line,
                hint="raise [tool.kivy.android].compile_sdk.",
            )
    return AndroidUsesPermission(
        name=name, max_sdk_version=max_sdk, uses_permission_flags=flags
    )


def _dedupe_uses_permissions(
    entries: list[AndroidUsesPermission], finder: _LineFinder
) -> tuple[AndroidUsesPermission, ...]:
    """Drop repeats of a permission; refuse repeats that disagree.

    ``"CAMERA"`` and ``"android.permission.CAMERA"`` are the same permission.
    Two entries for one permission with different attributes cannot both be
    emitted, and picking one would silently drop the other's attributes.
    """
    seen: dict[str, AndroidUsesPermission] = {}
    out: list[AndroidUsesPermission] = []
    for entry in entries:
        qualified = qualified_permission(entry.name)
        prior = seen.get(qualified)
        if prior is None:
            seen[qualified] = entry
            out.append(entry)
            continue
        if (prior.max_sdk_version, prior.uses_permission_flags) != (
            entry.max_sdk_version,
            entry.uses_permission_flags,
        ):
            raise ConfigError(
                f"[tool.kivy.android.permissions].uses declares {qualified} "
                "twice with different attributes",
                key_path="tool.kivy.android.permissions.uses",
                line=finder.line("uses"),
                hint="keep one entry for it, with the attributes you want.",
            )
    return tuple(out)


def _parse_android_icons(android: dict, finder: _LineFinder) -> AndroidIconConfig:
    table = android.get("icons")
    if table is None:
        return AndroidIconConfig()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.icons] must be a table",
            key_path="tool.kivy.android.icons",
        )
    source = table.get("source")
    if source is not None:
        source = _validate_android_relpath(
            source,
            key_path="tool.kivy.android.icons.source",
            finder=finder,
            key="source",
        )
    background = table.get("background")
    if background is not None:
        if not isinstance(background, str) or not background:
            raise ConfigError(
                "[tool.kivy.android.icons].background must be a #rrggbb color "
                "or an image path",
                key_path="tool.kivy.android.icons.background",
                line=finder.line("background"),
            )
        if background.startswith("#") and not _HEX_COLOR_RE.match(background):
            raise ConfigError(
                f"[tool.kivy.android.icons].background {background!r} is not a "
                "#rrggbb color",
                key_path="tool.kivy.android.icons.background",
                line=finder.line("background"),
            )
        if not background.startswith("#"):
            background = _validate_android_relpath(
                background,
                key_path="tool.kivy.android.icons.background",
                finder=finder,
                key="background",
            )
    monochrome = table.get("monochrome")
    if monochrome is not None:
        monochrome = _validate_android_relpath(
            monochrome,
            key_path="tool.kivy.android.icons.monochrome",
            finder=finder,
            key="monochrome",
        )
    return AndroidIconConfig(
        source=source, background=background, monochrome=monochrome
    )


def _parse_android_splash(android: dict, finder: _LineFinder) -> AndroidSplashConfig:
    # Rule 21 (splash half): types, #rrggbb colors, positive duration, relpaths.
    table = android.get("splash")
    if table is None:
        return AndroidSplashConfig()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.splash] must be a table",
            key_path="tool.kivy.android.splash",
        )
    source = table.get("source")
    if source is not None:
        source = _validate_android_relpath(
            source,
            key_path="tool.kivy.android.splash.source",
            finder=finder,
            key="source",
        )
    branding = table.get("branding")
    if branding is not None:
        branding = _validate_android_relpath(
            branding,
            key_path="tool.kivy.android.splash.branding",
            finder=finder,
            key="branding",
        )

    def _color(key: str) -> str | None:
        value = table.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not _HEX_COLOR_RE.match(value):
            raise ConfigError(
                f"[tool.kivy.android.splash].{key} must be a #rrggbb color",
                key_path=f"tool.kivy.android.splash.{key}",
                line=finder.line(key),
            )
        return value

    background = _color("background")
    icon_background = _color("icon_background")
    duration = table.get("animation_duration")
    if duration is not None and (
        isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0
    ):
        raise ConfigError(
            "[tool.kivy.android.splash].animation_duration must be a positive "
            "integer (milliseconds)",
            key_path="tool.kivy.android.splash.animation_duration",
            line=finder.line("animation_duration"),
        )
    return AndroidSplashConfig(
        source=source,
        background=background,
        icon_background=icon_background,
        animation_duration=duration,
        branding=branding,
    )


def _parse_android_archives(
    android: dict, kind_key: str, finder: _LineFinder
) -> list[AndroidArchiveDep]:
    # Rule 14: [tool.kivy.android.native.aars] / .jars, explicit URL-or-relative
    # sources only (mirrors the iOS xcframework rule via the shared validator).
    native = android.get("native")
    if native is None:
        return []
    if not isinstance(native, dict):
        raise ConfigError(
            "[tool.kivy.android.native] must be a table",
            key_path="tool.kivy.android.native",
        )
    table = native.get(kind_key)
    if table is None:
        return []
    kind = kind_key.rstrip("s")  # aars -> aar, jars -> jar
    key_root = f"tool.kivy.android.native.{kind_key}"
    if not isinstance(table, dict):
        raise ConfigError(f"[{key_root}] must be a table", key_path=key_root)
    deps: list[AndroidArchiveDep] = []
    for name, entry in table.items():
        key_path = f"{key_root}.{name}"
        if not isinstance(entry, dict):
            raise ConfigError(
                f"[{key_path}] must be an inline table", key_path=key_path
            )
        version = entry.get("version")
        source = entry.get("source")
        if not isinstance(version, str) or not version:
            raise ConfigError(
                f"{key_path}.version must be a non-empty string",
                key_path=f"{key_path}.version",
            )
        if not isinstance(source, str) or not source:
            raise ConfigError(
                f"{key_path}.source must be a non-empty string",
                key_path=f"{key_path}.source",
            )
        _validate_artifact_source(kind, name, source, f"{key_path}.source")
        deps.append(
            AndroidArchiveDep(name=name, version=version, source=source, kind=kind)
        )
    return deps


def _parse_android_gradle(android: dict, finder: _LineFinder) -> AndroidGradleConfig:
    # Rule 13: fully-versioned group:artifact:version coordinates only.
    table = android.get("gradle")
    if table is None:
        return AndroidGradleConfig()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.gradle] must be a table",
            key_path="tool.kivy.android.gradle",
        )
    platforms = _gradle_string_list(table, "platforms", finder)
    for bom in platforms:
        if not _is_exact_coordinate(bom):
            raise ConfigError(
                f"[tool.kivy.android.gradle].platforms entry {bom!r} is not a "
                "fully-versioned group:artifact:version BOM coordinate",
                key_path="tool.kivy.android.gradle.platforms",
                line=finder.line("platforms"),
                hint="dynamic versions (+, ranges, latest.*) are rejected for "
                "reproducibility.",
            )
    deps = _gradle_string_list(table, "dependencies", finder)
    for dep in deps:
        parts = dep.split(":")
        versionless = len(parts) == 2 and all(parts)
        if versionless and platforms:
            continue
        if not _is_exact_coordinate(dep):
            raise ConfigError(
                f"[tool.kivy.android.gradle].dependencies entry {dep!r} is not a "
                "fully-versioned group:artifact:version coordinate",
                key_path="tool.kivy.android.gradle.dependencies",
                line=finder.line("dependencies"),
                hint=(
                    "a group:artifact entry with no version needs a BOM in "
                    "[tool.kivy.android.gradle].platforms to supply it."
                    if versionless
                    else "dynamic versions (+, ranges, latest.*) are rejected "
                    "for reproducibility."
                ),
            )
    repos = _gradle_string_list(table, "repositories", finder)
    plugins = _parse_android_gradle_plugins(table, finder)
    return AndroidGradleConfig(
        dependencies=tuple(deps),
        repositories=tuple(repos),
        platforms=tuple(platforms),
        plugins=plugins,
    )


# Applied by the generator itself; a second declaration would conflict with the
# version kivyforge pins.
_MANAGED_GRADLE_PLUGINS = frozenset(
    {"com.android.application", "org.jetbrains.kotlin.android"}
)
_GRADLE_PLUGIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)+")


def _gradle_string_list(table: dict, key: str, finder: _LineFinder) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(
            f"[tool.kivy.android.gradle].{key} must be a list of strings",
            key_path=f"tool.kivy.android.gradle.{key}",
            line=finder.line(key),
        )
    return value


def _is_dynamic_version(version: str) -> bool:
    return (
        "+" in version
        or "*" in version
        or version.startswith(("[", "("))
        or version.lower().startswith("latest.")
    )


def _is_exact_coordinate(coordinate: str) -> bool:
    parts = coordinate.split(":")
    return len(parts) == 3 and all(parts) and not _is_dynamic_version(parts[2])


def _parse_android_gradle_plugins(
    table: dict, finder: _LineFinder
) -> tuple[tuple[str, str], ...]:
    plugins = table.get("plugins", {})
    key_path = "tool.kivy.android.gradle.plugins"
    if not isinstance(plugins, dict):
        raise ConfigError(
            "[tool.kivy.android.gradle].plugins must be a table of "
            'plugin id = "version"',
            key_path=key_path,
            line=finder.line("plugins"),
        )
    out: list[tuple[str, str]] = []
    for plugin_id, version in plugins.items():
        if isinstance(version, dict):
            raise ConfigError(
                f"[tool.kivy.android.gradle].plugins key {plugin_id!r} was read "
                "as a table, not a plugin id",
                key_path=f"{key_path}.{plugin_id}",
                line=finder.line("plugins"),
                hint="quote the plugin id, since TOML splits a bare key on dots: "
                '"com.google.gms.google-services" = "4.4.2".',
            )
        if not _GRADLE_PLUGIN_ID.fullmatch(plugin_id):
            raise ConfigError(
                f"[tool.kivy.android.gradle].plugins key {plugin_id!r} is not a "
                "Gradle plugin id",
                key_path=f"{key_path}.{plugin_id}",
                line=finder.line("plugins"),
                hint='plugin ids are dotted names, e.g. "com.google.gms.google-services".',
            )
        if plugin_id in _MANAGED_GRADLE_PLUGINS:
            raise ConfigError(
                f"[tool.kivy.android.gradle].plugins entry {plugin_id!r} is "
                "applied by kivyforge itself",
                key_path=f"{key_path}.{plugin_id}",
                line=finder.line("plugins"),
                hint="kivyforge pins this plugin's version; the Kotlin plugin is "
                "enabled by a non-empty [tool.kivy.android.src].kotlin.",
            )
        if not isinstance(version, str) or not version or _is_dynamic_version(version):
            raise ConfigError(
                f"[tool.kivy.android.gradle].plugins entry {plugin_id!r} needs an "
                f"exact version string, got {version!r}",
                key_path=f"{key_path}.{plugin_id}",
                line=finder.line("plugins"),
                hint="dynamic versions (+, ranges, latest.*) are rejected for "
                "reproducibility.",
            )
        out.append((plugin_id, version))
    return tuple(out)


#: Where a macOS include may go, under ``Contents/``: the two places Apple
#: documents for data (include-files-proposal §4.5). Anything else is a code
#: location, or a place ``codesign`` refuses data.
MACOS_INCLUDE_ROOTS = ("Resources", "SharedSupport")


def _parse_include_files(
    table: dict,
    *,
    platform: str,
    root_name: str,
    project_root: Path | None,
    allowed_roots: tuple[str, ...] = (),
) -> list[IncludeFile]:
    # Rule 18: dest inside the platform's root, sources repo-relative and
    # present; reserved paths are refused at build time against the
    # generator's own outputs.
    entries = table.get("include_files")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ConfigError(
            f"[[tool.kivy.{platform}.include_files]] must be an array of tables",
            key_path=f"tool.kivy.{platform}.include_files",
        )
    out: list[IncludeFile] = []
    for i, entry in enumerate(entries):
        key_path = f"tool.kivy.{platform}.include_files[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{key_path} must be a table", key_path=key_path)
        dest = entry.get("dest")
        if not isinstance(dest, str) or not dest:
            raise ConfigError(
                f"{key_path}.dest must be a non-empty string",
                key_path=f"{key_path}.dest",
            )
        if _is_absolute_source(dest) or _posix_normpath(dest).startswith(".."):
            raise ConfigError(
                f"{key_path}.dest must stay inside the {root_name}: {dest!r}",
                key_path=f"{key_path}.dest",
            )
        if allowed_roots and _posix_normpath(dest).split("/")[0] not in allowed_roots:
            raise ConfigError(
                f"{key_path}.dest must start with "
                f"{' or '.join(allowed_roots)}: {dest!r}",
                key_path=f"{key_path}.dest",
                hint="these are the places Apple documents for data in a bundle; "
                "codesign refuses a data file in a code location such as MacOS/ "
                "or Frameworks/.",
            )
        sources = entry.get("sources")
        if (
            not isinstance(sources, list)
            or not sources
            or not all(isinstance(s, str) and s for s in sources)
        ):
            raise ConfigError(
                f"{key_path}.sources must be a non-empty list of strings",
                key_path=f"{key_path}.sources",
            )
        for src in sources:
            if _is_absolute_source(src) or _posix_normpath(src).startswith(".."):
                raise ConfigError(
                    f"{key_path}.sources entry escapes the project: {src!r}",
                    key_path=f"{key_path}.sources",
                )
            if project_root is not None and not (project_root / src).exists():
                raise ConfigError(
                    f"{key_path}.sources entry does not exist: {src!r}",
                    key_path=f"{key_path}.sources",
                )
        out.append(IncludeFile(dest=dest, sources=tuple(sources)))
    return out


def _parse_android_src(
    android: dict, finder: _LineFinder, *, project_root: Path | None = None
) -> AndroidSrcConfig:
    table = android.get("src")
    if table is None:
        return AndroidSrcConfig()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.src] must be a table",
            key_path="tool.kivy.android.src",
        )

    def _roots(key: str) -> tuple[str, ...]:
        raw = table.get(key, [])
        if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
            raise ConfigError(
                f"[tool.kivy.android.src].{key} must be a list of strings",
                key_path=f"tool.kivy.android.src.{key}",
                line=finder.line(key),
            )
        for path in raw:
            _validate_android_relpath(
                path,
                key_path=f"tool.kivy.android.src.{key}",
                finder=finder,
                key=key,
            )
            # Gradle treats a missing srcDir as empty, so a typo here would
            # build green with the classes absent from the APK.
            root = project_root / path if project_root is not None else None
            if root is not None and not root.is_dir():
                what = "is not a directory" if root.exists() else "does not exist"
                raise ConfigError(
                    f"[tool.kivy.android.src].{key} entry {path!r} {what}",
                    key_path=f"tool.kivy.android.src.{key}",
                    line=finder.line(key),
                    hint="the path is relative to the project root; Gradle "
                    "would compile nothing from a missing one.",
                )
        return tuple(raw)

    return AndroidSrcConfig(java=_roots("java"), kotlin=_roots("kotlin"))


def _parse_android_proguard(
    android: dict, finder: _LineFinder, *, project_root: Path | None = None
) -> AndroidProguardConfig:
    # android/01 §proguard: ``keep`` verbatim, ``rules_files`` with the path
    # rules of ``include_files`` sources (repo-relative, present, inside the
    # project), except that each must be a file: a ruleset is one ``.pro``.
    table = android.get("proguard")
    if table is None:
        return AndroidProguardConfig()
    header = finder.table_line("tool", "kivy", "android", "proguard")
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.proguard] must be a table",
            key_path="tool.kivy.android.proguard",
            line=finder.line("proguard"),
        )

    def _strings(key: str) -> tuple[str, ...]:
        raw = table.get(key, [])
        if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
            raise ConfigError(
                f"[tool.kivy.android.proguard].{key} must be a list of strings",
                key_path=f"tool.kivy.android.proguard.{key}",
                line=_line(key),
            )
        return tuple(raw)

    def _line(key: str) -> int | None:
        if header is not None:
            found = finder.key_line(key, after=header)
            if found is not None:
                return found
        return finder.line(key) or header

    keep = _strings("keep")
    rules_files = _strings("rules_files")
    for src in rules_files:
        key_path = "tool.kivy.android.proguard.rules_files"
        if not src or _is_absolute_source(src) or _posix_normpath(src).startswith(".."):
            raise ConfigError(
                f"[tool.kivy.android.proguard].rules_files entry escapes the "
                f"project: {src!r}",
                key_path=key_path,
                line=_line("rules_files"),
                hint="name a .pro file by its path relative to the project root.",
            )
        path = project_root / src if project_root is not None else None
        if path is not None and not path.is_file():
            what = "is not a file" if path.exists() else "does not exist"
            raise ConfigError(
                f"[tool.kivy.android.proguard].rules_files entry {src!r} {what}",
                key_path=key_path,
                line=_line("rules_files"),
                hint="the path is relative to the project root.",
            )
    if len(set(rules_files)) != len(rules_files):
        raise ConfigError(
            "[tool.kivy.android.proguard].rules_files lists a file twice",
            key_path="tool.kivy.android.proguard.rules_files",
            line=_line("rules_files"),
        )
    return AndroidProguardConfig(keep=keep, rules_files=rules_files)


def _parse_android_services(android: dict, finder: _LineFinder) -> list[AndroidService]:
    entries = android.get("services")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ConfigError(
            "[[tool.kivy.android.services]] must be an array of tables",
            key_path="tool.kivy.android.services",
        )
    out: list[AndroidService] = []
    for i, entry in enumerate(entries):
        key_path = f"tool.kivy.android.services[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{key_path} must be a table", key_path=key_path)
        name = entry.get("name")
        if not isinstance(name, str) or not _JAVA_IDENT_RE.match(name or ""):
            raise ConfigError(
                f"{key_path}.name must be a Java identifier (the generated "
                "PythonService subclass name)",
                key_path=f"{key_path}.name",
            )
        entry_point = entry.get("entry_point")
        if (
            not isinstance(entry_point, str)
            or not entry_point
            or not all(
                part.isidentifier() and not keyword.iskeyword(part)
                for part in entry_point.split(".")
            )
        ):
            raise ConfigError(
                f"{key_path}.entry_point must be a (dotted) Python identifier",
                key_path=f"{key_path}.entry_point",
            )
        exported = entry.get("exported", False)
        foreground = entry.get("foreground", False)
        if not isinstance(exported, bool) or not isinstance(foreground, bool):
            raise ConfigError(
                f"{key_path}.exported / .foreground must be bools",
                key_path=key_path,
            )
        fstype = entry.get("foreground_service_type")
        notification_raw = entry.get("notification")
        notification: AndroidNotification | None = None
        if foreground:
            # Android 14+: a foreground service needs BOTH a type and a posted
            # notification (android/01 services).
            if fstype not in VALID_FOREGROUND_SERVICE_TYPES:
                valid = ", ".join(sorted(VALID_FOREGROUND_SERVICE_TYPES))
                raise ConfigError(
                    f"{key_path}: foreground = true requires "
                    f"foreground_service_type (one of: {valid})",
                    key_path=f"{key_path}.foreground_service_type",
                )
            if not isinstance(notification_raw, dict):
                raise ConfigError(
                    f"{key_path}: foreground = true requires a notification "
                    "table (channel_id, channel_name, title, text)",
                    key_path=f"{key_path}.notification",
                )
            for field_name in ("channel_id", "channel_name", "title", "text"):
                value = notification_raw.get(field_name)
                if not isinstance(value, str) or not value:
                    raise ConfigError(
                        f"{key_path}.notification.{field_name} must be a "
                        "non-empty string",
                        key_path=f"{key_path}.notification.{field_name}",
                    )
            icon = notification_raw.get("icon")
            if icon is not None and not isinstance(icon, str):
                raise ConfigError(
                    f"{key_path}.notification.icon must be a resource-name string",
                    key_path=f"{key_path}.notification.icon",
                )
            notification = AndroidNotification(
                channel_id=notification_raw["channel_id"],
                channel_name=notification_raw["channel_name"],
                title=notification_raw["title"],
                text=notification_raw["text"],
                icon=icon,
            )
        elif fstype is not None or notification_raw is not None:
            raise ConfigError(
                f"{key_path}: foreground_service_type / notification are only "
                "meaningful with foreground = true",
                key_path=key_path,
            )
        out.append(
            AndroidService(
                name=name,
                entry_point=entry_point,
                exported=exported,
                foreground=foreground,
                foreground_service_type=fstype if foreground else None,
                notification=notification,
            )
        )
    return out


def _parse_android_activities(
    android: dict, finder: _LineFinder
) -> list[AndroidActivity]:
    entries = android.get("activities")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ConfigError(
            "[[tool.kivy.android.activities]] must be an array of tables",
            key_path="tool.kivy.android.activities",
        )
    out: list[AndroidActivity] = []
    for i, entry in enumerate(entries):
        key_path = f"tool.kivy.android.activities[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{key_path} must be a table", key_path=key_path)
        name = entry.get("name")
        if not isinstance(name, str) or not all(
            _JAVA_IDENT_RE.match(s) for s in name.split(".")
        ):
            raise ConfigError(
                f"{key_path}.name must be a (qualified) Java class name",
                key_path=f"{key_path}.name",
            )
        exported = entry.get("exported", False)
        if not isinstance(exported, bool):
            raise ConfigError(
                f"{key_path}.exported must be a bool",
                key_path=f"{key_path}.exported",
            )
        out.append(AndroidActivity(name=name, exported=exported))
    return out


def _parse_android_intent_filters(
    android: dict, finder: _LineFinder
) -> list[AndroidIntentFilter]:
    entries = android.get("intent_filters")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ConfigError(
            "[[tool.kivy.android.intent_filters]] must be an array of tables",
            key_path="tool.kivy.android.intent_filters",
        )
    out: list[AndroidIntentFilter] = []
    for i, entry in enumerate(entries):
        key_path = f"tool.kivy.android.intent_filters[{i}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{key_path} must be a table", key_path=key_path)
        action = entry.get("action")
        if not isinstance(action, str) or not action:
            raise ConfigError(
                f"{key_path}.action must be a non-empty string",
                key_path=f"{key_path}.action",
            )
        categories = entry.get("categories", [])
        if not isinstance(categories, list) or not all(
            isinstance(c, str) and c for c in categories
        ):
            raise ConfigError(
                f"{key_path}.categories must be a list of non-empty strings",
                key_path=f"{key_path}.categories",
            )
        data_raw = entry.get("data", [])
        if not isinstance(data_raw, list):
            raise ConfigError(
                f"{key_path}.data must be a list of tables",
                key_path=f"{key_path}.data",
            )
        data: list[dict[str, str]] = []
        for j, item in enumerate(data_raw):
            if not isinstance(item, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in item.items()
            ):
                raise ConfigError(
                    f"{key_path}.data[{j}] must be a table of string attributes",
                    key_path=f"{key_path}.data",
                )
            unknown = set(item) - VALID_INTENT_DATA_KEYS
            if unknown:
                valid = ", ".join(sorted(VALID_INTENT_DATA_KEYS))
                raise ConfigError(
                    f"{key_path}.data[{j}] has unknown attribute(s) "
                    f"{sorted(unknown)}; valid: {valid}",
                    key_path=f"{key_path}.data",
                )
            data.append(dict(item))
        out.append(
            AndroidIntentFilter(
                action=action, categories=tuple(categories), data=tuple(data)
            )
        )
    return out


def _parse_android_manifest(
    android: dict, finder: _LineFinder
) -> AndroidManifestConfig:
    # Rules 15 (managed-attr collisions) and 17 (raw-XML well-formedness).
    table = android.get("manifest")
    if table is None:
        return AndroidManifestConfig()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.manifest] must be a table",
            key_path="tool.kivy.android.manifest",
        )

    def _attrs(key: str, managed: frozenset[str]) -> dict[str, object]:
        raw = table.get(key, {})
        if not isinstance(raw, dict):
            raise ConfigError(
                f"[tool.kivy.android.manifest].{key} must be a table",
                key_path=f"tool.kivy.android.manifest.{key}",
            )
        collisions = sorted(set(raw) & managed)
        if collisions:
            hint = (
                "these are written from the schema (android/01 §managed "
                "manifest keys); set the controlling field instead."
            )
            if key == "activity" and "android:name" in collisions:
                hint += (
                    " The main <activity>'s android:name is "
                    "[tool.kivy.android].main_activity."
                )
            raise ConfigError(
                f"[tool.kivy.android.manifest].{key} sets kivyforge-managed "
                f"attribute(s): {collisions}",
                key_path=f"tool.kivy.android.manifest.{key}",
                hint=hint,
            )
        # The generated root declares xmlns:tools so the raw-XML fragments can
        # carry merger directives; the attribute tables are not the place for
        # them (a tools:node="remove" on the launcher would delete the app's
        # entry point).
        for attr in sorted(raw):
            reason = foreign_namespace_attr(attr)
            if reason is not None:
                raise ConfigError(
                    f"[tool.kivy.android.manifest].{key}: {reason}",
                    key_path=f"tool.kivy.android.manifest.{key}",
                    line=finder.line(key),
                )
        return dict(raw)

    application = _attrs("application", MANAGED_ANDROID_APPLICATION_ATTRS)
    activity = _attrs("activity", MANAGED_ANDROID_ACTIVITY_ATTRS)

    placeholders_raw = table.get("placeholders", {})
    if not isinstance(placeholders_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in placeholders_raw.items()
    ):
        raise ConfigError(
            "[tool.kivy.android.manifest].placeholders must be a table of "
            "string -> string",
            key_path="tool.kivy.android.manifest.placeholders",
        )
    # These placeholders reach the manifest merger through manifestPlaceholders,
    # and AGP fills applicationId and packageName from the package itself: an
    # entry with either name fails processDebugMainManifest with an opaque
    # "Multiple entries with same key" (AGP 8.10, checked 2026-12-04). Refused
    # here with a message that names the field to change instead.
    reserved_placeholders = sorted(
        set(placeholders_raw) & {"applicationId", "packageName"}
    )
    if reserved_placeholders:
        raise ConfigError(
            "[tool.kivy.android.manifest].placeholders sets reserved "
            f"placeholder(s): {reserved_placeholders}",
            key_path="tool.kivy.android.manifest.placeholders",
            line=finder.line("placeholders"),
            hint="${applicationId} and ${packageName} always resolve to "
            "[tool.kivy.android].package; change that instead.",
        )

    allow_exported_raw = table.get("allow_exported", [])
    if not isinstance(allow_exported_raw, list) or not all(
        isinstance(v, str) and v.strip() for v in allow_exported_raw
    ):
        raise ConfigError(
            "[tool.kivy.android.manifest].allow_exported must be a list of "
            "non-empty component class names",
            key_path="tool.kivy.android.manifest.allow_exported",
            line=finder.line("allow_exported"),
            hint="each entry is a fully-qualified class as it appears in the "
            "merged manifest, e.g. 'com.vendor.sdk.TrampolineActivity'.",
        )

    def _xml_fragment(key: str) -> str:
        fragment = table.get(key, "")
        if not isinstance(fragment, str):
            raise ConfigError(
                f"[tool.kivy.android.manifest].{key} must be a string",
                key_path=f"tool.kivy.android.manifest.{key}",
            )
        if fragment.strip():
            import xml.etree.ElementTree as ET

            # The same two namespaces the generated <manifest> root declares,
            # so a fragment is checked against exactly what it will be
            # emitted into.
            wrapped = (
                "<kivyforge xmlns:android="
                '"http://schemas.android.com/apk/res/android" '
                'xmlns:tools="http://schemas.android.com/tools">'
                f"{fragment}</kivyforge>"
            )
            try:
                ET.fromstring(wrapped)
            except ET.ParseError as exc:
                raise ConfigError(
                    f"[tool.kivy.android.manifest].{key} is not well-formed XML: {exc}",
                    key_path=f"tool.kivy.android.manifest.{key}",
                    line=finder.line(key),
                ) from exc
        return fragment

    return AndroidManifestConfig(
        application=application,
        activity=activity,
        placeholders=dict(placeholders_raw),
        allow_exported=tuple(allow_exported_raw),
        extra_manifest_xml=_xml_fragment("extra_manifest_xml"),
        extra_application_xml=_xml_fragment("extra_application_xml"),
        extra_activity_xml=_xml_fragment("extra_activity_xml"),
    )


def _parse_android_signing(android: dict, finder: _LineFinder) -> AndroidSigningConfig:
    signing = android.get("signing")
    if signing is None:
        return AndroidSigningConfig()
    if not isinstance(signing, dict):
        raise ConfigError(
            "[tool.kivy.android.signing] must be a table",
            key_path="tool.kivy.android.signing",
        )
    for key in ("keystore", "key_alias", "store_password_env", "key_password_env"):
        value = signing.get(key, "")
        if not isinstance(value, str):
            raise ConfigError(
                f"[tool.kivy.android.signing].{key} must be a string",
                key_path=f"tool.kivy.android.signing.{key}",
                line=finder.line(key),
            )
    toggles: dict[str, bool] = {}
    for key, default in (
        ("v1_signing", False),
        ("v2_signing", True),
        ("v3_signing", True),
        ("v4_signing", False),
    ):
        value = signing.get(key, default)
        if not isinstance(value, bool):
            raise ConfigError(
                f"[tool.kivy.android.signing].{key} must be a bool",
                key_path=f"tool.kivy.android.signing.{key}",
                line=finder.line(key),
            )
        toggles[key] = value
    return AndroidSigningConfig(
        keystore=signing.get("keystore", ""),
        key_alias=signing.get("key_alias", ""),
        store_password_env=signing.get(
            "store_password_env", DEFAULT_ANDROID_STORE_PASSWORD_ENV
        ),
        key_password_env=signing.get(
            "key_password_env", DEFAULT_ANDROID_KEY_PASSWORD_ENV
        ),
        **toggles,
    )


def _parse_android_gradle_properties(
    android: dict, finder: _LineFinder
) -> dict[str, object]:
    table = android.get("gradle_properties", {})
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.gradle_properties] must be a table",
            key_path="tool.kivy.android.gradle_properties",
        )
    reserved = sorted(set(table) & RESERVED_ANDROID_GRADLE_PROPERTIES)
    if reserved:
        raise ConfigError(
            f"[tool.kivy.android.gradle_properties] sets kivyforge-reserved "
            f"key(s): {reserved}",
            key_path="tool.kivy.android.gradle_properties",
            hint="kivyforge manages these (android/01 §gradle_properties).",
        )
    return dict(table)


def _parse_android_build_settings(
    android: dict, finder: _LineFinder
) -> AndroidBuildSettings:
    # Rule 19: bool-or-"release" tri-states plus the debug_symbols enum.
    table = android.get("build_settings")
    if table is None:
        return AndroidBuildSettings()
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.android.build_settings] must be a table",
            key_path="tool.kivy.android.build_settings",
        )

    def _bool(key: str, default: bool) -> bool:
        value = table.get(key, default)
        if not isinstance(value, bool):
            raise ConfigError(
                f"[tool.kivy.android.build_settings].{key} must be a bool",
                key_path=f"tool.kivy.android.build_settings.{key}",
                line=finder.line(key),
            )
        return value

    def _tri(key: str) -> bool | str:
        value = table.get(key, ANDROID_RELEASE_ONLY)
        if isinstance(value, bool) or value == ANDROID_RELEASE_ONLY:
            return value
        raise ConfigError(
            f"[tool.kivy.android.build_settings].{key} must be a bool or the "
            'string "release"',
            key_path=f"tool.kivy.android.build_settings.{key}",
            line=finder.line(key),
        )

    minify = _bool("minify", False)
    shrink_resources = _bool("shrink_resources", False)
    if shrink_resources and not minify:
        raise ConfigError(
            "[tool.kivy.android.build_settings].shrink_resources requires "
            "minify = true",
            key_path="tool.kivy.android.build_settings.shrink_resources",
            line=finder.line("shrink_resources"),
        )
    debug_symbols = table.get("debug_symbols", "symbol_table")
    if debug_symbols not in VALID_ANDROID_DEBUG_SYMBOLS:
        valid = ", ".join(sorted(VALID_ANDROID_DEBUG_SYMBOLS))
        raise ConfigError(
            f"[tool.kivy.android.build_settings].debug_symbols "
            f"{debug_symbols!r} is invalid",
            key_path="tool.kivy.android.build_settings.debug_symbols",
            line=finder.line("debug_symbols"),
            hint=f"valid values are: {valid}.",
        )
    return AndroidBuildSettings(
        minify=minify,
        shrink_resources=shrink_resources,
        multidex=_bool("multidex", True),
        byte_compile=_tri("byte_compile"),
        strip_source=_tri("strip_source"),
        strip_native_libs=_tri("strip_native_libs"),
        debug_symbols=debug_symbols,
    )


def _parse_platform_schema_version(
    table: dict, finder: _LineFinder, *, key_path: str, supported: int
) -> int:
    # Each platform overlay carries its *own* schema_version and evolves
    # independently (spec 01), so the ceiling is the caller's platform constant
    # — never another platform's (e.g. Linux must not be gated by the macOS max).
    schema_version = table.get("schema_version")
    if schema_version is None:
        raise ConfigError(
            f"missing required [{key_path.rsplit('.', 1)[0]}].schema_version",
            key_path=key_path,
        )
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        raise ConfigError(
            "schema_version must be an integer",
            key_path=key_path,
            line=finder.line("schema_version"),
        )
    if schema_version > supported:
        raise ConfigError(
            f"schema_version {schema_version} is newer than this kivyforge "
            f"understands (max {supported})",
            key_path=key_path,
            line=finder.line("schema_version"),
            hint="upgrade kivyforge.",
        )
    if schema_version < 1:
        raise ConfigError(
            f"unsupported schema_version {schema_version}",
            key_path=key_path,
            line=finder.line("schema_version"),
        )
    return schema_version


def _parse_platform_python_version(table: dict, *, key_path: str) -> str:
    python = table.get("python")
    if python is None:
        raise ConfigError(
            f"missing required [{key_path}] table with a 'version'",
            key_path=f"{key_path}.version",
            hint=f'add:\n    [{key_path}]\n    version = "3.15.0"',
        )
    if not isinstance(python, dict):
        raise ConfigError(f"[{key_path}] must be a table", key_path=key_path)
    version = python.get("version")
    if version is None:
        raise ConfigError(
            f"missing required [{key_path}].version", key_path=f"{key_path}.version"
        )
    if not isinstance(version, str) or not version.strip():
        raise ConfigError(
            f"[{key_path}].version must be a non-empty string",
            key_path=f"{key_path}.version",
        )
    return version


def _parse_platform_icons(table: dict, *, key_path: str) -> IconConfig:
    icons = table.get("icons")
    if icons is None:
        return IconConfig()
    if not isinstance(icons, dict):
        raise ConfigError(f"[{key_path}] must be a table", key_path=key_path)
    return IconConfig(source=icons.get("source"))


def _parse_platform_find_links(
    table: dict, finder: _LineFinder, *, key_path: str, project_root: Path | None
) -> list[str]:
    raw = table.get("find_links", [])
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(
            f"[{key_path}] must be a list of strings",
            key_path=key_path,
            line=finder.line("find_links"),
        )
    out: list[str] = []
    for path in raw:
        if _is_absolute_source(path) or _posix_normpath(path) == "..":
            raise ConfigError(
                "find_links entries must be repo-relative paths",
                key_path=key_path,
                line=finder.line("find_links"),
            )
        normalized = _posix_normpath(path)
        if project_root is not None:
            _validate_find_link_scope(
                project_root, normalized, finder, key_path=key_path
            )
        out.append(normalized)
    return out


def _parse_platform_exclude(
    table: dict, finder: _LineFinder, *, key_path: str
) -> list[str]:
    raw = table.get("exclude", [])
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(
            f"[{key_path}] must be a list of package-name strings",
            key_path=key_path,
            line=finder.line("exclude"),
        )
    return [str(p) for p in raw]


def _check_requires_python_generic(
    project: ProjectMeta,
    python_version: str | None,
    finder: _LineFinder,
    *,
    key_path: str,
) -> None:
    if not project.requires_python or not python_version:
        return
    try:
        spec = SpecifierSet(project.requires_python)
    except InvalidSpecifier:
        raise ConfigError(
            f"[project].requires-python is not a valid specifier: "
            f"{project.requires_python!r}",
            key_path="project.requires-python",
        ) from None
    try:
        ver = Version(python_version)
    except InvalidVersion:
        raise ConfigError(
            f"[{key_path}] is not a valid version: {python_version!r}",
            key_path=key_path,
        ) from None
    if not spec.contains(ver, prereleases=True):
        hint = "align requires-python with the platform Python version."
        if ver.is_prerelease:
            hint = (
                f"pre-release runtimes such as {python_version} need an explicit "
                f'floor (e.g. requires-python = ">={python_version}").'
            )
        raise ConfigError(
            f"[project].requires-python ({project.requires_python}) excludes the "
            f"selected Python version {python_version}",
            key_path=key_path,
            line=finder.line("requires-python"),
            hint=hint,
        )


def _parse_simulator_archs(ios: dict, finder: _LineFinder) -> tuple[str, ...]:
    """``[tool.kivy.ios].simulator_archs`` — which simulator slices to pin.

    arm64 only: the x86_64 simulator slice had value solely on an Intel Mac
    host, and macOS 27 stops installing on Intel hardware. The key stays for
    schema stability, but there is only one valid value.
    """
    raw = ios.get("simulator_archs")
    if raw is None:
        return DEFAULT_SIMULATOR_ARCHS
    line = finder.line("simulator_archs")
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        raise ConfigError(
            "[tool.kivy.ios].simulator_archs must be a list of strings",
            key_path="tool.kivy.ios.simulator_archs",
            line=line,
        )
    if not raw:
        raise ConfigError(
            "[tool.kivy.ios].simulator_archs must not be empty",
            key_path="tool.kivy.ios.simulator_archs",
            line=line,
            hint='"arm64" is the only supported simulator arch.',
        )
    if "x86_64" in raw:
        raise ConfigError(
            "[tool.kivy.ios].simulator_archs no longer supports x86_64; kivyforge "
            "pins the arm64 simulator slice only",
            key_path="tool.kivy.ios.simulator_archs",
            line=line,
            hint=(
                'set simulator_archs = ["arm64"] (or drop the key — it is the '
                "default). The x86_64 simulator slice only ran on an Intel Mac "
                "host, and macOS 27 stops installing on Intel hardware."
            ),
        )
    unknown = [a for a in raw if a not in VALID_SIMULATOR_ARCHS]
    if unknown:
        valid = ", ".join(sorted(VALID_SIMULATOR_ARCHS))
        raise ConfigError(
            f"unknown simulator arch(es) {unknown} in [tool.kivy.ios].simulator_archs",
            key_path="tool.kivy.ios.simulator_archs",
            line=line,
            hint=f"valid values are: {valid}.",
        )
    # De-dupe while preserving declared order (stable, deterministic slices).
    seen: set[str] = set()
    ordered: list[str] = []
    for arch in raw:
        if arch not in seen:
            seen.add(arch)
            ordered.append(arch)
    return tuple(ordered)


def _parse_python_version(ios: dict) -> str:
    # Rule: [tool.kivy.ios.python].version is required (spec 01). Without it,
    # `kivyforge lock` would silently fall back to a hidden default Python
    # version rather than building against the version the project declares.
    python = ios.get("python")
    if python is None:
        raise ConfigError(
            "missing required [tool.kivy.ios.python] table with a 'version'",
            key_path="tool.kivy.ios.python.version",
            hint='add:\n    [tool.kivy.ios.python]\n    version = "3.15.0"\n'
            "  (the Python.xcframework version to build against).",
        )
    if not isinstance(python, dict):
        raise ConfigError(
            "[tool.kivy.ios.python] must be a table", key_path="tool.kivy.ios.python"
        )
    version = python.get("version")
    if version is None:
        raise ConfigError(
            "missing required [tool.kivy.ios.python].version",
            key_path="tool.kivy.ios.python.version",
        )
    if not isinstance(version, str) or not version.strip():
        raise ConfigError(
            "[tool.kivy.ios.python].version must be a non-empty string",
            key_path="tool.kivy.ios.python.version",
        )
    return version


def _check_requires_python(
    project: ProjectMeta, python_version: str | None, finder: _LineFinder
) -> None:
    # Rule 10: requires-python must not exclude the selected python version.
    if not project.requires_python or not python_version:
        return
    try:
        spec = SpecifierSet(project.requires_python)
    except InvalidSpecifier:
        raise ConfigError(
            f"[project].requires-python is not a valid specifier: "
            f"{project.requires_python!r}",
            key_path="project.requires-python",
        ) from None
    try:
        ver = Version(python_version)
    except InvalidVersion:
        raise ConfigError(
            f"[tool.kivy.ios.python].version is not a valid version: "
            f"{python_version!r}",
            key_path="tool.kivy.ios.python.version",
        ) from None
    if not spec.contains(ver, prereleases=True):
        hint = "align requires-python with the iOS Python version."
        if ver.is_prerelease:
            hint = (
                f"pre-release runtimes such as {python_version} need an explicit "
                f'floor (e.g. requires-python = ">={python_version}"), not '
                f'">=3.15" alone.'
            )
        raise ConfigError(
            f"[project].requires-python ({project.requires_python}) excludes the "
            f"selected Python.xcframework version {python_version}",
            key_path="tool.kivy.ios.python.version",
            line=finder.line("requires-python"),
            hint=hint,
        )


def _parse_find_links(
    ios: dict, finder: _LineFinder, *, project_root: Path | None = None
) -> list[str]:
    raw = ios.get("find_links", [])
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(
            "[tool.kivy.ios].find_links must be a list of strings",
            key_path="tool.kivy.ios.find_links",
            line=finder.line("find_links"),
        )
    out: list[str] = []
    for path in raw:
        if _is_absolute_source(path) or _posix_normpath(path) == "..":
            raise ConfigError(
                "find_links entries must be repo-relative paths",
                key_path="tool.kivy.ios.find_links",
                line=finder.line("find_links"),
            )
        normalized = _posix_normpath(path)
        if project_root is not None:
            _validate_find_link_scope(project_root, normalized, finder)
        out.append(normalized)
    return out


def _repo_root(start: Path) -> Path | None:
    """Nearest ancestor (inclusive) containing a ``.git`` marker, else None."""
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _validate_find_link_scope(
    project_root: Path,
    entry: str,
    finder: _LineFinder,
    *,
    key_path: str = "tool.kivy.ios.find_links",
) -> None:
    """Constrain find_links to repo-relative locations.

    Permitted: inside the project, a sibling under the same parent (e.g.
    ``../wheels``), or — when the project lives in a git checkout — anywhere
    within that repository (e.g. a shared ``examples/wheels/`` reached from a
    nested ``examples/<group>/<app>/`` via ``../../wheels``). This keeps wheels
    inside the tree while supporting one shared wheelhouse for grouped examples.
    ``key_path`` names the offending overlay so the error points at the right
    platform (find_links is a shared iOS/macOS/Linux surface).
    """
    resolved = (project_root / entry).resolve()
    root = project_root.resolve()
    allowed = [root, root.parent]
    repo = _repo_root(root)
    if repo is not None:
        allowed.append(repo)
    for base in allowed:
        if resolved == base or base in resolved.parents:
            return
    raise ConfigError(
        "find_links entries must stay within the project directory, a sibling "
        "directory under the same parent, or the enclosing repository",
        key_path=key_path,
        line=finder.line("find_links"),
        hint='e.g. "wheels" inside the project, "../wheels" for a sibling dir, '
        'or "../../wheels" for a shared examples wheelhouse.',
    )


def _parse_exclude(ios: dict, finder: _LineFinder) -> list[str]:
    raw = ios.get("exclude", [])
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(
            "[tool.kivy.ios].exclude must be a list of package-name strings",
            key_path="tool.kivy.ios.exclude",
            line=finder.line("exclude"),
        )
    return [str(p) for p in raw]


def _parse_icons(ios: dict) -> IconConfig:
    icons = ios.get("icons")
    if icons is None:
        return IconConfig()
    if not isinstance(icons, dict):
        raise ConfigError(
            "[tool.kivy.ios.icons] must be a table", key_path="tool.kivy.ios.icons"
        )
    return IconConfig(source=icons.get("source"))


def _parse_splash(ios: dict) -> SplashConfig:
    splash = ios.get("splash")
    if splash is None:
        return SplashConfig()
    if not isinstance(splash, dict):
        raise ConfigError(
            "[tool.kivy.ios.splash] must be a table", key_path="tool.kivy.ios.splash"
        )
    return SplashConfig(
        source=splash.get("source"), background=splash.get("background")
    )


def _parse_xcframeworks(ios: dict, finder: _LineFinder) -> list[XcframeworkDep]:
    native = ios.get("native")
    if not isinstance(native, dict):
        return []
    table = native.get("xcframeworks")
    if table is None:
        return []
    if not isinstance(table, dict):
        raise ConfigError(
            "[tool.kivy.ios.native.xcframeworks] must be a table",
            key_path="tool.kivy.ios.native.xcframeworks",
        )
    out: list[XcframeworkDep] = []
    for name, entry in table.items():
        key_path = f"tool.kivy.ios.native.xcframeworks.{name}"
        if not isinstance(entry, dict):
            raise ConfigError(
                f"xcframework {name!r} must be an inline table with version + source",
                key_path=key_path,
            )
        version = entry.get("version")
        source = entry.get("source")
        if not isinstance(version, str) or not version:
            raise ConfigError(
                f"xcframework {name!r} requires a string 'version'",
                key_path=key_path,
            )
        if not isinstance(source, str) or not source:
            raise ConfigError(
                f"xcframework {name!r} requires an explicit 'source' (URL or "
                f"repo-relative path)",
                key_path=key_path,
            )
        _validate_artifact_source("xcframework", name, source, key_path)
        out.append(
            XcframeworkDep(
                name=name,
                version=version,
                source=source,
                link=_require_bool(
                    entry.get("link", True),
                    key_path=f"{key_path}.link",
                    field="link",
                    finder=finder,
                ),
                embed=_require_bool(
                    entry.get("embed", True),
                    key_path=f"{key_path}.embed",
                    field="embed",
                    finder=finder,
                ),
            )
        )
    return out


def _validate_artifact_source(kind: str, name: str, source: str, key_path: str) -> None:
    # A URL is fetched as-is; anything else is a repo-relative path that must
    # stay inside the project (mirrors find_links / swift path rules, spec 01).
    # Shared by xcframeworks (iOS) and native binaries (desktop).
    if source.startswith(("http://", "https://")):
        return
    if _is_absolute_source(source):
        raise ConfigError(
            f"{kind} {name!r} source must not be an absolute path",
            key_path=key_path,
        )
    parts = PurePosixPath(_posix_normpath(source)).parts
    if parts and parts[0] == "..":
        raise ConfigError(
            f"{kind} {name!r} source must not escape the project directory",
            key_path=key_path,
            hint="vendor the artifact under the project (or a sibling dir) and use "
            "a repo-relative path, or give a direct https:// URL.",
        )


def _parse_native_binaries(
    overlay: dict, platform: str, finder: _LineFinder
) -> list[NativeBinaryDep]:
    """Parse ``[tool.kivy.<platform>.native.binaries]`` into ``NativeBinaryDep``s.

    Shared across the desktop backends; the ``platform`` string only shapes the
    ``key_path`` used in diagnostics.
    """
    native = overlay.get("native")
    if not isinstance(native, dict):
        return []
    table = native.get("binaries")
    if table is None:
        return []
    base = f"tool.kivy.{platform}.native.binaries"
    if not isinstance(table, dict):
        raise ConfigError(f"[{base}] must be a table", key_path=base)
    out: list[NativeBinaryDep] = []
    for name, entry in table.items():
        key_path = f"{base}.{name}"
        if not isinstance(entry, dict):
            raise ConfigError(
                f"native binary {name!r} must be an inline table with version + source",
                key_path=key_path,
            )
        version = entry.get("version")
        source = entry.get("source")
        if not isinstance(version, str) or not version:
            raise ConfigError(
                f"native binary {name!r} requires a string 'version'",
                key_path=key_path,
            )
        if not isinstance(source, str) or not source:
            raise ConfigError(
                f"native binary {name!r} requires an explicit 'source' (URL or "
                f"repo-relative path)",
                key_path=key_path,
            )
        _validate_artifact_source("native binary", name, source, key_path)
        out.append(NativeBinaryDep(name=name, version=version, source=source))
    return out


def _parse_desktop_build_settings(
    table: dict | None, base: str, finder: _LineFinder
) -> DesktopBuildSettings:
    """Parse a ``byte_compile``/``strip_source`` tri-state table at *base*.

    Shared by every backend with this release tri-state and no Android-style
    minify/R8/multidex: Windows/Linux/macOS at ``<platform>.build_settings``,
    and iOS at ``ios.python.build_settings`` (a nested path, since
    ``ios.build_settings`` is already the Xcode passthrough table). *base*
    only shapes the ``key_path`` used in diagnostics.
    """
    if table is None:
        return DesktopBuildSettings()
    if not isinstance(table, dict):
        raise ConfigError(f"[{base}] must be a table", key_path=base)

    def _tri(key: str) -> bool | str:
        value = table.get(key, DESKTOP_RELEASE_ONLY)
        if isinstance(value, bool) or value == DESKTOP_RELEASE_ONLY:
            return value
        raise ConfigError(
            f'[{base}].{key} must be a bool or the string "release"',
            key_path=f"{base}.{key}",
            line=finder.line(key),
        )

    return DesktopBuildSettings(
        byte_compile=_tri("byte_compile"),
        strip_source=_tri("strip_source"),
    )


def _parse_ios_python_build_settings(
    ios: dict, finder: _LineFinder
) -> DesktopBuildSettings:
    """Parse ``[tool.kivy.ios.python.build_settings]``.

    Nested under ``python`` (not directly under ``ios``) because
    ``ios.build_settings`` already names the free-form Xcode passthrough
    table (``[tool.kivy.ios.xcode.build_settings]``'s dataclass attribute);
    ``[tool.kivy.ios.python]`` is otherwise the natural home for anything
    about the shipped Python payload, and it is already a required table
    (see ``_parse_python_version``), so it is always present by this point.
    """
    python = ios.get("python")
    table = python.get("build_settings") if isinstance(python, dict) else None
    return _parse_desktop_build_settings(
        table, "tool.kivy.ios.python.build_settings", finder
    )


def _parse_swift_packages(
    overlay: dict, finder: _LineFinder, *, platform: str = "ios"
) -> list[SwiftPackageDep]:
    native = overlay.get("native")
    if not isinstance(native, dict):
        return []
    table = native.get("swift_packages")
    if table is None:
        return []
    table_path = f"tool.kivy.{platform}.native.swift_packages"
    if not isinstance(table, dict):
        raise ConfigError(f"[{table_path}] must be a table", key_path=table_path)
    out: list[SwiftPackageDep] = []
    for name, entry in table.items():
        key_path = f"{table_path}.{name}"
        if not isinstance(entry, dict):
            raise ConfigError(
                f"swift package {name!r} must be an inline table",
                key_path=key_path,
            )
        if platform == "macos":
            _refuse_xcode_target_settings(name, entry, key_path)
        url = entry.get("url")
        path = entry.get("path")
        if url is not None and (not isinstance(url, str) or not url):
            raise ConfigError(
                f"swift package {name!r} 'url' must be a non-empty string",
                key_path=key_path,
            )
        # Rule: exactly one of url / path identifies the package source.
        if bool(url) == bool(path):
            raise ConfigError(
                f"swift package {name!r} must set exactly one of 'url' or 'path'",
                key_path=key_path,
                hint="a remote package needs 'url' + 'requirement'; a local one "
                "needs a repo-relative 'path'.",
            )
        requirement: dict[str, object] | None = None
        if url:
            requirement = _parse_swift_requirement(
                name, entry.get("requirement"), key_path
            )
        else:
            path = _validate_swift_path(name, path, key_path)
        products = entry.get("products")
        if (
            not isinstance(products, list)
            or not products
            or not all(isinstance(p, str) and p for p in products)
        ):
            raise ConfigError(
                f"swift package {name!r} requires a non-empty 'products' list of "
                f"strings (the SPM library product(s) to link)",
                key_path=key_path,
            )
        out.append(
            SwiftPackageDep(
                name=name,
                products=tuple(products),
                url=url or None,
                path=path or None,
                requirement=requirement,
                link=_require_bool(
                    entry.get("link", True),
                    key_path=f"{key_path}.link",
                    field="link",
                    finder=finder,
                ),
                # Default true for a local `path` shim (the author controls its
                # own Package.swift and can declare `type: .dynamic` on purpose —
                # see keychain-spm's KeychainBridge); default false for a remote
                # `url` package, whose library product is `automatic` unless its
                # manifest says otherwise, which Xcode resolves to *static* for
                # a standalone consuming target like the one kivyforge generates.
                # `embed = true` on a static product fails at `xcodebuild build`,
                # not here, with an error that never mentions "static": `The
                # file "<Product>" couldn't be opened because there is no such
                # file.` Reproduced against two real remote products (Firebase's
                # FirebaseCore and FirebaseAuth) — see
                # docs/design/dev/ios-firebase-spm-signing-findings.md.
                # On macOS both keys are refused above, so this is True there:
                # the iOS default must not leak into pylock.macos.toml.
                embed=_require_bool(
                    entry.get("embed", not url or platform != "ios"),
                    key_path=f"{key_path}.embed",
                    field="embed",
                    finder=finder,
                ),
            )
        )
    return out


def _refuse_xcode_target_settings(name: str, entry: dict, key_path: str) -> None:
    """``link``/``embed`` say how an Xcode app target uses a product.

    A macOS ``.app`` has no Xcode target: every product is built into one
    framework the app loads (macos-swift-packages-proposal §3.1), so neither
    has a meaning there, and accepting one would promise a choice nothing
    makes.
    """
    for key in ("link", "embed"):
        if key in entry:
            raise ConfigError(
                f"swift package {name!r} sets {key!r}, which macOS does not use",
                key_path=f"{key_path}.{key}",
                hint="on macOS every product is built into "
                "Contents/Frameworks/KivyforgePackages.framework, which your "
                "Python code loads; remove the key.",
            )


def _parse_swift_requirement(
    name: str, requirement: object, key_path: str
) -> dict[str, object]:
    valid = ", ".join(sorted(VALID_SWIFT_REQUIREMENT_KINDS))
    if not isinstance(requirement, dict) or len(requirement) != 1:
        raise ConfigError(
            f"remote swift package {name!r} needs a 'requirement' with exactly one "
            f"version rule",
            key_path=key_path,
            hint=f"valid rules: {valid}.",
        )
    ((kind, value),) = requirement.items()
    if kind not in VALID_SWIFT_REQUIREMENT_KINDS:
        raise ConfigError(
            f"swift package {name!r} has unknown requirement rule {kind!r}",
            key_path=key_path,
            hint=f"valid rules: {valid}.",
        )
    if kind == "range":
        if (
            not isinstance(value, list)
            or len(value) != 2
            or not all(isinstance(v, str) and v for v in value)
        ):
            raise ConfigError(
                f"swift package {name!r} 'range' must be two version strings "
                f"[lower, upper)",
                key_path=key_path,
            )
    elif not isinstance(value, str) or not value:
        raise ConfigError(
            f"swift package {name!r} requirement {kind!r} must be a non-empty string",
            key_path=key_path,
        )
    return dict(requirement)


def _validate_swift_path(name: str, path: object, key_path: str) -> str:
    if not isinstance(path, str) or not path:
        raise ConfigError(
            f"swift package {name!r} 'path' must be a non-empty string",
            key_path=key_path,
        )
    if _is_absolute_source(path):
        raise ConfigError(
            f"swift package {name!r} 'path' must be relative, not an absolute path",
            key_path=key_path,
        )
    parts = PurePosixPath(_posix_normpath(path)).parts
    if parts and parts[0] == "..":
        raise ConfigError(
            f"swift package {name!r} 'path' must not escape the project directory",
            key_path=key_path,
        )
    return path


def _require_bool(
    value: object, *, key_path: str, field: str, finder: _LineFinder
) -> bool:
    """Reject non-boolean TOML values. ``bool("false")`` is ``True``, so coercing
    with ``bool()`` would silently turn a stray string/int into the wrong flag.
    """
    if not isinstance(value, bool):
        raise ConfigError(
            f"[{key_path}] must be a boolean (true/false), not {type(value).__name__}",
            key_path=key_path,
            line=finder.line(field),
        )
    return value


def _parse_signing(ios: dict, finder: _LineFinder) -> SigningConfig:
    signing = ios.get("signing")
    if signing is None:
        return SigningConfig()
    if not isinstance(signing, dict):
        raise ConfigError(
            "[tool.kivy.ios.signing] must be a table",
            key_path="tool.kivy.ios.signing",
        )
    return SigningConfig(
        team_id=signing.get("team_id", ""),
        identity=signing.get("identity", "Apple Development"),
        provisioning_profile=signing.get("provisioning_profile", ""),
        auto_signing=_require_bool(
            signing.get("auto_signing", True),
            key_path="tool.kivy.ios.signing.auto_signing",
            field="auto_signing",
            finder=finder,
        ),
        upload_symbols=_require_bool(
            signing.get("upload_symbols", True),
            key_path="tool.kivy.ios.signing.upload_symbols",
            field="upload_symbols",
            finder=finder,
        ),
    )


def _parse_info_plist(
    overlay: dict,
    finder: _LineFinder,
    *,
    platform: str = "ios",
    managed: frozenset[str] = MANAGED_INFO_PLIST_KEYS,
) -> dict[str, object]:
    info = overlay.get("info_plist")
    if info is None:
        return {}
    key_path = f"tool.kivy.{platform}.info_plist"
    if not isinstance(info, dict):
        raise ConfigError(f"[{key_path}] must be a table", key_path=key_path)
    conflicts = sorted(set(info) & managed)
    if conflicts:
        raise ConfigError(
            f"[{key_path}] sets kivyforge-managed key(s): {', '.join(conflicts)}",
            key_path=key_path,
            line=finder.line("info_plist"),
            hint="set these via their dedicated schema fields instead.",
        )
    return dict(info)


def _parse_build_settings(ios: dict, finder: _LineFinder) -> dict[str, str]:
    # Rule 8: reserved keys under xcode.build_settings are rejected.
    xcode = ios.get("xcode")
    if not isinstance(xcode, dict):
        return {}
    settings = xcode.get("build_settings")
    if settings is None:
        return {}
    if not isinstance(settings, dict):
        raise ConfigError(
            "[tool.kivy.ios.xcode.build_settings] must be a table",
            key_path="tool.kivy.ios.xcode.build_settings",
        )
    conflicts = sorted(set(settings) & RESERVED_BUILD_SETTINGS)
    if conflicts:
        raise ConfigError(
            f"[tool.kivy.ios.xcode.build_settings] sets toolchain-reserved key(s): "
            f"{', '.join(conflicts)}",
            key_path="tool.kivy.ios.xcode.build_settings",
            line=finder.line("build_settings"),
            hint="these are managed by the toolchain and cannot be overridden.",
        )
    # Xcode build settings are strings (spec 01); reject non-strings rather than
    # silently str()-coercing a TOML int/bool/list into a surprising value.
    result: dict[str, str] = {}
    for key, value in settings.items():
        if not isinstance(value, str):
            raise ConfigError(
                f"[tool.kivy.ios.xcode.build_settings].{key} must be a string, not "
                f"{type(value).__name__} (Xcode build settings are strings; quote "
                f'the value, e.g. {key} = "NO")',
                key_path=f"tool.kivy.ios.xcode.build_settings.{key}",
                line=finder.line(key),
            )
        result[key] = value
    return result


def _check_conditional_build_settings(
    settings: dict[str, str], *, managed: dict[str, bool], finder: _LineFinder
) -> None:
    """Reject a conditional key the toolchain will also write (spec 01).

    *managed* says, per :data:`CONDITIONAL_BUILD_SETTINGS` key, whether this
    config sets the setting that makes ``managed_settings`` emit it.
    """
    for key, controller in CONDITIONAL_BUILD_SETTINGS.items():
        if key in settings and managed[key]:
            raise ConfigError(
                f"[tool.kivy.ios.xcode.build_settings] sets {key}, which kivyforge "
                f"writes from {controller}",
                key_path=f"tool.kivy.ios.xcode.build_settings.{key}",
                line=finder.line(key),
                hint=f"remove one of them; while {controller} is set, kivyforge's "
                f"value would replace yours.",
            )


def _parse_privacy(ios: dict) -> str | None:
    privacy = ios.get("privacy_manifest")
    if privacy is None:
        return None
    if not isinstance(privacy, dict):
        raise ConfigError(
            "[tool.kivy.ios.privacy_manifest] must be a table",
            key_path="tool.kivy.ios.privacy_manifest",
        )
    return privacy.get("source")


def _parse_entitlements(ios: dict) -> dict[str, object]:
    ent = ios.get("entitlements")
    if ent is None:
        return {}
    if not isinstance(ent, dict):
        raise ConfigError(
            "[tool.kivy.ios.entitlements] must be a table",
            key_path="tool.kivy.ios.entitlements",
        )
    return dict(ent)


class _LineFinder:
    """Best-effort source-line lookup for a bare key name.

    tomllib does not expose per-key positions for semantically-valid TOML, so
    we scan the raw text for the first ``key =`` (or ``[table]``) occurrence.
    Returns None when not found; callers fall back to the dotted key path.
    """

    def __init__(self, text: str) -> None:
        self._lines = text.splitlines()

    def line(self, key: str) -> int | None:
        key_re = re.compile(rf"^\s*(\[*\s*){re.escape(key)}\b")
        for i, line in enumerate(self._lines, start=1):
            if key_re.search(line):
                return i
        return None

    def table_line(self, *parts: str, prefix: bool = False) -> int | None:
        """The line of a ``[a.b."c"]`` header, each part bare or quoted.

        With *prefix*, also a header of a table below it (``[a.b.c.d]``).
        """
        quoted = [
            rf"""(?:{re.escape(p)}|"{re.escape(p)}"|'{re.escape(p)}')""" for p in parts
        ]
        end = r"\s*[.\]]" if prefix else r"\s*\]"
        header = re.compile(r"^\s*\[\s*" + r"\s*\.\s*".join(quoted) + end)
        for i, line in enumerate(self._lines, start=1):
            if header.search(line):
                return i
        return None

    def key_line(self, key: str, *, after: int | None = None) -> int | None:
        """The first ``key =``, bare or quoted, on or after line *after*."""
        pattern = re.compile(
            rf"""^\s*(?:{re.escape(key)}|"{re.escape(key)}"|'{re.escape(key)}')\s*="""
        )
        start = after or 1
        for i, line in enumerate(self._lines[start - 1 :], start=start):
            if pattern.search(line):
                return i
        return None

    def unknown_key_line(self, entry: UnknownKey) -> int | None:
        """The line of an unknown key: its own ``[header]``, else ``key =``.

        ``line`` alone misses both a sub-table header (``[tool.kivy.android.
        proguard]`` does not start with ``proguard``) and a dotted key
        (``signing.team_idd = ...``).
        """
        header_re = re.compile(
            rf"^\s*\[\[?\s*{re.escape(entry.header)}\.{re.escape(entry.key)}\s*[\].]"
        )
        dotted_re = re.compile(rf"^\s*([\w\"'-]+\s*\.\s*)*{re.escape(entry.key)}\s*=")
        for pattern in (header_re, dotted_re):
            for i, line in enumerate(self._lines, start=1):
                if pattern.search(line):
                    return i
        return None
