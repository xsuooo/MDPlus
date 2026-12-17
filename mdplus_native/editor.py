"""Native Qt rich editor with source-bearing math and Mermaid objects."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import base64
import html
import json
from pathlib import Path
import re
from typing import Any
import uuid

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QMimeData, QPoint, QRectF, QSignalBlocker, QSizeF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QImageReader,
    QKeySequence,
    QPainter,
    QPen,
    QPyTextObject,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextDocumentFragment,
    QTextFormat,
    QTextImageFormat,
    QTextTable,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
)

from .document import SpecialNode, extract_specials
from . import semantic
from .editing import CodeHighlighter, EditingMixin, WritingTools
from .code_cards import CodeCards
from .writing_keys import WritingKeysMixin
from .image_data import decode_data_image
from .media import EditorImageLayout, MediaMixin, add_image_resource
from .paths import local_path
from .positions import restore_reading_anchor
from .svg import NativeSvgRenderer, clipboard_diagram_image


SPECIAL_OBJECT = int(QTextFormat.ObjectTypes.UserObject) + 7
PROP_KIND = int(QTextFormat.Property.UserProperty) + 701
PROP_SOURCE = PROP_KIND + 1
PROP_DISPLAY = PROP_KIND + 2
PROP_RAW = PROP_KIND + 3
PROP_IMAGE_SERIALIZATION = PROP_KIND + 4
PROP_SOURCE_SNAPSHOT = PROP_KIND + 5
FRAGMENT_MIME = "application/x-mdplus-native-fragment+json"
MAX_CLIPBOARD_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_DECODED_IMAGE_BYTES = 128 * 1024 * 1024


def _node_format(node: SpecialNode, base: QTextCharFormat | None = None) -> QTextCharFormat:
    fmt = QTextCharFormat(base) if base is not None else QTextCharFormat()
    fmt.setObjectType(SPECIAL_OBJECT)
    fmt.setProperty(PROP_KIND, node.kind)
    fmt.setProperty(PROP_SOURCE, node.source)
    fmt.setProperty(PROP_DISPLAY, node.display)
    fmt.setProperty(PROP_RAW, node.markdown())
    fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
    return fmt


def _format_node(fmt: QTextFormat) -> SpecialNode | None:
    if fmt.objectType() != SPECIAL_OBJECT:
        return None
    return SpecialNode(
        str(fmt.property(PROP_KIND) or ""),
        str(fmt.property(PROP_SOURCE) or ""),
        bool(fmt.property(PROP_DISPLAY)),
        str(fmt.property(PROP_RAW) or ""),
    )


def _object_positions(fragment):
    position = fragment.position()
    for char in fragment.text():
        if char == "\ufffc":
            yield position
        position += 2 if ord(char) > 0xFFFF else 1


def special_nodes(document: QTextDocument, *, first=None, end=None) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    block = document.begin() if first is None else first
    while block.isValid() and (end is None or block.position() <= end):
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                node = _format_node(fragment.charFormat())
                if node:
                    # Adjacent identical objects may share one text fragment.
                    for position in _object_positions(fragment):
                        nodes.append(
                            {
                                "kind": node.kind,
                                "source": node.source,
                                "display": node.display,
                                "raw": node.raw,
                                "position": position,
                            }
                        )
            iterator += 1
        block = block.next()
    return nodes


def populate_document(document: QTextDocument, source: str) -> None:
    semantic.populate(document, source, _node_format, _format_node)


@dataclass
class PreparedBody:
    document: QTextDocument
    canonical: str
    tables: dict
    paragraphs: dict | None = None

    @classmethod
    def build(cls, source, tokens, image_names, cancelled, gui_thread):
        # This private, layout-disabled tree has no widget, renderer, or shared
        # image resolver. Transfer its QObject affinity only after the last edit.
        doc = LocalDocument()
        doc.setLayoutEnabled(False)
        doc.setUndoRedoEnabled(False)
        doc._mdplus_image_to_token = image_names.get
        doc._mdplus_image_to_url = lambda token, original: original
        tables, paragraphs = {}, {}
        semantic.populate(doc, source, _node_format, _format_node, tokens=tokens, cancelled=cancelled,
                          initial_tables=tables, initial_paragraphs=paragraphs)
        cache = semantic.TableSerializationCache(doc, tables, paragraphs)
        canonical = semantic.serialize(doc, _format_node, table_cache=cache)
        doc.contentsChange.disconnect(cache.invalidate)
        if not doc.moveToThread(gui_thread):
            raise RuntimeError("无法将正文交给编辑器")
        return cls(doc, canonical, cache.tables, cache.paragraphs)


def _clone_with_tokens(
    document: QTextDocument,
) -> tuple[QTextDocument, dict[str, SpecialNode]]:
    clone = document.clone()
    if getattr(document, "_mdplus_lazy_tables", None):
        from dataclasses import replace as _dc_replace
        clone._mdplus_lazy_tables = {k: _dc_replace(v) for k, v in document._mdplus_lazy_tables.items()}
    # Qt exports these as <pre>. Viewport controls only occupy screen space.
    transaction = QTextCursor(clone)
    transaction.beginEditBlock()
    semantic.enable_export_table_borders(clone)
    for block in semantic.blocks(clone):
        fmt = block.blockFormat()
        if fmt.property(semantic.KIND) == "code":
            semantic.clear_fence_layout(fmt)
            fmt.setNonBreakableLines(True)
            QTextCursor(block).setBlockFormat(fmt)
    replacements: dict[str, SpecialNode] = {}
    for item in reversed(special_nodes(clone)):
        token = "MDPLUSEXPORT" + uuid.uuid4().hex.upper() + "END"
        node = SpecialNode(item["kind"], item["source"], item["display"], item["raw"])
        replacements[token] = node
        cursor = QTextCursor(clone)
        cursor.setPosition(item["position"])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        fmt = QTextCharFormat(cursor.charFormat())
        fmt.setObjectType(QTextFormat.ObjectTypes.NoObject)
        for prop in (PROP_KIND, PROP_SOURCE, PROP_DISPLAY, PROP_RAW):
            fmt.clearProperty(prop)
        cursor.insertText(token, fmt)
    transaction.endEditBlock()
    return clone, replacements


def document_markdown(document: QTextDocument) -> str:
    return semantic.serialize(document, _format_node)


def _replace_special(document: QTextDocument, position: int, node: SpecialNode) -> None:
    """Keep display objects in their own native block when their type changes."""
    cursor = QTextCursor(document)
    cursor.setPosition(position)
    original = QTextBlockFormat(cursor.blockFormat())
    paragraph = QTextBlockFormat(original)
    if original.property(semantic.CODE_ID):
        semantic.clear_fence_layout(paragraph)
    paragraph.setProperty(semantic.KIND, "paragraph")
    paragraph.setHeadingLevel(0)
    paragraph.setNonBreakableLines(False)
    paragraph.clearBackground()
    for prop in (semantic.CODE_ID, semantic.CODE_LANGUAGE, semantic.CODE_FENCE):
        paragraph.clearProperty(prop)
    if node.display and cursor.positionInBlock():
        cursor.insertBlock(paragraph, QTextCharFormat())
        # A display object inside a list item continues that item.
        if cursor.block().textList():
            cursor.block().textList().remove(cursor.block())
            meta = semantic.property_json(paragraph, semantic.LIST, {})
            meta["continuation"] = True
            semantic.set_json(paragraph, semantic.LIST, meta)
    fmt = QTextBlockFormat(paragraph)
    fmt.setProperty(semantic.KIND, "special" if node.display else "paragraph")
    cursor.setBlockFormat(fmt)
    cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
    cursor.insertText("\ufffc", _node_format(node))
    if node.display and not cursor.atBlockEnd():
        cursor.insertBlock(paragraph, QTextCharFormat())
        if cursor.block().textList():
            cursor.block().textList().remove(cursor.block())
            meta = semantic.property_json(paragraph, semantic.LIST, {})
            meta["continuation"] = True
            semantic.set_json(paragraph, semantic.LIST, meta)
            cursor.setBlockFormat(paragraph)


def _image_data_url(image: QImage) -> str:
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise ValueError("无法编码图片")
    return "data:image/png;base64," + base64.b64encode(bytes(data)).decode("ascii")


def _read_image(reader: QImageReader) -> QImage | None:
    size = reader.size()
    if not size.isValid() or size.width() * size.height() * 4 > MAX_DECODED_IMAGE_BYTES:
        return None
    image = reader.read()
    if image.isNull() or image.sizeInBytes() > MAX_DECODED_IMAGE_BYTES:
        return None
    return image


def _portable_images(document: QTextDocument) -> bool:
    """Make a copied fragment independent of either document's base directory."""

    images: list[tuple[int, QTextImageFormat]] = []
    block = document.begin()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.charFormat().isImageFormat():
                for position in _object_positions(fragment):
                    images.append((position, QTextImageFormat(fragment.charFormat().toImageFormat())))
            iterator += 1
        block = block.next()
    changed = False
    for position, fmt in images:
        if fmt.name().startswith("data:"):
            continue
        resource = document.resource(QTextDocument.ResourceType.ImageResource, QUrl(fmt.name()))
        if isinstance(resource, QByteArray):
            resource = QImage.fromData(resource)
        if not isinstance(resource, QImage) or resource.isNull():
            raise ValueError(f"图片不可用：{fmt.name()}")
        fmt.setName(_image_data_url(resource))
        cursor = QTextCursor(document)
        cursor.setPosition(position)
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        cursor.setCharFormat(fmt)
        changed = True
    return changed


class LocalDocument(QTextDocument):
    """Permit local/data images, never fetch document-controlled network URLs."""

    def loadResource(self, resource_type: int, name: QUrl):  # noqa: N802 (Qt override)
        if resource_type != int(QTextDocument.ResourceType.ImageResource):
            return super().loadResource(resource_type, name)
        if name.scheme() == "data":
            try:
                _mime, encoded, _filename = decode_data_image(name.toString())
                data = base64.b64decode(encoded, validate=True)
                buffer = QBuffer()
                buffer.setData(QByteArray(data))
                buffer.open(QIODevice.OpenModeFlag.ReadOnly)
                return _read_image(QImageReader(buffer))
            except ValueError:
                return None
        resolved = self.baseUrl().resolved(name)
        if not resolved.isLocalFile():
            return None
        path = Path(resolved.toLocalFile())
        try:
            if path.stat().st_size > MAX_IMAGE_BYTES:
                return None
            return _read_image(QImageReader(str(path)))
        except OSError:
            return None


@dataclass
class _PaintMedia:
    svg: str
    width: float
    height: float
    error: str | None
    renderer: QSvgRenderer | None
    image: QImage | None = None
    appearance: tuple | None = None


