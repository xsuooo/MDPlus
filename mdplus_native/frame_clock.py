"""Pace active widget animations against the window's current display."""

import ctypes
import math
import threading
import time

from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QEvent, QObject, QSignalBlocker, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QGuiApplication
from shiboken6 import isValid


def _compositor_wait():
    if QGuiApplication.platformName() != "windows":
        return None
    try:
        wait = ctypes.windll.dcomp.DCompositionWaitForCompositorClock
    except (AttributeError, OSError):
        return None
    wait.argtypes = (ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32)
    wait.restype = ctypes.c_uint32
    return wait


class FrameClock(QObject):
    pulse = Signal(object, bool)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.active = {}
        self._last_tick = 0.
        self.screen = None
        self.worker = None
        self.wait = _compositor_wait()
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._tick)
        self.pulse.connect(self._on_pulse, Qt.ConnectionType.QueuedConnection)
        self.handle = None
        self.outputs = set()
        window.installEventFilter(self)
        app = QGuiApplication.instance()
        app.screenAdded.connect(self._outputs_changed)
        app.screenRemoved.connect(self._outputs_changed)
        self._outputs_changed()
        self._bind_handle()
        window.destroyed.connect(self._stop)

    def _bind_handle(self):
        if not isValid(self.window):
            return
        handle = self.window.windowHandle()
        if handle is not self.handle:
            if self.handle is not None and isValid(self.handle):
                self.handle.screenChanged.disconnect(self._screen_changed)
            self.handle = handle
            if handle:
                handle.screenChanged.connect(self._screen_changed)
                self._screen_changed(handle.screen())

    def eventFilter(self, widget, event):  # noqa: N802
        if event.type() in (QEvent.Type.Show, QEvent.Type.WinIdChange):
            self._bind_handle()
        return False

    def _outputs_changed(self, *_):
        if not isValid(self.window):
            return
        outputs = set(QGuiApplication.screens())
        for screen in self.outputs - outputs:
            if isValid(screen):
                screen.refreshRateChanged.disconnect(self._rate_changed)
        for screen in outputs - self.outputs:
            screen.refreshRateChanged.connect(self._rate_changed)
        self.outputs = outputs
        self._screen_changed(self.window.screen())

    def _screen_changed(self, screen):
        self.screen = screen
        self._rate_changed()

    def _rate_changed(self, *_):
        screen = self.screen if (self.screen is not None and isValid(self.screen)) else (
            self.window.screen() if isValid(self.window) else None
        )
        rate = screen.refreshRate() if (screen is not None and isValid(screen)) else 60.
        self.period = 1 / (rate if math.isfinite(rate) and rate >= 1 else 60.)
        if self.active:
            self._start()

    def play(self, animation):
        idle = not self.active
        now = time.perf_counter()
        if animation in self.active:
            now = max(self.active[animation], self._last_tick, now - self.period)
        self.active[animation] = now
        if idle:
            self._start()

    def _start(self):
        # The compositor clock is desktop-wide. Mixed-refresh outputs need
        # independent deadlines from the screen actually hosting the window.
        if not self.wait or any(isValid(screen) and abs(screen.refreshRate() * self.period - 1) > .02
                                for screen in QGuiApplication.screens()):
            if self.worker:
                self._stop()
            deadline = time.perf_counter() + self.period
            if not self.timer.isActive() or deadline < self.deadline:
                self.deadline = deadline
                self._arm_timer()
            return
        if self.worker:
            return
        self.timer.stop()
        stop, queued = threading.Event(), threading.Event()
        self.worker = stop, queued
        wait = self.wait

        def pulses():
            while not stop.is_set():
                success = wait(0, None, 80) == 0
                if stop.is_set():
                    return
                if not queued.is_set() or not success:
                    queued.set()
                    try:
                        self.pulse.emit(stop, success)
                    except RuntimeError:  # Window destroyed while the wait returned.
                        return
                if not success:
                    return

        threading.Thread(target=pulses, name="mdplus-compositor", daemon=True).start()

    def _arm_timer(self):
        now = time.perf_counter()
        if self.deadline <= now:
            self.deadline += (math.floor((now - self.deadline) / self.period) + 1) * self.period
        self.timer.start(max(1, round(1000 * (self.deadline - now))))

    def _on_pulse(self, token, success):
        if not self.worker or self.worker[0] is not token:
            return
        self.worker[1].clear()
        if not success:
            self.worker = None
            self.deadline = time.perf_counter()
        self._tick()

    def _tick(self):
        now = self._last_tick = time.perf_counter()
        for animation, start in list(self.active.items()):
            if isValid(animation) and animation.state() == QAbstractAnimation.State.Paused:
                animation.setCurrentTime(min(animation.duration(), round(1000 * (now - start))))
            if not isValid(animation) or animation.state() != QAbstractAnimation.State.Paused:
                self.active.pop(animation, None)
        if not self.active:
            self._stop()
        elif not self.worker:
            self.deadline += self.period
            self._arm_timer()

    def _stop(self, *_):
        if self.worker:
            self.worker[0].set()
            self.worker = None
        if isValid(self.timer):
            self.timer.stop()


class ScreenAnimation(QVariantAnimation):
    def start_on_screen(self, owner):
        window = owner.window()
        clock = getattr(window, "_frame_clock", None)
        if clock is None:
            clock = window._frame_clock = FrameClock(window)
        self.start()
        self.pause()
        clock.play(self)


class WheelScroll(ScreenAnimation):
    """Interpolate mouse-wheel notches. Touchpads keep their native pixel stream."""

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.bar = editor.verticalScrollBar()
        self.setDuration(105)
        self.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.valueChanged.connect(self.bar.setValue)
        editor.installEventFilter(self)
        editor.viewport().installEventFilter(self)
        self.bar.sliderPressed.connect(self.stop)
        self.bar.valueChanged.connect(self._position_changed)

    def _position_changed(self, value):
        if self.state() == QAbstractAnimation.State.Paused and value != self.currentValue():
            self.stop()

    def eventFilter(self, watched, event):  # noqa: N802
        kind = event.type()
        if kind in (QEvent.Type.KeyPress, QEvent.Type.InputMethod, QEvent.Type.MouseButtonPress,
                    QEvent.Type.Hide, QEvent.Type.Resize):
            self.stop()
        if kind != QEvent.Type.Wheel:
            return False
        delta = event.angleDelta()
        hints = QGuiApplication.styleHints()
        if (event.modifiers() or not event.pixelDelta().isNull() or event.phase() != Qt.ScrollPhase.NoScrollPhase
                or delta.x() or not delta.y() or abs(delta.y()) % 120
                or hints.accessibility().motionPreference() == Qt.MotionPreference.ReducedMotion):
            self.stop()
            return False
        lines = hints.wheelScrollLines()
        distance = min(self.bar.pageStep(), self.bar.singleStep() * lines) * delta.y() // 120
        value = self.bar.value()
        target = self.endValue() if self.state() == QAbstractAnimation.State.Paused else value
        if (target - value) * distance > 0:
            target = value
        self.stop()
        target = min(self.bar.maximum(), max(self.bar.minimum(), target - distance))
        if target != value:
            with QSignalBlocker(self):
                self.setStartValue(value)
                self.setEndValue(target)
                self.setCurrentTime(0)
            self.start_on_screen(self.editor)
        event.accept()
        return True
