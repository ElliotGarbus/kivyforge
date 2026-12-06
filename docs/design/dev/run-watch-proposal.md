# Proposal — `kivyforge run --watch`: live preview on Android and iOS

> Status: **proposed 2026-12-05**, decisions in section 4 agreed the same day.
> Written for [#247](https://github.com/ElliotGarbus/kivyforge/issues/247);
> the approach was posted there as a comment the same day. Code claims were
> read from the source at `743a4a51`. Spikes are in section 3.

## 1. Problem

On a phone, every one-line change to an app's Python or KV costs a full
`kivyforge run`: a Gradle or Xcode build, an install, and a launch. #247 asks
for live preview, as in kaki, kivy-reloader and Flutter.

This is a mobile feature. On the desktop, `run` already starts the app from
the staged tree in seconds.

## 2. How other tools do it

- **[kaki](https://github.com/kengoon/kaki)** (kengoon fork). The phone
  connects to a server on the desktop, port 5567, and receives each changed
  file as a pickle. It reloads KV with `Builder.unload_file`/`load_file` and
  rebuilds the root widget. A change to the App's own module restarts the app
  with an Android intent and `System.exit(0)`. It needs a special App
  subclass, and it unpickles whatever reaches the port, so any peer on the
  network can run code in the app. Android only.
- **[kivy-reloader](https://github.com/kivy-school/kivy-reloader)** (Kivy
  School, MIT). The app runs a Trio server on port 8050. The desktop sends it
  a zip, over `adb forward` for USB or the phone's IP for Wi-Fi. The app
  extracts it, reloads modules and KV, and rebuilds the root widget. A change
  to `main.py` restarts the app. It needs a trio-based App subclass and a
  `kivy-reloader.toml`. Android only.
- **Flutter** reloads changed Dart libraries inside the running VM and keeps
  the app's state. Kivy has no equivalent.

Neither Kivy tool keeps the app's state: both rebuild the root widget. Both
need code in the app and a network listener in it.

## 3. Spikes (2026-12-05)

Each spike edited a label in an installed **debug** build, sent the changed
file without rebuilding, restarted the app, and saw the change on screen.

| Target | How the file got there | Copy | Relaunch to running |
|---|---|---|---|
| Pixel 8a, Android 17, `android-safe-area` | `adb shell "run-as <pkg> sh -c 'cat > files/_python_bundle/app/main.py'"` | 0.6 s, with the restart | 1.5 s (`am start -W`) |
| iPhone Air Simulator, iOS 27.0, `mobile-geometry` | Edited `main.kv` inside the installed `.app` (`simctl get_app_container`) | instant | 0.24 s plus app startup |
| iPhone 18 Pro Max, iOS 27.2.1, `mobile-geometry` | `xcrun devicectl device copy to --domain-type appDataContainer`, the whole `app/` folder (280 KB) | 0.72 s | 1.6 s to Kivy's main loop |

Findings:

- **Android.** A debug APK is debuggable, so `run-as` can write the
  extracted code in `files/_python_bundle/app/`. After the restart the app
  logged `bundle up to date ..., skipping unpack`: the edit survived because
  the on-device `VERSION` stamp still matched the APK's.
- **Simulator.** After the edit, `codesign --verify` reports `a sealed resource
  is missing or invalid`, but the Simulator does not enforce the seal and the
  app ran the edit.
- **iPhone.** The signed bundle cannot be changed, so the spike changed
  `kivyforge_bootstrap.m` to use `~/Library/kivyforge-live/app` in place of
  the bundled `app/` when it exists. The console printed `running from
  .../Library/kivyforge-live/app/main.py`, and the new label showed. The
  phone was connected over Wi-Fi, not USB. The spike change was reverted.
- **`run` itself.** Relaunching kills the app that `run` was following, so
  that `run` exits 1 with `App terminated due to signal 9`. A watch loop must
  own the launch and the log.
- **Not spiked: the Android emulator.** It uses the same `adb` and `run-as`
  path as a phone, so nothing in this design differs for it. PR 1's hardware
  pass covers it (section 7).

## 4. Decisions

### 4.1 One flag on `run`

```
kivyforge run -p android|ios --watch [the usual target flags]
```

`--watch` builds, installs and launches as `run` does, follows the app's log,
and then watches the project. On each save:

1. The change is classified (4.2).
2. If only app files changed, the staged app folder is sent to the installed
   app (4.4) and the app is restarted. Otherwise a normal full build and
   install runs.
3. The app is relaunched and its log is followed again.

`run` already owns installing, launching and following the log, so a new
verb would duplicate all three.

- **Mobile only.** `--watch` with a desktop platform is a usage error.
- **Refused with `--watch`:** `--release` (release builds ship `.pyc` without
  the source), `--smoke`, `--no-follow` (the loop never returns), and
  `--no-build` (nothing records what the installed app was built from).
- **Also refused:** a project whose `byte_compile` or `strip_source` applies
  to **debug** builds. The copy would differ from what the build ships. The
  message names the setting. This setting is rare, and refusing it is
  simpler than byte-compiling on each sync.
- **Errors do not end the watch.** A failed build, a failed copy, or an app
  that crashes at launch prints its error and its log, and the next save tries
  again. Each changed `.py` is compiled on the host first, so a syntax error
  is reported without a send or a restart.
- **Ctrl-C** ends the watch and leaves the app running, as `run`'s log follow
  does today.
- **Output.** The app's log is `run`'s product and goes to stdout. Every
  `[watch]` line is progress and goes to stderr (AGENTS.md).

### 4.2 What counts as "only app files"

| Change | Result |
|---|---|
| Anything under `[tool.kivy].app_dir` | Send and restart |
| `pyproject.toml`, `pylock.<platform>.toml`, or any file the config names: `include_files` sources, icon and splash sources, native artifacts, Android `src.java` and `src.kotlin` | Full build and install |
| Anything else in the project | Ignored |

The watcher polls file sizes and modification times every 0.5 s and waits
for 0.3 s without changes before acting, so an editor's save of several files
is one cycle. It skips `__pycache__`, `*.pyc`, dotfiles and editor temp files
(`*~`, `*.swp`, `.#*`). Polling needs no new dependency and behaves the same
on every host, and an `app_dir` is small enough that a scan is cheap.

### 4.3 One function stages the app folder

Today each backend lays out the bundled app folder its own way:

- **Android:** `_copy_app` in `platforms/android/stage/bundle.py` copies
  `app_dir` without `__pycache__`, installs the app's `.dist-info` in place of
  any development egg-info (`bundle/app_metadata.py`), and writes the entry
  launcher module.
- **iOS:** the Xcode project references `app/`, a symlink to `app_dir`. A
  build-phase script (`APP_METADATA_SCRIPT`, `ios/buildsettings.py`) then
  replaces the egg-info with the `.dist-info` staged in `_kivyforge_meta/`.

A new `stage_app_payload(config, platform, dest)` produces that folder, and
both the full build and the watch call it. What `--watch` sends is then what
a build ships. On iOS the build keeps its folder reference and script, and a
test checks that the payload equals the app folder of a built `.app`.

### 4.4 Sending the folder, per target

Each sync sends the **whole** staged folder. That handles deleted and renamed
files with no bookkeeping. The iPhone spike sent 280 KB in 0.72 s. Sending
only changed files can come later if apps with large assets in `app_dir` turn
out slow.

**USB or Wi-Fi.** kivyforge needs no transport of its own: the device tools
already reach a device either way, and every command below works on both.

- `devicectl` reaches a paired iPhone over the local network. The iPhone
  spike ran that way: CoreDevice reported its transport as `localNetwork`.
- `adb` reaches an Android device over Wi-Fi after `adb pair` and
  `adb connect` (wireless debugging, Android 11 and later); pass the
  `ip:port` as `--serial`.

Nothing in the app listens on a port, so no INTERNET permission is needed,
and only a device paired with this host can receive code.

**Android (phone and emulator).**

- Settled in PR 1: the folder goes as one tar on the stdin of
  `adb shell -T run-as <pkg> tar -x -C files/_python_bundle/app.kivyforge-new`,
  straight into the app's private storage; nothing passes through
  `/data/local/tmp`. `adb exec-in` was tried first and rejected: it returns
  before the device command finishes and always exits 0, so the swap raced
  the extraction. `shell -T` is binary-safe, waits, and returns the device
  command's status (API 24 and later, kivyforge's floor).
- The tar ends with a marker file holding a random token. The swap runs only
  if the marker holds that token, so a cut-off transfer never replaces `app`:
  `rm -rf app`, then rename `app.kivyforge-new` to `app`. Kivy's home
  (`app/.kivy`: config and logs) is moved across first, so it survives a
  send as it survives a reinstall. The device commands run under
  `umask 077`, so the files are private to the app as an extraction leaves
  them.
- After the first launch, check that `run-as` works. A build that isn't
  debuggable gets a clear error, not a failed copy.
- Restart: `am force-stop` before the swap, so the old process is not reading
  the folder being replaced; then the launcher intent from #252, and follow
  the new pid's logcat.

**iOS Simulator.**

- Settled in PR 2: the folder is staged in Python beside the installed
  bundle's `app/` (`simctl get_app_container`; the path moves with each
  install), then swapped in, as on Android. No rsync: the container is a
  local folder, and a staging failure then leaves the installed app as it
  was. `app` is a reserved `include_files` destination on iOS, so replacing
  the folder cannot remove an include.
