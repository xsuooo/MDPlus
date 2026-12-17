"""Native window chrome and document tabs for the writing workspace."""

from functools import lru_cache

from PySide6.QtCore import QByteArray, QEasingCurve, QEvent, QRect, QRectF, QSize, Qt, QSignalBlocker, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPen, QPixmap, QRegion
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QStackedWidget, QTabBar,
    QToolButton, QVBoxLayout, QWidget,
)

from .paths import FROZEN, RESOURCE_ROOT
from .frame_clock import ScreenAnimation


# The paths match the line icons in src/components/icons.tsx.
_ICONS = {
    "new": '<path d="M12 3v18M7.5 7.5h-1a3 3 0 0 0-3 3v8a3 3 0 0 0 3 3h9a3 3 0 0 0 3-3v-8a3 3 0 0 0-3-3h-1"/>',
    "open": '<path d="M4 19.5A2.5 2.5 0 0 1 1.5 17V7a2.5 2.5 0 0 1 2.5-2.5h4l2 2.5h8.5A2.5 2.5 0 0 1 21 9.5v7.5a2.5 2.5 0 0 1-2.5 2.5ZM8 13.5h6"/>',
    "save": '<path d="M4 3h13l3 3v15H4ZM8 3v5h8V3M8 21v-6h8v6"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8" cy="8" r="1.5"/><path d="m3 17 5-5 4 4 4-6 5 7"/>',
    "more": '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    "chevron": '<path d="m6 9 6 6 6-6"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "outline": '<path d="M3 6h5m2 .5h11M3 12h5m2 .5h11M3 18h5m2 .5h11"/>',
    "code": '<path d="m8 7-5 5 5 5m8-10 5 5-5 5m-2.5-13-3 16"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "keys": '<rect x="2.5" y="6.5" width="19" height="11" rx="2.5"/><path d="M6 10.5h1m2.5 0h1m2.5 0h1m2.5 0h1m-9 4h7"/>',
    "minimize": '<path d="M5 12h14"/>',
    "maximize": '<rect x="5.5" y="5.5" width="13" height="13" rx="1"/>',
    "restore": '<path d="M8 5h11v11M5 8h11v11H5z"/>',
    "close": '<path d="m6 6 12 12m0-12L6 18"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2.5m0 15V22M2 12h2.5m15 0H22M5 5l2 2m10 10 2 2m0-14-2 2M7 17l-2 2"/>',
    "moon": '<path d="M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5Z"/>',
    "undo": '<path d="m8 5-5 5 5 5M3 10h11a6 6 0 0 1 0 12" transform="translate(0 -2)"/>',
    "redo": '<path d="m16 5 5 5-5 5m5-5H10a6 6 0 0 0 0 12" transform="translate(0 -2)"/>',
    "bold": '<path stroke-width="2.4" d="M6.5 4h6a4 4 0 0 1 0 8h-6zm0 8h7a4 4 0 0 1 0 8h-7z"/>',
    "italic": '<path d="M11 4h8M5 20h8M15 4 9 20"/>',
    "strike": '<path d="M17.5 6.5c-1-1.6-3-2.5-5.5-2.5-5 0-7 4.6-3.8 6.7M18 15c1 6-9 7-12 2M3 12h18"/>',
    "inline": '<path d="m8 7-5 5 5 5m8-10 5 5-5 5"/>',
    "quote": '<path d="M4 7h6v6l-4 4m8-10h6v6l-4 4"/>',
    "bullet": '<path d="M9 6h12M9 12h12M9 18h12"/><circle cx="4" cy="6" r=".8"/><circle cx="4" cy="12" r=".8"/><circle cx="4" cy="18" r=".8"/>',
    "ordered": '<path d="m2.5 5 1.5-1v5m-1.5 0h3M2 15c2-3 5-1 3 1l-3 3h4M10 6h11M10 12h11M10 18h11"/>',
    "task": '<path d="m2 6 1.5 1.5L7 4M10 6h11m-11 6h11m-11 6h11"/><rect x="2.5" y="10" width="4" height="4" rx=".6"/><rect x="2.5" y="16" width="4" height="4" rx=".6"/>',
    "link": '<path d="m10 14 4-4m-3-3 2-2a4.3 4.3 0 0 1 6 6l-3 3m-3 3-2 2a4.3 4.3 0 0 1-6-6l3-3"/>',
    "table": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M10 10v10"/>',
    "insert": '<circle cx="12" cy="12" r="8.5"/><path d="M8 12h8m-4-4v8"/>',
    "pencil": '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/>',
    "eye": '<path d="M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6-10-6-10-6Z"/><circle cx="12" cy="12" r="2.5"/>',
}


