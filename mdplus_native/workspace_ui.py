"""Workspace navigation and quick-open widgets independent of window storage."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path
import threading
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, Signal, Slot
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame, QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea, QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .host import size_dialog
from .paths import path_key
from .search import CompositionTracker
from .preferences import PRESETS
from .studio import FeedbackAnimation, brand, icon


IGNORED_DIRECTORIES = {".git", ".hg", ".svn", ".vs", ".vscode", ".idea", "node_modules", "target", "dist", "build", "assets"}
_scan_workers: set["_ScanWorker"] = set()
_scan_shutdown = threading.Event()
_scan_application = None


def _mark_scan_shutdown(*_ignored):
    _scan_shutdown.set()


def _register_scan_shutdown():
    global _scan_application
    application = QApplication.instance()
    if _scan_application is not application:
        _scan_application = application
        _scan_shutdown.clear()
        application.aboutToQuit.connect(_mark_scan_shutdown)
        application.destroyed.connect(_mark_scan_shutdown)


class _ScanLifetime:
    def __init__(self):
        self.closed = threading.Event()

    def close(self, *_ignored):
        self.closed.set()


def _release_scan(worker):
    _scan_workers.discard(worker)
    worker.deleteLater()


class WritingScene(QWidget):
    def __init__(self):
        super().__init__()
        self.colors = ("#d4dac8", "#ad432e", "#f8f4e8")
        self.angle = -9
        self.setMouseTracking(True)
        self.offset = FeedbackAnimation(self, QPointF(), lambda *_: self.update(self.scene_rect()), 135)

    def scene_rect(self):
        size = min(self.width(), self.height(), self.window().height() * .5, 460)
        return QRectF((self.width() - size) / 2, (self.height() - size) / 2, size, size).adjusted(-8, -8, 8, 8).toAlignedRect()

    def mouseMoveEvent(self, event):  # noqa: N802
        if not self.offset.reduced_motion():
            x = event.position().x() / max(1, self.width()) - .5
            y = event.position().y() / max(1, self.height()) - .5
            self.offset.move_to(QPointF(8 * x, 8 * y))

    def leaveEvent(self, event):  # noqa: N802
        self.offset.move_to(QPointF())
        super().leaveEvent(event)

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        size = min(self.width(), self.height(), self.window().height() * .5, 460)
        painter.translate((self.width() - size) / 2, (self.height() - size) / 2)
        if not size:
            painter.end()
            return
        delta = self.offset.value
        painter.scale(size / 100, size / 100)
        painter.setPen(Qt.PenStyle.NoPen)
        back, ink, paper = self.colors
        painter.save()
        painter.translate(62 - delta.x() * 50 / size, 42 - delta.y() * 50 / size)
        painter.rotate(-self.angle * .55)
        painter.setBrush(QColor(back))
        painter.drawRoundedRect(QRectF(-36, -38, 72, 76), 3, 3)
        line_ink = QColor(self.palette().text().color())
        line_ink.setAlpha(55)
        painter.setBrush(line_ink)
        for i, length in enumerate((33, 26, 30, 21, 28)):
            painter.drawRoundedRect(QRectF(-6, -25 + i * 7, length, 1.5), .7, .7)
        painter.restore()
        painter.translate(34.5 + delta.x() * 100 / size, 59.5 + delta.y() * 100 / size)
        painter.rotate(self.angle)
        painter.setBrush(QColor(ink))
        painter.drawRoundedRect(QRectF(-31.5, -37.5, 63, 75), 3, 3)
        font = self.font()
        font.setPixelSize(56)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor(paper))
        painter.drawText(QRectF(-31.5, -37.5, 63, 75), Qt.AlignmentFlag.AlignCenter, "#")
        painter.end()


class WelcomePanel(QWidget):
    new_requested = Signal()
    open_requested = Signal()
    example_requested = Signal()
    open_path = Signal(str)
    remove_recent = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("nativeWelcome")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.outer = layout = QVBoxLayout(self)
        layout.setSpacing(0)
        hero = QHBoxLayout()
        hero.setSpacing(20)
        self.copy = copy = QVBoxLayout()
        copy.setSpacing(24)
        copy.addStretch()
        self.logo = brand(40)
        copy.addWidget(self.logo)
        self.heading = QLabel("开始写作，<br>或继续文稿。")
        self.heading.setAccessibleName("开始写作，或继续文稿。")
        copy.addWidget(self.heading)
        self.action_row = actions = QHBoxLayout()
        actions.setSpacing(12)
        self.action_buttons = []
        for label, symbol, signal in (
            ("新建空白文稿", "new", self.new_requested), ("打开文件", "open", self.open_requested),
        ):
            button = QPushButton(label)
            button.setObjectName("welcomePrimary" if symbol == "new" else "welcomeOpen")
            button.setIconSize(QSize(18, 18))
            button.setMaximumWidth(164 if symbol == "new" else 134)
            button.setFixedHeight(52)
            self.action_buttons.append((button, symbol))
            button.clicked.connect(lambda checked=False, signal=signal: signal.emit())
            actions.addWidget(button, 1)
        actions.setAlignment(Qt.AlignmentFlag.AlignLeft)
        copy.addLayout(actions)
        self.hint = hint = QLabel("也可以把 Markdown 文件拖进窗口打开")
        hint.setObjectName("welcomeHint")
        copy.addWidget(hint)
        copy.addStretch()
        hero.addLayout(copy, 115)
        self.scene = WritingScene()
        hero.addWidget(self.scene, 100)
        layout.addLayout(hero, 1)
        rule = QFrame()
        rule.setObjectName("welcomeRule")
        rule.setFixedHeight(1)
        layout.addWidget(rule)
        layout.addSpacing(12)
        self.bottom = bottom = QHBoxLayout()
        recent = QVBoxLayout()
        self.recent_heading = QLabel("继续写作")
        self.recent_heading.setObjectName("welcomeRecentsTitle")
        recent.addWidget(self.recent_heading)
        self.recents = QListWidget()
        self.recents.setObjectName("welcomeRecents")
        self.recents.setAccessibleName("最近文件")
        self.recents.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.recents.setFlow(QListWidget.Flow.LeftToRight)
        self.recents.setWrapping(True)
        self.recents.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.recents.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.recents.itemClicked.connect(self._open_recent)
        self.recents.itemActivated.connect(self._open_recent)
        self.recents.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.recents.customContextMenuRequested.connect(self._recent_menu)
        recent.addWidget(self.recents)
        bottom.addLayout(recent, 1)
        self.example = example = QPushButton("打开示例文档")
        example.setObjectName("welcomeExample")
        example.clicked.connect(lambda: self.example_requested.emit())
        bottom.addWidget(example, 0, Qt.AlignmentFlag.AlignBottom)
        layout.addLayout(bottom)
        self._recent_items = None
        self.set_recent([])

    def set_appearance(self, p, colors):
        folio = p["appearance"] == "folio" and p["theme"] == "light"
        self.scene.colors = ("#d4dac8", "#ad432e", "#f8f4e8") if folio else (colors.border, colors.accent, colors.paper)
        self.scene.angle = PRESETS[p["appearance"]].cover_angle
        self.scene.update()
        self.heading.setText(f'开始写作，<br>或继续文稿。<span style="color:{colors.accent};font-weight:300">▏</span>')
        for button, symbol in self.action_buttons:
            button.setIcon(icon(symbol, colors.paper if symbol == "new" else colors.text))

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._fit_content()

    def _fit_content(self):
        width, height = self.width(), self.height()
        inset = max(round((width - 1480) / 2), min(88, max(12, round(width * .055))))
        self.outer.setContentsMargins(inset, min(56, round(height * .05)), inset, min(36, round(height * .04)))
        narrow = width < 360
        direction = QHBoxLayout.Direction.TopToBottom if narrow else QHBoxLayout.Direction.LeftToRight
        changing_direction = self.action_row.direction() != direction
        if changing_direction:
            self.action_row.setDirection(direction)
            self.action_row.setSpacing(6 if narrow else 12)
            self.bottom.setDirection(direction)
            for button, _ in self.action_buttons:
                button.setFixedHeight(36 if narrow else 52)
        compact = narrow or height < (550 if self.recents.count() else 380)
        self.copy.setSpacing(10 if compact else 24)
        self.logo.setVisible(not compact)
        self.hint.setVisible(not narrow and height >= 380)
        self.heading.setVisible(not narrow or height >= 280)
        font = self.heading.font()
        font.setPixelSize(max(20, min(108, round(width * .066), round(height * (.09 if compact else .13)))))
        font.setWeight(QFont.Weight.DemiBold)
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 98)
        self.heading.setFont(font)
        self.scene.setVisible(width >= 760)
        available = width - 2 * inset - (0 if narrow else self.example.sizeHint().width()) - 24
        columns = max(1, available // 235)
        row_height = max(44, self.recents.fontMetrics().lineSpacing() * 2 + 12)
        cell = QSize(max(1, min(350, available // columns)), row_height)
        self.recents.setGridSize(cell)
        for index in range(self.recents.count()):
            item = self.recents.item(index)
            if item.sizeHint() != cell:
                item.setSizeHint(cell)
        rows = min(3, max(1, height // 170), (self.recents.count() + columns - 1) // columns)
        self.recents.setFixedHeight(rows * row_height + 2)
        if changing_direction:
            self.outer.activate()

    def set_recent(self, files):
        if self._recent_items == files:
            return
        self._recent_items = list(files) if isinstance(files, (list, tuple)) else []
        self.recents.clear()
        seen = set()
        for entry in files if isinstance(files, (list, tuple)) else ():
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not entry["path"]:
                continue
            path = entry["path"]
            key = path_key(path)
            if key in seen:
                continue
            seen.add(key)
            name = entry.get("name") or ntpath.basename(path)
            directory = ntpath.dirname(path.replace("/", "\\"))
            item = QListWidgetItem(f"{name}\n{directory}")
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, f"打开 {name}，{path}")
            item.setToolTip(path)
            self.recents.addItem(item)
            if self.recents.count() == 5:
                break
        visible = self.recents.count() > 0
        self.recent_heading.setVisible(visible)
        self.recents.setVisible(visible)
        self._fit_content()

    def _open_recent(self, item):
        if item and (path := item.data(Qt.ItemDataRole.UserRole)):
            self.open_path.emit(path)

    def _recent_menu(self, point):
        item = self.recents.itemAt(point)
        if item is None:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        menu.addAction("打开", lambda: self.open_path.emit(path))
        menu.addAction("复制文件路径", lambda: QApplication.clipboard().setText(path))
        menu.addAction("从最近列表移除", lambda: self.remove_recent.emit(path))
        try:
            menu.exec(self.recents.viewport().mapToGlobal(point))
        finally:
            menu.deleteLater()


def scan_workspace(root: str) -> list[dict[str, str]]:
    """Same bounded folder visibility as the existing Rust workspace scanner."""
    path = Path(root)
    if not path.is_absolute() or any(ord(character) < 32 for character in root):
        raise ValueError("工作区必须是有效绝对路径")
    path = path.resolve(strict=True)
    if not path.is_dir():
        raise ValueError("工作区不是目录")
    files: list[dict[str, str]] = []

    def visit(directory: Path, depth: int):
        if depth > 6 or len(files) >= 500:
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name.casefold())
        except OSError:
            if depth == 0:
                raise
            return
        children = []
        for entry in entries:
            if len(files) >= 500:
                break
            try:
                # Windows junctions are reparse points even when is_symlink is false.
                if entry.is_symlink() or getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                    continue
                candidate = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith(".") and entry.name.casefold() not in IGNORED_DIRECTORIES:
                        children.append(candidate)
                elif entry.is_file(follow_symlinks=False) and candidate.suffix.casefold() in {".md", ".markdown"}:
                    files.append({"path": str(candidate), "name": entry.name, "relativePath": candidate.relative_to(path).as_posix()})
            except OSError:
                continue
        for child in children:
            visit(child, depth + 1)

    visit(path, 0)
    return sorted(files, key=lambda item: item["relativePath"].casefold())


class _ScanWorker(QObject):
    result = Signal(int, str, object, object)
    finished = Signal(object)

    def __init__(self, generation: int, root: str, scanner: Callable, lifetime: _ScanLifetime):
        super().__init__()
        self.generation = generation
        self.root = root
        self.scanner = scanner
        self.lifetime = lifetime
        self.shutdown = _scan_shutdown
        # A filesystem read can be blocked inside the OS. Its Python daemon
        # must not make interpreter teardown destroy a running native QThread.
        self._thread = threading.Thread(target=self.run, name="mdplus-workspace", daemon=True)

    def start(self):
        self._thread.start()

    def isRunning(self):  # Kept for the scan registry's diagnostic callers.
        return self._thread.is_alive()

    def run(self):
        files, error = None, None
        try:
            if not self.lifetime.closed.is_set() and not self.shutdown.is_set():
                files = self.scanner(self.root)
                if not isinstance(files, list):
                    raise TypeError("工作区扫描返回了无效结果")
        except Exception as failure:
            files, error = None, str(failure)
        # A completed read still releases its worker after panel destruction.
        # During process teardown it never calls into disappearing Qt state.
        if self.shutdown.is_set():
            return
        try:
            if not self.lifetime.closed.is_set():
                self.result.emit(self.generation, self.root, files, error)
            if not self.shutdown.is_set():
                self.finished.emit(self)
        except RuntimeError:
            pass


class WorkspacePanel(QScrollArea):
    open_path = Signal(str)
    root_changed = Signal(object)
    error_changed = Signal(str)
    files_changed = Signal()
    reveal_requested = Signal(str)

    def __init__(self, scanner: Callable | None = None, parent=None, root: str | None = None, *, current_document: Callable | None = None):
        super().__init__(parent)
        self.scanner = scanner or scan_workspace
        self.current_document = current_document
        self.root = root
        self.files: list[dict] = []
        self.loading = False
        self.error: str | None = None
        self._generation = 0
        self._scan_lifetime = _ScanLifetime()
        self._scan_worker = None
        self._scan_pending = None
        _register_scan_shutdown()
        self.destroyed.connect(self._scan_lifetime.close)
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        self.setObjectName("workspacePanel")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(4, 4, 4, 4)
        actions = QHBoxLayout()
        for title, callback in (("打开文件夹", self.choose_folder), ("刷新", self.refresh_folder), ("关闭", self.close_folder)):
            button = QPushButton(title)
            button.clicked.connect(callback)
            actions.addWidget(button)
        layout.addLayout(actions)
        self.current_folder_button = QPushButton("打开当前文稿所在目录")
        self.current_folder_button.setAccessibleName("打开当前文稿所在目录")
        self.current_folder_button.clicked.connect(self.open_current_folder)
        self.current_folder_button.setVisible(current_document is not None)
        layout.addWidget(self.current_folder_button)
        self.root_label = QLabel(root or "未打开工作区文件夹")
        self.root_label.setWordWrap(True)
        self.root_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.root_label)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("筛选文稿…")
        self.filter.setAccessibleName("筛选工作区文稿")
        from .search import CompositionTracker
        self._filter_composition = CompositionTracker(self.filter)
        self.filter.installEventFilter(self._filter_composition)
        self.filter.textChanged.connect(self._render)
        layout.addWidget(self.filter)
        self.tree = QTreeWidget()
        self.tree.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.tree.setMinimumHeight(44)
        self.tree.setHeaderHidden(True)
        self.tree.setAccessibleName("工作区文稿")
        self.tree.itemActivated.connect(self._activate)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.tree, 1)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.setWidget(content)
        content.setAutoFillBackground(False)
        self.viewport().setAutoFillBackground(False)

    @property
    def activity_version(self):
        return self._generation

    def choose_folder(self):
        root = QFileDialog.getExistingDirectory(self, "打开工作区文件夹", self.root or "")
        if root:
            self.open_folder(root)

    def open_current_folder(self):
        path = self.current_document() if self.current_document else None
        if not path or not Path(path).is_absolute():
            self.notice.setText("请先保存当前文稿，再打开其所在目录。")
            return
        self.open_folder(str(Path(path).parent))

    def open_folder(self, root: str):
        if self._scan_lifetime.closed.is_set():
            return
        self._requested_root = str(root)
        self._generation += 1
        self.loading = True
        self.error = None
        self.notice.setText("正在读取目录…")
        self._scan_pending = (self._generation, str(root))
        self._start_scan()

    def _start_scan(self):
        if self._scan_worker is not None or self._scan_pending is None or self._scan_lifetime.closed.is_set():
            return
        generation, root = self._scan_pending
        self._scan_pending = None
        worker = _ScanWorker(generation, root, self.scanner, self._scan_lifetime)
        self._scan_worker = worker
        _scan_workers.add(worker)
        worker.result.connect(self._complete, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._scan_finished, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(_release_scan, Qt.ConnectionType.QueuedConnection)
        worker.start()

    @Slot(object)
    def _scan_finished(self, worker):
        if self._scan_worker is worker:
            self._scan_worker = None
        self._start_scan()

    @Slot(int, str, object, object)
    def _complete(self, generation, root, files, error):
        if self._scan_lifetime.closed.is_set() or generation != self._generation:
            return
        self.loading = False
        if error is not None:
            self.error = error
            self.notice.setText("读取失败，可刷新重试：" + error)
            self.error_changed.emit(error)
            return
        self.root = root
        self.files = [
            {"path": str(item["path"]), "name": str(item.get("name") or Path(item["path"]).name),
             "relativePath": str(item.get("relativePath") or item.get("relative_path") or item["path"])}
            for item in files if isinstance(item, dict) and isinstance(item.get("path"), str)
        ]
        self.error = None
        self.root_label.setText(root)
        self.root_label.setToolTip(root)
        self.notice.setText(f"{len(self.files)} 篇文稿")
        self._render()
        self.root_changed.emit(root)
        self.error_changed.emit("")
        self.files_changed.emit()

    def refresh_folder(self):
        target = self.root or getattr(self, "_requested_root", None)
        if target:
            self.open_folder(target)

    def close_folder(self):
        self._generation += 1
        self._scan_pending = None
        self.root = None
        self._requested_root = None
        self.files = []
        self.loading = False
        self.error = None
        self.tree.clear()
        self.root_label.setText("未打开工作区文件夹")
        self.notice.clear()
        self.root_changed.emit(None)
        self.error_changed.emit("")
        self.files_changed.emit()

    def shutdown(self):
        self._scan_lifetime.close()
        self._generation += 1
        self._scan_pending = None
        self.loading = False

    def closeEvent(self, event):  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def _render(self, *args):
        self.tree.clear()
        tokens = self.filter.text().casefold().split()
        folders: dict[tuple[str, ...], QTreeWidgetItem] = {}
        for entry in self.files:
            relative = entry["relativePath"].replace("\\", "/")
            if not all(token in f'{entry["name"]} {relative}'.casefold() for token in tokens):
                continue
            parts = relative.split("/")
            parent = self.tree.invisibleRootItem()
            for depth in range(1, len(parts)):
                key = tuple(parts[:depth])
                item = folders.get(key)
                if item is None:
                    item = QTreeWidgetItem([parts[depth - 1]])
                    parent.addChild(item)
                    folders[key] = item
                    item.setExpanded(True)
                parent = item
            item = QTreeWidgetItem([entry["name"]])
            item.setToolTip(0, entry["path"])
            item.setData(0, Qt.ItemDataRole.UserRole, entry["path"])
            parent.addChild(item)

    def _activate(self, item, column=0):
        path = item.data(0, Qt.ItemDataRole.UserRole)
        if path:
            self.open_path.emit(path)

    def _context_menu(self, point):
        item = self.tree.itemAt(point)
        if item is None:
            return
        path = item.data(0, Qt.ItemDataRole.UserRole)
        if not path:
            return
        menu = QMenu(self)
        menu.addAction("打开", lambda: self.open_path.emit(path))
        menu.addAction("复制路径", lambda: QApplication.clipboard().setText(path))
        menu.addAction("在文件管理器中显示", lambda: self.reveal_requested.emit(path))
        try:
            menu.exec(self.tree.viewport().mapToGlobal(point))
        finally:
            menu.deleteLater()


def _get(item, key, default=None):
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def build_quick_open_candidates(tabs, workspace_files, recent_files, query="") -> list[dict]:
    candidates = []
    seen = set()
    for index, tab in enumerate(tabs):
        path = _get(tab, "path")
        if path:
            seen.add(path_key(path))
        tab_id = _get(tab, "id", _get(tab, "tab_id", str(index)))
        candidates.append({
            "key": f"tab:{tab_id}", "tabId": tab_id, "path": str(path) if path else None,
            "title": _get(tab, "title", "未命名"), "subtitle": str(path) if path else "未保存草稿", "badge": "已打开",
        })
    for group, files in (("工作区", workspace_files), ("最近", recent_files)):
        for entry in files:
            path = _get(entry, "path")
            if not path:
                continue
            key = path_key(path)
            if key in seen:
                continue
            seen.add(key)
            candidates.append({
                "key": f"{group}:{key}", "path": str(path), "title": _get(entry, "name", ntpath.basename(str(path))),
                "subtitle": _get(entry, "relativePath", str(path)) if group == "工作区" else str(path), "badge": group,
            })
    tokens = query.strip().casefold().split()
    return [item for item in candidates if all(token in f'{item["title"]} {item["subtitle"]}'.casefold() for token in tokens)]


class QuickOpenDialog(QDialog):
    selected = Signal(object)

    def __init__(self, tabs, workspace_files=(), recent_files=(), parent=None):
        super().__init__(parent)
        self.setWindowTitle("快速切换 / 打开文稿")
        size_dialog(self, 650, 460)
        self.tabs, self.workspace_files, self.recent_files = list(tabs), list(workspace_files), list(recent_files)
        self.chosen: dict | None = None
        self._previous_focus = QApplication.focusWidget()
        layout = QVBoxLayout(self)
        self.query = QLineEdit()
        self.query.setPlaceholderText("搜索已打开、工作区或最近文稿…")
        self.query.setAccessibleName("搜索已打开、工作区或最近文档")
        self._composition = CompositionTracker(self)
        self.query.installEventFilter(self._composition)
        self.query.installEventFilter(self)
        layout.addWidget(self.query)
        self.results = QListWidget()
        self.results.setAccessibleName("文档列表")
        self.results.installEventFilter(self)
        self.results.itemActivated.connect(self._choose)
        self.results.itemClicked.connect(self._choose)
        layout.addWidget(self.results, 1)
        self.empty = QLabel("未找到匹配的文稿")
        layout.addWidget(self.empty)
        self.query.textChanged.connect(self._refresh)
        self._refresh()
        self.query.setFocus()

    def _refresh(self, *args):
        self.results.clear()
        for candidate in build_quick_open_candidates(self.tabs, self.workspace_files, self.recent_files, self.query.text()):
            item = QListWidgetItem(f'{candidate["title"]}    · {candidate["badge"]}\n{candidate["subtitle"]}')
            item.setData(Qt.ItemDataRole.UserRole, candidate)
            item.setToolTip(candidate["subtitle"])
            self.results.addItem(item)
        self.empty.setVisible(self.results.count() == 0)
        if self.results.count():
            self.results.setCurrentRow(0)

    def _choose(self, item=None):
        if self.query.property("mdplus_composing"):
            return
        item = item or self.results.currentItem()
        if item is None:
            return
        self.chosen = item.data(Qt.ItemDataRole.UserRole)
        self.accept()
        self.selected.emit(self.chosen)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.KeyPress and watched is self.query:
            if self.query.property("mdplus_composing"):
                # QLineEdit/input method must consume composing Enter/Escape.
                return event.key() == Qt.Key.Key_Escape
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up) and self.results.count():
                delta = 1 if event.key() == Qt.Key.Key_Down else -1
                self.results.setCurrentRow((self.results.currentRow() + delta) % self.results.count())
                return True
            if event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
                self._choose()
                return True
        return super().eventFilter(watched, event)

    def done(self, result):
        super().done(result)
        if self._previous_focus is not None:
            try:
                self._previous_focus.setFocus()
            except RuntimeError:
                pass