- The app's console is `simctl launch --console --terminate-running-process`
  as a background child in its own session, not `run_foreground`.
  `--console-pty` is not needed with no terminal attached. The simctl client
  ignores SIGTERM (the first version waited 5 s per restart for it); SIGINT
  ends the client and the app at once, and is what a restart sends; SIGKILL
  ends only the client, and is what Ctrl-C sends, so the app keeps running.
  `simctl terminate` follows a restart's SIGINT for the case with no console.

**iPhone.**

- Settled in PR 3: each send is one `devicectl device copy to` of a new
  folder, `Library/kivyforge-live/g<20-digit time>/`, holding `app/` and a
  `MANIFEST` (4.5). There is no `current` pointer file: copying a folder
  merges into what is there but does **not** overwrite a file inside it
  (measured: a second copy left `current` with its first content), so a
  design that rewrites any path is unsafe. Every send writes only new paths,
  the fixed-width name sorts by time, and the app removes the old
  generations. The copy runs while the old app is still up, so a failed copy
  leaves it running.
- Relaunch with `devicectl device process launch --console --terminate-existing`
  as a background child. The devicectl client, like simctl's, ignores
  SIGTERM, and SIGKILL ends only the client. Unlike simctl, it passes SIGINT
  to the app, where Python raises `KeyboardInterrupt`: with SIGINT, every
  restart printed a traceback and `bootstrap fatal`. So the iPhone restart
  stops the client with SIGKILL and lets `--terminate-existing` end the app.

