---
title: Run your iOS app on the simulator or a device
sources:
  - docs/design/platforms/ios/04-cli-ios.md
  - docs/design/platforms/ios/08-signing-prerequisites-ios.md
  - docs/design/platforms/ios/05-xcode-project-generation.md
  - FAQ.md
  - kivyforge/platforms/ios/live.py
  - kivyforge/live/loop.py
---

# Run your iOS app on the simulator or a device

This page shows you how to build and launch your app on the iOS Simulator, which
needs no signing, and on a connected iPhone or iPad, which does.

## Before you begin

- [Configure your iOS app](configure.md) and lock it with
  `kivyforge lock -p ios`.
- For a device: a `team_id` and an Apple account added to Xcode. See
  [Sign your iOS app](signing.md).

## Run on the Simulator

1. Build, install, and launch the app:

    ```bash
    kivyforge run -p ios --simulator
    ```

    `--simulator` is the default target for `run`, so you can omit it. `run`
    builds the app, boots a Simulator if none is running, installs the app, and
    launches it.

2. Optional: to target a specific Simulator, list the available simulators and
   devices, then pass a name or UDID (unique device identifier) with
   `--destination`:

    ```bash
    kivyforge run -p ios --list-devices
    kivyforge run -p ios --simulator --destination "DEVICE_NAME"
    ```

    Replace `DEVICE_NAME` with a simulator name or UDID from the list.

!!! tip "Iterate on Python source"
    For development builds, the generated project links your `app_dir` through a
    symbolic link. After you edit Python source, pressing Run in Xcode picks up
    the change without rerunning kivyforge. Run `kivyforge build` again when you
    change `pyproject.toml`.

## Preview changes as you save

`--watch` keeps `run` going after the launch. Each time you save a file in
your `[tool.kivy].app_dir`, kivyforge sends the app's files to the installed
app and restarts it, with no Xcode build:

```bash
kivyforge run -p ios --watch
kivyforge run -p ios --device --watch
```

The first runs on the Simulator, where a restart takes about 0.2 seconds. The
second runs on an iPhone or iPad set up as in [Run on a device](#run-on-a-device),
over USB or the network, where a send and restart takes about 1 second and the
app then needs its usual start-up time.

`run` prints a `[watch]` line for each change, and the app's console output
follows between them:

```text
[watch] src/main.py changed: sending the app
[watch] sent 5 files (231 KB) and restarted org.example.myapp in 0.2 s
```

- **Python, KV and data files under `app_dir`** are sent. The whole folder
  goes each time, so deleted and renamed files are handled too.
- **`pyproject.toml`, the lock, and files the iOS config names**, such as the
  icon or `include_files`, need a new build. Saving one of these runs a full
  build and install instead.
- **Anything else**, such as a README, is ignored.
- A Python file with a syntax error is reported and not sent. This check runs
  only when your Python is at least as new as the app's; otherwise the file is
  sent, and the app's traceback shows in the console.
- A failed send or build is reported and the watch continues. Save again to
  retry.

Press Ctrl+C to stop watching. The app keeps running with the files it was
last sent. A later `run` without `--watch` installs a fresh build, which
replaces them.

On a device, the signed app can't change, so the sent files go into the app's
own data folder, and a debug build runs them in place of the bundled ones.
Every install, from kivyforge or from Xcode, makes the app ignore and delete
files sent to an earlier install. A release build has no such code: an app you
package or ship always runs its bundled files.

`--watch` restarts the app rather than reloading it in place, so the app
starts from its first screen each time. It can't be combined with `--no-build`
or `--list-devices`.

## Run on a device

1. Set up signing. See [Sign your iOS app](signing.md).
2. Connect the device, then build, sign, install, and launch the app:

    ```bash
    kivyforge run -p ios --device
    ```

    `run` skips paired devices that are switched off or out of range. To
    choose between several devices it can reach, pass `--destination` with a
    device name or UDID from `kivyforge run -p ios --list-devices`. Use the
    UDID when two devices have the same name.

`run` streams the app's console to your terminal until the app ends. To end
it on the device, close it from the app switcher; going to the Home Screen
only suspends it. iOS often ends a closed app with SIGKILL, which `devicectl`
reports as "App terminated due to signal 9.", so `run` then exits with an
error even though the app ran normally. Pressing Ctrl+C in the terminal stops
`run` instead.

### Where the app's output goes

`run` builds the Debug configuration, which keeps the app's `print()` output and
Kivy's log on the console, so they stream to your terminal. A Release build,
which `package` makes, sends them to the Apple system log instead: a shipped app
has no console, and the system log is where a crash's traceback can be found.

To read a Release build's output:

- **On a device**, open Console.app on your Mac, select the device, and filter
  on the app's process name.
- **Kivy's own log file** is in the app's data container. Copy it to your Mac
  with `devicectl`, replacing `DEVICE_UDID`, `BUNDLE_ID` and the date in the
  file name:

    ```bash
    xcrun devicectl device copy from --device DEVICE_UDID --domain-type appDataContainer --domain-identifier BUNDLE_ID --source Documents/.kivy/logs/kivy_YY-MM-DD_0.txt --destination kivy.txt
    ```

    To list the log files, run `xcrun devicectl device info files --device DEVICE_UDID --domain-type appDataContainer --domain-identifier BUNDLE_ID --subdirectory Documents/.kivy/logs`.

To install an app you already built, add `--no-build`.

## Build without running

- `kivyforge build -p ios --simulator` or `kivyforge build -p ios --device`
  builds the `.app` without installing it.
- `kivyforge build -p ios` with no target stops after generating the Xcode
  project, ready to [open in Xcode](xcode.md).

## Verify

The app window appears in the Simulator or on the device. To get the path of the
built `.app`, run a `build` command with `--json` and read `data.artifacts`:

```bash
kivyforge build -p ios --simulator --json
```

## What's next

- [Open the iOS project in Xcode](xcode.md).
- [Add a Swift package to your iOS app](swift-packages.md) or
  [call iOS APIs with Rubicon-ObjC](rubicon.md).
- [Sign your iOS app](signing.md) for distribution.
