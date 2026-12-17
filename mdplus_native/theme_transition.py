"""Short window-wide theme reveal using bounded snapshots of this client only."""

import math

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRectF, QSize, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QWidget
from .frame_clock import ScreenAnimation


def _surface(window, chrome):
    scale = min(window.devicePixelRatioF(), math.sqrt(2_100_000 / max(1, window.width() * window.height())))
    size = QSize(max(1, round(window.width() * scale)), max(1, round(window.height() * scale)))
    image = QPixmap(size)
    image.fill(QColor(chrome))
    return image


def _copy_raster(window, device, chrome):
    if not isinstance(device, QImage) or device.isNull():
        return None
    image = _surface(window, chrome)
    painter = QPainter(image)
    painter.drawImage(image.rect(), device, device.rect())
    painter.end()
    return image


def capture_theme(window, chrome, *, presented=False):
    hints = QApplication.styleHints()
    if (not window.isVisible() or window.isMinimized()
            or hints.accessibility().motionPreference() == Qt.MotionPreference.ReducedMotion):
        return None
    # Copy the last composited client raster. A backing store owns its device
    # only between beginPaint/endPaint. An empty region preserves its pixels.
    handle = window.windowHandle()
    store = window.backingStore() if presented and handle and handle.isExposed() else None
    if store and store.size() == window.size() and not window.testAttribute(Qt.WidgetAttribute.WA_WState_InPaintEvent):
        store.beginPaint(QRegion())
        try:
            image = _copy_raster(window, store.paintDevice(), chrome)
            if image is not None:
                return image
        finally:
            store.endPaint()
    image = _surface(window, chrome)
    painter = QPainter(image)
    painter.scale(image.width() / max(1, window.width()), image.height() / max(1, window.height()))
    # The OS owns the backdrop pixels. Use the theme's chrome under its tint in
    # the transient snapshot, without reading other windows or the desktop.
    window._snapshot_chrome = QColor(chrome)
    try:
        window.render(painter, QPoint())
    finally:
        window._snapshot_chrome = None
        painter.end()
    return image


class ThemeReveal(QWidget):
    def __init__(self, window, before, chrome, expanding, center):
        super().__init__(window)
        self.setObjectName("themeReveal")
        self.setGeometry(window.rect())
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.center = QPointF(center)
        self.before = before
        self.chrome = chrome
        self.expanding = expanding
        self.inside = None
        self.outside = QPixmap()
        maximum = math.hypot(max(center.x(), self.width() - center.x()),
                             max(center.y(), self.height() - center.y()))
        self.radius = 18. if expanding else max(0., maximum - 18.)
        self.bounds = QPainterPath()
        self.bounds.addRect(self.rect().toRectF())
        self.visible_disk = self.disk(self.radius)
        self.animation = ScreenAnimation(self)
        self.animation.setStartValue(self.radius)
        self.animation.setEndValue(maximum + 6 if expanding else 0.)
        self.animation.setDuration(260)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic if expanding else QEasingCurve.Type.InCubic)
        self.animation.valueChanged.connect(self.set_radius)
        self.animation.finished.connect(self.finish)
        self.hints = QApplication.styleHints()
        self.hints.accessibility().motionPreferenceChanged.connect(self.finish)
        self._finished = False
        self._failsafe = QTimer(self)
        self._failsafe.setSingleShot(True)
        self._failsafe.timeout.connect(self.finish)
        self._failsafe.start(500)
        QApplication.instance().installEventFilter(self)
        self.show()
        self.raise_()
        window.update()

    def disk(self, radius):
        if radius <= 0:
            return QRegion()
        circle = QPainterPath()
        circle.addEllipse(self.center, radius, radius)
        return QRegion(self.bounds.intersected(circle).toFillPolygon().toPolygon())

    def set_radius(self, value):
        previous = self.visible_disk
        self.radius = value
        self.visible_disk = self.disk(value)
        self.update(self.visible_disk.xored(previous))

    def paintEvent(self, event):  # noqa: N802
        if self.inside is None:
            # This first pass is transparent to Qt's occlusion calculation, so
            # the new layout has just painted into the same client backing store.
            # Subsequent frames need only the changing band of these two rasters.
            window = self.parentWidget()
            store = window.backingStore()
            after = (
                _copy_raster(window, store.paintDevice(), self.chrome)
                if store and store.size() == window.size()
                else None
            )
            if after is None:
                self.finish()
                return
            self._failsafe.stop()
            self.inside, self.outside = (after, self.before) if self.expanding else (self.before, after)
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
            # The new palette and its first paint can take more than a frame.
            # Start measuring reveal time when both client images are ready.
            self.animation.start_on_screen(self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.before.size() != self.size())
        painter.drawPixmap(self.rect(), self.outside)
        painter.setClipRegion(self.visible_disk)
        painter.drawPixmap(self.rect(), self.inside)
        painter.end()

    def eventFilter(self, watched, event):  # noqa: N802
        kind = event.type()
        owner = self.parentWidget()
        if (watched is owner and kind in (
                QEvent.Type.Resize, QEvent.Type.Hide, QEvent.Type.Close, QEvent.Type.WindowDeactivate,
                QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal)
                or kind in (QEvent.Type.KeyPress, QEvent.Type.InputMethod, QEvent.Type.MouseButtonPress,
                            QEvent.Type.Wheel, QEvent.Type.ShortcutOverride)
                and isinstance(watched, QWidget) and watched.window() is owner
                or kind == QEvent.Type.Shortcut and owner is not None):
            self.finish()
        return False

    def finish(self, *_):
        if getattr(self, "_finished", False):
            return
        self._finished = True
        if hasattr(self, "_failsafe"):
            self._failsafe.stop()
        owner = self.parentWidget()
        if owner is None:
            return
        self.animation.stop()
        QApplication.instance().removeEventFilter(self)
        owner.update()
        self.hide()
        self.before = QPixmap()
        self.outside = QPixmap()
        self.inside = None
        if owner.theme_reveal is self:
            owner.theme_reveal = None
        self.deleteLater()
