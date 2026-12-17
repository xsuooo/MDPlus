"""Exercise frame pacing, wheel handoff and incremental theme paints."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QPixmap, QRegion, QWheelEvent
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTextEdit, QWidget

from mdplus_native.frame_clock import FrameClock, ScreenAnimation, WheelScroll
from mdplus_native.theme_transition import ThemeReveal


class FrameClockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = QWidget()
        self.window.resize(817, 439)
        self.window.show()
        self.app.processEvents()
        self.clock = self.window._frame_clock = FrameClock(self.window)
        self.clock.wait = None
        self.time = self.enterContext(patch("mdplus_native.frame_clock.time"))
        self.time.perf_counter.return_value = 0.

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()

    def test_refresh_notifications_never_postpone_an_armed_frame(self):
        screen = Mock()
        screen.refreshRate.return_value = 60.
        self.clock._screen_changed(screen)
        animation = ScreenAnimation(self.window)
        animation.setStartValue(0.)
        animation.setEndValue(1.)
        animation.setDuration(180)
        animation.start_on_screen(self.window)
        deadline = self.clock.deadline
        for moment, rate in enumerate((120., 144., 165., 200., 240., 75.), start=1):
            self.time.perf_counter.return_value = moment / 1000
            screen.refreshRate.return_value = rate
            self.clock._rate_changed()
            self.assertAlmostEqual(self.clock.period, 1 / rate)
            self.assertLessEqual(self.clock.deadline, deadline)
            deadline = self.clock.deadline
        self.time.perf_counter.return_value = .090
        self.clock._tick()
        self.assertEqual(animation.currentTime(), 90)
        self.assertGreater(self.clock.deadline, .090)
        self.assertLessEqual(self.clock.deadline, .090 + self.clock.period)
        self.time.perf_counter.return_value = .200
        self.clock._tick()
        self.assertEqual(animation.currentValue(), 1.)
        self.assertFalse(self.clock.timer.isActive())
        self.assertFalse(self.clock.active)

    def test_wheel_burst_advances_during_input_and_preserves_explicit_jumps(self):
        hints = self.enterContext(patch("mdplus_native.frame_clock.QGuiApplication.styleHints"))
        hints.return_value.wheelScrollLines.return_value = 3
        self.clock._screen_changed(Mock(refreshRate=Mock(return_value=200.)))
        for editor_type in (QTextEdit, QPlainTextEdit):
            with self.subTest(editor=editor_type):
                editor = editor_type(self.window)
                editor.setPlainText("paragraph\n" * 500)
                editor.setGeometry(self.window.rect())
                editor.show()
                self.app.processEvents()
                editor.wheel_scroll = WheelScroll(editor)
                bar = editor.verticalScrollBar()
                viewport = editor.viewport()
                point = QPointF(40, 40)

                def wheel(delta):
                    event = QWheelEvent(point, viewport.mapToGlobal(point), QPoint(), QPoint(0, delta),
                                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                        Qt.ScrollPhase.NoScrollPhase, False)
                    self.app.sendEvent(viewport, event)

                start = self.time.perf_counter()
                for tick in range(20):
                    self.time.perf_counter.return_value = start + tick / 200
                    wheel(-120)
                    self.clock._tick()
                target = 20 * min(bar.pageStep(), bar.singleStep() * 3)
                self.assertGreater(bar.value(), 0)
                self.assertLess(bar.value(), target)
                self.time.perf_counter.return_value = start + .210
                self.clock._tick()
                self.assertEqual(bar.value(), target)
                wheel(120)
                self.time.perf_counter.return_value = start + .230
                self.clock._tick()
                bar.setValue(300)
                self.time.perf_counter.return_value = start + .400
                self.clock._tick()
                self.assertEqual(bar.value(), 300)
                editor.hide()

    def test_clipped_reveal_matches_full_repaint_in_both_directions(self):
        self.window.setStyleSheet("background: #101010;")
        before = QPixmap(self.window.size())
        before.fill(Qt.GlobalColor.white)
        center = QPoint(782, 411)
        store = self.window.backingStore()

        def pixels():
            store.beginPaint(QRegion())
            try:
                return store.paintDevice().copy()
            finally:
                store.endPaint()

        for expanding in (True, False):
            reveal = self.window.theme_reveal = ThemeReveal(self.window, before, "#101010", expanding, center)
            with patch.object(reveal.animation, "start_on_screen"):
                self.app.processEvents()
                for moment in (10, 40, 90, 130, 180, 255):
                    reveal.animation.setCurrentTime(moment)
                    self.app.processEvents()
                    self.assertTrue(reveal.rect().contains(reveal.visible_disk.boundingRect()))
                    incremental = pixels()
                    if moment == 130:
                        inside = incremental.pixelColor(center * incremental.devicePixelRatioF()).name()
                        outside = incremental.pixelColor(5, 5).name()
                        expected = ("#101010", "#ffffff") if expanding else ("#ffffff", "#101010")
                        self.assertEqual((inside, outside), expected)
                    reveal.repaint()
                    self.assertTrue(incremental == pixels(), (expanding, moment))
                reveal.finish()

    def test_destroying_animated_widget_ignores_late_window_events(self):
        from shiboken6 import delete
        widget = QWidget()
        widget.show()
        self.app.processEvents()
        animation = ScreenAnimation(widget)
        animation.setStartValue(0.)
        animation.setEndValue(1.)
        animation.setDuration(100)
        animation.start_on_screen(widget)
        clock = widget._frame_clock
        clock.setParent(None)
        delete(widget)
        clock._bind_handle()
        clock._outputs_changed()
        clock.deleteLater()

    def test_theme_reveal_finishes_on_shortcut_and_rate_changed_survives_deleted_screen(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QKeyEvent, QPixmap
        from mdplus_native.theme_transition import ThemeReveal

        before = QPixmap(self.window.size())
        before.fill(Qt.GlobalColor.white)
        self.window.theme_reveal = reveal = ThemeReveal(self.window, before, "#ffffff", True, QPointF(10, 10))
        shortcut_event = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_F2, Qt.KeyboardModifier.NoModifier)
        reveal.eventFilter(self.window, shortcut_event)
        self.assertIsNone(self.window.theme_reveal)

        # Deleted/invalid screen passed to _rate_changed must not raise RuntimeError.
        self.clock.screen = Mock()
        with patch("mdplus_native.frame_clock.isValid", side_effect=lambda obj: obj is self.window):
            self.clock._rate_changed()
        self.assertAlmostEqual(self.clock.period, 1 / 60.)


if __name__ == "__main__":
    unittest.main()