@lru_cache(maxsize=len(_ICONS))
def _glyph(name):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="black" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">{_ICONS[name]}</svg>'
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return pixmap


@lru_cache(maxsize=256)
def icon(name, ink):
    pixmap = QPixmap(_glyph(name))
    painter = QPainter(pixmap)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), QColor(ink))
    painter.end()
    return QIcon(pixmap)


@lru_cache(maxsize=32)
def appearance_swatch(paper, accent, checked):
    pixmap = QPixmap(36, 36)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QColor(accent))
    painter.setBrush(QColor(accent if checked else paper))
    painter.drawEllipse(3, 3, 29, 29)
    if checked:
        painter.setPen(QPen(QColor(paper), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(10, 18, 15, 23)
        painter.drawLine(15, 23, 25, 12)
    else:
        painter.setBrush(QColor(accent))
        painter.drawEllipse(11, 11, 13, 13)
    painter.end()
    return QIcon(pixmap)


def brand(size):
    path = RESOURCE_ROOT / ("icon.png" if FROZEN else "assets/icons/icon.png")
    label = QLabel()
    label.setFixedSize(size, size)
    label.setPixmap(QIcon(str(path)).pixmap(QSize(size, size), label.devicePixelRatioF()))
    return label


class FeedbackAnimation(ScreenAnimation):
    """One interruptible interpolation shared with the window's other feedback."""
    def __init__(self, owner, initial, repaint, duration=150):
        super().__init__(owner)
        self.owner = owner
        self.value = self.target = initial
        self.repaint = repaint
        self.setDuration(duration)
        self.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.valueChanged.connect(self._display)
        self.style_hints = QGuiApplication.styleHints()
        self.style_hints.accessibility().motionPreferenceChanged.connect(self.settle)
        owner.installEventFilter(self)

    def reduced_motion(self):
        return self.style_hints.accessibility().motionPreference() == Qt.MotionPreference.ReducedMotion

    def _display(self, value):
        previous, self.value = self.value, value
        if previous != value:
            self.repaint(previous, value)

    def settle(self, *_):
        self.stop()
        self._display(self.target)

    def move_to(self, value, *, immediate=False):
        if immediate or not self.owner.isVisible() or self.reduced_motion():
            self.target = value
            self.settle()
        elif value != self.target:
            self.stop()
            self.target = value
            with QSignalBlocker(self):
                self.setStartValue(self.value)
                self.setEndValue(value)
                self.setCurrentTime(0)
            self.start_on_screen(self.owner)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.Hide:
            self.settle()
        return False


class StudioButton(QToolButton):
    def __init__(self):
        super().__init__()
        self.hover_feedback = None
        self.tint = QColor("#68745d")
        self._normal_icon = None
        self._hover_icon = None

    def set_hover_icon(self, normal: QIcon, hovered: QIcon):
        self._normal_icon = normal
        self._hover_icon = hovered
        self.setIcon(hovered if self.underMouse() and self.isEnabled() else normal)

    def enterEvent(self, event):  # noqa: N802
        super().enterEvent(event)
        if self.isEnabled():
            if self._hover_icon is not None:
                self.setIcon(self._hover_icon)
            if self.hover_feedback is None:
                self.hover_feedback = FeedbackAnimation(self, 0., lambda *_: self.update(), 90)
            self.hover_feedback.move_to(1.)

    def leaveEvent(self, event):  # noqa: N802
        super().leaveEvent(event)
        if self._normal_icon is not None:
            self.setIcon(self._normal_icon)
        if self.hover_feedback:
            self.hover_feedback.move_to(0.)

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        if (self.objectName() != "windowClose" and self.hover_feedback
                and self.hover_feedback.value > .01 and self.isEnabled()):
            shade = QColor(self.tint)
            shade.setAlpha(round(24 * self.hover_feedback.value))
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(shade)
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 4, 4)
            painter.end()


def tool_button(label, *, action=None, callback=None, menu=None, symbol=None, text="", name=""):
    button = StudioButton()
    button.setObjectName(name)
    if action is not None:
        button.setDefaultAction(action)
    if callback is not None:
        button.clicked.connect(callback)
    if menu is not None:
        button.setMenu(menu)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    button.setText(text)
    button.setAccessibleName(label)
    button.setToolTip(label)
    button.setProperty("symbol", symbol)
    button.setIconSize(QSize(16, 16))
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if text else Qt.ToolButtonStyle.ToolButtonIconOnly)
    button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    if symbol:
        button.setIcon(icon(symbol, "#383b32"))
    return button


