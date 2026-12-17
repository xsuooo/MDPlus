"""Native prototype shell, with no browser host or production settings access."""

from __future__ import annotations

import argparse
from bisect import bisect_left
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import weakref

from PySide6.QtCore import QIODevice, QSaveFile, QThread, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontDatabase,
    QKeySequence,
    QPainter,
    QImage,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .dialogs import SaveChangesDialog, SaveDecision
from .document import extract_specials
from .editor import RichEditor
from .images import ImageMigration
from .source_editor import SourceEditor
from .media import add_image_resource, decode_image_resources
from .source_outline import SourceOutline
from .rendering import Renderer
from .positions import capture_editor, restore_editor
from .paths import PROTOTYPE_ROOT, REPOSITORY_ROOT, AUDIT_ROOT, FONT_CACHE_ROOT, FROZEN, local_path


STYLE = """
QMainWindow, QWidget#workspace { background: #f5f4ef; color: #24322d; }
QMenuBar, QToolBar { background: #faf9f5; border: none; padding: 5px; }
QToolBar { spacing: 5px; border-bottom: 1px solid #dedfd7; }
QToolButton { padding: 7px 10px; border-radius: 5px; }
QToolButton:hover, QToolButton:checked { background: #e0eae2; color: #245c47; }
QTabWidget::pane { border: 1px solid #dedfd7; background: #fffefa; }
QTabBar::tab { padding: 10px 17px; background: #eeeee8; color: #627168; }
QTabBar::tab:selected { background: #fffefa; color: #285d48; }
QTextEdit, QPlainTextEdit {
  background: #fffefa; color: #28362f; border: none;
  selection-background-color: #c6dfcf; selection-color: #153d2c;
}
QTreeWidget { background: #f5f4ef; border: none; outline: none; padding: 8px; }
QTreeWidget::item { padding: 8px 2px; border-radius: 4px; }
QTreeWidget::item:selected { background: #e0eae2; color: #245c47; }
QLabel#outlineTitle { color: #64776c; padding: 20px 17px 8px; }
QLabel#notice { color: #68776d; padding: 7px 14px; }
QStatusBar { background: #f0f1e9; color: #66756a; }
QLineEdit, QComboBox {
  border: 1px solid #d2d9ce; border-radius: 4px;
  padding: 5px; background: #fffefa; color: #28362f;
}
QPushButton { padding: 6px 11px; }
QSplitter::handle { background: #e4e5dc; width: 1px; }
"""


def configure_fonts(application: QApplication) -> dict[str, str]:
    """Use installed system faces; only headless Qt needs explicit YaHei files."""
    available = set(QFontDatabase.families())
    if not {"Microsoft YaHei", "Microsoft YaHei UI"} & available:
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for name in ("msyh.ttc", "msyhbd.ttc"):
            path = fonts / name
            if path.is_file():
                QFontDatabase.addApplicationFont(str(path))
        available = set(QFontDatabase.families())
    from .fonts import register_fonts
    register_fonts(REPOSITORY_ROOT, FONT_CACHE_ROOT, families=["Cascadia Code"])
    available.update(QFontDatabase.families())
    body = "Microsoft YaHei UI" if "Microsoft YaHei UI" in available else application.font().family()
    code = "Cascadia Code" if "Cascadia Code" in available else "Consolas"
    application.setFont(QFont(body, 10))
    return {"body": body, "code": code}


def configure_platform() -> None:
    """Keep the Windows widget host while avoiding copied CJK font tables.

    Qt's FreeType backend reads the bundled faces without the Windows default
    backend's large retained font allocations. An explicit backend remains an
    override for platform diagnostics; offscreen and other hosts are untouched.
    """
    if os.name != "nt":
        return
    platform = os.environ.get("QT_QPA_PLATFORM") or "windows"
    parts = platform.split(":")
    if parts[0] == "windows" and not any(part.startswith("fontengine=") for part in parts[1:]):
        os.environ["QT_QPA_PLATFORM"] = platform + ":fontengine=freetype"


def atomic_write(path: Path, data: bytes) -> None:
    target = QSaveFile(str(path))
    if not target.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(target.errorString())
    if target.write(data) != len(data):
        target.cancelWriting()
        raise OSError(target.errorString())
    if not target.commit():
        raise OSError(target.errorString())