def _media_image_tag(node: SpecialNode, media: _PaintMedia, *, clipboard: bool) -> str:
    if clipboard and node.kind == "mermaid" and media.svg:
        url = _image_data_url(clipboard_diagram_image(media.svg, media.width, media.height))
    elif media.svg:
        data = base64.b64encode(media.svg.encode("utf-8")).decode("ascii")
        url = f"data:image/svg+xml;base64,{data}"
    else:
        url = _image_data_url(media.image)
    return (f'<img src="{url}" alt="{html.escape(node.source, quote=True)}" '
            f'width="{media.width:g}" height="{media.height:g}" />')


class SpecialObjectRenderer(QPyTextObject):
    def __init__(self, parent=None, renderer=None):
        super().__init__(parent)
        self.renderer = renderer
        self.cache: OrderedDict[tuple[str, str, bool], _PaintMedia] = OrderedDict()
        self.appearance = None
        self.preview_epoch = 0
        self.needed = {}
        self.schedule_previews = None
        self.async_previews = False
        self.destroyed.connect(self.cache.clear)
        self._editor = parent if isinstance(parent, QTextEdit) else None
        self._animation_refresh = QTimer(self)
        self._animation_refresh.setSingleShot(True)
        self._animation_refresh.timeout.connect(self.refresh_animations)
        if self._editor is not None:
            self._editor.document().contentsChanged.connect(self.schedule_animation_refresh)
            self._editor.verticalScrollBar().valueChanged.connect(self.schedule_animation_refresh)

    def schedule_animation_refresh(self, *_):
        if any(media.renderer is not None and media.renderer.animated() for media in self.cache.values()):
            self._animation_refresh.start(0)

    @staticmethod
    def _release_media(media):
        if media.renderer is not None:
            media.renderer.setAnimationEnabled(False)
            media.renderer.deleteLater()

    def clear_cache(self):
        self._animation_refresh.stop()
        self.preview_epoch += 1
        self.needed.clear()
        for media in self.cache.values():
            self._release_media(media)
        self.cache.clear()

    def _visible_media(self):
        if not self._editor or not self._editor.isVisible():
            return set()
        first, end = self._editor._blocks_in_band(self._editor.viewport().rect())
        return {(node["kind"], node["source"], node["display"]) for node in special_nodes(
            self._editor.document(), first=first, end=end.position() + end.length() - 1)}

    def refresh_animations(self):
        if not any(media.renderer is not None and media.renderer.animated() for media in self.cache.values()):
            return
        active = self._visible_media()
        for key, media in self.cache.items():
            if media.renderer is not None:
                media.renderer.setAnimationEnabled(key in active)

    def set_appearance(self, appearance):
        if self.appearance != appearance:
            self.async_previews = bool(self.schedule_previews)
            self.appearance = appearance
            self.preview_epoch += 1
            self.needed.clear()
            self._editor.viewport().update()

    def media(self, node: SpecialNode, *, preview=False, visible=False) -> _PaintMedia:
        key = (node.kind, node.source, node.display)
        cached = self.cache.get(key)
        if cached is not None and cached.appearance == self.appearance:
            self.cache.move_to_end(key)
            return cached
        if preview and self.async_previews:
            prepared = self.renderer.cached_preview(key, self.appearance)
            placeholder = cached or _PaintMedia("", 180 if node.display else 45, 24, None, None)
            if prepared is not None and (not visible or (prepared.width, prepared.height) == (placeholder.width, placeholder.height)):
                return self._install(key, prepared)
            if visible and self._editor.isVisible() and len(self.needed) < 48 and key not in self.needed:
                self.needed[key] = placeholder.width, placeholder.height
                self.schedule_previews()
            return placeholder
        try:
            if self.renderer is None:
                raise RuntimeError("渲染器尚未连接")
            result = self.renderer.render(node.kind, node.source, display=node.display)
        except Exception as error:
            result = {"error": str(error)}
        return self._install(key, result)

    def _install(self, key, result):
        try:
            get = result.get if isinstance(result, dict) else lambda key, default=None: getattr(result, key, default)
            svg = get("svg", "")
            if isinstance(svg, bytes):
                svg = svg.decode("utf-8")
            error = get("error")
            png = get("png")
            image = QImage.fromData(png) if png and not error else None
            if image is not None and image.isNull():
                raise ValueError("渲染结果不是有效 PNG")
            svg_renderer = NativeSvgRenderer(svg, self) if svg and not error and image is None else None
            if svg_renderer is not None and not svg_renderer.isValid():
                svg_renderer.deleteLater()
                raise ValueError("渲染结果不是有效 SVG")
            if svg_renderer is not None:
                # Snapshot/PDF handlers remain still; visible editors repaint
                # when the native renderer advances an animation frame.
                active = self._editor is not None and self._editor.isVisible()
                if active and svg_renderer.animated():
                    # intrinsicSize can install a cached asset during Qt's
                    # layout pass. Resolve its viewport position afterwards.
                    active = False
                    self._animation_refresh.start(0)
                svg_renderer.setAnimationEnabled(active)
                if self._editor is not None:
                    svg_renderer.repaintNeeded.connect(self._editor.viewport().update)
            if not error and svg_renderer is None and image is None:
                raise ValueError("渲染器未返回图片")
            size = image.size() if image is not None else (svg_renderer.defaultSize() if svg_renderer else None)
            width = float(get("width", 0) or (size.width() if size else 420))
            height = float(get("height", 0) or (size.height() if size else 56))
            media = _PaintMedia(svg, max(1, width), max(1, height), error, svg_renderer, image)
        except Exception as error:
            media = _PaintMedia("", 460, 58, str(error), None)
        media.appearance = self.appearance
        previous = self.cache.pop(key, None)
        if previous is not None:
            self._release_media(previous)
        self.cache[key] = media
        while len(self.cache) > 1 and (len(self.cache) > 48 or sum(len(item.svg) + (item.image.sizeInBytes() if item.image else 0) for item in self.cache.values()) > 16 * 1024 * 1024):
            _key, evicted = self.cache.popitem(last=False)
            self._release_media(evicted)
        return media

    def finish_previews(self, keys, results):
        resized = set()
        for key, result in zip(keys, results):
            previous_size = self.needed.pop(key, None)
            media = self.cache.get(key)
            if media is None or media.appearance != self.appearance:
                media = self._install(key, result)
            if previous_size != (media.width, media.height):
                resized.add(key)
        if resized:
            doc = self._editor.document()
            top = self._editor.cursorForPosition(self._editor.viewport().rect().topLeft())
            gap = self._editor.cursorRect(top).top()
            for node in special_nodes(doc):
                if (node["kind"], node["source"], node["display"]) in resized:
                    doc.markContentsDirty(node["position"], 1)
            restore_reading_anchor(self._editor, top, gap)
        self._editor.viewport().update()

    def intrinsicSize(self, document, position, fmt):  # noqa: N802
        node = _format_node(fmt)
        if node is None:
            return QSizeF(0, 0)
        media = self.media(node, preview=True)
        width = document.textWidth()
        available = max(120.0, width - 44.0) if width > 0 else 760.0
        max_height = 600.0 if node.kind == "mermaid" else (220.0 if node.display else 60.0)
        scale = min(1.0, available / media.width, max_height / media.height)
        return QSizeF(max(8.0, media.width * scale), max(18.0, media.height * scale) + (12 if node.display else 2))

    def drawObject(self, painter, rect, document, position, fmt):  # noqa: N802
        node = _format_node(fmt)
        if node is None:
            return
        media = self.media(node, preview=True, visible=True)
        painter.save()
        if media.renderer is not None or media.image is not None:
            if media.appearance and self.appearance and media.appearance[0] != self.appearance[0]:
                painter.fillRect(rect, QColor("#f5f5f2" if media.appearance[0] == "light" else "#20252c"))
            draw_rect = QRectF(rect)
            if node.display:
                draw_rect.adjust(0, 6, 0, -6)
            if media.image is not None:
                painter.drawImage(draw_rect, media.image)
            else:
                media.renderer.render(painter, draw_rect)
        elif media.error:
            dark = bool(self.appearance and self.appearance[0] == "dark")
            painter.setPen(QPen(QColor("#e06c75" if dark else "#bc4040"), 1))
            painter.setBrush(QColor("#3a1f22" if dark else "#fff2ee"))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 4, 4)
            painter.setPen(QColor("#f2b6b6" if dark else "#922d2d"))
            label = "Mermaid" if node.kind == "mermaid" else "公式"
            painter.drawText(rect.adjusted(9, 4, -9, -4), Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap, f"{label}：{media.error}\n双击编辑原码")
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            dark = bool(self.appearance and self.appearance[0] == "dark")
            painter.setBrush(QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 14))
            painter.drawRoundedRect(rect.adjusted(2, 4, -2, -4), 4, 4)
        painter.restore()