class TitleRow(QWidget):
    def __init__(self, window, actions, more, recents):
        super().__init__()
        self.setObjectName("titleRow")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.row = layout = QHBoxLayout(self)
        layout.setContentsMargins(24, 0, 0, 1)
        layout.setSpacing(3)
        self.brand = QWidget()
        self.brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        identity = QHBoxLayout(self.brand)
        identity.setContentsMargins(0, 0, 0, 0)
        identity.setSpacing(10)
        identity.addWidget(brand(26))
        self.wordmark = QLabel()
        identity.addWidget(self.wordmark)
        identity.addStretch()
        layout.addWidget(self.brand)
        self.file_buttons = []
        for key, label in (("new", "新建"), ("open", "打开"), ("save", "保存"), ("more", "更多")):
            button = tool_button(label, action=actions.get(key), menu=more if key == "more" else None,
                                 text=label, symbol=key, name="newDocument" if key == "new" else "")
            button.setFixedHeight(40)
            layout.addWidget(button)
            self.file_buttons.append(button)
        layout.addStretch(1)
        # Compact 3-icon segmented mode switcher: Edit / Markdown / Preview
        self.mode_switcher = switcher = QFrame()
        switcher.setObjectName("modeSwitcher")
        switcher.setFixedHeight(38)
        mode_row = QHBoxLayout(switcher)
        mode_row.setContentsMargins(3, 3, 3, 3)
        mode_row.setSpacing(2)
        self.mode_buttons = []
        for key, label in (("pencil", "编辑模式（所见即所得）"), ("code", "Markdown 源码模式"), ("eye", "纯净阅读预览")):
            button = tool_button(label, action=actions.get(key), symbol=key)
            button.setFixedSize(32, 30)
            button.setIconSize(QSize(15, 15))
            mode_row.addWidget(button)
            self.mode_buttons.append(button)
            if key == "code":
                self.mode_button = button
        layout.addWidget(switcher)
        layout.addSpacing(6)
        self.view_group = group = QFrame()
        group.setObjectName("viewActions")
        group.setFixedHeight(38)
        view = QHBoxLayout(group)
        view.setContentsMargins(3, 3, 3, 3)
        view.setSpacing(2)
        self.view_extras = []
        for key, label in (("search", "搜索当前文稿"), ("outline", "切换目录"),
                           ("clock", "最近文稿"), ("keys", "快捷键设置")):
            button = tool_button(label, action=actions.get(key), menu=recents if key == "clock" else None,
                                 symbol=key)
            button.setFixedSize(32, 30)
            if key in ("clock", "keys"):
                self.view_extras.append(button)
            view.addWidget(button)
        layout.addWidget(group)
        self.separator = QFrame()
        self.separator.setObjectName("windowSeparator")
        self.separator.setFixedSize(1, 20)
        layout.addSpacing(5)
        layout.addWidget(self.separator)
        layout.addSpacing(5)
        for symbol, label, callback in (
            ("minimize", "最小化", window.showMinimized), ("maximize", "最大化 / 还原", self.toggle_maximized),
            ("close", "关闭窗口", window.close),
        ):
            button = tool_button(label, callback=callback, symbol=symbol, name="windowClose" if symbol == "close" else "windowButton")
            button.setFixedWidth(42)
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
            button.setIconSize(QSize(14, 14))
            layout.addWidget(button)
            if symbol == "maximize":
                self.maximize_button = button

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._fit_buttons()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "mode_button"):
            self._fit_buttons()

    def _fit_buttons(self):
        width = self.width()
        inset = 12 if width <= 900 else 16 if width <= 1100 else 24
        self.row.setContentsMargins(inset, 0, 0, 1)
        self.mode_switcher.setVisible(width >= 480)
        self.view_group.setVisible(width >= 600)
        for button in self.view_extras:
            button.setVisible(width >= 680)
        for button in self.file_buttons[:2]:
            button.setVisible(width >= 430)
        self.wordmark.setVisible(width >= 760)
        self.brand.setFixedWidth(32 if width < 760 else 110 if width <= 920 else 116 if width <= 1120 else 145)
        labels = sum(button.fontMetrics().horizontalAdvance(button.text()) for button in self.file_buttons)
        show_labels = width >= max(900, 720 + labels)
        for button in self.file_buttons:
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if show_labels else Qt.ToolButtonStyle.ToolButtonIconOnly)

    def toggle_maximized(self):
        window = self.window()
        if window.isMaximized():
            window.showNormal()
        else:
            window.showMaximized()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemMove()
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle_maximized()
        else:
            super().mouseDoubleClickEvent(event)


