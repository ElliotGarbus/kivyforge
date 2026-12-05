"""Mobile Geometry — a showcase for the ``kivy.mobile`` runtime-geometry API.

Displays live values for every Tier-1 function in ``kivy.mobile``:

  * DPI, scale, density
  * Safe area insets (top / bottom / left / right) with a visual overlay
  * Keyboard height — updates in real time as the keyboard appears / hides

``kivy.mobile`` ships in Kivy core and provides safe desktop fallbacks, so
this app runs unchanged on the desktop (for a quick smoke-test) and on iOS
(where the values come from UIKit).

How to run
----------
Desktop (quick smoke-test)::

    cd examples/mobile/mobile-geometry
    python src/main.py

iOS device / simulator::

    cd examples/mobile/mobile-geometry
    kivyforge build .
    kivyforge run .

Tap the TextInput at the bottom to show/hide the software keyboard and watch
the "Keyboard height" row and bar update.
"""

import os

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.lang import Builder
from kivy.mobile import (
    get_density,
    get_dpi,
    get_keyboard_height,
    get_safe_area,
    get_scale,
    subscribe_keyboard_height,
)
from kivy.properties import DictProperty, NumericProperty
from kivy.uix.boxlayout import BoxLayout

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
_SAFE_AREA_ZERO = {"top": 0.0, "left": 0.0, "bottom": 0.0, "right": 0.0}
# Runtime window/Dock icon (bundled under the app dir). The installed app icon
# (Finder/Home Screen) is set separately via [tool.kivy.*.icons].
_ICON = os.path.join(_SRC_DIR, "icon.png")


class MobileGeometryRoot(BoxLayout):
    pass


class MobileGeometryApp(App):
    keyboard_height = NumericProperty(0)
    safe_area = DictProperty(_SAFE_AREA_ZERO.copy())
    # Fraction 0-1 used by the KV keyboard-bar widget
    kb_bar_width = NumericProperty(0)

    icon = _ICON

    def build(self):
        if os.path.isfile(_ICON):
            Window.set_icon(_ICON)
        kv_path = os.path.join(_SRC_DIR, "main.kv")
        Builder.load_file(kv_path)
        return MobileGeometryRoot()

    def on_start(self):
        # Populate static values immediately.
        self._refresh_labels()

        # Live keyboard height via subscription.
        subscribe_keyboard_height(self._on_keyboard_height)

        # Refresh safe area after each rotation. A device rotation reaches
        # Kivy as a resize: on_rotate fires only when the app sets
        # Window.rotation itself, so binding it alone never refreshes.
        Window.bind(on_resize=self._on_resize)

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    def _on_keyboard_height(self, height: float) -> None:
        """Called from the ObjC notification; schedule onto Kivy main thread."""
        Clock.schedule_once(lambda dt: self._apply_keyboard_height(height), 0)

    def _apply_keyboard_height(self, height: float) -> None:
        self.keyboard_height = height
        root = self.root
        root.ids.lbl_kb.text = f"{height:.1f} px"
        # A phone keyboard covers well under half the window.
        self.kb_bar_width = min(1.0, height / (Window.height / 2))

    def _on_resize(self, window, width, height) -> None:
        # UIKit updates safeAreaInsets asynchronously — defer one frame.
        Clock.schedule_once(lambda dt: self._refresh_safe_area(), 0)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _refresh_labels(self) -> None:
        ids = self.root.ids
        ids.lbl_dpi.text = f"{get_dpi():.1f}"
        ids.lbl_scale.text = f"{get_scale():.2f}x"
        ids.lbl_density.text = f"{get_density():.2f}"
        self._refresh_safe_area()
        ids.lbl_kb.text = f"{get_keyboard_height():.1f} px"

    def _refresh_safe_area(self) -> None:
        sa = get_safe_area()
        self.safe_area = sa
        ids = self.root.ids
        ids.lbl_sa_top.text = f"{sa['top']:.1f} px"
        ids.lbl_sa_bottom.text = f"{sa['bottom']:.1f} px"
        ids.lbl_sa_left.text = f"{sa['left']:.1f} px"
        ids.lbl_sa_right.text = f"{sa['right']:.1f} px"


MobileGeometryApp().run()
