/*
 * kivyforge_bootstrap.m — dual-mode iOS bootstrap.
 *
 * When SDL3 is available (Kivy wheel embedded in Frameworks/) SDL_RunApp
 * drives the UIKit lifecycle.  When SDL3 is absent, the no-SDL path below
 * runs the entry module and exits.  That path is the smoke-test scaffold
 * used to prove the generated Xcode project before a Kivy dependency was
 * wired up — not a supported headless or console app mode.  The right path
 * is chosen at compile time by __has_include so the same source file works
 * in both configurations without any ifdef noise in generated projects.
 *
 * Python headers  → Python.xcframework (always present)
 * SDL3 headers    → Frameworks/SDL3.xcframework (only for Kivy apps)
 *
 * HEADER_SEARCH_PATHS is managed by `kivyforge build`; it adds SDL3 paths
 * only when SDL3.xcframework is present, which is exactly the condition
 * __has_include tests.
 *
 * Build flags (set by `kivyforge build` via GCC_PREPROCESSOR_DEFINITIONS,
 * platforms/ios/buildsettings.py):
 *
 *   KIVYFORGE_REQUIRES_SDL=1
 *       Set whenever this project stages SDL3.xcframework (i.e. it depends on
 *       Kivy). If SDL3 headers are then missing at compile time — a broken
 *       vendoring step, a manually edited HEADER_SEARCH_PATHS — the build
 *       FAILS with an actionable error instead of silently falling back to
 *       the no-SDL path below, which runs Python and exits and can never
 *       open a window. Credit: PR #1 (kengoon).
 *
 *   KIVYFORGE_CONSOLE_STDIO=1
 *       Set for the Debug configuration only. Python's stdout and stderr stay
 *       on file descriptors 1 and 2, which `kivyforge run` shows. Without it
 *       (Release) they go to the Apple system log, CPython's iOS default:
 *       a shipped app has no console, and the log is where a traceback can
 *       be recovered from. Issue #210.
 *
 *   KIVYFORGE_LIVE_SYNC=1
 *       Set for the Debug configuration only. On an iPhone the signed bundle
 *       cannot change, so `run --watch` sends the app's files into the data
 *       container instead, and _live_app_path() below runs them in place of
 *       the bundled app/ (run-watch-proposal.md 4.4, 4.5). A Release build,
 *       and so a shipped app, has no such code path.
 */

/* ── common ─────────────────────────────────────────────────────────────── */
#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>
#include <Python.h>
#include "kivyforge_bootstrap.h"
#include "kivyforge_native_modules.h"

#if defined(KIVYFORGE_REQUIRES_SDL) && !__has_include(<SDL3/SDL_main.h>)
#error "Kivy app selected (KIVYFORGE_REQUIRES_SDL) but SDL3 headers were not found. Check that SDL3.xcframework is embedded and HEADER_SEARCH_PATHS includes it."
#endif

typedef struct {
    const char *entry_module;
    const char *entry_launcher;
    const char *app_dir;
    const char *python_ver;
    int         fullscreen;
} _BootstrapArgs;

static _BootstrapArgs _g_args;

static void _crash(NSString *message) {
    NSLog(@"kivyforge bootstrap fatal: %@", message);
    exit(1);
}

/* Run the entry module the way `python -m <module>` would, i.e. with
 * __name__ == "__main__", so `if __name__ == "__main__": App().run()` blocks
 * execute — the ordinary Python idiom, and the same contract Linux/macOS/
 * Windows already give (docs/design/common/01-pyproject-kivy-spec.md). Plain
 * PyImport_ImportModule (the previous approach here) leaves __name__ as the
 * module's own dotted name and never triggers those blocks. Approach credited
 * to PR #1 (kengoon), which caught this for iOS first. */
static void _run_entry_module(const char *name) {
    PyObject *runpy = PyImport_ImportModule("runpy");
    PyObject *result = runpy
        ? PyObject_CallMethod(runpy, "run_module", "sOsO",
                               name, Py_None, "__main__", Py_True)
        : NULL;

    if (result == NULL) {
        PyErr_Print();  /* a SystemExit raised by the app exits here, as usual */
        _crash([NSString stringWithFormat:
            @"failed to run entry module \"%s\"", name]);
    }

    Py_DECREF(result);
    Py_XDECREF(runpy);
}

/* Run the launcher kivyforge generated for a module:function entry point
 * (kivyforge/bundle/entry_launcher.py) as __main__. It imports the app's
 * module as part of its package and calls the function, as an installed
 * gui-script does. Desktop and Android ship it as a module beside the app;
 * here it is source compiled into the binary, because a debug build's app/
 * is the user's own source tree, which kivyforge never writes into. A
 * function that returns success ends the launcher normally; any other status
 * is a SystemExit, which PyErr_Print turns into the process exit, as it does
 * for an entry module that calls sys.exit(). */