class PaperTabBar(QTabBar):
    def __init__(self):
        super().__init__()
        self.setObjectName("paperTabs")
        self.setAccessibleName("打开的文稿")
        self.setDocumentMode(True)
        self.setMovable(True)
        self.setExpanding(False)
        self.setDrawBase(False)
        self.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.setUsesScrollButtons(True)
        self.setMouseTracking(True)
        self.ink = QColor("#456947")
        self._restoring = False
        self.marker = FeedbackAnimation(self, QRect(), self._repaint_mark)
        self.marker_color = FeedbackAnimation(self, self.ink, lambda *_: self.update(self.marker.value), 120)
        self.currentChanged.connect(self.move_marker)

    def set_restoring(self, restoring: bool):
        self._restoring = bool(restoring)
        if not self._restoring:
            self.move_marker(immediate=True)

    def _repaint_mark(self, previous, value):
        self.update(QRegion(previous.adjusted(-1, -1, 1, 1)).united(QRegion(value.adjusted(-1, -1, 1, 1))))

    def marker_rect(self):
        tab = self.tabRect(self.currentIndex())
        if not tab.isValid():
            return QRect()
        return QRect(tab.x() + 9, tab.center().y() - 5, 4, 12)

    def move_marker(self, *_args, immediate=False):
        rect = self.marker_rect()
        self.marker.move_to(
            rect,
            immediate=immediate or self._restoring or not self.marker.value.isValid() or not rect.isValid(),
        )

    def tabLayoutChange(self):  # noqa: N802
        super().tabLayoutChange()
        if hasattr(self, "marker"):
            self.move_marker(immediate=True)

    def tabSizeHint(self, index):  # noqa: N802
        size = super().tabSizeHint(index)
        size.setWidth(min(280, max(96, self.fontMetrics().horizontalAdvance(self.tabText(index)) + 65)))
        return size

    def paintEvent(self, event):  # noqa: N802
        # Never launch a new animation from inside paintEvent; snap if layout moved.
        if self.marker.target != self.marker_rect():
            self.move_marker(immediate=True)
        super().paintEvent(event)
        if self.currentIndex() >= 0:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self.marker_color.value)
            painter.drawRoundedRect(self.marker.value, 2, 2)
            painter.end()

    def update_close_buttons(self):
        hot = self.tabAt(self.mapFromGlobal(self.cursor().pos())) if self.underMouse() else -1
        for index in range(self.count()):
            button = self.tabButton(index, QTabBar.ButtonPosition.RightSide)
            if button:
                button.setVisible(index in (hot, self.currentIndex()))

    def mouseMoveEvent(self, event):  # noqa: N802
        super().mouseMoveEvent(event)
        self.update_close_buttons()

    def leaveEvent(self, event):  # noqa: N802
        super().leaveEvent(event)
        self.update_close_buttons()