### 4.5 Stale copies

A synced copy must never outlive a newer full install.

**Android: the stamp also records the install.** `PythonBundle.unpackLocked`
skips extraction when the on-device `VERSION` equals the APK's, and `VERSION`
is a hash of the bundle's contents. Suppose you sync an edit, undo it in the
editor, and run a plain `run`. That APK has the original `VERSION`, so
extraction is skipped and the app keeps running the synced edit. The fix:
the on-device stamp records `VERSION` plus the installed APK's path and
modification time, read in Java from `ApplicationInfo.sourceDir` (each
install changes one or both), so every install
extracts again. That applies to every build, so a shipped app
extracts once after each update. That costs one extraction per update, and
it is also correct for any other tool that edits the extracted files.

**iPhone: the install's container folder.** Settled in PR 3, in place of the
build ID planned here, which `kivyforge build` would have written into
Info.plist: an Xcode-only rebuild (Cmd-R) keeps the plist, so it would have
kept the ID too, and the app would have gone on running files sent to the
install before.

- Every install puts the bundle in a new
  `/private/var/containers/Bundle/Application/<UUID>/` folder, even for the
  same build (measured: a reinstall of an unchanged `.app` moved it). The
  host reads that `<UUID>` once per install (`devicectl device info apps`)
  and writes it as the `base` line of each generation's `MANIFEST`; the app
  reads its own from its bundle path. An install from Xcode changes it too.