static void _run_entry_launcher(const char *source) {
    if (PyRun_SimpleString(source) != 0)
        _crash(@"the entry point launcher raised");
}

/* Add every package-contributed native module to the interpreter's inittab.
 * Failing loudly here is deliberate: the alternative is an app that starts,
 * imports a same-named typing stub the package ships for off-device editing,
 * and returns None from every call. */
static void kivyforge_register_native_modules(void) {
    for (const KivyforgeNativeModule *m = kivyforge_native_modules; m->name; ++m) {
        if (PyImport_AppendInittab(m->name, m->initfunc) == -1) {
            _crash([NSString stringWithFormat:
                @"PyImport_AppendInittab failed for native module \"%s\"", m->name]);
        }
    }
}

#if defined(KIVYFORGE_LIVE_SYNC)
/* `run --watch` on an iPhone writes each send as a new generation,
 * Library/kivyforge-live/g<20 digits>/, holding app/ and a MANIFEST:
 *
 *     kivyforge-live 1
 *     base <the bundle's container folder when the files were sent>
 *     <size> <path under app/>      (one line per file)
 *
 * devicectl cannot delete, and does not overwrite a file inside a folder it
 * copies, so every send writes only new paths and the app cleans up. A
 * generation is used only if its base is this install's container folder,
 * which every install changes (from Xcode too), so sent files never outlive
 * a newer install; and only if every listed file is there at its size, so a
 * copy cut off part way is never run. */
static BOOL _live_generation_ok(NSString *generation, NSString *base) {
    NSString *manifest = [NSString
        stringWithContentsOfFile:[generation stringByAppendingPathComponent:@"MANIFEST"]
                        encoding:NSUTF8StringEncoding
                           error:nil];
    if (manifest == nil) return NO;
    NSArray<NSString *> *lines = [manifest componentsSeparatedByString:@"\n"];
    if (lines.count < 2 || ![lines[0] isEqualToString:@"kivyforge-live 1"] ||
        ![lines[1] isEqualToString:[@"base " stringByAppendingString:base]])
        return NO;
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *app = [generation stringByAppendingPathComponent:@"app"];
    for (NSUInteger i = 2; i < lines.count; i++) {
        NSString *line = lines[i];
        if (line.length == 0) continue;
        NSRange space = [line rangeOfString:@" "];
        if (space.location == NSNotFound) return NO;
        long long size = [[line substringToIndex:space.location] longLongValue];
        NSString *rel = [line substringFromIndex:space.location + 1];
        NSDictionary *attrs = [fm attributesOfItemAtPath:[app stringByAppendingPathComponent:rel]
                                                   error:nil];
        if (attrs == nil || (long long)[attrs fileSize] != size) return NO;
    }
    return YES;
}

/* The newest usable generation's app/, or nil for the bundled one. Every
 * other entry under kivyforge-live is removed. */
static NSString *_live_app_path(void) {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *library = NSSearchPathForDirectoriesInDomains(
        NSLibraryDirectory, NSUserDomainMask, YES).firstObject;
    NSString *live = [library stringByAppendingPathComponent:@"kivyforge-live"];
    NSArray<NSString *> *names = [fm contentsOfDirectoryAtPath:live error:nil];
    if (names.count == 0) return nil;
    NSString *base = [[[[NSBundle mainBundle] bundlePath]
        stringByDeletingLastPathComponent] lastPathComponent];
    NSString *chosen = nil;
    for (NSString *name in [[names sortedArrayUsingSelector:@selector(compare:)]
                               reverseObjectEnumerator]) {
        if ([name hasPrefix:@"g"] &&
            _live_generation_ok([live stringByAppendingPathComponent:name], base)) {
            chosen = name;
            break;
        }
    }
    for (NSString *name in names) {
        if (![name isEqualToString:chosen])
            [fm removeItemAtPath:[live stringByAppendingPathComponent:name] error:nil];
    }
    if (chosen == nil) return nil;
    NSLog(@"kivyforge: running the files `run --watch` sent (%@)", chosen);
    return [[live stringByAppendingPathComponent:chosen] stringByAppendingPathComponent:@"app"];
}
#endif