class DocumentTabs(QWidget):
    """One tab bar spans the window, including the independently sized sidebar."""
    currentChanged = Signal(int)
    tabCloseRequested = Signal(int)

    def __init__(self, new_document):
        super().__init__()
        self.stack = QStackedWidget(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)
        self.strip = QFrame(self)
        self.strip.setObjectName("tabStrip")
        self.strip.setFixedHeight(46)
        row = QHBoxLayout(self.strip)
        row.setContentsMargins(16, 0, 10, 0)
        row.setSpacing(6)
        self.bar = PaperTabBar()
        self.bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        row.addWidget(self.bar, 0, Qt.AlignmentFlag.AlignBottom)
        add = tool_button("新建文稿", symbol="plus", callback=new_document)
        add.setFixedSize(30, 32)
        row.addWidget(add, 0, Qt.AlignmentFlag.AlignBottom)
        row.addStretch()
        self.bar.currentChanged.connect(self._select)
        self.strip.hide()

    def tabBar(self):
        return self.bar

    def count(self):
        return self.bar.count()

    def currentIndex(self):
        return self.bar.currentIndex()

    def widget(self, index):
        return self.bar.tabData(index)

    def currentWidget(self):
        return self.widget(self.currentIndex())

    def indexOf(self, page):
        return next((i for i in range(self.count()) if self.widget(i) is page), -1)

    def setCurrentIndex(self, index):
        self.bar.setCurrentIndex(index)

    def setCurrentWidget(self, page):
        self.setCurrentIndex(self.indexOf(page))

    def setTabText(self, index, title):
        if self.bar.tabText(index) != title:
            self.bar.setTabText(index, title)

    def setTabToolTip(self, index, path):
        self.bar.setTabToolTip(index, path)

    def addTab(self, page, title):
        self.stack.addWidget(page)
        with QSignalBlocker(self.bar):
            index = self.bar.addTab(title)
            self.bar.setTabData(index, page)
        close = tool_button(f"关闭 {title}", text="×", name="tabClose",
                            callback=lambda: self.tabCloseRequested.emit(self.indexOf(page)))
        close.setFixedSize(24, 24)
        self.bar.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        self.strip.show()
        if self.currentIndex() == index:
            self.bar.move_marker()
            self._select(index)
        else:
            self.bar.update_close_buttons()
        return index

    def removeTab(self, index):
        page = self.widget(index)
        if page:
            self.bar.removeTab(index)
            self.stack.removeWidget(page)
            self.strip.setVisible(self.count() > 0)

    def _select(self, index):
        page = self.widget(index)
        if page:
            self.stack.setCurrentWidget(page)
        self.bar.update_close_buttons()
        self.currentChanged.emit(index)
        if page and self.isVisible() and QApplication.activeModalWidget() is None:
            focus = QApplication.focusWidget()
            keep_aux = focus is not None and isinstance(focus, QLineEdit) and focus.isVisible()
            if not keep_aux:
                page.active_editor.setFocus()


class PathLabel(QLabel):
    def __init__(self, *, shrinkable=False):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Maximum if shrinkable else QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter,
                         self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, self.width()))
