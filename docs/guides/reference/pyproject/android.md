---
title: "[tool.kivy.android] reference"
sources:
  - kivyforge/config/model.py
  - kivyforge/config/loader.py
  - docs/design/platforms/android/01-pyproject-android.md
  - docs/design/platforms/android/07-signing-prerequisites-android.md
  - examples/mobile/hello-android/pyproject.toml
  - examples/mobile/qr-maven/pyproject.toml
---

# `[tool.kivy.android]` reference

The Android overlay of `pyproject.toml`. For a task-oriented walkthrough, see
[Configure your Android app](../../guides/android/configure.md).

kivyforge validates the value of every key it reads and fails with a message
that names the key. It also rejects a key it does not recognize, except in
tables whose keys belong to another tool, such as `gradle_properties`. A change
to a lock input (the
dependencies, `abis`, `min_sdk`, `kivy_generation`, the indexes, `find_links`,
`exclude`, or native libraries) makes the lock stale; run
`kivyforge lock -p android` afterward.

## `[tool.kivy.android]`

| Key | Type | Default | Description |
|---|---|---|---|
| `schema_version` | integer | required | Overlay schema version. Must be `1`. |
| `package` | string | required | The applicationId: two or more dot-separated Java identifiers, for example `org.example.myapp`. |
| `version_code` | integer or `"auto"` | `1` | Google Play version code. An integer is used as is (at most 2,100,000,000). `"auto"` derives it from a final `MAJOR.MINOR.PATCH` `[project].version` as `MAJOR*1000000 + MINOR*10000 + PATCH*100 + build`. |
| `build` | integer | `0` | Re-upload counter from `0` to `99`. Used only when `version_code = "auto"`. |
| `min_sdk` | integer | `24` | Minimum Android API level. Values below `24` are rejected. |
| `target_sdk` | integer | `35` | Target API level. Must be at least `min_sdk`. |
| `compile_sdk` | integer | value of `target_sdk` | API level the project compiles against. Must be at least `target_sdk`. |
| `kivy_generation` | integer | `2` | `2` for Kivy 2.3.1 on SDL2, `3` for Kivy 3.0 on SDL3. Selects the SDL bootstrap only; it does not choose the Kivy version, which comes from `[project].dependencies`. `lock` and `doctor` warn if the two disagree. |
| `ndk` | integer | `27` | NDK major version the build uses: `27`, `28`, or `29`. kivyforge maps it to a full version, listed in [Choose the NDK](../../guides/android/supported-versions.md#choose-the-ndk), and the first build installs that version if it is missing. Only `27` is tested on device; `build` and `doctor` say so when you select another. Changing it does not make the lock stale. |
| `abis` | list of string | `["arm64_v8a", "x86_64"]` | ABIs (application binary interfaces) to build. Only `arm64_v8a` and `x86_64` are accepted. |
| `extra_index_urls` | list of string | `[]` | Extra package indexes to resolve wheels from, such as the mobile wheel index. When indexes tie on a package version, the first listed wins. See [Where packages come from](../../concepts/runtimes-and-wheels.md#where-packages-come-from). |
| `find_links` | list of string | `[]` | Local directories of wheels. A package with a wheel here comes only from these directories. See [Where packages come from](../../concepts/runtimes-and-wheels.md#where-packages-come-from). |
| `exclude` | list of string | `[]` | Dependency names to prune from the resolve. |
| `[sources]` | table | none | Which index a package comes from on this target, as `package = { index = "NAME" }`. An entry replaces the `[tool.kivy.sources]` entry for the same package. See [Package indexes and sources](tool-kivy.md#package-indexes-and-sources). |
| `base_theme` | string | `"Theme.Material3.DayNight.NoActionBar"` | Parent theme of the generated app theme. |
| `fullscreen` | bool | `false` | Hide the status bar and the navigation bar. A swipe from the edge shows them for a moment. Replaces buildozer's `fullscreen = 1`. |
| `main_activity` | string | `"org.kivy.android.PythonActivity"` | The launcher: your own public subclass of `org.kivy.android.PythonActivity`, fully qualified, from `[tool.kivy.android.src]`. Use it to run Java in the activity's `onCreate`. It may not be in `org.kivy.android`, `org.libsdl.app`, `org.jnius` or `org.renpy.android`. The build fails with javac's error if the class is missing, abstract, not a `PythonActivity`, or has no public no-argument constructor. Replaces buildozer's `android.entrypoint`. See [Java and Kotlin libraries](../../guides/android/java-libraries.md#run-java-when-the-activity-is-created). |
| `gradle_properties` | table | `{}` | Extra `gradle.properties` entries. `android.useAndroidX` is reserved. |

## `[tool.kivy.android.python]`

| Key | Type | Default | Description |
|---|---|---|---|
| `version` | string | required | CPython version of the python.org Android runtime, for example `"3.14.6"`. Must satisfy `[project].requires-python`. |

## `[tool.kivy.android.permissions]`

| Key | Type | Default | Description |
|---|---|---|---|
| `uses` | list of string or table | `[]` | Permissions to request. Bare names such as `"CAMERA"` get the `android.permission.` prefix. A permission that needs attributes is a table: `{ name = "BLUETOOTH", max_sdk_version = 30 }` requests it only up to API 30, and `{ name = "BLUETOOTH_SCAN", uses_permission_flags = "neverForLocation" }` declares that scanning is never used for location (needs `compile_sdk` 31 or higher). `max_sdk_version` may not be below `min_sdk`. Listing a permission twice is allowed only with the same attributes. |
| `features` | list of table | `[]` | Each `{ name, required }` entry becomes a `<uses-feature>` element. `required` defaults to `true`. An entry overrides the synthesized feature of the same name. |
| `auto_features` | bool | `true` | Add a non-required `<uses-feature>` for each permission that implies hardware, such as `CAMERA`. |

## `[tool.kivy.android.icons]`

| Key | Type | Default | Description |
|---|---|---|---|
| `source` | string | — | Project-relative path to a 1024x1024 PNG. kivyforge generates the adaptive icon set from it. If unset, a plain default icon is generated. |
| `background` | string | white | `#rrggbb` color or project-relative image path for the adaptive icon background layer. |
| `monochrome` | string | — | Project-relative path to a monochrome layer for themed icons. Requires `compile_sdk` 33 or higher. |

## `[tool.kivy.android.splash]`

A splash screen is generated only when `source` is set. It requires `compile_sdk`
31 or higher.

| Key | Type | Default | Description |
|---|---|---|---|
| `source` | string | — | Project-relative path to the centered splash icon: a PNG, or an animated vector drawable XML file. |
| `background` | string | white | `#rrggbb` background color. |
| `icon_background` | string | — | `#rrggbb` color of a circle behind the icon. |
| `animation_duration` | integer | — | Animation length in milliseconds, for an animated `source`. |
| `branding` | string | — | Project-relative path to an image shown at the bottom of the splash screen. |

## `[tool.kivy.android.gradle]`

| Key | Type | Default | Description |
|---|---|---|---|
| `dependencies` | list of string | `[]` | Maven coordinates in `group:artifact:version` form. Dynamic versions (`+`, ranges, `latest.*`) are rejected. When `platforms` is set, an entry can be `group:artifact` and take its version from the BOM. |
| `repositories` | list of string | `[]` | Extra Maven repository URLs, in addition to `google()` and `mavenCentral()`. When `plugins` is set, Gradle also looks for plugins here. |
| `platforms` | list of string | `[]` | BOM coordinates in `group:artifact:version` form, imported with Gradle's `platform()`. The version must be exact. |
| `plugins` | table | `{}` | Gradle plugin ID = exact version, for example `"com.google.gms.google-services" = "4.4.2"`. Quote each ID. `com.android.application` and `org.jetbrains.kotlin.android` are rejected, because kivyforge applies them. |

## `[tool.kivy.android.native.aars]` and `[tool.kivy.android.native.jars]`

Each table maps a library name to an inline table:

| Key | Type | Default | Description |
|---|---|---|---|
| `version` | string | required | Exact version of the archive. |
| `source` | string | required | A download URL or a project-relative path. Absolute paths and paths outside the project are rejected. |

```toml
[tool.kivy.android.native.aars]
LocalWidget = { version = "0.2.0", source = "libs/LocalWidget-0.2.0.aar" }
```

## `[tool.kivy.android.src]`

| Key | Type | Default | Description |
|---|---|---|---|
| `java` | list of string | `[]` | Project-relative Java source directories to compile into the app. Each must be an existing directory. |
| `kotlin` | list of string | `[]` | Project-relative Kotlin source directories. Each must be an existing directory. A non-empty list enables the Kotlin Gradle plugin. |

The directories are compiled in place, so an edit is picked up by the next
build without any copy step.

## `[[tool.kivy.android.include_files]]`

An array of tables. Each entry copies project files into the generated Android
project. See [Add Android resources](../../guides/android/configure.md#add-android-resources).

| Key | Type | Default | Description |
|---|---|---|---|
| `dest` | string | required | Destination directory, relative to the generated `<app>-android/` project. |
| `sources` | list of string | required | Project-relative files or directories to copy. Each must exist. A file lands in `dest` under its own name; a directory's contents land in `dest` with their subfolders. |

A file that would replace the generated manifest or a Gradle file is rejected.
A file that replaces a generated resource is copied and reported with
`KF-ANDROID-INCLUDE-OVERRIDE`. A file removed from `sources` is removed from the
generated project on the next build.

## `[tool.kivy.android.proguard]`

R8 keep rules for release builds with `minify = true`. See
[Release builds with R8](../../guides/android/java-libraries.md#release-builds-with-r8).

| Key | Type | Default | Description |
|---|---|---|---|
| `keep` | list of string | `[]` | R8/ProGuard directives, copied verbatim into the generated `app/proguard-rules.pro`. |
| `rules_files` | list of string | `[]` | Project-relative `.pro` files, appended after `keep` in order. Each must be an existing file inside the project. `kivyforge lock` records each file's SHA-256, and `build` refuses a file that changed since (`KF-LOCK-DRIFT`); run `kivyforge lock -p android` to accept the change. |

The generated file holds kivyforge's own rules first, then `keep`, then each
rules file, each under a comment naming where it came from. It is written the
same way when `minify` is off, when R8 does not read it.

## `[[tool.kivy.android.services]]`

An array of tables. See [Add a background service](../../guides/android/services.md).

| Key | Type | Default | Description |
|---|---|---|---|
| `name` | string | required | A Java identifier. The generated class is `org.kivy.android.Service<name>`. |
| `entry_point` | string | required | Python module, optionally dotted, that runs in the service. |
| `exported` | bool | `false` | Value of `android:exported`. |
| `foreground` | bool | `false` | Make this a foreground service. Requires `foreground_service_type` and `notification`. |
| `foreground_service_type` | string | — | One of `camera`, `connectedDevice`, `dataSync`, `health`, `location`, `mediaPlayback`, `mediaProcessing`, `mediaProjection`, `microphone`, `phoneCall`, `remoteMessaging`, `shortService`, `specialUse`, `systemExempted`. |
| `notification` | table | — | `channel_id`, `channel_name`, `title`, and `text` (all required strings), and an optional `icon` resource name. |

## `[[tool.kivy.android.activities]]`

| Key | Type | Default | Description |
|---|---|---|---|
| `name` | string | required | Fully qualified Java class name of an activity you supply through `[tool.kivy.android.src]`. |
| `exported` | bool | `false` | Value of `android:exported`. |

## `[[tool.kivy.android.intent_filters]]`

Each entry becomes an `<intent-filter>` on the main activity.

| Key | Type | Default | Description |
|---|---|---|---|
| `action` | string | required | Intent action, for example `android.intent.action.VIEW`. |
| `categories` | list of string | `[]` | Intent categories. |
| `data` | list of table | `[]` | `<data>` attributes. Allowed keys: `scheme`, `host`, `port`, `path`, `pathPrefix`, `pathPattern`, `mimeType`. |

## `[tool.kivy.android.manifest]`

| Key | Type | Default | Description |
|---|---|---|---|
| `application` | table | `{}` | `android:` attributes added to `<application>`. `android:label`, `android:icon`, `android:roundIcon`, `android:theme`, and `android:extractNativeLibs` are managed by kivyforge and rejected, as is any key in another namespace such as `tools:`. |
| `activity` | table | `{}` | `android:` attributes added to the main `<activity>`. `android:name`, `android:label`, `android:screenOrientation`, and `android:theme` are rejected, as is any `tools:` key. |
| `placeholders` | table | `{}` | Manifest placeholders, string to string. Each `${KEY}` is replaced in the `extra_*_xml` fragments and passed to Gradle as `manifestPlaceholders`, so library manifests that need one (for example AppAuth's `appAuthRedirectScheme`) resolve too. `applicationId` and `packageName` are rejected: they always resolve to `package`. |
| `allow_exported` | list of string | `[]` | Fully qualified component names that the release manifest policy accepts as exported. To drop a library's component instead, declare it in `extra_application_xml` with `tools:node="remove"`. |
| `extra_manifest_xml` | string | `""` | XML inserted inside `<manifest>`. Must be well formed. The `android:` and `tools:` prefixes are declared for you, so manifest-merger directives (`tools:node`, `tools:replace`) can be used as Android's documentation shows them. |
| `extra_application_xml` | string | `""` | XML inserted inside `<application>`. Same rules. |
| `extra_activity_xml` | string | `""` | XML inserted inside the main `<activity>`. Same rules. |

## `[tool.kivy.android.signing]`

Release signing for `kivyforge package`. See
[Sign and publish to Google Play](../../guides/android/signing.md).

| Key | Type | Default | Description |
|---|---|---|---|
| `keystore` | string | — | Path to the release keystore, relative to the project or absolute. Overridden by `--keystore`. |
| `key_alias` | string | — | Key alias in the keystore. Overridden by `--key-alias`. |
| `store_password_env` | string | `"KIVYFORGE_KEYSTORE_PASSWORD"` | Name of the environment variable that holds the keystore password. |
| `key_password_env` | string | `"KIVYFORGE_KEY_PASSWORD"` | Name of the environment variable that holds the key password. If it is unset, the keystore password is used. |
| `v1_signing` | bool | `false` | APK Signature Scheme v1 (JAR signing). |
| `v2_signing` | bool | `true` | APK Signature Scheme v2. |
| `v3_signing` | bool | `true` | APK Signature Scheme v3, which supports key rotation. |
| `v4_signing` | bool | `false` | APK Signature Scheme v4, for incremental installs. |

The `v1_signing` to `v4_signing` toggles apply to APK output. Passwords never go
in `pyproject.toml`.

## `[tool.kivy.android.build_settings]`

| Key | Type | Default | Description |
|---|---|---|---|
| `byte_compile` | bool or `"release"` | `"release"` | Compile the Python payload to `.pyc`. `"release"` applies to release builds only. |
| `strip_source` | bool or `"release"` | `"release"` | Drop `.py` files after compiling. Ignored when `byte_compile` is off. |
| `strip_native_libs` | bool or `"release"` | `"release"` | Strip debug symbols from the shipped `.so` files. Libraries that stripping would corrupt (ones auditwheel's repair edited with patchelf) always keep their symbols, and the build says how many. |
| `debug_symbols` | string | `"symbol_table"` | Native debug symbols to export: `symbol_table`, `full`, or `none`. |
| `minify` | bool | `false` | Enable R8 for release builds. Java that only Python reaches needs keep rules in [`[tool.kivy.android.proguard]`](#toolkivyandroidproguard). |
| `shrink_resources` | bool | `false` | Remove unused resources. Requires `minify = true`. |
| `multidex` | bool | `true` | Enable multidex. |

Compiling needs a CPython of the same minor as the runtime you ship, running
on the machine you build on, because the Android runtime can't run there. You
don't install it: `kivyforge lock` pins one for each of macOS, Linux and Windows in the lock, and the
first release build on a machine downloads it (about 23 to 36 MB, depending on the host), caches it, and
compiles with it. Every machine that builds the lock uses the same build.
`kivyforge doctor -p android` says whether it's installed yet.

Without a usable pin, `"release"` ships source with a warning and `true` fails
the build. A lock written before kivyforge pinned it is reported by
`kivyforge lock --check`; a plain `kivyforge lock -p android` adds the pin and
keeps every other one.

For build machines without network access or behind a firewall, see
`KIVYFORGE_HOST_PYTHON_DOWNLOADS` and `KIVYFORGE_HOST_PYTHON_MIRROR` in
[Environment variables](../environment.md).

## Example

```toml
[tool.kivy.android]
schema_version = 1
package = "org.kivyforge.helloandroid"
min_sdk = 24
target_sdk = 35
kivy_generation = 2
abis = ["arm64_v8a", "x86_64"]
extra_index_urls = ["https://elliotgarbus.github.io/kivy-mobile-wheels/simple/"]
exclude = ["kivy-garden", "docutils", "pygments"]

[tool.kivy.android.python]
version = "3.14.6"

[tool.kivy.android.permissions]
uses = ["INTERNET"]
```

## What's next

- [Configure your Android app](../../guides/android/configure.md)
- [Add Java libraries](../../guides/android/java-libraries.md)
- [Add a background service](../../guides/android/services.md)