/* Shared Python initialisation — no SDL dependency. */
static void _run_python(void) {
    NSString *resourcePath = [[NSBundle mainBundle] resourcePath];
    NSString *pythonHome   = [resourcePath stringByAppendingPathComponent:@"python"];
    NSString *appPath      = [resourcePath stringByAppendingPathComponent:
                                  [NSString stringWithUTF8String:_g_args.app_dir]];
#if defined(KIVYFORGE_LIVE_SYNC)
    NSString *liveApp = _live_app_path();
    if (liveApp != nil) appPath = liveApp;
#endif
    NSString *pipDeps      = [resourcePath stringByAppendingPathComponent:@"pip-deps"];
    NSString *pyVer        = [NSString stringWithUTF8String:_g_args.python_ver];

    setenv("PYTHONHOME", [pythonHome UTF8String], 1);
    /* sys.platform == "ios" triggers Kivy's iOS code paths. */
    setenv("KIVY_BUILD", "ios", 1);
    /* On iOS, Kivy takes fullscreen at launch from this variable, not from its
     * graphics.fullscreen setting. Always set, so the app does not depend on
     * what the installed Kivy does when it is missing. */
    setenv("IOS_IS_WINDOWED", _g_args.fullscreen ? "False" : "True", 1);

    NSString *stdlib   = [pythonHome stringByAppendingPathComponent:
                              [@"lib/python" stringByAppendingString:pyVer]];
    NSString *dynload  = [stdlib stringByAppendingPathComponent:@"lib-dynload"];
    NSString *pythonPath = [@[stdlib, dynload, appPath]
                                componentsJoinedByString:@":"];
    setenv("PYTHONPATH", [pythonPath UTF8String], 1);

    PyStatus status;
    PyPreConfig preconfig;
    PyPreConfig_InitIsolatedConfig(&preconfig);
    preconfig.utf8_mode = 1;
    status = Py_PreInitialize(&preconfig);
    if (PyStatus_Exception(status)) _crash(@"Py_PreInitialize failed");

    /* Register package-contributed native modules into the inittab. This must
     * happen after Py_PreInitialize and before Py_InitializeFromConfig: these
     * modules are compiled into the app target rather than loaded from a
     * shared object, so `import` cannot find them any other way. The table is
     * empty unless packages declared modules (SPEC.md §7.7). */
    kivyforge_register_native_modules();

    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    config.buffered_stdio          = 0;
    config.write_bytecode          = 0;
    config.install_signal_handlers = 1;
    config.use_environment         = 1;
    /* Set either way rather than left to CPython's default, so which stream
     * Python writes to is this file's decision (KIVYFORGE_CONSOLE_STDIO). */
#if defined(KIVYFORGE_CONSOLE_STDIO)
    config.use_system_logger       = 0;
#else
    config.use_system_logger       = 1;
#endif
    PyConfig_SetBytesString(&config, &config.home, [pythonHome UTF8String]);

    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) _crash(@"Py_InitializeFromConfig failed");

    NSString *addsite = [NSString stringWithFormat:
        @"import site; site.addsitedir(\"%@\")", pipDeps];
    if (PyRun_SimpleString([addsite UTF8String]) != 0)
        _crash(@"failed to add pip-deps as a site directory");

    if (_g_args.entry_launcher[0] != '\0')
        _run_entry_launcher(_g_args.entry_launcher);
    else
        _run_entry_module(_g_args.entry_module);
    Py_Finalize();
}

/* ── SDL3 path — Kivy apps ──────────────────────────────────────────────── */
#if __has_include(<SDL3/SDL_main.h>)

#define SDL_MAIN_HANDLED
#include <SDL3/SDL_main.h>
#include <SDL3/SDL.h>

static int _sdl_callback(int argc, char *argv[]) {
    @autoreleasepool { _run_python(); }
    return 0;
}

int kivyforge_main(
    int         argc,
    char       *argv[],
    const char *entry_module,
    const char *entry_launcher,
    const char *app_dir,
    const char *python_ver,
    int         fullscreen)
{
    _g_args.entry_module   = entry_module;
    _g_args.entry_launcher = entry_launcher;
    _g_args.app_dir        = app_dir;
    _g_args.python_ver     = python_ver;
    _g_args.fullscreen     = fullscreen;
    return SDL_RunApp(argc, argv, _sdl_callback, NULL);
}

/* ── no-SDL path — smoke-test scaffold, not a supported app mode ────────── */
#else

/*
 * Smoke-test scaffold.  While the Xcode project generator was coming
 * together, this path was how a project with no Kivy/SDL dependency could
 * still compile, launch, run the entry module, and exit — proving the
 * project, not offering a headless or console app.
 *
 * Python runs on the main thread, and UIApplicationMain is not called.
 * Calling it starts a UIKit lifecycle this path has no scene and no first
 * frame for, which logs "UIScene lifecycle will soon be required" and
 * leaves a CoreAnimation launch measurement that never completes.  A Kivy
 * app takes the SDL path above, where SDL_RunApp owns that lifecycle.
 */
int kivyforge_main(
    int         argc,
    char       *argv[],
    const char *entry_module,
    const char *entry_launcher,
    const char *app_dir,
    const char *python_ver,
    int         fullscreen)
{
    (void)argc;
    (void)argv;
    _g_args.entry_module   = entry_module;
    _g_args.entry_launcher = entry_launcher;
    _g_args.app_dir        = app_dir;
    _g_args.python_ver     = python_ver;
    _g_args.fullscreen     = fullscreen;
    @autoreleasepool { _run_python(); }
    return 0;
}

#endif /* __has_include(<SDL3/SDL_main.h>) */