def demo_document() -> tuple[str, Path]:
    """Return demo source and its existing document path for relative resources."""
    directory = AUDIT_ROOT / "demo"
    directory.mkdir(parents=True, exist_ok=True)
    image = QImage(600, 118, QImage.Format.Format_ARGB32)
    image.fill(QColor("#e9efe4"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#577f69"))
    painter.drawRoundedRect(22, 21, 76, 76, 17, 17)
    painter.setPen(QColor("#fffdf3"))
    painter.setFont(QFont("Cascadia Code", 24, QFont.Weight.Bold))
    painter.drawText(22, 21, 76, 76, Qt.AlignmentFlag.AlignCenter, "M+")
    painter.setPen(QColor("#294b39"))
    painter.setFont(QFont("Microsoft YaHei UI", 17, QFont.Weight.DemiBold))
    painter.drawText(122, 51, "直接编辑，保留表达")
    painter.setFont(QFont("Microsoft YaHei UI", 10))
    painter.drawText(122, 82, "本地图片 · 表格 · 数学公式 · Mermaid")
    painter.end()
    if not image.save(str(directory / "native-note.png"), "PNG"):
        raise OSError("无法生成演示图片")
    source = (PROTOTYPE_ROOT / "fixtures/mixed.md").read_text(encoding="utf-8")
    origin = directory / "mixed.md"
    atomic_write(origin, source.encode("utf-8"))
    return source, origin


def document_render_status(page) -> dict:
    """Check visible image bytes as well as formula and diagram render results."""
    images = page.rich.image_nodes() if page else []
    resources = {item["url"] for item in page.rich.image_resources()} if page else set()
    missing = [item for item in images if item["url"] not in resources]
    errors = page.rich.render_errors() if page else []
    errors.extend(
        {"kind": "image", "source": item["url"], "error": "图片资源尚未加载"}
        for item in missing
    )
    return {
        "special_nodes": len(page.rich.special_nodes()) if page else 0,
        "image_nodes": len(images),
        "loaded_image_nodes": len(images) - len(missing),
        "render_errors": errors,
    }


class DocumentPage(QWidget):
    rich_class = RichEditor
    source_class = SourceEditor
    changed = Signal()
    mode_changed = Signal()
    outline_changed = Signal()

    def __init__(self, source: str, base_dir: Path, renderer, title: str, path: Path | None = None, image_library=None, *, resource_origin: Path | None = None, configure_editors=None, defer_body=False):
        super().__init__()
        self.title = title
        self.path = path
        self.resource_origin = resource_origin
        self.base_dir = Path(local_path(base_dir))
        self.saved_source = source
        self.renderer = renderer
        self._syncing = False
        self._snapshot_key = None
        self._snapshot_text = source
        self._source_imported = source
        self._mode_places = {}
        self._mode_exchange = None
        self.mode_epoch = 0
        self.is_preview = False
        self.opening_body = threading.Event() if defer_body else None
        self.deferred_body = None
        self._opening_future = None
        self._opening_place = None
        self._requested_opening_mode = None
        self.rich = self.rich_class(renderer=renderer)
        self.bind_images(image_library)
        self.rich.setObjectName("nativeRichEditor")
        self.rich.setAccessibleName("正文编辑器")
        self.source = self.source_class()
        self.source.setObjectName("nativeSourceEditor")
        self.source.setAccessibleName("Markdown 源码编辑器")
        self.source.setFont(QFont("Cascadia Code", 11))
        if configure_editors:
            configure_editors(self)
        if defer_body:
            self.rich.base_dir = Path(local_path(Path(base_dir).resolve()))
            self.rich.document().setBaseUrl(QUrl.fromLocalFile(local_path(self.rich.base_dir) + "/"))
        else:
            self.rich.set_markdown(source, base_dir=base_dir)
            self.rich.moveCursor(QTextCursor.MoveOperation.Start)
        self.source.set_markdown(source, reset_history=True)
        source_panel = QWidget()
        source_layout = QVBoxLayout(source_panel)
        source_layout.setContentsMargins(0, 0, 0, 0)
        source_layout.setSpacing(0)
        self.source_banner = QWidget()
        source_header = QHBoxLayout(self.source_banner)
        source_header.setContentsMargins(14, 6, 14, 6)
        self.source_label = QLabel("正文正在排版 · 可直接编辑 Markdown" if defer_body else "")
        source_header.addWidget(self.source_label)
        source_header.addStretch()
        self.return_to_body = QPushButton("返回正文")
        self.return_to_body.setAccessibleName("返回正文编辑")
        self.return_to_body.setToolTip("返回所见即所得编辑（Ctrl+Shift+M / F2）")
        self.return_to_body.clicked.connect(lambda: self.set_source_mode(False))
        source_header.addWidget(self.return_to_body)
        # Only show this banner while a large body is actively laying out in the background.
        self.source_banner.setVisible(defer_body)
        source_layout.addWidget(self.source_banner)
        source_layout.addWidget(self.source, 1)
        self.source_outline = SourceOutline(self)
        self.source_outline.updated.connect(self.outline_changed)
        self._rich_outline_key = None
        self.stack = QStackedWidget()
        self.stack.addWidget(self.rich)
        self.stack.addWidget(source_panel)
        if defer_body:
            self.stack.setCurrentIndex(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)
        self._committed_revisions = {editor: editor.document().revision() for editor in (self.rich, self.source)}
        self.rich.document().contentsChange.connect(self._rich_contents_changed)
        if hasattr(self.rich, "tablesMaterialized"):
            self.rich.tablesMaterialized.connect(self._on_tables_materialized)
        self.rich.textChanged.connect(self._on_change)
        self.source.textChanged.connect(self._on_change)
        from .search import CompositionTracker
        self._composition = CompositionTracker(self)
        self.source.installEventFilter(self._composition)
        self.rich.installEventFilter(self._composition)

    @staticmethod
    def _scan_rich_headings(first, last):
        result = []
        block = first
        while block.isValid():
            level = block.blockFormat().headingLevel()
            if level:
                result.append((block.text(), level, block.position()))
            if block == last:
                break
            block = block.next()
        return result

    def _rich_contents_changed(self, position, removed, added):
        if self._rich_outline_key is None:
            return
        document = self.rich.document()
        if self._syncing or self._rich_outline_key[0] is not document:
            self._rich_outline_key = None
            return
        last_position = min(position + added, document.characterCount() - 1)
        first, last = document.findBlock(position), document.findBlock(last_position)
        if not first.isValid() or not last.isValid():
            self._rich_outline_key = None
            return
        delta = added - removed
        headings = self._rich_headings
        start = bisect_left(headings, first.position(), key=lambda entry: entry[2])
        old_end = last.position() + last.length() - delta
        end = bisect_left(headings, old_end, lo=start, key=lambda entry: entry[2])
        if delta and end < len(headings):
            headings[end:] = [(title, level, offset + delta) for title, level, offset in headings[end:]]
        headings[start:end] = self._scan_rich_headings(first, last)
        self._rich_outline_key = (document, document.revision())

    @property
    def is_source(self) -> bool:
        return self.stack.currentIndex() == 1

    @property
    def mode(self) -> str:
        return "source" if self.is_source else "preview" if self.is_preview else "rich"

    def set_preview_mode(self, enabled: bool) -> None:
        if enabled:
            if self.is_source:
                self.set_source_mode(False)
                if self.is_source:
                    return
            if self.is_preview:
                return
            self.is_preview = True
            self.rich.setReadOnly(True)
            self.mode_changed.emit()
        else:
            if not self.is_preview:
                return
            self.is_preview = False
            self.rich.setReadOnly(False)
            self.rich.setFocus()
            self.mode_changed.emit()

    def set_mode(self, mode: str) -> None:
        if mode == "source":
            self.is_preview = False
            self.rich.setReadOnly(False)
            self.set_source_mode(True)
        elif mode == "preview":
            self.set_preview_mode(True)
        else:
            self.is_preview = False
            self.rich.setReadOnly(False)
            if self.is_source:
                self.set_source_mode(False)
            else:
                self.rich.setFocus()
                self.mode_changed.emit()

    @property
    def active_editor(self):
        return self.source if self.is_source else self.rich

    @property
    def resource_path(self):
        return self.path or self.resource_origin or self.base_dir / self.title

    def bind_images(self, library):
        self._snapshot_key = None
        self.image_library = library
        if library is not None:
            self.rich.set_image_resolvers(
                lambda url: self.image_library.resolve_token(url, str(self.resource_path)),
                lambda token, original: self.image_library.disk_url(token, original),
            )

    def _on_tables_materialized(self):
        self._committed_revisions[self.rich] = self.rich.document().revision()
        self._rich_outline_key = None

    def _on_change(self):
        self._snapshot_key = None
        editor = self.sender()
        if editor in self._committed_revisions:
            self._committed_revisions[editor] = editor.document().revision()
        if not self._syncing:
            if self.is_source:
                if self.opening_body is not None:
                    self._requested_opening_mode = True
                self.source_outline.request_editor(self.source)
            self.changed.emit()

    def markdown(self) -> str:
        editor = self.active_editor
        revision = editor.document().revision()
        if revision != self._committed_revisions[editor]:
            return editor.markdown()
        key = (self.is_source, revision, self.rich._special_draft,
               getattr(self.image_library, "url_revision", 0))
        if self._snapshot_key != key:
            self._snapshot_text = editor.markdown()
            self._snapshot_key = key
        return self._snapshot_text

    def is_dirty(self) -> bool:
        return self.markdown() != self.saved_source

    def set_source_mode(self, enabled: bool) -> None:
        if self.opening_body is not None:
            self._requested_opening_mode = enabled
            return
        if not enabled and self.is_preview:
            self.is_preview = False
            self.rich.setReadOnly(False)
            if not self.is_source:
                self.rich.setFocus()
                self.mode_changed.emit()
                return
        if enabled == self.is_source:
            return
        if enabled and self.is_preview:
            self.is_preview = False
            self.rich.setReadOnly(False)
        QApplication.inputMethod().commit()
        outgoing = capture_editor(self.active_editor)
        self._mode_places[self.is_source] = outgoing
        self.mode_epoch += 1
        self._syncing = True
        try:
            text = self.markdown()
            if enabled:
                if text != self.source.markdown():
                    self.source.set_markdown(text)
                self._source_imported = text
                self.stack.setCurrentIndex(1)
            else:
                if text != self.rich.markdown():
                    self.rich.set_markdown(text, base_dir=self.base_dir, reset_history=False)
                self._source_imported = text
                self.stack.setCurrentIndex(0)
        finally:
            self._syncing = False
        destination = self._mode_places.get(enabled)
        if destination:
            restore_editor(self.active_editor, destination)
        else:
            restore_editor(self.active_editor, outgoing)
        self.active_editor.setFocus()
        if enabled:
            self.source_outline.request_editor(self.source)
        else:
            self.source_outline.cancel()
        self.mode_changed.emit()

    def _using_opening_source(self):
        cursor = self.source.textCursor()
        if self.source.property("mdplus_composing"):
            return True
        if self._requested_opening_mode is not None:
            return self._requested_opening_mode
        return (cursor.hasSelection() or bool(cursor.position()) or self.source.document().isUndoAvailable()
                or bool(self.source.verticalScrollBar().value()) or bool(self.source.horizontalScrollBar().value()))

    def finish_opening_body(self, source, prepared):
        self.opening_body = None
        self.source_label.setText("")
        self.source_banner.hide()
        if prepared is None:
            return
        keep_source = self._using_opening_source()
        rebuild = not keep_source and self.source.markdown() != source
        # Keep focus in its existing tab, search field or dialog.
        focused = self.source.hasFocus() or self.return_to_body.hasFocus()
        select_view = None if keep_source or rebuild else lambda: self.stack.setCurrentIndex(0)
        self._syncing = True
        try:
            self.rich.adopt_opening_body(prepared, select_view=select_view)
            self._rich_outline_key = None
            self._committed_revisions[self.rich] = self.rich.document().revision()
            self.rich.document().contentsChange.connect(self._rich_contents_changed)
        finally:
            self._syncing = False
        if keep_source:
            return
        if rebuild:
            self.set_source_mode(False)
            return
        self._snapshot_key = None
        if self._opening_place:
            restore_editor(self.rich, self._opening_place)
        if focused:
            self.rich.setFocus()
        self.source_outline.cancel()
        self.mode_epoch += 1
        self.mode_changed.emit()

    def capture_place(self) -> dict:
        if self.opening_body is not None and not self._using_opening_source():
            return self._opening_place or {"sourceMode": False}
        return {"sourceMode": self.is_source, **capture_editor(self.active_editor)}

    def restore_place(self, place: dict):
        if not isinstance(place, dict):
            return
        if self.opening_body is not None:
            self._opening_place = place
            if place.get("sourceMode") is True:
                self._requested_opening_mode = True
                restore_editor(self.source, place)
            return
        self.set_source_mode(place.get("sourceMode") is True)
        restore_editor(self.active_editor, place)

    def replace_markdown(self, text: str, base_dir=None, reset_history=False):
        self.deferred_body = None
        if self.opening_body is not None:
            self.opening_body.set()
            self.opening_body = None
            self.source_label.setText("")
            self.source_banner.hide()
        places = {False: capture_editor(self.rich), True: capture_editor(self.source)}
        if reset_history:
            self.mode_epoch += 1
        self._syncing = True
        try:
            if base_dir is not None:
                self.base_dir = Path(local_path(base_dir))
            self.rich.set_markdown(text, base_dir=self.base_dir, reset_history=reset_history)
            self.source.set_markdown(text, reset_history=reset_history)
            self._source_imported = text
        finally:
            self._syncing = False
        for source_mode, place in places.items():
            restore_editor(self.source if source_mode else self.rich, place)
        if self.is_source:
            self.source_outline.request_editor(self.source)

    def install_image_resources(self, resources: dict):
        self.install_decoded_images(decode_image_resources(resources))

    def install_decoded_images(self, images):
        for url, image in images.items():
            names = {url}
            if self.image_library is not None:
                names.add(self.image_library.resolve_token(url, str(self.resource_path)))
            for name in names:
                add_image_resource(self.rich.document(), name, image)
                self.rich._known_image_resources[name] = QImage(image) if isinstance(image, QImage) else image
        if images:
            # addResource updates the pixels, but Qt retains the missing-image
            # line height until layout is invalidated. Do not edit QText formats:
            # image preparation must not create an undo step or dirty the text.
            document = self.rich.document()
            document.markContentsDirty(0, document.characterCount())
            self.rich.viewport().update()

    def adopt_saved_source(self, original: str, migration: ImageMigration, path: Path) -> None:
        self._snapshot_key = None
        self._syncing = True
        try:
            # Rich image tokens and undo records are immutable across saves.
            # The owning library has already adopted the new serialization URLs.
            # The worker computed these offsets against the exact saved input.
            # Newer typing keeps its own references until its next save.
            if self.is_source and migration.edits and self.source.markdown() == original:
                self.source.apply_rewrite(original, migration.edits)
            self.path = path
            self.resource_origin = None
            self.title = path.name
            parent = Path(local_path(path.parent))
            self.base_dir = parent
            self.rich.base_dir = parent
            self.rich.document().setBaseUrl(QUrl.fromLocalFile(local_path(parent) + "/"))
            self.saved_source = migration.markdown
        finally:
            self._syncing = False
        if self.is_source:
            self.source_outline.request_editor(self.source)

    def export_snapshot(self) -> RichEditor:
        """Detached snapshot: exports do not move selection or alter undo history."""
        snapshot = RichEditor(renderer=self.renderer)
        if self.image_library is not None:
            snapshot.set_image_resolvers(
                lambda url: self.image_library.resolve_token(url, str(self.resource_path)),
                lambda token, original: self.image_library.disk_url(token, original),
            )
        snapshot.set_markdown(self.markdown(), base_dir=self.base_dir)
        resources = dict(self.rich._known_image_resources)
        for node in self.rich.image_nodes():
            url = node["url"]
            if url not in resources:
                resources[url] = self.rich._image_resource(url)
        for url, image in resources.items():
            if image is None:
                continue
            names = {url}
            if self.image_library is not None:
                disk_url = self.image_library.disk_url(url, url)
                names.add(self.image_library.resolve_token(disk_url, str(self.resource_path)))
            for name in names:
                add_image_resource(snapshot.document(), name, image)
                snapshot._known_image_resources[name] = QImage(image) if isinstance(image, QImage) else image
        snapshot.document().setDefaultFont(self.rich.document().defaultFont())
        return snapshot

    def headings(self) -> list[tuple[str, int, int]]:
        if self.is_source:
            if not self.source_outline.requested:
                self.source_outline.request_editor(self.source)
            return self.source_outline.headings
        document = self.rich.document()
        key = document, document.revision()
        if key[1] != self._committed_revisions[self.rich]:
            return self._scan_rich_headings(document.begin(), document.lastBlock())
        if self._rich_outline_key != key:
            self._rich_headings = self._scan_rich_headings(document.begin(), document.lastBlock())
            self._rich_outline_key = key
        return list(self._rich_headings)


class RenderWarmup(QThread):
    def __init__(self, renderer, source: str, parent=None):
        super().__init__(parent)
        self.renderer = renderer
        self.source = source
        self.error: str | None = None

    def run(self):
        try:
            _, nodes = extract_specials(self.source)
            self.renderer.render_many([(n.kind, n.source, n.display) for n in nodes.values()])
        except Exception as error:
            self.error = str(error)


class MainWindow(QMainWindow):
    page_class = DocumentPage
    ready = Signal()

    def __init__(self, renderer):
        super().__init__()
        self.renderer = renderer
        self._worker: RenderWarmup | None = None
        self._test_exit = False
        self.setWindowTitle("MDPlus 原生原型")
        self.resize(1160, 850)
        self.setMinimumSize(850, 560)
        self.setStyleSheet(STYLE)
        self.tabs = self.create_tabs()
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self.refresh)
        self.outline = QTreeWidget()
        self.outline.setObjectName("outlineTree")
        self.outline.setHeaderHidden(True)
        self.outline.setAccessibleName("文稿目录")
        self.outline.itemActivated.connect(self.navigate_heading)
        self.outline.itemClicked.connect(self.navigate_heading)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel("文稿目录")
        label.setObjectName("outlineTitle")
        side_layout.addWidget(label)
        side_layout.addWidget(self.outline)
        splitter = QSplitter()
        splitter.addWidget(side)
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([205, 955])
        workspace = QWidget()
        workspace.setObjectName("workspace")
        layout = QVBoxLayout(workspace)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(splitter, 1)
        notice = QLabel("原生原型 · 双击公式或图表可编辑 · 文稿需手动保存副本")
        notice.setObjectName("notice")
        notice.setMaximumHeight(34)
        layout.addWidget(notice)
        self.setCentralWidget(workspace)
        self._rich_actions: list[QAction] = []
        self._build_actions()
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(140)
        self._refresh_timer.timeout.connect(self.refresh)
        self.statusBar().showMessage("正在准备原生文档…")

    def create_tabs(self):
        tabs = QTabWidget()
        tabs.setDocumentMode(True)
        tabs.setTabsClosable(True)
        tabs.setMovable(True)
        return tabs

    def action(self, text, callback, shortcut=None, menu=None, toolbar=None):
        action = QAction(text, self)
        action.triggered.connect(callback)
        if shortcut:
            action.setShortcut(shortcut)
        self.addAction(action)
        if menu is not None:
            menu.addAction(action)
        if toolbar is not None:
            toolbar.addAction(action)
        return action

    def _build_actions(self):
        file_menu = self.menuBar().addMenu("文件")
        edit_menu = self.menuBar().addMenu("编辑")
        insert_menu = self.menuBar().addMenu("插入")
        view_menu = self.menuBar().addMenu("视图")
        help_menu = self.menuBar().addMenu("帮助")
        toolbar = QToolBar("编辑工具", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        self.action("新建", self.new_document, QKeySequence.StandardKey.New, file_menu)
        self.action("打开…", self.open_file, QKeySequence.StandardKey.Open, file_menu, toolbar)
        self.action("保存副本…", self.save_copy, QKeySequence.StandardKey.Save, file_menu, toolbar)
        self.action("导出 HTML…", lambda: self.export("html"), None, file_menu)
        self.action("导出 PDF…", lambda: self.export("pdf"), "Ctrl+Shift+E", file_menu, toolbar)
        self.action("关闭文稿", lambda: self.close_tab(self.tabs.currentIndex()), "Ctrl+W", file_menu)
        self.action("退出", self.close, QKeySequence.StandardKey.Quit, file_menu)
        toolbar.addSeparator()
        for label, method, key in (
            ("撤销", "undo", QKeySequence.StandardKey.Undo),
            ("重做", "redo", QKeySequence.StandardKey.Redo),
            ("剪切", "cut", QKeySequence.StandardKey.Cut),
            ("复制", "copy", QKeySequence.StandardKey.Copy),
            ("粘贴", "paste", QKeySequence.StandardKey.Paste),
            ("全选", "selectAll", QKeySequence.StandardKey.SelectAll),
        ):
            self.action(label, lambda checked=False, m=method: self.edit_action(m), key, edit_menu)
        self.action("查找…", self.find, QKeySequence.StandardKey.Find, edit_menu)
        self.heading = QComboBox()
        self.heading.setAccessibleName("段落样式")
        self.heading.addItems(["正文", "标题 1", "标题 2", "标题 3"])
        self.heading.activated.connect(self.format_heading)
        toolbar.addWidget(self.heading)
        for label, mark, key in (
            ("粗体", "bold", "Ctrl+B"),
            ("斜体", "italic", "Ctrl+I"),
            ("删除线", "strike", None),
            ("代码", "code", None),
        ):
            item = self.action(label, lambda checked=False, m=mark: self.format_mark(m), key, edit_menu, toolbar)
            self._rich_actions.append(item)
        toolbar.addSeparator()
        for label, callback in (
            ("表格", lambda: self.rich_action("insert_table")),
            ("图片…", self.insert_image),
            ("公式…", lambda: self.insert_special("math")),
            ("图表…", lambda: self.insert_special("mermaid")),
        ):
            self._rich_actions.append(self.action(label, callback, None, insert_menu, toolbar))
        toolbar.addSeparator()
        self.source_action = self.action("源码", self.toggle_source, "Ctrl+/", view_menu, toolbar)
        self.source_action.setCheckable(True)
        self.action("放大", lambda: self.zoom(1), QKeySequence.StandardKey.ZoomIn, view_menu)
        self.action("缩小", lambda: self.zoom(-1), QKeySequence.StandardKey.ZoomOut, view_menu)
        self.action("关于此原型", self.about, None, help_menu)

    def page(self) -> DocumentPage | None:
        return self.tabs.currentWidget()

    def add_document(self, source: str, base_dir: Path, title: str, path: Path | None = None, *, image_library=None, resource_origin=None, configure_editors=None, defer_body=False, activate=True) -> DocumentPage:
        page = self.page_class(source, base_dir, self.renderer, title, path, image_library, resource_origin=resource_origin,
                            configure_editors=configure_editors, defer_body=defer_body)
        page.changed.connect(self._refresh_timer.start)
        page.mode_changed.connect(self.refresh)
        page.outline_changed.connect(self._refresh_timer.start)
        index = self.tabs.addTab(page, title)
        if activate:
            self.tabs.setCurrentIndex(index)
            self.refresh()
            page.active_editor.setFocus()
        return page

    def load_initial(self, source: str, base_dir: Path, title: str, path: Path | None, *, resource_origin=None):
        self.menuBar().setEnabled(False)
        for toolbar in self.findChildren(QToolBar):
            toolbar.setEnabled(False)
        self._worker = RenderWarmup(self.renderer, source, self)

        def complete():
            self.menuBar().setEnabled(True)
            for toolbar in self.findChildren(QToolBar):
                toolbar.setEnabled(True)
            self.add_document(source, base_dir, title, path, resource_origin=resource_origin)
            if self._worker.error:
                self.statusBar().showMessage("预渲染失败：" + self._worker.error)
            self._worker.deleteLater()
            self._worker = None
            QTimer.singleShot(150, self, self.ready.emit)

        self._worker.finished.connect(complete)
        self._worker.start()

    def refresh(self, *args):
        page = self.page()
        if page is None:
            self.outline.clear()
            return
        for index in range(self.tabs.count()):
            item = self.tabs.widget(index)
            self.tabs.setTabText(index, item.title + (" •" if item.is_dirty() else ""))
        self.source_action.setChecked(page.is_source)
        self.heading.setEnabled(not page.is_source)
        for action in self._rich_actions:
            action.setEnabled(not page.is_source)
        self.refresh_outline(page)
        self.refresh_status(page)

    def refresh_outline(self, page):
        previous = getattr(self, "_outline_page", None)
        same_page = page is not None and previous is not None and previous() is page
        headings = page.headings() if page else []
        pending = bool(page and page.is_source and page.source_outline.loading)
        self.outline.setEnabled(not pending)
        if same_page and (pending or self._outline_headings == headings):
            return
        if same_page and len(self._outline_headings) == len(headings) and all(
                previous[:2] == current[:2] for previous, current in zip(self._outline_headings, headings)):
            self._outline_headings = headings
            return
        old = self.outline.currentItem() if same_page else None
        selected = self.outline.indexOfTopLevelItem(old) if old else -1
        scroll = self.outline.verticalScrollBar().value() if same_page else 0
        horizontal = self.outline.horizontalScrollBar().value() if same_page else 0
        if old:
            selected = self._heading_index(selected, headings)
        self._outline_page = weakref.ref(page) if page else None
        self._outline_headings = headings
        self.outline.clear()
        items = []
        for title, level, _position in headings:
            items.append(QTreeWidgetItem(["  " * (level - 1) + title]))
        self.outline.addTopLevelItems(items)
        if 0 <= selected < len(items):
            self.outline.setCurrentItem(items[selected])
        if scroll or horizontal:
            self.outline.doItemsLayout()
            self.outline.verticalScrollBar().setValue(scroll)
            self.outline.horizontalScrollBar().setValue(horizontal)

    def _heading_index(self, index, headings):
        if not 0 <= index < len(self._outline_headings):
            return -1
        label = self._outline_headings[index][:2]
        if index < len(headings) and headings[index][:2] == label:
            return index
        matches = (number for number, entry in enumerate(headings) if entry[:2] == label)
        fallback = index if len(headings) == len(self._outline_headings) else -1
        return min(matches, key=lambda number: abs(number - index), default=fallback)

    def refresh_status(self, page):
        count = len(page.active_editor.toPlainText())
        mode = "Markdown 源码" if page.is_source else "所见即所得"
        self.statusBar().showMessage(f"{mode}   ·   {count:,} 字符   ·   Ctrl+/ 切换视图")

    def navigate_heading(self, item, column=0):
        page = self.page()
        if page:
            editor = page.active_editor
            if not page.is_source and hasattr(editor, "materialize_all_tables") and editor.has_lazy_tables():
                editor.materialize_all_tables()
            cursor = editor.textCursor()
            if isinstance(item, int):
                position = item
            else:
                if page.is_source and page.source_outline.loading:
                    return
                headings = page.headings()
                index = self._heading_index(self.outline.indexOfTopLevelItem(item), headings)
                if index < 0:
                    return
                position = headings[index][2]
            cursor.setPosition(position)
            editor.setTextCursor(cursor)
            editor.ensureCursorVisible()
            editor.setFocus()

    def new_document(self):
        self.add_document("", AUDIT_ROOT / "demo", "未命名")

    def open_file(self):
        name, _ = QFileDialog.getOpenFileName(self, "打开 Markdown", "", "Markdown (*.md *.markdown);;全部文件 (*)")
        if not name:
            return
        path = Path(name).resolve()
        for index in range(self.tabs.count()):
            if self.tabs.widget(index).path == path:
                self.tabs.setCurrentIndex(index)
                return
        try:
            source = path.read_bytes().decode("utf-8-sig")
            self.add_document(source, path.parent, path.name, path)
        except (OSError, UnicodeError) as error:
            self.show_error("打开失败", error)

    def write_copy(self, page: DocumentPage, path: Path):
        if page.path and path.resolve() == page.path.resolve():
            raise ValueError("原型只保存副本，请选择与原稿不同的文件名。")
        snapshot = page.export_snapshot()
        try:
            text = snapshot.portable_markdown()
            atomic_write(path, text.encode("utf-8"))
        finally:
            snapshot.deleteLater()
        # The live buffer and its base directory are unchanged by Save Copy.
        page.saved_source = page.markdown()
        self.refresh()

    def save_copy(self, page=None) -> bool:
        page = page if isinstance(page, DocumentPage) else self.page()
        if page is None:
            return False
        QApplication.inputMethod().commit()
        default = page.base_dir / (Path(page.title).stem + ".native-copy.md")
        name, _ = QFileDialog.getSaveFileName(self, "保存 Markdown 副本", str(default), "Markdown (*.md)")
        if not name:
            return False
        try:
            self.write_copy(page, Path(name))
            self.statusBar().showMessage(f"副本已保存：{name}", 7000)
            return True
        except (OSError, ValueError) as error:
            self.show_error("保存失败", error)
            return False

    def export_to(self, page: DocumentPage, kind: str, path: Path):
        snapshot = page.export_snapshot()
        try:
            if kind == "html":
                from .exporting import export_html

                export_html(snapshot, path)
            elif kind == "pdf":
                from .exporting import export_pdf

                export_pdf(snapshot, path)
            else:
                raise ValueError("未知导出格式")
        finally:
            snapshot.deleteLater()

    def export(self, kind: str):
        page = self.page()
        if page is None:
            return
        QApplication.inputMethod().commit()
        default = page.base_dir / (Path(page.title).stem + "." + kind)
        name, _ = QFileDialog.getSaveFileName(self, f"导出 {kind.upper()}", str(default), f"{kind.upper()} (*.{kind})")
        if not name:
            return
        try:
            self.export_to(page, kind, Path(name))
            self.statusBar().showMessage(f"已导出：{name}", 7000)
        except (OSError, ValueError, RuntimeError) as error:
            self.show_error("导出失败", error)

    def confirm_close(self, page: DocumentPage) -> bool:
        QApplication.inputMethod().commit()
        if not page.is_dirty():
            return True
        choice = SaveChangesDialog.ask(
            page.title,
            "当前内容尚未保存。保存会写入副本；不保存将丢弃本次修改。",
            self,
        )
        if choice == SaveDecision.SAVE:
            return self.save_copy(page)
        return choice == SaveDecision.DISCARD

    def close_tab(self, index: int):
        if index < 0:
            return
        page = self.tabs.widget(index)
        if not self.confirm_close(page):
            return
        self.tabs.removeTab(index)
        page.deleteLater()
        if not self.tabs.count():
            self.new_document()

    def closeEvent(self, event):  # noqa: N802
        if self._worker is not None and self._worker.isRunning():
            self.statusBar().showMessage("正在完成公式与图表的首次渲染，请稍候…")
            event.ignore()
            return
        if not self._test_exit:
            for index in range(self.tabs.count()):
                if not self.confirm_close(self.tabs.widget(index)):
                    event.ignore()
                    return
        for index in range(self.tabs.count()):
            self.tabs.widget(index).source_outline.close()
        event.accept()

    def edit_action(self, method: str):
        page = self.page()
        if page:
            getattr(page.active_editor, method)()

    def rich_action(self, method: str, *args):
        page = self.page()
        if page and not page.is_source:
            getattr(page.rich, method)(*args)
            page.rich.setFocus()

    def format_heading(self, level: int):
        self.rich_action("set_heading", level)

    def format_mark(self, mark: str):
        self.rich_action("toggle_mark", mark)

    def toggle_source(self, enabled: bool):
        if self.page():
            self.page().set_source_mode(enabled)

    def zoom(self, delta: int):
        if self.page():
            self.page().active_editor.zoomIn(delta)

    def insert_image(self):
        path, _ = QFileDialog.getOpenFileName(self, "插入图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if path:
            try:
                self.rich_action("insert_image", path)
            except (ValueError, OSError) as error:
                self.show_error("插图失败", error)

    def insert_special(self, kind: str):
        dialog = QDialog(self)
        dialog.setWindowTitle("插入公式" if kind == "math" else "插入 Mermaid")
        dialog.resize(620, 330)
        layout = QVBoxLayout(dialog)
        source = QPlainTextEdit(r"\frac{a}{b} + \sqrt{x}" if kind == "math" else "flowchart LR\n  A[开始] --> B[完成]")
        source.setObjectName("specialSource")
        source.setFont(self.page().source.font() if self.page() else QFont("Cascadia Code", 11))
        layout.addWidget(source)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("插入")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and source.toPlainText().strip():
                self.rich_action("insert_special", kind, source.toPlainText(), True)
        finally:
            dialog.deleteLater()

    def find(self):
        if self.page() is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("查找")
        layout = QHBoxLayout(dialog)
        text = QLineEdit()
        text.setPlaceholderText("查找文字")
        layout.addWidget(text)
        button = QPushButton("下一个")
        layout.addWidget(button)

        def next_match():
            editor = self.page().active_editor
            if not editor.find(text.text()):
                editor.moveCursor(QTextCursor.MoveOperation.Start)
                editor.find(text.text())

        button.clicked.connect(next_match)
        text.returnPressed.connect(next_match)
        dialog.exec()

    def about(self):
        QMessageBox.information(
            self,
            "MDPlus 原生原型",
            "原生窗口与正文编辑已连通。\n\n"
            "可验证中文、表格、本地图片、公式、Mermaid、撤销、源码和独立导出。\n"
            "当前只保存副本；自动保存、恢复、外部变更保护和其余完整功能仍待迁移。\n\n"
            "运行依赖：Qt Widgets / PySide6、MathJax、Merman；无浏览器窗口。",
        )

    def show_error(self, title: str, error: Exception):
        QMessageBox.critical(self, title, str(error))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="MDPlus desktop Markdown editor")
    parser.add_argument("files", nargs="*", type=Path, help="Open Markdown documents")
    parser.add_argument("--file", type=Path, help="Open a Markdown document")
    parser.add_argument("--data-dir", type=Path, help="Use an isolated settings and recovery profile")
    parser.add_argument("--demo", action="store_true", help="Open the mixed-document example")
    parser.add_argument("--new-instance", action="store_true", help="Use an independent window for verification")
    parser.add_argument("--probe-dir", type=Path, help="Write render readiness for the process tree probe")
    parser.add_argument("--exit-after", type=float, default=0, help="Exit N seconds after render readiness")
    parser.add_argument("--smoke", action="store_true", help="Export demo evidence and exit")
    parser.add_argument("--output", type=Path, help="Evidence output for --smoke")
    args = parser.parse_args(argv)
    if args.exit_after < 0:
        parser.error("--exit-after must be nonnegative")
    configure_platform()
    application = QApplication([sys.argv[0]])
    application.setApplicationName("MDPlus")
    application.setOrganizationName("MDPlus")
    fonts = configure_fonts(application)
    from .backend import NativeBackend
    from .application import NativeMainWindow
    from .host import SingleInstance
    evidence_mode = args.smoke or args.probe_dir is not None
    evidence_dir = (args.output or args.probe_dir or AUDIT_ROOT / "smoke").resolve() if evidence_mode else None

    def report_fatal(title: str, error: BaseException | str, parent=None) -> None:
        message = str(error)
        if evidence_dir is not None:
            try:
                evidence_dir.mkdir(parents=True, exist_ok=True)
                (evidence_dir / "error.log").write_text(f"{title}: {message}\n", encoding="utf-8")
            except OSError:
                pass
        if sys.stderr:
            print(f"{title}: {message}", file=sys.stderr, flush=True)
        elif not evidence_mode:
            QMessageBox.critical(parent, title, message)

    data_dir = args.data_dir or (
        (args.output or args.probe_dir or AUDIT_ROOT / "smoke") / "profile"
        if evidence_mode else
        (Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local/share"))) / "MDPlusNative" if FROZEN else AUDIT_ROOT / "profile")
    )
    paths = [str(path.absolute()) for path in ([args.file] if args.file else []) + args.files]
    # Observing a real file must use the same preferences, resources, session
    # and startup work as an ordinary launch. Only the explicit smoke/example
    # paths use the prepared initial-document fixture.
    initial_document = args.smoke or args.demo or args.probe_dir is not None and not paths
    single = SingleInstance("MDPlusNative", data_dir, application)
    if not args.new_instance and not evidence_mode:
        try:
            if not single.start(paths):
                return 0
        except Exception as error:
            report_fatal("MDPlus 无法启动", error)
            return 1
    try:
        backend = NativeBackend(data_dir)
    except Exception as error:
        report_fatal("MDPlus 无法启动", error)
        single.close()
        return 1
    renderer = Renderer()
    window = NativeMainWindow(renderer, backend)
    window._test_exit = bool(evidence_mode or args.exit_after)
    single.open_requested.connect(window.open_paths)
    def shutdown():
        window.stop_previews()
        for page in window.pages():
            page.source_outline.close()
        window.controller.close()
        backend.close()
        renderer.close()
        single.close()
    application.aboutToQuit.connect(shutdown)
    source = None
    resource_origin = None
    try:
        if initial_document:
            if args.file:
                snapshot = backend.call("read_document", path=str(args.file.absolute()))
                path = Path(snapshot["path"])
                source, base_dir, title = snapshot["content"], path.parent, path.name
            else:
                source, resource_origin = demo_document()
                base_dir = resource_origin.parent
                path, title = None, "原生编辑演示"
        else:
            path, base_dir, title = None, AUDIT_ROOT, "MDPlus"
    except Exception as error:
        report_fatal("文稿无法打开", error, parent=window)
        shutdown()
        return 1

    def ready():
        window.controller.remote_tasks.flush()
        page = window.page()
        render_status = document_render_status(page)
        errors = render_status["render_errors"]
        pages = [{
            "path": str(candidate.path) if candidate.path else None,
            "source_sha256": hashlib.sha256(candidate.markdown().encode("utf-8")).hexdigest(),
            "source_unchanged": candidate.markdown() == candidate.saved_source,
            "is_source": candidate.is_source,
            **(render_status if candidate is page else document_render_status(candidate)),
        } for candidate in window.pages()]
        evidence = {
            "ready_at": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
            "platform": application.platformName(),
            "platform_options": os.environ.get("QT_QPA_PLATFORM"),
            "fonts": fonts,
            **render_status,
            "source_unchanged": (page is not None and page.markdown() == source
                                 if source is not None else all(item["source_unchanged"] for item in pages)),
            "source_sha256": hashlib.sha256((source or (page.markdown() if page else "")).encode("utf-8")).hexdigest(),
            "pages": pages,
            "startup_path": "initial_document" if initial_document else "normal",
            "startup_complete": window._startup_complete,
            "preferences": window.preferences,
            "sidebar_visible": window.sidebar.isVisible(),
            "window_size": [window.width(), window.height()],
            "device_pixel_ratio": window.devicePixelRatioF(),
            "effective_fonts": {
                "body_families": page.rich.font().families(),
                "code_families": page.source.font().families(),
                "body_point_size": page.rich.font().pointSizeF(),
                "code_point_size": page.source.font().pointSizeF(),
            } if page else None,
            "renderer": renderer.diagnostics(),
        }
        if args.probe_dir:
            args.probe_dir.mkdir(parents=True, exist_ok=True)
            atomic_write(args.probe_dir / "ready.json", json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8"))
        if sys.stdout:
            print(json.dumps(evidence, ensure_ascii=False), flush=True)
        if args.smoke:
            directory = (args.output or AUDIT_ROOT / "smoke").resolve()
            directory.mkdir(parents=True, exist_ok=True)
            try:
                window.export_to(page, "html", directory / "mixed.html")
                window.export_to(page, "pdf", directory / "mixed.pdf")
                window.grab().save(str(directory / "window.png"))
                atomic_write(directory / "ready.json", json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8"))
                if errors:
                    raise ValueError("混合文稿存在渲染错误")
            except Exception as error:
                report_fatal("Smoke failed", error)
                application.exit(1)
                return
            QTimer.singleShot(0, application.quit)
        elif args.exit_after:
            QTimer.singleShot(round(args.exit_after * 1000), application.quit)

    if evidence_mode or args.exit_after:
        window.ready.connect(ready)
    if source is not None:
        window.show()
        window.load_initial(source, base_dir, title, path, resource_origin=resource_origin)
    else:
        window.startup(paths, reveal_on_ready=not evidence_mode)
        if evidence_mode:
            window.show()
    return application.exec()
