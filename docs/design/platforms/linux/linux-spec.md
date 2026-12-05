# Linux — Design Spec

The Linux backend produces a self-contained, distributable application. The
**primary artifact is an [AppImage](https://appimage.org/)** (`package -f
appimage`, the default): a single executable file the user can `chmod +x` and
run on any mainstream distribution. The **run-from-folder AppDir**
(`package -f folder`) is the required substrate the AppImage wraps — it is also
the no-FUSE / CI / container-safe path and the debugging substrate. Like macOS
it bundles a relocatable CPython, the app's resolved wheels, and the user's
source; unlike macOS there is no code-signing analog on Linux.

> **Status: implemented.** The Linux backend ships: `[tool.kivy.linux]`
> parsing, `pylock.linux.toml` resolution (python-build-standalone
> `x86_64-unknown-linux-gnu` / `aarch64-unknown-linux-gnu` runtime +
> manylinux-tagged wheels), the AppDir generator (`AppRun` shell launcher,
> generated `.desktop` + hicolor icons), `build` / `run` / `package -f
> appimage|folder`, and Linux `doctor` checks. Developed and verified on WSL2
> Ubuntu (x86_64); aarch64 is a Raspberry Pi *target* (cross-build only). A
> couple of details differ from the original plan and are flagged inline (the
> resolver requests the full manylinux tag ladder in one pip invocation rather
> than relying on pip's `--platform` expansion, and the effective glibc floor
> is derived on demand rather than stored as a distinct lock field).

## Scope

In scope for the Linux backend:

- `[tool.kivy.linux]` overlay parsing + a `LinuxConfig` dataclass.
- `pylock.linux.toml` resolution (Linux Python runtime + manylinux-tagged wheels).
- An AppDir bundle generator (`AppRun` launcher, bundled Python + wheels + app
  source, generated `.desktop` entry + hicolor icons).
- A declared **native-binaries channel** (`[tool.kivy.linux.native.binaries]`)
  for non-wheel `.so`s / helper executables — *implemented*
  (see ["Native binaries that are not wheels"](#native-binaries-that-are-not-wheels-toolkivylinuxnativebinaries)).
- `build` / `run` (launch `./AppRun`) and `package -f appimage` (default) /
  `-f folder`.
- Linux `doctor` checks.
- **aarch64 as a build *target*** — cross-built on Linux x86_64, run on a
  Raspberry Pi 4 or 5 with 64-bit Raspberry Pi OS. See
  [Architectures](#architectures).

Out of scope for the Linux backend (deferred / external):

- **`.deb` / `.rpm` native packages** — external; recommend
  [`fpm`](https://github.com/jordansissel/fpm). Revisited only on a concrete
  user-demand signal ("package for my distro's repo").
- **Flatpak** — external; recommend `flatpak-builder`. Revisited on a
  Flathub / sandboxing / immutable-distro demand signal.
- **Opt-in first-run self-integration** (a prompt to copy the `.desktop`/icon
  into `~/.local/share/applications/` using `$APPIMAGE`/`$APPDIR`) — designed
  here as a fast-follow, not built this phase (see
  ["Desktop integration"](#desktop-integration)).
- **32-bit ARM** (`armv7l` / `armhf`) — a third arch, a different PBS triple,
  and a manylinux tier with far worse wheel coverage. 64-bit Pi OS is the
  default image.
- **Native aarch64 *building*** (kivyforge running on the Pi) — untested and
  unclaimed. The supported path is cross-build only.
- **musl / Alpine** — static PBS musl builds can't `dlopen()` extensions, and
  Kivy publishes no musllinux wheels. Out of scope.
- **AppImage update metadata / zsync**, and **signing** — no Linux signing
  analog is in scope.

## Architectures

Supported:

- **`x86_64`** — native on a Linux x86_64 host (the default).
- **`aarch64`** — **cross-only** from an x86_64 Linux host. Opt in with
  `[tool.kivy.linux].archs = ["aarch64"]` (or both). `package --arch aarch64`
  produces one AppImage; there is no fat binary.

**The Pi is a target, never a host.** kivyforge never executes on the Pi.
Supported combination: Raspberry Pi 4 or 5 running 64-bit Raspberry Pi OS.
A Windows machine cannot build this target at all (`check_host_capability`
requires Linux; WSL2 counts). Hardware confirmation so far is a **Pi 5**
(Debian 13 / labwc, Broadcom V3D) in
[`aarch64-pi-target-findings.md`](../../dev/aarch64-pi-target-findings.md);
a Pi 4 has not been run.

32-bit ARM and musl are out of scope, with the reasons in §Scope.

The byte-compile ladder already handles a foreign target: the staged aarch64
interpreter cannot run on x86_64, so compilation falls back to a final CPython
of the same minor on the host: the one `pylock.linux.toml` pins for x86_64
Linux whenever `archs` includes `aarch64`
([10 — byte-compiling](../../common/10-byte-compile.md)). A `.pyc`'s magic number is keyed to the minor,
not the architecture. `appimagetool` runs as a *host* binary and embeds the
*target* type2 runtime with `--runtime-file`.

## `[tool.kivy.linux]` overlay

An additive overlay on top of the shared `[project]` + `[tool.kivy]` tables (see
[common pyproject spec](../../common/01-pyproject-kivy-spec.md)). Only fields
that differ from the cross-platform defaults or are Linux-specific appear here.

```toml
[tool.kivy.linux]
schema_version = 1
app_id = "org.example.myapp"     # reverse-DNS; .desktop basename, Icon=, StartupWMClass
glibc_floor = "2.17"             # optional; drives the manylinux resolve tag (see below)
archs = ["x86_64"]               # x86_64 (default) and/or aarch64 (Pi target)

[tool.kivy.linux.python]
version = "3.15.0"               # bundled Python runtime version

[tool.kivy.linux.icons]
source = "assets/icon.png"       # 1024×1024 PNG → root icon + hicolor sizes

[tool.kivy.linux.desktop]
categories = ["Utility"]         # freedesktop main categories for the .desktop entry

[tool.kivy.linux.build_settings]
byte_compile = "release"   # "release" | true | false — .pyc for usr/app + usr/lib
strip_source = "release"   # "release" | true | false — drop .py once byte-compiled

# extra_index_urls / find_links / exclude behave as on iOS/macOS.
```

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `schema_version` | integer | yes | — | Linux overlay schema version; independent of other platforms'. |
| `app_id` | string | yes | — | Reverse-DNS identifier. Names the `.desktop` file (`<app_id>.desktop`), the `Icon=` key, and the window `StartupWMClass` / Wayland app-id. Only letters, digits, hyphen, period allowed (a valid `.desktop` basename); an invalid `app_id` is a hard `ConfigError` (mirrors the macOS `bundle_id` fail-fast). |
| `glibc_floor` | string | no | *(runtime floor, 2.17)* | The Linux analog of macOS `minimum_system_version`. `None` means the runtime's own glibc floor (2.17) applies. Setting it *higher* (e.g. `"2.28"`) admits newer-manylinux-only wheels at the cost of raising the artifact's host floor. A value *below* the runtime floor is the same config-time error macOS raises via `floor_error`. |
| `archs` | list of string | no | `["x86_64"]` | Target architecture set: `x86_64` (native) and/or `aarch64` (cross-only from an x86_64 Linux host; Raspberry Pi target). Unlike macOS there is **no fat binary** — each arch is a separate AppImage. |
| `extra_index_urls` | list of string | no | `[]` | Supplemental wheel indexes (manylinux tags), same semantics as iOS/macOS. |
| `find_links` | list of string | no | `[]` | Repo-relative vendored-wheel directories for `lock`. A package with any wheel here comes only from `find_links`, on every arch ([package-index-proposal §3](../../dev/package-index-proposal.md#3-behaviour-and-config)). |
| `exclude` | list of string | no | `[]` | Prune unused transitive deps from the resolved graph. |

Icons: `[tool.kivy.linux.icons].source` (1024×1024 PNG) is resized into the
freedesktop **hicolor** size set plus the root `<app_id>.png` AppImage requires.
Resizing uses [Pillow](https://python-pillow.org/), a core dependency. Splash screens are not a desktop
concept and have no subtable.

> **Implementation note — default icon when `source` is unset.** `appimagetool`
> refuses to build unless the icon named by the `.desktop` `Icon=` key exists at
> the AppDir root, so an icon is *not* optional at package time even when the
> project configures none. When `source` is unset, kivyforge therefore writes a
> plain generated solid-colour `<app_id>.png` (root + a 256px hicolor entry)
> using **only the standard library** (`zlib`), so Pillow stays an opt-in extra
> needed only for resizing a real source image.

> **`.DirIcon`.** kivyforge also writes `.DirIcon` (a copy of the root
> `<app_id>.png`) at the AppDir root. `appimagetool` derives `.DirIcon` from the
> `.desktop` `Icon=` key at package time, but the **`-f folder` artifact** is
> consumed directly by file managers / AppImage tooling that read `.DirIcon` for
> the directory icon, so the backend emits it for a consistent icon across both
> artifacts. It is a plain copy (not a symlink) to keep the folder artifact
> self-contained and relocatable.

Desktop entry: `[tool.kivy.linux.desktop].categories` supplies the freedesktop
main categories written into the `.desktop` `Categories=` key (default
`Utility`).

Build settings: `[tool.kivy.linux.build_settings]` controls byte-compiling the
shipped Python payload — `usr/app/` and `usr/lib/` only, never the staged
stdlib. `byte_compile` / `strip_source` are each `"release"` (the default,
meaning `package` and `run --release` only — plain `build`/`run` keep
readable `.py`) or an explicit `true`/`false`; `strip_source` is ignored while `byte_compile` is
off. The compiler is picked in order: the bundle's own staged
`usr/python/bin/python3` when it can run on this host (target arch == host
arch — kivyforge never depends on emulation); otherwise a final CPython of
the same minor found on the host; otherwise, `byte_compile = "release"`
degrades to shipping source with a warning, while `byte_compile = true` fails
the build outright. The search after the staged interpreter is described once,
in [10 — byte-compiling](../../common/10-byte-compile.md). Same defaults and
ladder as [windows-spec](../windows/windows-spec.md) and
[macos-spec](../macos/macos-spec.md).

Shared `[tool.kivy]` keys consumed: `display_name` (→ `.desktop` `Name=`),
`app_dir`, `entry_point`. `orientation` is not meaningful on desktop and is
ignored.

## Python runtime acquisition

Linux uses the same relocatable-CPython strategy as macOS — the shared
[`RuntimeProvider` abstraction](../../common/07-runtime-provider-pattern.md)
backed by [`python-build-standalone`](https://github.com/astral-sh/python-build-standalone)
(PBS) — with the **`x86_64-unknown-linux-gnu`** `install_only` build. PBS's
GitHub metadata fetcher is triple-agnostic, so this is a one-line
specialization of the generic `PbsProvider` (baseline microarchitecture, not
the `_v2`/`_v3` variants).

The linux-gnu `install_only` archive is the same unix-prefix layout as the
darwin ones (`bin/`, `lib/python3.x/`) and uses `$ORIGIN`-relative rpaths, so it
is relocatable as-shipped — **no patchelf pass**, and the shared normalization
applies unchanged. There is **no `lipo` merge**: Linux ships one arch per
AppImage.

This inherits a **glibc ≥ 2.17 floor** (manylinux2014-class) from PBS's
build host, with no old-distro build host of our own. **musl is out of scope.**

### No compiled build step

The AppDir entry point (`AppRun`) is a POSIX shell script (see
["Launcher"](#launcher)), so kivyforge builds **no native code at package
time** — no manylinux/low-glibc build container is needed. (If a compiled shim
ever became necessary it would have to be built in a manylinux2014-class
container so it couldn't raise the bundle's glibc floor above the runtime's.
Recorded here as a conditional, not a task.)

## `pylock.linux.toml`

Same pattern as macOS (see [common lockfile concept](../../common/03-lockfile-concept.md)):
PEP 751 `[[packages]]` for wheels + a single `[tool.kivyforge]` extension table
holding the runtime pin and provenance. The platform is identified by the
filename. Linux wheels use manylinux platform tags; `kivyforge lock` resolves
wheels honoring the glibc floor, records the arch set, and pins the matching
per-arch runtime artifact.

### manylinux resolution — the tag ladder

> **Implementation note — spike finding.** The original plan assumed pip
> expands the manylinux hierarchy downward from a single requested
> `--platform manylinux_2_17_x86_64` (matching `manylinux2014`, `manylinux2010`,
> `manylinux1`, and lower `manylinux_2_y`). **This is not how pip 26.x
> behaves.** With an explicit `--platform`, pip matches only that exact tag
> (plus its legacy alias — `manylinux2014` ⇄ `manylinux_2_17`, etc.) and does
> **not** accept wheels built for an older glibc. Empirically, requesting
> `--platform manylinux_2_39_x86_64` found no match for a package whose newest
> wheel was tagged `manylinux_2_28` — no downward expansion.

The resolver therefore requests the **full manylinux ladder at or below the
floor in one pip invocation**. For a floor of glibc 2.17 that is the perennial
tags `manylinux_2_5_x86_64` … `manylinux_2_17_x86_64` plus the legacy aliases
(`manylinux1`, `manylinux2010`, `manylinux2014`) that map at or below the floor.
Passing several `--platform` flags to a single `pip install --dry-run --report`
run resolves **one consistent version set** while accepting a wheel that matches
any requested tag — so a package that ships only a `manylinux1` wheel and one
that ships `manylinux2014` are both locked at the newest version whose wheel
runs on the floor. A wheel that needs a *newer* glibc than the floor
(`manylinux_2_28` when the floor is 2.17) is correctly excluded; if that leaves
a compiled dependency uncovered, `lock` fails fast and names the package (raise
`glibc_floor`, or supply `extra_index_urls`/`find_links`).

The `Variant` seam carries the primary tag plus these extra request tags; the
generic resolver passes them all to pip. macOS is unaffected (its variants
carry a single tag).

### Coverage rule

A wheel's (possibly compound, dot-joined) platform tag covers `x86_64` when any
of its sub-tags is a manylinux tag (legacy `manylinux1`/`manylinux2010`/
`manylinux2014` or perennial `manylinux_2_y`) for `x86_64`, or the plain
`linux_x86_64` tag. `musllinux_*` never covers. `py3-none-any` is pure-Python
and always complete (handled by the shared core).

Plain `linux_x86_64` (non-manylinux) wheels are **accepted only from
`find_links`** with a warning that the tag makes no glibc promise — they are the
user's own vendored wheels and portability is their call.

### Effective glibc floor

`[tool.kivyforge.python_runtime].floor` records the runtime's own glibc floor
(2.17). The artifact's **effective** host requirement is
`max(runtime floor, highest locked wheel manylinux level)` — it is **derived on
demand** from the locked wheels (by `doctor` and the docs) rather than stored as
a separate field, keeping the shared lock model platform-agnostic.

> **The recorded runtime floor (2.17) is a pinned assumption, not a derived
> value.** PBS's `install_only` archives expose no structured glibc metadata, and
> `kivyforge lock` records only the runtime's URL + SHA-256 (it does not download
> the archive), so there is nothing to inspect at lock time. The floor is
> therefore a constant tracked in kivyforge (`DEFAULT_GLIBC_FLOOR`) and versioned
> with releases: **if PBS raises its linux-gnu build baseline above glibc 2.17,
> that constant must be bumped in the same release**, or the lock/doctor would
> advertise compatibility the binary no longer meets. A deeper safeguard —
> ELF-inspecting the staged `bin/python3` version-needs at build time to *prove*
> the floor — is a deferred fast-follow, recorded here rather than built.

## AppDir / AppImage layout

**The folder artifact *is* an AppDir** — one tree serves `-f folder`,
`-f appimage`, and the dev loop:

```
build/linux/MyApp.AppDir/
├── AppRun                          ← POSIX sh launcher (generated)
├── <app_id>.desktop                ← generated from [project] + [tool.kivy.linux]
├── <app_id>.png                    ← root icon (appimagetool requirement)
├── .DirIcon                        ← copy of the root icon (folder-artifact icon)
└── usr/
    ├── app/                        ← user code (from [tool.kivy].app_dir)
    ├── bin/                        ← declared native binaries (native.binaries);
    │                                 absent when the table is empty
    ├── lib/                        ← installed wheels (site-packages)
    ├── python/                     ← PBS runtime (bin/, lib/python3.x/)
    └── share/icons/hicolor/<N>x<N>/apps/<app_id>.png
```

### Launcher

`AppRun` is a POSIX shell script — AppImage does not require an ELF `AppRun`,
and Linux has no analog of the Finder/LaunchServices problem that forced the
compiled Mach-O stub on macOS. It resolves its own directory via
`readlink -f`, then exports:

- `PYTHONHOME=$HERE/usr/python`
- `PYTHONPATH=$HERE/usr/app:$HERE/usr/lib`
- `PYTHONNOUSERSITE=1` (isolate from `~/.local` / user site config)
- `SDL_VIDEO_X11_WMCLASS=<app_id>` and its Wayland analog
  (`SDL_VIDEO_WAYLAND_WMCLASS`) so the window's WM_CLASS matches the
  `.desktop`'s `StartupWMClass` and the app groups under its own icon

and `exec`s `"$HERE/usr/python/bin/python3" "$HERE/usr/app/<entry_point>.py"
"$@"`. A dotted `entry_point` (e.g. `pkg.start`, per the shared
[`app_dir`/`entry_point` contract](../../common/01-pyproject-kivy-spec.md#app_dir--entry_point-interaction))
maps to the nested source path `usr/app/pkg/start.py`. (Since the strip_source
fix the exec is `python3 -P -m <entry_point>`, which finds a sourceless `.pyc`
too.) For a `module:function` entry point the module is `_kivyforge_main`, the
launcher staged into `usr/app` that calls the function ([common spec](../../common/01-pyproject-kivy-spec.md#modulefunction-and-projectgui-scripts)).
The base launcher sets
**no `LD_LIBRARY_PATH`**: PBS rpaths are `$ORIGIN`-relative and manylinux wheels
vendor their native libs (auditwheel), so the environment stays clean for the
host's own libGL. The one exception is the declared native-binaries channel,
which **appends** `usr/bin` to `LD_LIBRARY_PATH` when (and only when) the app
declares native binaries — appending keeps host resolution first, so the "clean
for libGL" property holds (see
["Native binaries that are not wheels"](#native-binaries-that-are-not-wheels-toolkivylinuxnativebinaries)).

### Native binaries that are not wheels (`[tool.kivy.linux.native.binaries]`)

> **Implementation status: implemented.** A scoped addition to the shipped
> backend, mirroring the shipped macOS channel and specified alongside the
> Windows backend (which defines the same channel; see the
> [Windows spec](../windows/windows-spec.md#native-binaries-that-are-not-wheels)).
> The pure staging mechanics live in the shared
> `kivyforge/artifacts/native_stage_util.py` (extracted rule-of-three across
> macOS + Linux + the imminent Windows channel); the Linux backend consumes its
> `stage_binaries()` via a thin `native_stage.py` wrapper (`bin_label="usr/bin"`,
> translating `NativeStageError` → `AppDirError`) and added the `.tar.gz`/`.tgz`
> extraction to it. Demonstrated by
> [`examples/desktop/hello-native`](../../../../examples/desktop/hello-native),
> which ships a helper (`roll`, by name) and a library (`libgreet.so`, by soname)
> on both Linux and macOS from one source tree.

Some apps need native binaries that no wheel delivers: vendor SDK `.so`s or
helper executables (a bundled `ffmpeg`). The
**`[tool.kivy.linux.native.binaries]`** table is the declared channel — the
desktop sibling of iOS's `[tool.kivy.ios.native.xcframeworks]`, same
name → `{ version, source }` shape, same explicit-source rules (a direct
download URL or a repo-relative path; absolute/escaping paths rejected):

```toml
[tool.kivy.linux.native.binaries]
sdk    = { version = "2.1.0", source = "https://vendor.example/sdk-2.1.0-linux-x86_64.zip" }
ffmpeg = { version = "7.1",   source = "binaries/linux/ffmpeg" }
```

Semantics, per pipeline stage:

- **`lock`** — resolves each artifact's SHA-256 and pins
  `name`/`version`/`source`/`sha256` in a
  `[[tool.kivyforge.native_binaries]]` array in `pylock.linux.toml` — the
  same integrity discipline as wheels and the runtime.
- **`build`** — fetches through the shared download/cache/verify machinery
  and stages into **`usr/bin/`** (single files copied as-is with exec bits
  preserved; `.zip`, `.tar.gz`, and `.tgz` sources extracted preserving
  structure — tar is unpacked with the hardened `filter="data"` extractor.
  macOS, by contrast, handles `.zip` only).
- **`AppRun`** — when the app declares native binaries, prepends
  `$HERE/usr/bin` to `PATH` (helpers run by name —
  `subprocess.run(["ffmpeg", ...])`, CWD-independently: `AppRun` does not
  `chdir` into `usr/app`) and **appends** `$HERE/usr/bin` to `LD_LIBRARY_PATH`
  (declared `.so`s load by soname — `ctypes.CDLL("libgreet.so")` — and their
  inter-library `NEEDED` deps resolve). Both exports are omitted entirely when
  the table is empty (symmetry with the "absent `usr/bin`" rule). The loading
  model — and why *append* rather than by-path-only or prepend — is analysed in
  ["Library loading model"](#library-loading-model) below.
- **`doctor`** — each declared source exists/is reachable, and each staged
  ELF's class + machine matches the target arch (an aarch64 or 32-bit binary
  fails only at load time with a cryptic message). A best-effort WARN comparing
  the binary's glibc version-needs (its `GLIBC_2.xx` symbol requirements) against
  the effective floor is a **deferred fast-follow** — it needs verneed
  (`.gnu.version_r`) parsing beyond the header-only class/machine read, and
  parallels the deferred `python3` version-needs safeguard noted under
  ["Effective glibc floor"](#effective-glibc-floor). Until then, a declared
  binary's host floor is the user's own call (the same caveat as a vendored
  plain `linux_x86_64` wheel).
- **No signing** exists on Linux, so there is no signing interaction.

#### Library loading model

Helper *executables* are unambiguous — they go on `PATH` and run by name. The
real design question is how declared shared libraries (`.so`) become loadable.
On Linux the dynamic loader resolves a `dlopen`-by-soname roughly in the order
`LD_LIBRARY_PATH` → the binary's `RUNPATH` → `/etc/ld.so.cache` → default system
dirs, so `LD_LIBRARY_PATH` is the only lever available without rewriting the
user's binary (patchelf/rpath surgery would cross the consume-prebuilt-artifacts
boundary — out of scope). Three models were considered:

| Model | By-name load | Transitive `NEEDED` among declared libs | Host libGL/libEGL resolution | Subprocess env pollution | Can override same-soname system lib |
|-------|:---:|:---:|:---:|:---:|:---:|
| **A** — PATH only, `.so` by absolute path (macOS parity) | ✗ | ✗ (only the top lib the app names loads) | untouched (safest) | none | ✗ |
| **B** — append `usr/bin` to `LD_LIBRARY_PATH` **(chosen)** | ✓ | ✓ | host searched first (preserved) | low (appended → low priority) | ✗ (by design) |
| **C** — prepend `usr/bin` to `LD_LIBRARY_PATH` | ✓ | ✓ | **shadowed** (declared wins) | high (declared wins in children) | ✓ |

**Chosen: B (append).** It is the only model that loads a *multi-`.so` SDK*: by-
path loading (A) resolves only the single library the app explicitly `dlopen`s,
so a declared `libA.so` needing a declared `libB.so` fails under A. B also lets
third-party packages that `dlopen` their own vendored lib by soname work (they
can't be told to use an absolute path). Appending puts `usr/bin` at *lowest*
priority, so the host's own libraries and the wheels' auditwheel-vendored `.so`s
still win — which preserves this spec's "keep the environment clean for host
libGL/libEGL" property. **C (prepend) is rejected**: it shadows host libraries
of the same soname (the exact perturbation this spec set out to avoid) and
pollutes spawned subprocesses at high priority (a system `ffmpeg`/`git` could
pick up the wrong `libssl`). The one thing append cannot do — override a
same-soname system library with a vendored copy — is precisely the safety
property we want, so it is a feature, not a limitation.

macOS cannot offer any of B/C: `DYLD_*` is stripped under SIP / Hardened
Runtime, so the macOS spec documents by-path loads only. The by-path recipe
on Linux is `Path(sys.prefix).parent / "bin"` (`sys.prefix` is `usr/python`,
so its parent is `usr/`, giving the `bin` directory; the same derivation holds
on Windows). macOS keeps libraries in `Contents/Frameworks`, so there it is
`Path(sys.prefix).parents[1] / "Frameworks"`. Linux simply adds the by-name
convenience on top. A vendor `.so` whose *sibling* dependencies are
not themselves declared (and lack `$ORIGIN` rpaths) still won't resolve them;
declare the whole set, preload in order via `ctypes`, or ask the vendor for
`$ORIGIN`-rpath'd builds.

**The boundary:** kivyforge fetches, verifies, and stages declared binaries.
It does **not** resolve their dependencies or patch their rpaths (the
consume-prebuilt-artifacts principle). And **the glibc floor is the user's
own call for these files**: a declared binary bypasses the manylinux tag
machinery, so kivyforge cannot vouch for its portability beyond the
best-effort `doctor` WARN — the same caveat as plain `linux_x86_64` wheels
from `find_links`.

**Two AppImage-specific notes:** the mounted AppImage is **read-only** — a
helper that writes next to itself works from the `-f folder` artifact but
fails inside the AppImage. And **the escape hatch remains**: files dropped
under `app_dir` are copied wholesale into `usr/app/` (exec bits preserved)
but get no pinning, no `PATH` entry, and no arch check — load them by
absolute path derived from `__file__`.

### Desktop integration

The `.desktop` entry is **generated** from `pyproject.toml` at package time (the
Linux analog of `Info.plist`/`.icns`):

- `Name` ← `display_name`
- `Exec=AppRun %f`
- `Icon=<app_id>`
- `Categories` ← `[tool.kivy.linux.desktop].categories` (default `Utility;`)
- `StartupWMClass=<app_id>`, `Terminal=false`, `Type=Application`

It must pass `desktop-file-validate` (also a `doctor` check).

**Opt-in first-run self-integration** (a prompt to copy the `.desktop`/icon into
`~/.local/share/applications/` after the user agrees, using `$APPIMAGE`/
`$APPDIR`) is a designed **fast-follow**, not built this phase.

## `build` / `run` / `package`

- **`build`** — resolve (if needed), acquire the runtime and wheels, and
  assemble the AppDir tree.
- **`run`** — build (unless `--no-build`), then execute `./AppRun` directly in
  the foreground so the developer sees stdout/stderr + tracebacks. The fast dev
  loop needs no AppImage and no FUSE. `--release` builds
  the release flavor first, so `byte_compile`/`strip_source` apply exactly as
  they do for `package` — the only way to exercise them through the dev loop
  (added 2026-09-23, test-matrix §5.5; it does not combine with `--no-build`,
  since nothing records which flavor the existing build was).
- **`package -f appimage`** (default) — wrap the AppDir into a single
  `.AppImage` executable. **`package -f folder`** emits the AppDir directory
  itself (the substrate / fallback).

### AppImage tooling

`package -f appimage` acquires two pinned build tools through the existing
`kivyforge/artifacts` download / cache / SHA-256-verify machinery:

- a pinned **`appimagetool`** static build, and
- a pinned **type2 static-FUSE runtime** file (`--runtime-file`).

Embedding a static-FUSE runtime means users aren't hit by the
libfuse2-vs-libfuse3 packaging mess on current distros (Ubuntu 24.04's
`libfuse2t64` rename, etc.). These pins live as **constants in kivyforge**,
versioned with kivyforge releases — they are build tools, not app dependencies,
so they do not belong in the app's lockfile.

Invocation runs with `APPIMAGE_EXTRACT_AND_RUN=1` so the *build host* needs no
FUSE either (WSL2 / containers / CI just work):

```
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 appimagetool \
    --runtime-file <type2-runtime> MyApp.AppDir <output>
```

Output: `dist/linux/<Name>-<version>-x86_64.AppImage`, `chmod +x`.
Update-embedding / zsync is out of scope.

### FUSE / host contract (user-facing)

The embedded static-FUSE type2 runtime means the *shipped* AppImage needs no
host **`libfuse2` package** — that removes the libfuse2-vs-libfuse3 packaging
pain, **not** the kernel's FUSE support. To self-mount, the runtime still needs
the kernel **`/dev/fuse`** device available at launch; a locked-down environment
(hardened container, some CI, restrictive sandbox) that lacks `/dev/fuse` will
fail to mount. `--appimage-extract-and-run` (or `APPIMAGE_EXTRACT_AND_RUN=1`) is
the universal, no-kernel-FUSE fallback and is surfaced in the `package` output
and docs. So precisely: no `libfuse2` *package* is ever required; kernel FUSE is
required only for the default self-mount path, and extract-and-run needs neither.

`libGL`/`libEGL` and an X11 or Wayland session come **from the host** — nobody
vendors these. The docs and `doctor` state this as an explicit requirement so it
never surfaces as an opaque runtime crash. The artifact's host contract is:
glibc ≥ the effective floor, `libGL`/`libEGL` present, and an X11/Wayland
session.

## No code signing

Linux has no analog of the macOS ad-hoc-signing floor (nothing refuses to run an
unsigned ELF), so the backend does no signing. Distribution trust on Linux is a
distro-repository / GPG-on-the-package concern handled by the external native
packaging tools, out of kivyforge's scope.

## `doctor` checks (Linux)

| Check | Scope | What it validates |
|-------|-------|-------------------|
| Host is Linux (glibc) | environment | Linux host; WARN on a musl host (the PBS gnu runtime won't run there). |
| GL libraries present | environment | `libGL.so.1` / `libEGL.so.1` findable (`ldconfig -p`); WARN with the host-contract message + distro package hints. |
| GStreamer | environment | `libgstreamer-1.0.so.0`, `libgstapp-1.0.so.0`, `libgstvideo-1.0.so.0` findable (`ldconfig -p`); WARN (only video needs them) with the Debian-family and Fedora package lists. The installed version is not compared with the 1.22 floor. |
| Display session | environment | `DISPLAY` / `WAYLAND_DISPLAY` set; WARN if headless with the `xvfb-run` hint. |
| kivyforge version | environment | Self-version; warn if newer on PyPI (best-effort). |
| App source directory | project | `[tool.kivy].app_dir` resolves to an existing directory. |
| glibc floor vs. runtime | project | `[tool.kivy.linux].glibc_floor` ≥ the runtime's 2.17 floor; reports the artifact's effective floor derived from the lock. |
| Architecture coverage | project | Every compiled dep resolves a manylinux `x86_64` wheel honoring the floor; FAIL names the package. |
| App icon | project | If `[tool.kivy.linux.icons].source` is set, FAIL unless a valid 1024×1024 PNG. SKIP if unset. |
| Desktop entry valid | project | The generated `.desktop` passes `desktop-file-validate`. SKIP if the tool isn't installed (optional); FAIL on actual validation errors. |
| find_links directories | project | If set, each entry is an existing directory containing `.whl` files. |
| Required hosts reachable | project | The lockfile hosts plus the pinned appimagetool / type2-runtime asset hosts. |

`doctor` reports each check as PASS / WARN / FAIL with a remediation hint; exit
code is non-zero only on FAIL.

Config-time (`kivyforge lock`/`build`/`package`, not `doctor`): an invalid
`app_id` (not a valid `.desktop` basename) is a hard `ConfigError`, mirroring
the macOS `bundle_id` fail-fast.

## Host requirements

- A Linux host with glibc (the gnu PBS runtime; musl hosts are unsupported).
  Cross-building aarch64 does not add a foreign toolchain or emulator.
- For `run` / interactive testing: `libGL`/`libEGL` and an X11 or Wayland
  session (on WSL2 this is WSLg; `LIBGL_ALWAYS_SOFTWARE=1` is the software-GL
  fallback and `xvfb-run` the headless path). `run` of an aarch64 AppDir on
  x86_64 cannot work; copy the AppImage to the Pi.
- No `libfuse2` **package** is required to *build* an AppImage
  (`APPIMAGE_EXTRACT_AND_RUN=1`) or to *run* the shipped one (the embedded
  static-FUSE runtime is statically linked). Kernel FUSE (`/dev/fuse`) is still
  needed for the shipped AppImage's default self-mount; where it is unavailable,
  run with `--appimage-extract-and-run` (or `APPIMAGE_EXTRACT_AND_RUN=1`), which
  needs no FUSE at all.
- `desktop-file-validate` (from `desktop-file-utils`) is optional — used by the
  `doctor` check when present.

## Module layout

Everything Linux-specific lives under the self-contained `kivyforge/platforms/linux/`
package (platform-first consolidation):

- `kivyforge/platforms/linux/__init__.py` — the `LinuxPlatform` backend
  (`host_system = "Linux"`, `package_formats = ("appimage", "folder")`) with its
  `build`/`run`/`package`/`doctor` verb methods (each lazily imports the module
  below).
- `kivyforge/platforms/linux/` (bundler modules) — the AppDir bundler + AppImage
  packaging (`bundle.py`, `runtime_stage.py`, `wheels_stage.py`, `launcher.py`,
  `desktop.py`, `icons.py`, `appimage.py`).
- `kivyforge/platforms/linux/lock/` — the lock profile + runtime provider
  (`profile.py`, `runtime.py`), built on the shared `kivyforge/lock/` wheel+runtime
  engine.
- `kivyforge/platforms/linux/cli.py` — Linux implementation of the shared
  `build`/`run`/`package` verbs (dispatched from `LinuxPlatform`).
- `kivyforge/platforms/linux/doctor.py` — Linux `doctor` checks + `linux_doctor`
  orchestration, reusing the neutral checks in `kivyforge/doctor/checks_common.py`.