class RichEditor(WritingKeysMixin, EditingMixin, MediaMixin, QTextEdit):
    linkActivated = Signal(str)
    linkContextRequested = Signal(str, str)
    imageInsertRequested = Signal(object)
    filesDropped = Signal(list, object)
    imagesInserted = Signal(list)
    imagePreviewRequested = Signal(dict)
    mediaSelectionChanged = Signal(list)
    errorOccurred = Signal(str)
    tablesMaterialized = Signal()

    def __init__(self, parent=None, renderer=None):
        super().__init__(parent)
        self._local_document = LocalDocument(self)
        self.setDocument(self._local_document)
        self._table_serialization = semantic.TableSerializationCache(self._local_document)
        self._band_selection = None
        self.cursorPositionChanged.connect(self._clear_stale_band_selection)
        self.object_renderer = SpecialObjectRenderer(self, renderer)
        self.document().documentLayout().registerHandler(SPECIAL_OBJECT, self.object_renderer)
        self._source_snapshots: OrderedDict[tuple[str, str], str] = OrderedDict()
        self.base_dir: Path | None = None
        self.setAcceptRichText(True)
        self.setTabChangesFocus(False)
        self.setPlaceholderText("开始写作…")
        self.document().setDocumentMargin(16)
        self.setFont(QFont("Microsoft YaHei UI", 11))
        self._composing = False
        self._materializing_lazy = False
        self._input_rule_state = None
        self._special_draft = None
        self._pending_code_theme = None
        self.image_importer = None
        self.fragment_importer = None
        self._init_media()
        self.image_layout = EditorImageLayout(self._local_document, self._known_image_resources)
        self.code_highlighter = CodeHighlighter(self.document())
        self.writing_tools = WritingTools(self)
        self.code_cards = CodeCards(self)
        self.verticalScrollBar().valueChanged.connect(self._on_scroll_materialize)
        self.viewport().setMouseTracking(True)
        self._hover_link = ""
        self._press_pos = None
        self.setAcceptDrops(True)

    def has_lazy_tables(self) -> bool:
        return semantic.has_lazy_tables(self.document())

    def _finish_lazy_materialization(self, doc, ranges, new_styled, new_band_lines, *, reset_undo: bool):
        hint = getattr(doc, "_mdplus_highlight_hint", None)
        if hint is not None:
            if len(hint) == 6:
                doc._mdplus_highlight_hint = (doc.revision(), hint[1], hint[2], True, hint[4], hint[5] | new_styled)
            else:
                doc._mdplus_highlight_hint = (doc.revision(), hint[1], hint[2], True, hint[4] | new_styled)
        with QSignalBlocker(self), QSignalBlocker(doc):
            for first_blk, last_blk in ranges:
                self.code_highlighter.rehighlight_range(first_blk, last_blk)
            if reset_undo:
                doc.setUndoRedoEnabled(True)
                doc.setModified(False)
        self._table_serialization.tables.update(new_band_lines)
        self._table_serialization.revision = doc.revision()
        self._table_serialization.block_count = doc.blockCount()
        self.tablesMaterialized.emit()

    def materialize_lazy_band(self, lazy_id: str, *, max_bands: int | None = None) -> bool:
        doc = self.document()
        if self._materializing_lazy or not semantic.has_lazy_tables(doc):
            return False
        if doc.isUndoAvailable() or doc.isRedoAvailable():
            return False
        self._materializing_lazy = True
        layout_was_enabled = doc.isLayoutEnabled()
        try:
            with QSignalBlocker(self), QSignalBlocker(doc):
                if layout_was_enabled:
                    doc.setLayoutEnabled(False)
                doc.setUndoRedoEnabled(False)
                tables, styled, first_blk, last_blk, band_lines = semantic.materialize_lazy_table(
                    doc, lazy_id, max_bands=max_bands,
                )
            if not tables:
                with QSignalBlocker(doc):
                    doc.setUndoRedoEnabled(True)
                    doc.setModified(False)
                return False
            ranges = [(first_blk, last_blk)] if first_blk is not None and last_blk is not None else []
            self._finish_lazy_materialization(doc, ranges, styled, band_lines, reset_undo=True)
            return True
        finally:
            if layout_was_enabled and not doc.isLayoutEnabled():
                doc.setLayoutEnabled(True)
            self._materializing_lazy = False

    def materialize_all_tables(self) -> bool:
        doc = self.document()
        if self._materializing_lazy or not semantic.has_lazy_tables(doc):
            return False
        clean_history = not (doc.isUndoAvailable() or doc.isRedoAvailable())
        self._materializing_lazy = True
        layout_was_enabled = doc.isLayoutEnabled()
        try:
            cursor = self.textCursor()
            anchor, pos = cursor.anchor(), cursor.position()
            scroll_y = self.verticalScrollBar().value()
            with QSignalBlocker(self), QSignalBlocker(doc):
                if layout_was_enabled:
                    doc.setLayoutEnabled(False)
                if clean_history:
                    doc.setUndoRedoEnabled(False)
                tables, styled, ranges, band_lines = semantic.materialize_all_lazy_tables(doc)
            if not tables:
                if clean_history:
                    with QSignalBlocker(doc):
                        doc.setUndoRedoEnabled(True)
                        doc.setModified(False)
                return False
            self._finish_lazy_materialization(doc, ranges, styled, band_lines, reset_undo=clean_history)
            if layout_was_enabled and not doc.isLayoutEnabled():
                doc.setLayoutEnabled(True)
            limit = doc.characterCount() - 1
            restored = QTextCursor(doc)
            restored.setPosition(min(limit, anchor))
            restored.setPosition(min(limit, pos), QTextCursor.MoveMode.KeepAnchor)
            with QSignalBlocker(self):
                self.setTextCursor(restored)
                self.verticalScrollBar().setValue(scroll_y)
            return True
        finally:
            if layout_was_enabled and not doc.isLayoutEnabled():
                doc.setLayoutEnabled(True)
            self._materializing_lazy = False

    def _on_scroll_materialize(self, _value=0):
        doc = self.document()
        if self._materializing_lazy or not semantic.has_lazy_tables(doc):
            return
        if doc.isUndoAvailable() or doc.isRedoAvailable():
            return
        lazy_map = getattr(doc, "_mdplus_lazy_tables", None)
        if not lazy_map:
            return
        layout = doc.documentLayout()
        scroll_bar = self.verticalScrollBar()
        scroll_y = scroll_bar.value()
        vp_h = max(200, self.viewport().height())
        preload_bottom = scroll_y + vp_h * 2
        for lazy_id, payload in list(lazy_map.items()):
            placeholder = semantic._find_placeholder_block(doc, payload)
            if placeholder is None:
                continue
            # Refine row-height estimate from the preceding laid-out band.
            prev_blk = placeholder.previous()
            if prev_blk.isValid():
                prev_table = QTextCursor(prev_blk).currentTable()
                if prev_table is not None and prev_table.rows() > 0:
                    first_r = layout.blockBoundingRect(prev_table.firstCursorPosition().block())
                    last_r = layout.blockBoundingRect(prev_table.lastCursorPosition().block())
                    if last_r.bottom() > first_r.top():
                        measured = (last_r.bottom() - first_r.top() + 21.0) / prev_table.rows()
                        if 16.0 <= measured <= 400.0:
                            payload.est_row_height = measured
            p_top = layout.blockBoundingRect(placeholder).top()
            est_full_height = payload.total_rows * payload.est_row_height
            at_bottom = (
                scroll_bar.maximum() > est_full_height * 0.5
                and scroll_y >= scroll_bar.maximum() - vp_h
            )
            if at_bottom:
                self.materialize_lazy_band(lazy_id, max_bands=None)
                with QSignalBlocker(scroll_bar):
                    scroll_bar.setValue(scroll_bar.maximum())
            elif preload_bottom >= p_top:
                needed_px = preload_bottom - p_top
                needed_rows = max(semantic.TABLE_BAND_SIZE, int(needed_px / max(16.0, payload.est_row_height)) + semantic.TABLE_BAND_SIZE)
                needed_bands = (needed_rows + semantic.TABLE_BAND_SIZE - 1) // semantic.TABLE_BAND_SIZE
                self.materialize_lazy_band(lazy_id, max_bands=needed_bands)
                if scroll_bar.value() != scroll_y:
                    with QSignalBlocker(scroll_bar):
                        scroll_bar.setValue(min(scroll_bar.maximum(), scroll_y))

    def selectAll(self):  # noqa: N802
        self.clear_image_selection()
        if self.has_lazy_tables():
            self.materialize_all_tables()
        super().selectAll()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if self._pending_code_theme is not None:
            self.set_code_theme(*self._pending_code_theme)
        self.object_renderer.refresh_animations()
        if self.object_renderer.needed and self.object_renderer.schedule_previews:
            self.object_renderer.schedule_previews()

    def hideEvent(self, event):  # noqa: N802
        self.object_renderer.refresh_animations()
        self.image_layout.release_previews()
        super().hideEvent(event)

    def set_markdown(self, source: str, base_dir=None, reset_history: bool = True) -> None:
        self._input_rule_state = None
        self.cancel_position_leases()
        self.clear_image_selection()
        if base_dir is not None:
            self.base_dir = Path(local_path(Path(base_dir).resolve()))
            self.document().setBaseUrl(QUrl.fromLocalFile(local_path(self.base_dir) + "/"))
        identity = uuid.uuid4().hex
        if reset_history:
            self._source_snapshots.clear()
            self._known_image_resources.clear()
            self._deleted_image_selection = None
            self.object_renderer.clear_cache()
            populate_document(self.document(), source)
            self._set_source_identity(identity)
            self.document().clearUndoRedoStacks()
            self.document().setModified(False)
            self.setTextCursor(QTextCursor(self.document()))
            self.verticalScrollBar().setValue(self.verticalScrollBar().minimum())
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().minimum())
        else:
            if self.has_lazy_tables():
                self.materialize_all_tables()
            incoming = LocalDocument()
            incoming.setDefaultFont(self.document().defaultFont())
            incoming.setBaseUrl(self.document().baseUrl())
            semantic.copy_image_resolvers(self.document(), incoming)
            semantic.populate(incoming, source, _node_format, _format_node, defer_lazy=False)
            cursor = QTextCursor(self.document())
            cursor.beginEditBlock()
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.insertFragment(QTextDocumentFragment(incoming))
            semantic.merge_metadata(incoming, self.document())
            self._set_source_identity(identity)
            cursor.endEditBlock()
            incoming.deleteLater()
        canonical = semantic.serialize(self.document(), _format_node, table_cache=self._table_serialization)
        key = (identity, canonical)
        # With image aliases, exact source is already preserved by native block
        # metadata; an import may legitimately resolve to a newly adopted path.
        self._source_snapshots[key] = canonical if getattr(self.document(), "_mdplus_image_to_url", None) is not None else source
        self._source_snapshots.move_to_end(key)
        while len(self._source_snapshots) > 1 and (len(self._source_snapshots) > 32 or sum(4 * (len(identity) + len(canonical) + len(original)) for (identity, canonical), original in self._source_snapshots.items()) > 16 * 1024 * 1024):
            self._source_snapshots.popitem(last=False)
        self.viewport().update()

    def adopt_opening_body(self, prepared, *, select_view=None):
        old, document = self.document(), prepared.document
        hint = getattr(document, "_mdplus_highlight_hint", None)
        hint_valid = hint is not None and hint[0] == document.revision()
        document.setParent(self)
        document.setBaseUrl(old.baseUrl())
        document.setDefaultFont(old.defaultFont())
        document.setDocumentMargin(old.documentMargin())
        semantic.copy_image_resolvers(old, document)
        for name, image in self._known_image_resources.items():
            add_image_resource(document, name, image)
        self.code_highlighter.setParent(self)
        self.code_highlighter.setDocument(None)
        self.cancel_position_leases()
        self._local_document = document
        self.setDocument(document)
        self.image_layout = EditorImageLayout(document, self._known_image_resources)
        document.documentLayout().registerHandler(SPECIAL_OBJECT, self.object_renderer)
        document.contentsChanged.connect(self.object_renderer.schedule_animation_refresh)
        identity = uuid.uuid4().hex
        self._set_source_identity(identity)
        if hint_valid:
            document._mdplus_highlight_hint = (document.revision(), *hint[1:])
        self._source_snapshots.clear()
        self._source_snapshots[(identity, prepared.canonical)] = prepared.canonical
        self.code_highlighter.setDocument(document)
        # Qt otherwise queues a full rehighlight after layout is enabled,
        # reshaping the whole table tree once for every highlighted cell.
        self.code_highlighter.rehighlight()
        document.setUndoRedoEnabled(True)
        document.setModified(False)
        # Show the fully installed document at its destination viewport width
        # before the one synchronous full layout. No layout work is deferred.
        self._table_serialization = semantic.TableSerializationCache(document, prepared.tables, prepared.paragraphs)
        try:
            if select_view is not None:
                select_view()
        finally:
            document.setLayoutEnabled(True)
            old.deleteLater()

    def _set_source_identity(self, identity: str) -> None:
        # Frame format changes join the document's native undo transaction.
        # Canonically equal imports can therefore keep distinct original text.
        doc = self.document()
        hint = getattr(doc, "_mdplus_highlight_hint", None)
        hint_valid = hint is not None and hint[0] == doc.revision()
        frame = doc.rootFrame()
        fmt = frame.frameFormat()
        fmt.setTopMargin(58)
        fmt.setBottomMargin(96)
        fmt.setProperty(PROP_SOURCE_SNAPSHOT, identity)
        frame.setFrameFormat(fmt)
        if hint_valid:
            doc._mdplus_highlight_hint = (doc.revision(), *hint[1:])

    def markdown(self) -> str:
        if self._special_draft is not None:
            temporary = self.snapshot_document(freeze_images=False)
            try:
                return document_markdown(temporary)
            finally:
                temporary.deleteLater()
        canonical = semantic.serialize(self.document(), _format_node, table_cache=self._table_serialization)
        identity = str(self.document().rootFrame().frameFormat().property(PROP_SOURCE_SNAPSHOT) or "")
        return self._source_snapshots.get((identity, canonical), canonical)

    def snapshot_document(self, *, include_draft=True, selection=False, freeze_images=True):
        """Return an owned detached document including current dialog drafts."""
        if selection and self.selected_image_positions():
            return self._selected_media_document()
        original = self.document()
        snapshot = LocalDocument()
        snapshot.setDefaultFont(original.defaultFont())
        snapshot.setDefaultStyleSheet(original.defaultStyleSheet())
        snapshot.setBaseUrl(original.baseUrl())
        snapshot.setDocumentMargin(original.documentMargin())
        snapshot.setTextWidth(original.textWidth())
        draft = self._special_draft if include_draft else None
        direct_selection = selection and draft is None
        QTextCursor(snapshot).insertFragment(self.textCursor().selection() if direct_selection else QTextDocumentFragment(original))
        snapshot.rootFrame().setFrameFormat(original.rootFrame().frameFormat())
        if not direct_selection:
            semantic.copy_metadata(original, snapshot)
        semantic.copy_image_resolvers(original, snapshot, freeze=True)
        if freeze_images:
            names = set()
            for block in semantic.blocks(snapshot):
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid() and fragment.charFormat().isImageFormat():
                        names.add(fragment.charFormat().toImageFormat().name())
                    iterator += 1
            for name in names:
                image = self._image_resource(name)
                if image is not None:
                    frozen = image.copy()
                    snapshot.addResource(QTextDocument.ResourceType.ImageResource, QUrl(name), frozen)
                    snapshot.addResource(QTextDocument.ResourceType.ImageResource, snapshot.baseUrl().resolved(QUrl(name)), frozen)
        if direct_selection:
            semantic.discard_metadata(snapshot)
            snapshot.setUndoRedoEnabled(False)
            return snapshot
        # Live cursors map the selected range if an inline draft becomes a block.
        selected = QTextCursor(snapshot)
        selected.setPosition(self.textCursor().anchor())
        selected.setPosition(self.textCursor().position(), QTextCursor.MoveMode.KeepAnchor)
        if draft is not None:
            position, node = draft
            _replace_special(snapshot, position, node)
        if not selection:
            snapshot.setUndoRedoEnabled(False)
            return snapshot
        fragment = LocalDocument()
        fragment.setDefaultFont(snapshot.defaultFont())
        fragment.setDefaultStyleSheet(snapshot.defaultStyleSheet())
        fragment.setBaseUrl(snapshot.baseUrl())
        QTextCursor(fragment).insertFragment(selected.selection())
        semantic.copy_image_resolvers(snapshot, fragment, freeze=True)
        if freeze_images:
            for item in self.image_nodes():
                image = snapshot.resource(QTextDocument.ResourceType.ImageResource, QUrl(item["url"]))
                if isinstance(image, QImage) and not image.isNull():
                    fragment.addResource(QTextDocument.ResourceType.ImageResource, QUrl(item["url"]), image)
        semantic.discard_metadata(fragment)
        fragment.setUndoRedoEnabled(False)
        snapshot.deleteLater()
        return fragment

    def portable_markdown(self) -> str:
        """Embed local images for Save Copy without mutating the live document."""

        document = self.snapshot_document()
        try:
            if not _portable_images(document):
                return self.markdown()
            return document_markdown(document)
        finally:
            document.deleteLater()

    def special_nodes(self) -> list[dict[str, Any]]:
        return special_nodes(self.document())

    def render_errors(self) -> list[dict[str, str]]:
        errors: list[dict[str, str]] = []
        for item in self.special_nodes():
            media = self.object_renderer.media(SpecialNode(item["kind"], item["source"], item["display"], item["raw"]))
            if media.error:
                errors.append({"kind": item["kind"], "source": item["source"], "error": media.error})
        return errors

    def insert_special(self, kind: str, source: str, display: bool = True) -> None:
        self._insert_object(_node_format(SpecialNode(kind, source, display)), display=display)

    def _insert_object(self, object_format: QTextCharFormat, *, display=False) -> None:
        cursor = self.textCursor()
        start = cursor.selectionStart()
        cursor.beginEditBlock()
        try:
            cursor.removeSelectedText()
            fence = cursor.blockFormat().property(semantic.CODE_ID)
            if fence and not cursor.atBlockEnd():
                # Split off the suffix while it still inherits the code language and font.
                cursor.insertBlock()
                cursor.movePosition(QTextCursor.MoveOperation.PreviousCharacter)
            if (display or fence) and cursor.positionInBlock():
                cursor.insertBlock()
            if fence or not object_format.isImageFormat():
                fmt = cursor.blockFormat()
                if fence:
                    semantic.clear_fence_layout(fmt)
                    for prop in (semantic.CODE_ID, semantic.CODE_LANGUAGE, semantic.CODE_FENCE,
                                 QTextFormat.Property.BlockCodeLanguage):
                        fmt.clearProperty(prop)
                fmt.setProperty(semantic.KIND, "special" if display else "paragraph")
                fmt.setNonBreakableLines(False)
                fmt.clearBackground()
                cursor.setBlockFormat(fmt)
                cursor.setCharFormat(QTextCharFormat())
            if object_format.isImageFormat():
                cursor.insertImage(object_format)
            else:
                cursor.insertText("\ufffc", object_format)
                cursor.setCharFormat(QTextCharFormat())
            if display:
                following = cursor.block().next()
                if fence and following.isValid() and following.blockFormat().property(semantic.CODE_ID) == fence:
                    cursor.movePosition(QTextCursor.MoveOperation.NextBlock)
                else:
                    next_format = QTextBlockFormat()
                    next_format.setProperty(semantic.GROUP, cursor.blockFormat().property(semantic.GROUP) or "")
                    cursor.insertBlock(next_format)
            semantic.refresh_fence_edges(self.document(), start, cursor.position())
        finally:
            cursor.endEditBlock()
        self.setTextCursor(cursor)

    def _selection_document(self) -> QTextDocument:
        return self.snapshot_document(selection=True)

    def selection_markdown(self) -> str:
        return document_markdown(self._selection_document())

    def createMimeDataFromSelection(self):  # noqa: N802
        document = self._selection_document()
        try:
            _portable_images(document)
            rendered_html = self._export_document_html(document, clipboard=True)
        except ValueError:
            # Unavailable images or invalid formulas must not prevent copying
            # their source. Explicit export still reports the failure.
            rendered_html = None
        markdown = document_markdown(document)
        mime = QMimeData()
        mime.setText(markdown)
        mime.setHtml(rendered_html if rendered_html is not None else "<pre>" + html.escape(markdown) + "</pre>")
        payload = json.dumps({"version": 1, "markdown": markdown}, ensure_ascii=False).encode("utf-8")
        if len(payload) <= MAX_CLIPBOARD_BYTES:
            mime.setData(FRAGMENT_MIME, QByteArray(payload))
        return mime

    def canInsertFromMimeData(self, source):  # noqa: N802
        return source.hasFormat(FRAGMENT_MIME) or source.hasImage() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):  # noqa: N802
        if self.has_lazy_tables():
            self.materialize_all_tables()
        if not self.isReadOnly():
            self._clear_cross_band_selection(self.textCursor())
        if source.hasFormat(FRAGMENT_MIME):
            data = bytes(source.data(FRAGMENT_MIME))
            if len(data) > MAX_CLIPBOARD_BYTES:
                return
            try:
                payload = json.loads(data)
                if payload.get("version") != 1 or not isinstance(payload.get("markdown"), str):
                    return
            except (ValueError, TypeError, AttributeError):
                return
            lease = self.capture_position(selection=True)
            if self.fragment_importer is not None:
                self.fragment_importer(payload["markdown"], lease)
            else:
                self.insert_markdown(payload["markdown"], position_lease=lease)
            return
        if source.hasImage():
            image = source.imageData()
            if not isinstance(image, QImage):
                image = QImage(image)
            if not image.isNull():
                lease = self.capture_position()
                if self.image_importer is not None:
                    self.image_importer([image], lease)
                else:
                    self.insert_images([image], position_lease=lease)
            return
        cursor = self.textCursor()
        in_code = (self.document().findBlock(cursor.selectionStart()).blockFormat().property(semantic.KIND) == "code"
                   and self.document().findBlock(cursor.selectionEnd()).blockFormat().property(semantic.KIND) == "code")
        if in_code and source.hasText():
            text = source.text().replace("\r\n", "\n").replace("\r", "\n").replace(chr(0x2029), "\n")
            lines = text.split("\n")
            with self._fence_edit(cursor, paragraph_breaks=len(lines) > 1):
                cursor.removeSelectedText()
                code_format = QTextBlockFormat(cursor.blockFormat())
                code_char = QTextCharFormat(cursor.charFormat())
                for index, line in enumerate(lines):
                    if index:
                        cursor.insertBlock(code_format, code_char)
                    cursor.insertText(line, code_char)
                self.setTextCursor(cursor)
            return
        if source.hasHtml():
            value = source.html()
            if len(value.encode("utf-8")) > MAX_CLIPBOARD_BYTES:
                self.errorOccurred.emit("剪贴板内容超过 32 MiB")
                return
            document = LocalDocument()
            document.setBaseUrl(self.document().baseUrl())
            # Keep Qt's default heading weight from merging plain and explicitly bold spans.
            document.setDefaultStyleSheet("h1, h2, h3, h4, h5, h6 { font-weight: normal; }")
            document.setHtml(value)
            semantic.adopt_html(document)
            markdown = document_markdown(document)
            document.deleteLater()
            lease = self.capture_position(selection=True)
            if self.fragment_importer is not None:
                self.fragment_importer(markdown, lease)
            else:
                self.insert_markdown(markdown, position_lease=lease)
            return
        cursor = self.textCursor()
        breaks = any(char in source.text() for char in "\r\n\u2029") if source.hasText() else False
        with self._fence_edit(cursor, paragraph_breaks=breaks):
            super().insertFromMimeData(source)

    def insert_markdown(self, source: str, *, position_lease=None) -> bool:
        if self.has_lazy_tables():
            self.materialize_all_tables()
        lease = position_lease or self.capture_position(selection=True)
        cursor = lease.cursor()
        if cursor is None:
            return False
        document = LocalDocument()
        document.setBaseUrl(self.document().baseUrl())
        semantic.copy_image_resolvers(self.document(), document)
        semantic.populate(document, source, _node_format, _format_node, defer_lazy=False)
        semantic.discard_metadata(document)
        cursor.beginEditBlock()
        start = cursor.selectionStart()
        cursor.insertFragment(QTextDocumentFragment(document))
        semantic.refresh_fence_edges(self.document(), start, cursor.position())
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        lease.release()
        document.deleteLater()
        return True

    def insert_image(self, image_or_path: QImage | str | Path, *, url: str | None = None) -> None:
        if isinstance(image_or_path, QImage):
            image = image_or_path
        else:
            path = Path(image_or_path)
            if path.stat().st_size > MAX_IMAGE_BYTES:
                raise ValueError("图片超过原型的 64 MiB 限制")
            image = _read_image(QImageReader(str(path)))
        if image is None or image.isNull():
            raise ValueError("无法读取图片")
        if image.sizeInBytes() > MAX_DECODED_IMAGE_BYTES:
            raise ValueError("解码图片超过原型的 128 MiB 限制")
        original = str(url) if url is not None else _image_data_url(image)
        url = semantic.image_token(self.document(), original)
        self.document().addResource(QTextDocument.ResourceType.ImageResource, QUrl(url), image)
        self._known_image_resources[url] = image
        fmt = QTextImageFormat()
        fmt.setName(url)
        fmt.setProperty(semantic.IMAGE_SOURCE, original)
        self._insert_object(fmt)

    def set_heading(self, level: int) -> None:
        if self.has_lazy_tables():
            self.materialize_all_tables()
        cursor = self.textCursor()
        level = max(0, min(6, level))
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        if end > start and self.document().findBlock(end).position() == end:
            end -= 1
        paragraphs = QTextCursor(self.document())
        paragraphs.setPosition(start)
        paragraphs.movePosition(QTextCursor.MoveOperation.StartOfBlock)
        paragraphs.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        paragraphs.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        paragraphs.beginEditBlock()
        from .editing import selected_blocks
        for block in selected_blocks(paragraphs):
            target = QTextCursor(block)
            fmt = block.blockFormat()
            if fmt.property(semantic.KIND) == "code":
                semantic.clear_fence_layout(fmt)
                fmt.clearBackground()
            fmt.setHeadingLevel(level)
            semantic.paragraph_spacing(fmt, level)
            fmt.setProperty(semantic.KIND, "paragraph")
            for prop in (semantic.CODE_ID, semantic.CODE_LANGUAGE, semantic.CODE_FENCE,
                         QTextFormat.Property.BlockCodeLanguage, QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
                fmt.clearProperty(prop)
            fmt.setNonBreakableLines(False)
            target.setBlockFormat(fmt)
            changes = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().objectType() == QTextFormat.ObjectTypes.NoObject:
                    current = fragment.charFormat()
                    char = QTextCharFormat()
                    char.setFontWeight(QFont.Weight.Bold if level or current.property(semantic.EXPLICIT_STRONG) else QFont.Weight.Normal)
                    char.setFontPointSize({1: 24, 2: 19, 3: 15, 4: 13, 5: 12, 6: 11}.get(level, self.document().defaultFont().pointSizeF()))
                    if not current.property(semantic.INLINE_CODE):
                        char.setFontFamilies(self.document().defaultFont().families())
                        char.setFontFixedPitch(False)
                    changes.append((fragment.position(), fragment.length(), char))
                iterator += 1
            for position, length, char in changes:
                target.setPosition(position)
                target.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                target.mergeCharFormat(char)
            char = QTextCharFormat()
            char.setFontWeight(QFont.Weight.Bold if level else QFont.Weight.Normal)
            char.setFontPointSize({1: 24, 2: 19, 3: 15, 4: 13, 5: 12, 6: 11}.get(level, self.document().defaultFont().pointSizeF()))
            target.mergeBlockCharFormat(char)
        semantic.refresh_fence_edges(self.document(), start, end)
        paragraphs.endEditBlock()
        self.setTextCursor(cursor)

    def toggle_mark(self, mark: str) -> None:
        if self.has_lazy_tables():
            self.materialize_all_tables()
        current = self.currentCharFormat()
        fmt = QTextCharFormat()
        if mark == "bold":
            active = current.fontWeight() >= QFont.Weight.Bold
            fmt.setFontWeight(QFont.Weight.Normal if active else QFont.Weight.Bold)
            fmt.setProperty(semantic.EXPLICIT_STRONG, not active)
        elif mark == "italic":
            fmt.setFontItalic(not current.fontItalic())
        elif mark == "strike":
            fmt.setFontStrikeOut(not current.fontStrikeOut())
        elif mark == "code":
            active = bool(current.property(semantic.INLINE_CODE) or current.fontFixedPitch())
            fmt.setProperty(semantic.INLINE_CODE, not active)
            fmt.setFontFixedPitch(not active)
            fmt.setFontFamilies(["Consolas"] if not active else ["Microsoft YaHei UI"])
        self.mergeCurrentCharFormat(fmt)

    def insert_table(self, rows: int = 3, columns: int = 3) -> None:
        if rows < 1 or columns < 1 or rows * columns > 10000:
            raise ValueError("表格尺寸无效")
        cursor = self.textCursor()
        cursor.beginEditBlock()
        table = cursor.insertTable(rows, columns, semantic.table_format(cursor.blockFormat().property(semantic.GROUP) or ""))
        semantic.style_table_cells(table)
        for col in range(columns):
            header = table.cellAt(0, col).firstCursorPosition()
            bold = QTextCharFormat()
            bold.setFontWeight(QFont.Weight.Bold)
            header.insertText(f"列 {col + 1}", bold)
        cursor.endEditBlock()
        self.setTextCursor(table.cellAt(min(1, rows - 1), 0).firstCursorPosition())

    def export_html(self, document: QTextDocument | None = None) -> str:
        if document is not None:
            return self._export_document_html(document)
        original = self.snapshot_document()
        try:
            return self._export_document_html(original)
        finally:
            original.deleteLater()

    def _export_document_html(self, original: QTextDocument, *, clipboard=False) -> str:
        clone, nodes = _clone_with_tokens(original)
        try:
            result = clone.toHtml()
        finally:
            clone.deleteLater()
        for token, node in nodes.items():
            media = self.object_renderer.media(node)
            if media.error:
                raise ValueError(f"{node.kind} 渲染失败，导出已停止：{media.error}")
            result = result.replace(token, _media_image_tag(node, media, clipboard=clipboard))

        def embed_image(match: re.Match[str]) -> str:
            source = html.unescape(match.group(1))
            if source.startswith("data:"):
                return match.group(0)
            resource = original.resource(QTextDocument.ResourceType.ImageResource, QUrl(source))
            if isinstance(resource, QImage) and not resource.isNull():
                return f'src="{_image_data_url(resource)}"'
            if isinstance(resource, QByteArray):
                image = QImage.fromData(resource)
                if not image.isNull():
                    return f'src="{_image_data_url(image)}"'
            raise ValueError(f"图片不可用，导出已停止：{source}")

        return re.sub(r'src="([^"]+)"', embed_image, result)

    def _node_at(self, position: int) -> tuple[int, SpecialNode] | None:
        for candidate in (position, position - 1):
            if 0 <= candidate < self.document().characterCount() - 1:
                cursor = QTextCursor(self.document())
                cursor.setPosition(candidate)
                cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
                node = _format_node(cursor.charFormat())
                if node and cursor.selectedText() == "\ufffc":
                    return candidate, node
        return None

    def special_at_point(self, point):
        found = self._node_at(self.cursorForPosition(point).position())
        if found is None:
            return None
        position, node = found
        cursor = QTextCursor(self.document())
        cursor.setPosition(position)
        rectangle = self.cursorRect(cursor)
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        size = self.object_renderer.intrinsicSize(self.document(), position, cursor.charFormat())
        hit = QRectF(rectangle.left(), rectangle.bottom() - size.height() + 1, size.width(), size.height())
        return found if hit.contains(point) else None

    def preview_special(self, position=None):
        found = self._node_at(self.textCursor().position() if position is None else position)
        if found is None:
            return False
        _position, node = found
        media = self.object_renderer.media(node)
        if media.error:
            self.errorOccurred.emit(f"预览失败：{media.error}")
            return False
        image = media.image
        if image is None and media.renderer is not None:
            scale = min(1.0, 4096 / media.width, 4096 / media.height)
            image = QImage(max(1, round(media.width * scale)), max(1, round(media.height * scale)), QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            media.renderer.render(painter)
            painter.end()
        if image is None or image.isNull():
            return False
        self._show_media_viewer(image, "Mermaid" if node.kind == "mermaid" else "数学公式", svg=media.svg)
        return True

    def edit_special(self, position: int) -> bool:
        found = self._node_at(position)
        if found is None:
            return False
        position, node = found
        dialog = QDialog(self)
        dialog.setWindowTitle("编辑 Mermaid" if node.kind == "mermaid" else "编辑公式")
        dialog.resize(640, 360)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("保存会作为一个撤销步骤；取消保留原文。"))
        source = QPlainTextEdit(node.source)
        source.setObjectName("specialSource")
        source.setFont(self.code_font())
        layout.addWidget(source)
        display = QCheckBox("独立公式块")
        display.setChecked(node.display)
        display.setVisible(node.kind == "math")
        layout.addWidget(display)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Reset)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.button(QDialogButtonBox.StandardButton.Reset).setText("清空")
        buttons.button(QDialogButtonBox.StandardButton.Reset).clicked.connect(source.clear)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        def draft_changed():
            draft_source = source.toPlainText()
            draft_display = display.isChecked() if node.kind == "math" else True
            self._special_draft = None if draft_source == node.source and draft_display == node.display else (position, SpecialNode(node.kind, draft_source, draft_display))
            self.textChanged.emit()
        source.textChanged.connect(draft_changed)
        display.toggled.connect(draft_changed)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            had_draft = self._special_draft is not None
            self._special_draft = None
        if accepted:
            self.commit_special(position, source.toPlainText(), display.isChecked() if node.kind == "math" else True)
        elif had_draft:
            self.textChanged.emit()
        dialog.deleteLater()
        return True

    def commit_special(self, position: int, source: str, display: bool | None = None) -> bool:
        found = self._node_at(position)
        if found is None:
            return False
        position, node = found
        display = node.display if display is None else display
        if node.source == source and node.display == display:
            return True
        cursor = QTextCursor(self.document())
        cursor.setPosition(position)
        cursor.beginEditBlock()
        _replace_special(self.document(), position, SpecialNode(node.kind, source, display))
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def set_typography(self, body_families, code_families, scale=1.0):
        font = QFont(self.document().defaultFont())
        font.setFamilies(body_families)
        font.setPointSizeF(12 * scale)
        if self.document().defaultFont() != font:
            self.document().setDefaultFont(font)
        if self.code_highlighter.code_families == list(code_families) and self.code_highlighter.scale == scale:
            return
        self.code_highlighter.code_families = list(code_families)
        self.code_highlighter.scale = scale
        self.code_highlighter.formats.clear()
        doc = self.document()
        batch = doc.isLayoutEnabled()
        if batch:
            doc.setLayoutEnabled(False)
        try:
            with QSignalBlocker(self):
                self.code_highlighter.rehighlight()
        finally:
            if batch:
                doc.setLayoutEnabled(True)
        self.viewport().update()

    def code_font(self):
        return self.code_highlighter.code_font()

    def set_code_theme(self, dark=False, accent=None):
        self._pending_code_theme = None
        # QSyntaxHighlighter reports display-only changes through textChanged.
        # A color change must never schedule autosave or recovery.
        with QSignalBlocker(self):
            if self.code_highlighter.set_theme(dark, accent):
                self.code_highlighter.recolor_view(self)
        self.viewport().update()

    def request_code_theme(self, dark, accent):
        if self.isVisible():
            self.set_code_theme(dark, accent)
        else:
            self._pending_code_theme = (dark, accent)

    def copy(self):
        if self.textCursor().hasSelection() or self.selected_image_positions():
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setMimeData(self.createMimeDataFromSelection())

    def _clear_stale_band_selection(self):
        if getattr(self, "_updating_band_selection", False):
            return
        self._band_selection = None

    def _cross_band_table_selection(self, cursor: QTextCursor):
        """Return (bands, start_pos, end_pos) when cursor spans sibling QTextTables of one banded table."""
        if not cursor.hasSelection():
            return None
        doc = self.document()
        start_pos = cursor.selectionStart()
        end_pos = cursor.selectionEnd()
        tracked = getattr(self, "_band_selection", None)
        if tracked is not None:
            tracked_band, tracked_sel, exact_a, exact_b = tracked
            if tracked_sel == (start_pos, end_pos):
                probe = QTextCursor(doc)
                probe.setPosition(min(doc.characterCount() - 1, max(0, exact_a)))
                tbl = probe.currentTable()
                if tbl is not None and tbl.format().property(semantic.TABLE_BAND) == tracked_band:
                    bands, _ = semantic.table_bands(doc, tbl)
                    if len(bands) >= 2:
                        return bands, min(exact_a, exact_b), max(exact_a, exact_b)
        limit = doc.characterCount() - 1
        start_cur = QTextCursor(doc)
        start_cur.setPosition(start_pos)
        end_cur = QTextCursor(doc)
        end_cur.setPosition(end_pos)
        start_table = start_cur.currentTable()
        end_table = end_cur.currentTable()
        if start_table is None and start_pos + 1 <= limit:
            probe = QTextCursor(doc)
            probe.setPosition(start_pos + 1)
            candidate = probe.currentTable()
            if candidate is not None and candidate.firstPosition() - 1 == start_pos:
                start_table = candidate
        if end_table is None and end_pos - 1 >= 0:
            probe = QTextCursor(doc)
            probe.setPosition(end_pos - 1)
            candidate = probe.currentTable()
            if candidate is not None and candidate.lastPosition() + 1 == end_pos:
                end_table = candidate
        if start_table is not None and end_table is not None and start_table == end_table:
            return None
        start_band = (
            start_table.format().property(semantic.TABLE_BAND)
            if start_table is not None
            else start_cur.block().blockFormat().property(semantic.TABLE_BAND)
        )
        end_band = (
            end_table.format().property(semantic.TABLE_BAND)
            if end_table is not None
            else end_cur.block().blockFormat().property(semantic.TABLE_BAND)
        )
        if not start_band or start_band != end_band:
            return None
        anchor_table = start_table or end_table
        if anchor_table is None:
            return None
        bands, _ = semantic.table_bands(doc, anchor_table)
        if len(bands) < 2:
            return None
        # Allow whole-document or outside-table selections (e.g., Ctrl+A + Delete) to delete the table normally.
        if start_pos < bands[0].firstPosition() - 1 or end_pos > bands[-1].lastPosition() + 1:
            return None
        return bands, start_pos, end_pos

    def _clear_cross_band_selection(self, cursor: QTextCursor, insert_text: str = "") -> bool:
        """Clear only selected cells across a banded table seam without destroying whole QTextTable bands."""
        hit = self._cross_band_table_selection(cursor)
        if hit is None:
            return False
        bands, start_pos, end_pos = hit
        doc = self.document()
        edit = QTextCursor(doc)
        first_caret = None
        edit.beginEditBlock()
        try:
            # Clear cell ranges in reverse document order so earlier positions stay stable.
            ranges = []
            for table in bands:
                if table.lastPosition() < start_pos or table.firstPosition() > end_pos:
                    continue
                for row in range(table.rows()):
                    for col in range(table.columns()):
                        cell = table.cellAt(row, col)
                        c_start = cell.firstPosition()
                        c_end = cell.lastPosition()
                        if c_end < start_pos or c_start > end_pos:
                            continue
                        lo = max(start_pos, c_start)
                        hi = min(end_pos, c_end)
                        if first_caret is None:
                            first_caret = lo
                        if hi > lo:
                            ranges.append((lo, hi))
            for lo, hi in reversed(ranges):
                cell_cur = QTextCursor(doc)
                cell_cur.setPosition(lo)
                cell_cur.setPosition(hi, QTextCursor.MoveMode.KeepAnchor)
                cell_cur.removeSelectedText()
            caret = QTextCursor(doc)
            caret.setPosition(first_caret if first_caret is not None else start_pos)
            if insert_text:
                caret.insertText(insert_text)
        finally:
            edit.endEditBlock()
        self.setTextCursor(caret)
        return True

    def cut(self):
        self.copy()
        if self.isReadOnly():
            return
        if self.has_lazy_tables():
            self.materialize_all_tables()
        if not self.delete_selected_images():
            cursor = self.textCursor()
            if cursor.hasSelection():
                if self._clear_cross_band_selection(cursor):
                    return
                with self._fence_edit(cursor):
                    cursor.removeSelectedText()

    @contextmanager
    def _fence_edit(self, cursor=None, *, paragraph_breaks=False):
        """Keep changed fence boundaries in the text operation's undo step."""
        cursor = cursor if cursor is not None else self.textCursor()
        start = cursor.selectionStart()
        end = QTextCursor(cursor)
        end.setPosition(cursor.selectionEnd())
        joins_blocks = cursor.block() != self.document().findBlock(cursor.selectionStart()) or (
            self.document().findBlock(cursor.selectionStart()) != self.document().findBlock(cursor.selectionEnd()))
        cursor.beginEditBlock()
        try:
            if joins_blocks and not paragraph_breaks:
                # Put layout edits before the native text change so redo keeps
                # the text operation's caret rather than a formatted block end.
                semantic.prepare_fence_removal(self.document(), cursor, start, cursor.selectionEnd())
            yield
        finally:
            if not joins_blocks or paragraph_breaks:
                semantic.refresh_fence_edges(self.document(), start, max(end.position(), self.textCursor().position()))
            cursor.endEditBlock()

    def undo(self):
        super().undo()
        semantic.sync_lazy_tables_after_history(self.document())
        deleted = self._deleted_image_selection
        if deleted:
            if all((image_format := self._image_format_at(position)) is not None and image_format.name() == url
                   for position, url in zip(deleted["positions"], deleted["urls"])):
                self.select_images(deleted["positions"])

    def redo(self):
        super().redo()
        semantic.sync_lazy_tables_after_history(self.document())

    def inputMethodEvent(self, event):  # noqa: N802
        self._composing = bool(event.preeditString())
        has_edit = bool(event.commitString() or event.preeditString() or event.replacementLength())
        if has_edit and not self.isReadOnly() and self.has_lazy_tables():
            self.materialize_all_tables()
        if has_edit and not self.isReadOnly():
            self._clear_cross_band_selection(self.textCursor())
        cursor = self.textCursor()
        structural = has_edit and (
            self.document().findBlock(cursor.selectionStart()) != self.document().findBlock(cursor.selectionEnd())
            or event.replacementLength()
            or any(char in event.commitString() for char in "\r\n\u2029")
        )
        if event.replacementLength():
            limit = self.document().characterCount() - 1
            start = min(limit, max(0, cursor.position() + event.replacementStart()))
            end = min(limit, max(0, start + event.replacementLength()))
            cursor.setPosition(min(start, cursor.selectionStart()))
            cursor.setPosition(max(end, self.textCursor().selectionEnd()), QTextCursor.MoveMode.KeepAnchor)
        breaks = any(char in event.commitString() for char in "\r\n\u2029")
        with self._fence_edit(cursor, paragraph_breaks=breaks) if structural else nullcontext():
            super().inputMethodEvent(event)
        if not self._composing and event.commitString():
            self.apply_input_rule()
        self.writing_tools.schedule()

    def keyPressEvent(self, event):  # noqa: N802
        if not self._composing:
            previous_rule = self._input_rule_state
            self._input_rule_state = None
            if event.key() == Qt.Key.Key_Backspace and event.modifiers() == Qt.KeyboardModifier.NoModifier and previous_rule == (self.document().revision(), self.textCursor().position()):
                self.undo()
                return
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab, Qt.Key.Key_Escape):
                self.writing_tools.update()
            if self.writing_tools.key(event):
                event.accept()
                return
            if event.matches(QKeySequence.StandardKey.Copy):
                self.copy()
                return
            if event.matches(QKeySequence.StandardKey.Cut):
                self.cut()
                return
            if event.matches(QKeySequence.StandardKey.Undo):
                self.undo()
                return
            if event.matches(QKeySequence.StandardKey.Redo):
                self.redo()
                return
            if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.delete_selected_images():
                return
            if event.key() == Qt.Key.Key_Escape:
                if self._finish_marquee(cancel=True):
                    return
                self.clear_image_selection()
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                if event.key() == Qt.Key.Key_K and not self.isReadOnly():
                    self.edit_link()
                    return
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    if self.activate_link():
                        event.accept()
                        return
            if not self.isReadOnly() and self.has_lazy_tables() and event.key() in (
                Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab, Qt.Key.Key_Backtab,
                Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_BracketLeft, Qt.Key.Key_BracketRight,
                Qt.Key.Key_Space,
            ):
                self.materialize_all_tables()
            if self.writing_key(event):
                event.accept()
                return
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not self.isReadOnly():
                    if context := self.code_context():
                        cursor = self.textCursor()
                        cursor.setPosition(context["to"])
                        cursor.insertBlock(QTextBlockFormat(), QTextCharFormat())
                        self.setTextCursor(cursor)
                        return
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and event.modifiers() == Qt.KeyboardModifier.NoModifier:
                if self.apply_input_rule(ending="\n"):
                    return
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not (
                event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
            ):
                if self._cross_table_band(event.key() == Qt.Key.Key_Down, bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)):
                    event.accept()
                    return
        cursor = self.textCursor()
        spans_blocks = self.document().findBlock(cursor.selectionStart()) != self.document().findBlock(cursor.selectionEnd())
        deletes = (event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
                   and (cursor.hasSelection() or cursor.atBlockStart() or cursor.atBlockEnd()))
        text = event.text()
        printable = (bool(text) and (text[0].isprintable() or text[0] == "\t") and not event.modifiers() &
                     (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier))
        if (
            self._selected_images
            and not self._composing
            and (
                printable
                or event.key() in (
                    Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down,
                    Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                    Qt.Key.Key_Return, Qt.Key.Key_Enter,
                )
            )
        ):
            self.clear_image_selection()
        if not self.isReadOnly() and self.has_lazy_tables() and (
            printable or event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace, Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            self.materialize_all_tables()
            cursor = self.textCursor()
            spans_blocks = self.document().findBlock(cursor.selectionStart()) != self.document().findBlock(cursor.selectionEnd())
            deletes = (event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
                       and (cursor.hasSelection() or cursor.atBlockStart() or cursor.atBlockEnd()))
        if not self.isReadOnly() and (deletes or printable or event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            if self._clear_cross_band_selection(cursor, insert_text=text if printable else ""):
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    self.textCursor().insertText("\n")
                if not self._composing and printable:
                    self.apply_input_rule()
                return
        structural = ((spans_blocks and printable) or deletes
                      or event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter))
        breaks = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        with self._fence_edit(cursor, paragraph_breaks=breaks) if structural and not self.isReadOnly() else nullcontext():
            super().keyPressEvent(event)
        if not self._composing and printable:
            self.apply_input_rule()

    def _cross_table_band(self, downward: bool, keep_anchor: bool) -> bool:
        """Keep Up/Down navigation seamless across internal banded table seams."""
        cursor = self.textCursor()
        table = cursor.currentTable()
        if table is None or not table.format().property(semantic.TABLE_BAND):
            return False
        cell = table.cellAt(cursor)
        if not cell.isValid():
            return False
        if downward and cell.row() < table.rows() - 1:
            return False
        if not downward and cell.row() > 0:
            return False
        block = cursor.block()
        if downward and block != cell.lastCursorPosition().block():
            return False
        if not downward and block != cell.firstCursorPosition().block():
            return False
        layout = block.layout()
        if layout is not None and layout.lineCount() > 1:
            line = layout.lineForTextPosition(cursor.positionInBlock())
            if line.isValid():
                if downward and line.lineNumber() < layout.lineCount() - 1:
                    return False
                if not downward and line.lineNumber() > 0:
                    return False
        bands, band_index = semantic.table_bands(self.document(), table)
        target_index = band_index + (1 if downward else -1)
        if target_index == len(bands) and downward:
            after_band = self.document().findBlock(bands[-1].lastPosition() + 1)
            lazy_id = after_band.blockFormat().property(semantic.TABLE_LAZY_PLACEHOLDER) if after_band.isValid() else None
            if lazy_id:
                materialized = self.materialize_lazy_band(lazy_id, max_bands=2)
                if not materialized:
                    materialized = self.materialize_all_tables()
                if materialized:
                    bands, band_index = semantic.table_bands(self.document(), table)
                    target_index = band_index + 1
        if not (0 <= target_index < len(bands)):
            return False
        target_band = bands[target_index]
        target_row = 0 if downward else target_band.rows() - 1
        target_col = min(cell.column(), target_band.columns() - 1)
        dest_pos = target_band.cellAt(target_row, target_col).firstCursorPosition().position()
        mode = QTextCursor.MoveMode.KeepAnchor if keep_anchor else QTextCursor.MoveMode.MoveAnchor
        band_id = table.format().property(semantic.TABLE_BAND)
        exact_anchor = (
            self._band_selection[2]
            if (keep_anchor and self._band_selection and self._band_selection[0] == band_id)
            else cursor.anchor()
        )
        cursor.setPosition(dest_pos, mode)
        self._updating_band_selection = True
        try:
            self.setTextCursor(cursor)
            if keep_anchor and cursor.hasSelection():
                self._band_selection = (band_id, (cursor.selectionStart(), cursor.selectionEnd()), exact_anchor, dest_pos)
            else:
                self._band_selection = None
        finally:
            self._updating_band_selection = False
        self.ensureCursorVisible()
        return True

    def paintEvent(self, event):  # noqa: N802
        if self.code_highlighter.palette_changed:
            self.code_highlighter.recolor_view(self)
        if (self.code_highlighter.has_fences or self.code_highlighter.has_heading_rules
                or getattr(self.code_highlighter, "has_quotes", False)):
            self._paint_block_decorations(event)
        super().paintEvent(event)
        if self.document().rootFrame().childFrames():
            self._paint_table_grids(event)
        if self.code_cards.gutters:
            painter = QPainter(self.viewport())
            self.code_cards.clip_overflow(painter)
            painter.end()
        self._paint_media_selection()

    def _paint_table_grids(self, event):
        """Draw crisp 1px inner grid lines only for the rows currently in the viewport."""
        clip = self.viewport().rect().intersected(event.rect())
        if clip.isEmpty():
            return
        frames = self.document().rootFrame().childFrames()
        if not frames:
            return
        layout = self.document().documentLayout()
        scroll_x = self.horizontalScrollBar().value()
        scroll_y = self.verticalScrollBar().value()
        view_top = scroll_y + clip.top()
        view_bottom = scroll_y + clip.bottom()
        painter = None
        try:
            for frame_idx, frame in enumerate(frames):
                if not isinstance(frame, QTextTable) or frame.rows() <= 0 or frame.columns() <= 0:
                    continue
                first_block = frame.firstCursorPosition().block()
                if first_block.layout().lineCount() == 0:
                    # Qt already laid out everything up to the viewport during super().paintEvent.
                    # Never force layout of off-screen tables below the viewport.
                    break
                rows, cols = frame.rows(), frame.columns()
                first_cell = frame.cellAt(0, 0)
                first_cf = first_cell.format().toTableCellFormat()
                first_rect = layout.blockBoundingRect(first_block)
                # Avoid layout.frameBoundingRect(), which forces full-document layout in Qt.
                approx_top = first_rect.top() - first_cf.topPadding()
                if approx_top > view_bottom + 200:
                    break
                last_block = frame.lastCursorPosition().block()
                if last_block.layout().lineCount() == 0:
                    continue
                last_cell = frame.cellAt(rows - 1, cols - 1)
                last_cf = last_cell.format().toTableCellFormat()
                last_rect = layout.blockBoundingRect(last_block)
                approx_bottom = last_rect.bottom() + last_cf.bottomPadding()
                if approx_bottom < view_top - 200:
                    continue

                def row_y(r):
                    return layout.blockBoundingRect(frame.cellAt(r, 0).firstCursorPosition().block()).top()

                # Binary search first and last visible rows without hitTest().
                lo, hi = 0, rows - 1
                while lo < hi:
                    mid = (lo + hi) // 2
                    if row_y(mid) < view_top:
                        lo = mid + 1
                    else:
                        hi = mid
                r_start = max(0, lo - 1)
                lo, hi = r_start, rows - 1
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if row_y(mid) <= view_bottom:
                        lo = mid
                    else:
                        hi = mid - 1
                r_end = min(rows - 1, lo + 1)

                def row_top_edge(r):
                    best = None
                    for c in range(cols):
                        cell = frame.cellAt(r, c)
                        if not cell.isValid():
                            continue
                        cf = cell.format().toTableCellFormat()
                        y_val = layout.blockBoundingRect(cell.firstCursorPosition().block()).top() - cf.topPadding()
                        if best is None or y_val < best:
                            best = y_val
                    return best

                def row_bottom_edge(r):
                    best = None
                    for c in range(cols):
                        cell = frame.cellAt(r, c)
                        if not cell.isValid():
                            continue
                        cf = cell.format().toTableCellFormat()
                        y_val = layout.blockBoundingRect(cell.lastCursorPosition().block()).bottom() + cf.bottomPadding()
                        if best is None or y_val > best:
                            best = y_val
                    return best

                table_top_doc = row_top_edge(0)
                table_bottom_doc = row_bottom_edge(rows - 1)
                if table_top_doc is None or table_bottom_doc is None:
                    continue
                if table_bottom_doc < view_top or table_top_doc > view_bottom:
                    continue
                left_cell = frame.cellAt(r_start, 0)
                right_cell = frame.cellAt(r_start, cols - 1)
                t_left = round(layout.blockBoundingRect(left_cell.firstCursorPosition().block()).left()
                               - left_cell.format().toTableCellFormat().leftPadding() - scroll_x)
                t_right = round(layout.blockBoundingRect(right_cell.firstCursorPosition().block()).right()
                                + right_cell.format().toTableCellFormat().rightPadding() - scroll_x)
                t_top = max(float(clip.top()), table_top_doc - scroll_y)
                t_bottom = min(float(clip.bottom()), table_bottom_doc - scroll_y)
                if t_bottom <= t_top or t_right <= t_left:
                    continue
                if painter is None:
                    painter = QPainter(self.viewport())
                    painter.setClipRect(clip)
                    grid_color = QColor(self.palette().color(self.palette().ColorRole.Mid))
                    painter.setPen(QPen(grid_color, 1))

                # Column dividers across the visible vertical span of the table.
                for col in range(1, cols):
                    cell = frame.cellAt(r_start, col)
                    if not cell.isValid():
                        continue
                    cf = cell.format().toTableCellFormat()
                    b_rect = layout.blockBoundingRect(cell.firstCursorPosition().block())
                    x = round(b_rect.left() - cf.leftPadding() - scroll_x)
                    if t_left < x < t_right:
                        painter.drawLine(x, round(t_top), x, round(t_bottom))
                # Row dividers only between visible rows.
                for row in range(r_start + 1, r_end + 1):
                    edge = row_top_edge(row)
                    if edge is not None:
                        y = round(edge - scroll_y)
                        if clip.top() - 1 <= y <= clip.bottom() + 1:
                            painter.drawLine(t_left, y, t_right, y)
                # Banded tables suppress Qt's per-band frame border so seams stay
                # 0px; paint crisp 1px outer borders and the single seam divider.
                band_id = frame.format().property(semantic.TABLE_BAND)
                if band_id:
                    next_same = (frame_idx + 1 < len(frames) and isinstance(frames[frame_idx + 1], QTextTable)
                                 and frames[frame_idx + 1].format().property(semantic.TABLE_BAND) == band_id)
                    if not next_same:
                        after_blk = self.document().findBlock(frame.lastPosition() + 1)
                        if after_blk.isValid() and after_blk.blockFormat().property(semantic.TABLE_LAZY_PLACEHOLDER):
                            next_same = True
                    painter.drawLine(t_left, round(t_top), t_left, round(t_bottom))
                    painter.drawLine(t_right, round(t_top), t_right, round(t_bottom))
                    top_y = round(table_top_doc - scroll_y)
                    if clip.top() - 1 <= top_y <= clip.bottom() + 1:
                        painter.drawLine(t_left, top_y, t_right, top_y)
                    if not next_same:
                        bottom_y = round(table_bottom_doc - scroll_y)
                        if clip.top() - 1 <= bottom_y <= clip.bottom() + 1:
                            painter.drawLine(t_left, bottom_y, t_right, bottom_y)
        finally:
            if painter is not None:
                painter.end()

    def _blocks_in_band(self, bounds):
        """Hit text inside the reading column, since the margins can span an entire table."""
        doc = self.document()
        if doc.lastBlock().layout().lineCount() == 0:
            # While Qt is still lazily laying out off-screen bands, walk only
            # already-laid-out blocks/tables so paint never forces full layout.
            layout = doc.documentLayout()
            scroll_y = self.verticalScrollBar().value()
            view_top = scroll_y + bounds.top()
            view_bottom = scroll_y + bounds.bottom()
            first = None
            last = doc.begin()
            block = doc.begin()
            while block.isValid() and block.layout().lineCount() > 0:
                rect = layout.blockBoundingRect(block)
                if rect.bottom() >= view_top and first is None:
                    first = block
                if rect.top() <= view_bottom:
                    last = block
                elif first is not None:
                    break
                block = block.next()
            if first is None:
                first = doc.begin()
            for candidate, is_first in ((first, True), (last, False)):
                table = QTextCursor(candidate).currentTable()
                if table is not None:
                    cell = table.cellAt(candidate.position())
                    if cell.isValid():
                        if is_first:
                            first = table.cellAt(cell.row(), 0).firstCursorPosition().block()
                        else:
                            row = cell.row() + cell.rowSpan() - 1
                            last = table.cellAt(row, table.columns() - 1).lastCursorPosition().block()
            return first, last

        middle = self.viewport().rect().center().x()

        def boundary(height, first):
            cursor = self.cursorForPosition(QPoint(middle, height))
            block = cursor.block()
            if block.blockFormat().property(semantic.TABLE_BAND_SEAM):
                neighbor = block.next() if first else block.previous()
                if neighbor.isValid():
                    cursor = QTextCursor(neighbor)
            table = cursor.currentTable()
            if table is not None:
                cell = table.cellAt(cursor)
                if cell.isValid():
                    if first:
                        return table.cellAt(cell.row(), 0).firstCursorPosition().block()
                    row = cell.row() + cell.rowSpan() - 1
                    return table.cellAt(row, table.columns() - 1).lastCursorPosition().block()
            return cursor.block()

        return boundary(bounds.top(), True), boundary(bounds.bottom(), False)

    def _paint_block_decorations(self, event):
        clip = self.viewport().rect() if self.code_highlighter.has_fences else event.rect()
        first, last = self._blocks_in_band(clip)
        last_position = last.position() + last.length() - 1
        first = first.previous() if first.previous().isValid() else first
        layout = self.document().documentLayout()
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.code_highlighter.has_fences:
            self.code_cards.paint(painter, first, last_position, layout)
        palette = self.palette()
        rule_color = palette.color(palette.ColorRole.Mid)
        if getattr(self.code_highlighter, "has_quotes", False):
            scroll_y = self.verticalScrollBar().value()
            scroll_x = self.horizontalScrollBar().value()
            margin = round(self.document().documentMargin())
            bar_color = QColor(palette.color(palette.ColorRole.Link))
            bar_color.setAlpha(155)
            tint = QColor(palette.color(palette.ColorRole.Button))
            tint.setAlpha(135)
            block = first
            while block.isValid() and block.position() <= last_position:
                bf = block.blockFormat()
                quote = int(bf.property(semantic.QUOTE) or bf.property(QTextFormat.Property.BlockQuoteLevel) or 0)
                if quote and bf.property(semantic.KIND) != "code":
                    rect = layout.blockBoundingRect(block)
                    top_y = round(rect.top()) - scroll_y - 2
                    height = max(1, round(rect.height()) + 4)
                    left_x = margin - scroll_x
                    right_x = self.viewport().width() - margin
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(tint)
                    painter.drawRoundedRect(QRectF(left_x + 4, top_y, max(1, right_x - left_x - 4), height), 4, 4)
                    painter.setBrush(bar_color)
                    for level in range(quote):
                        bx = left_x + level * 24 + 4
                        painter.drawRoundedRect(QRectF(bx, top_y, 3, height), 1.5, 1.5)
                block = block.next()
        if self.code_highlighter.has_heading_rules:
            block = first
            while block.isValid() and block.position() <= last_position:
                if block.blockFormat().headingLevel() == 1:
                    end = QTextCursor(block)
                    end.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                    y = self.cursorRect(end).bottom() + 20
                    margin = round(self.document().documentMargin())
                    painter.setPen(rule_color)
                    painter.drawLine(margin, y, self.viewport().width() - margin, y)
                block = block.next()
        painter.end()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "writing_tools"):
            self.writing_tools.schedule()
            self.object_renderer.schedule_animation_refresh()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        if event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            found = self.special_at_point(event.position().toPoint())
            if found:
                self.clear_image_selection()
                cursor = QTextCursor(self.document())
                cursor.setPosition(found[0])
                cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
                self.setTextCursor(cursor)
                self.setFocus()
                event.accept()
                return
        if self._media_press(event):
            event.accept()
            return
        super().mousePressEvent(event)

    def _update_link_hover(self, point, modifiers):
        href = self.anchorAt(point)
        clickable = bool(href) and (self.isReadOnly() or bool(modifiers & Qt.KeyboardModifier.ControlModifier))
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.IBeamCursor)
        if href != self._hover_link:
            self._hover_link = href
            if href:
                hint = "单击打开" if self.isReadOnly() else "Ctrl+单击打开"
                self.viewport().setToolTip(f"{href}\n{hint}")
            else:
                self.viewport().setToolTip("")

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._media_move(event):
            event.accept()
            return
        self._update_link_hover(event.position().toPoint(), event.modifiers())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hover_link = ""
        self.viewport().setToolTip("")
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        super().leaveEvent(event)

    def contextMenuEvent(self, event):  # noqa: N802
        menu = self.createStandardContextMenu(event.pos())
        href = self.anchorAt(event.pos())
        if href:
            from PySide6.QtWidgets import QApplication
            first = menu.actions()[0] if menu.actions() else None
            open_act = menu.addAction("打开链接")
            open_act.triggered.connect(lambda _=False, target=href: self.linkActivated.emit(target))
            reveal_act = menu.addAction("在资源管理器中显示位置")
            reveal_act.triggered.connect(lambda _=False, target=href: self.linkContextRequested.emit("reveal", target))
            sys_act = menu.addAction("用系统默认程序打开")
            sys_act.triggered.connect(lambda _=False, target=href: self.linkContextRequested.emit("system", target))
            copy_act = menu.addAction("复制链接地址")
            copy_act.triggered.connect(lambda _=False, target=href: QApplication.clipboard().setText(target))
            # Hide local-only options for http(s)/#anchor links.
            is_web_or_anchor = href.startswith("#") or href.lower().startswith(("http://", "https://"))
            reveal_act.setVisible(not is_web_or_anchor)
            sys_act.setVisible(not is_web_or_anchor)
            if first is not None:
                for act in (open_act, reveal_act, sys_act, copy_act):
                    menu.removeAction(act)
                    menu.insertAction(first, act)
                menu.insertSeparator(first)
        menu.exec(event.globalPos())
        menu.deleteLater()

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        if event.modifiers() != Qt.KeyboardModifier.NoModifier:
            event.accept()
            return
        image = self.image_at_point(event.position().toPoint())
        if image is not None:
            self.preview_image(image)
            event.accept()
            return
        if not self.isReadOnly() and self.edit_special(self.cursorForPosition(event.position().toPoint()).position()):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if self._finish_marquee():
            event.accept()
            return
        point = event.position().toPoint()
        pressed = self._press_pos
        self._press_pos = None
        dragged = pressed is not None and (point - pressed).manhattanLength() > 6
        if event.button() == Qt.MouseButton.LeftButton and not dragged:
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if ctrl or (self.isReadOnly() and not self.textCursor().hasSelection()):
                href = self.anchorAt(point)
                if href:
                    self.linkActivated.emit(href)
                    event.accept()
                    return
        if event.button() == Qt.MouseButton.LeftButton and not self.isReadOnly():
            cursor = self.cursorForPosition(event.position().toPoint())
            block = cursor.block()
            fmt = block.blockFormat()
            marker = fmt.marker()
            if marker in (QTextBlockFormat.MarkerType.Checked, QTextBlockFormat.MarkerType.Unchecked):
                start = QTextCursor(block)
                text_x = self.cursorRect(start).left()
                if text_x - 30 <= event.position().x() < text_x:
                    fmt.setMarker(QTextBlockFormat.MarkerType.Unchecked if marker == QTextBlockFormat.MarkerType.Checked else QTextBlockFormat.MarkerType.Checked)
                    start.beginEditBlock()
                    start.setBlockFormat(fmt)
                    start.endEditBlock()
                    event.accept()
                    return
        super().mouseReleaseEvent(event)

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):  # noqa: N802
        lease = self.capture_position(self.cursorForPosition(event.position().toPoint()).position())
        if event.mimeData().hasUrls():
            paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
            if paths:
                self.filesDropped.emit(paths, lease)
                event.acceptProposedAction()
                return
        if event.mimeData().hasImage():
            image = event.mimeData().imageData()
            images = [image if isinstance(image, QImage) else QImage(image)]
            if self.image_importer is not None:
                self.image_importer(images, lease)
            else:
                self.insert_images(images, position_lease=lease)
            event.acceptProposedAction()
            return
        lease.release()
        super().dropEvent(event)