- The `MANIFEST` also lists every file with its size. At start-up the
  bootstrap uses the newest generation whose `base` matches and whose files
  are all there at those sizes, and deletes everything else under
  `Library/kivyforge-live`. A copy cut off part way, or one sent to an
  earlier install, is never run.

The override is compiled only into Debug builds, behind a new
`KIVYFORGE_LIVE_SYNC=1` define. It goes next to the existing Debug-only
`KIVYFORGE_CONSOLE_STDIO` in `managed_settings`. A shipped app has no such
code path.

**Simulator.** A full install replaces the `.app`, and the synced files with
it.

### 4.6 Not in this proposal

- **Reloading KV in place, keeping state.** A restart works with any app and
  takes about 2 s. In-place reloading is where kaki and kivy-reloader carry
  most of their complexity: Factory registrations, Clock events, and apps
  that load KV in unusual ways.
- **Sending only the changed files** (4.4).

## 5. Failure codes

PR 1 adds no `KF-*` code. Each refusal below is `KF-ERROR`, exit 1, with a
message naming the fix; a code can be added when a caller needs to branch on
one, and `run --watch` never ends on its own, so an agent has no envelope to
branch on.

- `--watch` with a refused flag or platform: names the flag and why.
- `byte_compile` or `strip_source` applying to debug: names the
  `[tool.kivy.android.build_settings]` key.
- `run-as` refused (not debuggable): says to build debug.
- `adb` missing or failing: as for a plain `run`.

Inside the loop, a failed cycle prints its diagnostic and the watch
continues. Only a failure before the first launch ends `run`.

## 6. PRs

Each PR has hermetic tests, a CHANGELOG entry under `[Unreleased]`, a
hardware-checklist item and, after its pass, a test-matrix §7 row.

0. **This proposal.**
1. **Android:** `stage_app_payload` (Android side), the watcher and
   classifier, the `run-as` send, `--watch` for Android, and the stamp change
   in `PythonBundle.java`. Tests use a fake `adb` runner. Linux and Windows
   hosts get Android `--watch` with no extra work.
2. **iOS Simulator:** the iOS side of `stage_app_payload`, the rsync, and the
   console child process.
3. **iPhone:** the `KIVYFORGE_LIVE_SYNC` define, the bootstrap override with
   generations and the install check (4.5: the bundle's container folder, not
   a build ID), and the `devicectl` send.

## 7. Verification

Hardware items to add to `hardware-checklist.toml`, one per PR. Each item
edits a label, a `.kv` rule and a module imported by `main.py`, and deletes a
file. It then checks that each change shows up after one save, and times
save-to-screen.

- **PR 1:** two Android targets, each running the full item:
  - a Pixel 8a, over USB and again over wireless debugging;
  - the Android emulator, the `kf_api35_arm64` AVD (`run --watch --emulator`).

  On both, also check that a plain `run` after a sync installs the APK's
  code, which tests the stamp change.
- **PR 2:** an iOS 27 Simulator.
- **PR 3:** an iPhone on iOS 27. Also check that an install from Xcode after a
  sync runs the bundled code, which tests the install check. Any install
  changes the container folder the check compares, so a plain `run` after a
  sync tests the same path; the hardware item keeps the Xcode install as its
  own step.

## 8. Docs and changelog

- A guide page: "Live preview with `run --watch`". It covers what restarts,
  what triggers a full build, and that app state is lost on each restart.
- `run`'s help text and the Android and iOS CLI specs.
- `AGENTS.md`, under "Driving kivyforge from an agent": `--watch` never
  returns, so agents should not use it.
