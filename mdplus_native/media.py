"""Native media selection, position leases, batch import and preview."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import weakref

from PySide6.QtCore import QByteArray, QBuffer, QEvent, QIODevice, QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPen, QPyTextObject, QTextCharFormat, QTextCursor, QTextDocument, QTextFormat, QTextLength, QTextTable
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QRubberBand,
    QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from . import semantic
from .paths import APPLICATION_CONFIG
from .svg import NativeSvgRenderer

MAX_DECODED_IMAGE_BYTES = int(
    json.loads(APPLICATION_CONFIG.read_text(encoding="utf-8"))["limits"]["imageMemoryBytes"]
)


def png_bytes(image: QImage) -> bytes:
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise ValueError("无法编码图片")
    return bytes(data)


def natural_key(value):
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", str(value))]


def decode_image_bytes(data, *, prefer_encoded: bool = False):
    """Validate decoded image byte budget via QImageReader before allocating pixels."""
    raw = data if isinstance(data, QByteArray) else QByteArray(data)
    if raw.isEmpty():
        return None
    buffer = QBuffer(raw)
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        return None
    reader = QImageReader(buffer)
    size = reader.size()
    if size.isValid():
        if size.width() <= 0 or size.height() <= 0:
            return None
        estimated = size.width() * size.height() * 4
        if estimated > MAX_DECODED_IMAGE_BYTES:
            return None
        if prefer_encoded and estimated >= 4 * 1024 * 1024 and raw.size() < estimated:
            if reader.canRead():
                return EncodedImage(raw, size)
            return None
    image = reader.read()
    if image.isNull() or image.sizeInBytes() > MAX_DECODED_IMAGE_BYTES:
        return None
    if prefer_encoded and image.sizeInBytes() >= 4 * 1024 * 1024 and raw.size() < image.sizeInBytes():
        return EncodedImage(raw, image.size())
    return image


class EncodedImage:
    """Keep original bytes and at most one screen-sized raster for a large image."""

    def __init__(self, data, size):
        self.data = QByteArray(data)
        self.size = size
        self.preview = QImage()

    @staticmethod
    def from_bytes(data):
        return decode_image_bytes(data, prefer_encoded=True)

    def for_screen(self, pixels):
        size = self.size.scaled(pixels.expandedTo(QSize(1, 1)), Qt.AspectRatioMode.KeepAspectRatio)
        size = size.expandedTo(QSize(1, 1)).boundedTo(self.size)
        # The same resource can appear in the body and narrower table cells.
        # Keep one raster large enough for both instead of decoding each size.
        if self.preview.width() < size.width() or self.preview.height() < size.height():
            buffer = QBuffer(self.data)
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buffer)
            reader.setScaledSize(size)
            self.preview = reader.read()
        return self.preview


def add_image_resource(document, name, image):
    data = image.data if isinstance(image, EncodedImage) else image
    url = QUrl(name)
    document.addResource(QTextDocument.ResourceType.ImageResource, url, data)
    document.addResource(QTextDocument.ResourceType.ImageResource, document.baseUrl().resolved(url), data)


def decode_image_resources(resources):
    decoded, images = {}, {}
    for url, data in resources.items():
        encoded = data["dataBase64"]
        if encoded not in decoded:
            decoded[encoded] = EncodedImage.from_bytes(base64.b64decode(encoded, validate=True))
        if decoded[encoded] is not None:
            images[url] = decoded[encoded]
    return images


class EditorImageLayout(QPyTextObject):
    """Fit the native image resource to the reading column or its table cell."""

    def __init__(self, document, resources=None):
        layout = document.documentLayout()
        super().__init__(layout)
        self.resources = resources if resources is not None else {}
        self.native_image = layout.handlerForObject(QTextFormat.ObjectTypes.ImageObject)
        layout.registerHandler(QTextFormat.ObjectTypes.ImageObject, self)

    def intrinsicSize(self, document, position, fmt):  # noqa: N802
        image_format = fmt.toImageFormat()
        image = self.resources.get(image_format.name())
        if isinstance(image, EncodedImage) and not image_format.width() and not image_format.height():
            size = QSizeF(image.size)
        else:
            size = self.native_image.intrinsicSize(document, position, fmt)
        available = document.textWidth() - 2 * document.documentMargin()
        if available <= 0:
            return size
        # frameAt() can spin inside Qt while a document with sibling tables is
        # being laid out. Walk the committed frame ranges without a layout hit test.
        frame = document.rootFrame()
        while True:
            frame = next((child for child in frame.childFrames()
                          if child.firstPosition() <= position <= child.lastPosition()), None)
            if frame is None:
                break
            if not isinstance(frame, QTextTable):
                continue
            table = frame
            cell = table.cellAt(position)
            table_format = table.format()
            cell_format = cell.format().toTableCellFormat()
            width = min(available, table_format.width().value(available))
            columns = table.columns()
            spacing = table_format.cellSpacing()
            inner = width - 2 * table_format.border() - (columns + 1) * spacing
            constraints = table_format.columnWidthConstraints()
            if len(constraints) == columns:
                widths = [c.value(inner) if c.type() != QTextLength.Type.VariableLength else None for c in constraints]
                remaining = inner - sum(w for w in widths if w is not None)
                share = max(0, remaining) / max(1, widths.count(None))
                available = sum(share if w is None else w for w in widths[cell.column():cell.column() + cell.columnSpan()])
            else:
                available = inner * cell.columnSpan() / columns
            available -= 2 * table_format.border()
            for prop, padding in ((QTextFormat.Property.TableCellLeftPadding, cell_format.leftPadding()),
                                  (QTextFormat.Property.TableCellRightPadding, cell_format.rightPadding())):
                available -= padding if cell_format.hasProperty(prop) else table_format.cellPadding()
        block = document.findBlock(position)
        if block.isValid():
            bf = block.blockFormat()
            list_indent = block.textList().format().indent() if block.textList() is not None else 0
            available -= bf.leftMargin() + bf.rightMargin() + (bf.indent() + list_indent) * document.indentWidth()
        if size.width() > max(1, available):
            size *= max(1, available) / size.width()
        return size

    def drawObject(self, painter, rect, document, position, fmt):  # noqa: N802
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        image = self.resources.get(fmt.toImageFormat().name())
        if isinstance(image, EncodedImage):
            pixels = painter.deviceTransform().mapRect(rect).size().toSize()
            painter.drawImage(rect, image.for_screen(pixels))
        else:
            self.native_image.drawObject(painter, rect, document, position, fmt)
        painter.restore()

    def release_previews(self):
        for image in self.resources.values():
            if isinstance(image, EncodedImage) and not image.preview.isNull():
                image.preview = QImage()


class PositionLease:
    """A live QTextCursor maps through edits; document/mode replacement cancels it."""

    def __init__(self, editor, position=None, *, selection=False):
        self._owner = weakref.ref(editor)
        self._epoch = editor._lease_epoch
        self._cursor = QTextCursor(editor.textCursor()) if selection and position is None else QTextCursor(editor.document())
        if not selection or position is not None:
            self._cursor.setPosition(editor.textCursor().selectionEnd() if position is None else max(0, min(position, editor.document().characterCount() - 1)))
        self._released = False

    def read(self):
        editor = self._owner()
        if self._released or editor is None or self._epoch != editor._lease_epoch:
            return None
        return self._cursor.position()

    def release(self):
        self._released = True

    def cursor(self):
        return QTextCursor(self._cursor) if self.read() is not None else None


class _MediaImage(QWidget):
    """Scale while painting the visible viewport, without a huge zoom pixmap."""

    def __init__(self, image, svg=None):
        super().__init__()
        self.image = image
        self.renderer = NativeSvgRenderer(svg, self) if svg else None
        if self.renderer is not None:
            if not self.renderer.isValid():
                self.renderer.deleteLater()
                self.renderer = None
            else:
                self.renderer.setAnimationEnabled(False)
                self.renderer.repaintNeeded.connect(self.update)

    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        # Keep transparent PNGs / dark-ink diagrams legible in dark mode too.
        if self.renderer is None and self.image.hasAlphaChannel():
            painter.fillRect(self.rect(), QColor("#f5f5f2"))
        if self.renderer is not None:
            self.renderer.render(painter, QRectF(self.rect()))
        else:
            painter.drawImage(self.rect(), self.image)

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        if self.renderer is not None:
            self.renderer.setAnimationEnabled(True)

    def hideEvent(self, event):  # noqa: N802
        if self.renderer is not None:
            self.renderer.setAnimationEnabled(False)
        super().hideEvent(event)


class MediaViewer(QDialog):
    def __init__(self, editor, image: QImage, title="图片", *, svg=None):
        super().__init__(editor)
        self.setWindowTitle(title)
        self.setObjectName("mediaViewer")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(900, 650)
        self.image = image
        self.zoom = 1.0
        self.fit = 1.0
        self._manual_zoom = False
        self._drag = None
        self._saved_cursor = editor.textCursor()
        self._saved_doc = editor.document()
        self._saved_pos = (self._saved_cursor.anchor(), self._saved_cursor.position())
        self._saved_scroll = editor.verticalScrollBar().value()
        self._suppress_restore = False
        self._editor = editor
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.output = QLabel()
        self.output.setAccessibleName("预览缩放比例")
        for text, name, callback in [
            ("−", "缩小预览", lambda: self.step_zoom(False)),
            ("+", "放大预览", lambda: self.step_zoom(True)),
            ("适应窗口", "适应窗口", self.fit_image),
            ("原始大小", "原始大小", lambda: self.set_zoom(1, reset=True)),
        ]:
            button = QToolButton()
            button.setText(text)
            button.setAccessibleName(name)
            button.clicked.connect(callback)
            controls.addWidget(button)
        controls.addWidget(self.output)
        controls.addStretch()
        close = QToolButton()
        close.setText("关闭")
        close.setAccessibleName("关闭查看器")
        close.clicked.connect(self.close)
        controls.addWidget(close)
        layout.addLayout(controls)
        self.area = QScrollArea()
        self.area.setAccessibleName("预览画布，可滚动或拖动查看")
        self.area.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.area.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label = _MediaImage(image, svg)
        self.area.setWidget(self.label)
        self.area.viewport().installEventFilter(self)
        self.label.installEventFilter(self)
        self.area.installEventFilter(self)
        self.area.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        self.label.setCursor(Qt.CursorShape.OpenHandCursor)
        layout.addWidget(self.area)
        layout.addWidget(QLabel("拖动查看 · Ctrl+滚轮缩放 · Esc 返回"))
        QTimer.singleShot(0, self, self.fit_image)

    def fit_image(self):
        self.fit = min(1.0, max(1, self.area.viewport().width() - 16) / self.image.width(), max(1, self.area.viewport().height() - 16) / self.image.height())
        self.set_zoom(self.fit, manual=False, reset=True)

    def set_zoom(self, zoom, *, manual=True, reset=False, point=None):
        point = QPointF(point if point is not None else self.area.viewport().rect().center())
        origin = QPointF(self.label.mapTo(self.area.viewport(), QPoint(0, 0)))
        image_point = (point - origin) / self.zoom
        self._manual_zoom = manual
        self._end_drag()
        self.zoom = max(0.1 if manual else 0.001, min(4.0, zoom))
        size = QSize(max(1, round(self.image.width() * self.zoom)), max(1, round(self.image.height() * self.zoom)))
        self.label.resize(size)
        self.label.update()
        self.output.setText(f"{self.zoom:.0%}")
        if reset:
            self.area.horizontalScrollBar().setValue(0)
            self.area.verticalScrollBar().setValue(0)
        else:
            origin = QPointF(self.label.mapTo(self.area.viewport(), QPoint(0, 0)))
            shift = origin + image_point * self.zoom - point
            self.area.horizontalScrollBar().setValue(round(self.area.horizontalScrollBar().value() + shift.x()))
            self.area.verticalScrollBar().setValue(round(self.area.verticalScrollBar().value() + shift.y()))

    def step_zoom(self, increase, *, fine=False, point=None):
        value = (round(self.zoom * 100) + (1 if increase else -1)) / 100 if fine else self.zoom * 1.25 if increase else self.zoom / 1.25
        self.set_zoom(value, point=point)

    def _end_drag(self):
        if self._drag is not None:
            watched = self._drag[0]
            self._drag = None
            watched.releaseMouse()
            self.area.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            self.label.setCursor(Qt.CursorShape.OpenHandCursor)

    def eventFilter(self, watched, event):  # noqa: N802
        kind = event.type()
        if kind == QEvent.Type.Resize and watched is self.area.viewport() and not self._manual_zoom:
            QTimer.singleShot(0, self, self.fit_image)
        if kind == QEvent.Type.Wheel:
            modifiers = event.modifiers()
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta and modifiers & Qt.KeyboardModifier.ControlModifier and not modifiers & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
                point = watched.mapTo(self.area.viewport(), event.position().toPoint())
                self.step_zoom(delta > 0, fine=True, point=point)
                event.accept()
                return True
        elif kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._drag = (watched, event.globalPosition(), self.area.horizontalScrollBar().value(), self.area.verticalScrollBar().value())
            watched.grabMouse()
            self.area.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            self.label.setCursor(Qt.CursorShape.ClosedHandCursor)
            return True
        elif kind == QEvent.Type.MouseMove and self._drag is not None:
            _owner, origin, left, top = self._drag
            difference = event.globalPosition() - origin
            self.area.horizontalScrollBar().setValue(round(left - difference.x()))
            self.area.verticalScrollBar().setValue(round(top - difference.y()))
            return True
        elif kind in (QEvent.Type.MouseButtonRelease, QEvent.Type.UngrabMouse) and self._drag is not None:
            self._end_drag()
            return True
        elif kind == QEvent.Type.KeyPress:
            if self._viewer_key(event):
                return True
        return super().eventFilter(watched, event)

    def _viewer_key(self, event):
        if event.modifiers() & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
            return False
        if event.key() in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.step_zoom(True)
        elif event.key() == Qt.Key.Key_Minus:
            self.step_zoom(False)
        elif event.key() == Qt.Key.Key_0:
            self.fit_image()
        elif event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            return False
        event.accept()
        return True

    def keyPressEvent(self, event):  # noqa: N802
        if not self._viewer_key(event):
            super().keyPressEvent(event)

    def closeEvent(self, event):  # noqa: N802
        self._end_drag()
        editor = self._editor
        if not self._suppress_restore and editor is not None and editor.document() is self._saved_doc:
            cur = editor.textCursor()
            unchanged_cursor = (cur.anchor(), cur.position()) == self._saved_pos
            unchanged_scroll = editor.verticalScrollBar().value() == self._saved_scroll
            if unchanged_cursor and unchanged_scroll:
                editor.setTextCursor(self._saved_cursor)
                editor.verticalScrollBar().setValue(self._saved_scroll)
                editor.setFocus()
        super().closeEvent(event)


class MediaMixin:
    def _init_media(self):
        self._lease_epoch = 0
        self._selected_images = []
        self._known_image_resources = {}
        # Python callbacks and writing tools can outlive the deleted Qt wrapper.
        # Image pixels belong to the editor's Qt lifetime, including undo-only
        # resources; capture only the dictionary, never the owning editor.
        self.destroyed.connect(self._known_image_resources.clear)
        self._marquee_origin = None
        self._marquee_before = None
        self._marquee_saved = []
        self._marquee_active = False
        self._marquee_last = None
        self._rubber_band = QRubberBand(QRubberBand.Shape.Rectangle, self.viewport())
        self._marquee_timer = QTimer(self)
        self._marquee_timer.setInterval(30)
        self._marquee_timer.timeout.connect(self._marquee_autoscroll)
        self._media_viewer = None
        self._deleted_image_selection = None
        self._image_drag = None

    def set_image_resolvers(self, url_to_token=None, token_to_url=None):
        """Bind document-owned image aliases without changing text or history.

        ``url_to_token(url)`` runs only when importing an image node.
        ``token_to_url(token, original_url)`` runs during serialization; the
        original hint preserves distinct source URLs sharing the same pixels.
        Bind before the first set_markdown()/insert_markdown() for this page.
        """
        self.document()._mdplus_image_to_token = url_to_token
        self.document()._mdplus_image_to_url = token_to_url

    def capture_position(self, position=None, *, selection=False):
        return PositionLease(self, position, selection=selection)

    def cancel_position_leases(self):
        self._lease_epoch += 1

    def _images_between(self, start, end):
        block = self.document().findBlock(start)
        while block.isValid() and block.position() < end:
            if "￼" not in block.text():
                block = block.next()
                continue
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().isImageFormat():
                    fmt = fragment.charFormat().toImageFormat()
                    for position in semantic.object_positions(fragment):
                        if start <= position < end:
                            yield position, fmt
                iterator += 1
            block = block.next()

    def image_nodes(self):
        return [{"position": position, "url": fmt.name(), "format": fmt}
                for position, fmt in self._images_between(0, self.document().characterCount())]

    def _image_resource(self, url):
        stored = self._known_image_resources.get(url)
        if isinstance(stored, EncodedImage):
            return decode_image_bytes(stored.data)
        image = self.document().resource(QTextDocument.ResourceType.ImageResource, QUrl(url))
        if isinstance(image, QByteArray):
            image = decode_image_bytes(image)
        if not isinstance(image, QImage) or image.isNull():
            image = self._known_image_resources.get(url)
            if isinstance(image, EncodedImage):
                image = decode_image_bytes(image.data)
        if isinstance(image, QImage) and not image.isNull():
            self._known_image_resources[url] = image
            return image
        return None

    def image_resources(self, include_history=False):
        current = self.image_nodes()
        records = {}
        for item in current:
            image = self._image_resource(item["url"])
            if image is not None:
                records[item["url"]] = {"url": item["url"], "image": image, "bytes": png_bytes(image), "mime": "image/png", "position": item["position"]}
        if include_history:
            for url, image in self._known_image_resources.items():
                if url not in records:
                    if isinstance(image, EncodedImage):
                        image = decode_image_bytes(image.data)
                    if image is not None and not image.isNull():
                        records[url] = {"url": url, "image": image, "bytes": png_bytes(image), "mime": "image/png", "position": None}
        return list(records.values())

    def rewrite_image_urls(self, mapping):
        changes = [item for item in self.image_nodes() if item["url"] in mapping and mapping[item["url"]] != item["url"]]
        if not changes:
            return False
        transaction = QTextCursor(self.document())
        transaction.beginEditBlock()
        for item in changes:
            image = self._image_resource(item["url"])
            destination = str(mapping[item["url"]])
            if image is not None:
                self._known_image_resources[destination] = image
                self.document().addResource(QTextDocument.ResourceType.ImageResource, QUrl(destination), image)
            fmt = item["format"]
            fmt.setName(destination)
            target = QTextCursor(self.document())
            target.setPosition(item["position"])
            target.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            target.setCharFormat(fmt)
        transaction.endEditBlock()
        return True

    def insert_images(self, images, *, position_lease=None, natural_sort=True):
        """Load before mutating; successful files insert as one native transaction."""
        values = list(images)
        if natural_sort and values and all(isinstance(value, (str, Path)) for value in values):
            values.sort(key=lambda value: natural_key(Path(value).name))
        lease = position_lease or self.capture_position()
        prepared, failures = [], []
        from .editor import MAX_IMAGE_BYTES, _read_image
        for value in values:
            try:
                if isinstance(value, QImage):
                    image = value
                else:
                    path = Path(value)
                    if path.stat().st_size > MAX_IMAGE_BYTES:
                        raise ValueError("图片超过 64 MiB")
                    image = _read_image(QImageReader(str(path)))
                if image is None or image.isNull() or image.sizeInBytes() > 128 * 1024 * 1024:
                    raise ValueError("无法读取图片或图片过大")
                prepared.append((value, image))
            except (OSError, ValueError) as error:
                failures.append({"source": str(value), "error": str(error)})
        cursor = lease.cursor()
        if cursor is None:
            return {"inserted": [], "errors": failures, "cancelled": True}
        inserted = []
        cursor.beginEditBlock()
        self.setTextCursor(cursor)
        for value, image in prepared:
            self.insert_image(image)
            after = self.textCursor()
            position = after.position() - 1
            target = QTextCursor(self.document())
            target.setPosition(position)
            target.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            url = target.charFormat().toImageFormat().name()
            self._known_image_resources[url] = image
            inserted.append({"url": url, "image": image, "bytes": png_bytes(image), "mime": "image/png", "source_path": str(value) if isinstance(value, (str, Path)) else None, "position": position})
            self.setTextCursor(after)
        cursor.endEditBlock()
        lease.release()
        if inserted:
            self.imagesInserted.emit(inserted)
        for failure in failures:
            self.errorOccurred.emit(failure["source"] + "：" + failure["error"])
        return {"inserted": inserted, "errors": failures, "cancelled": False}

    def selected_image_positions(self):
        return sorted({
            cursor.selectionStart() for cursor in self._selected_images
            if cursor.hasSelection()
            and cursor.selectionEnd() - cursor.selectionStart() == 1
            and self._image_format_at(cursor.selectionStart()) is not None
        })

    def select_images(self, positions, *, additive=False):
        selected = set(self.selected_image_positions()) if additive else set()
        selected.update(position for position in positions if self._image_format_at(position) is not None)
        selected = sorted(selected)
        self._selected_images = []
        for position in selected:
            cursor = QTextCursor(self.document())
            cursor.setPosition(position)
            cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            self._selected_images.append(cursor)
        self.viewport().update()
        self.mediaSelectionChanged.emit(selected)
        return selected

    def clear_image_selection(self):
        if self._selected_images:
            self._selected_images = []
            self.viewport().update()
            self.mediaSelectionChanged.emit([])

    def _selected_media_document(self):
        from .editor import LocalDocument
        document = LocalDocument()
        document.setBaseUrl(self.document().baseUrl())
        target = QTextCursor(document)
        for position in self.selected_image_positions():
            source = QTextCursor(self.document())
            source.setPosition(position)
            source.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            target.insertFragment(source.selection())
            url = source.charFormat().toImageFormat().name()
            image = self._image_resource(url)
            if image is not None:
                document.addResource(QTextDocument.ResourceType.ImageResource, QUrl(url), image.copy())
        semantic.copy_image_resolvers(self.document(), document, freeze=True)
        semantic.discard_metadata(document)
        return document

    def delete_selected_images(self):
        if self.isReadOnly():
            return False
        positions = self.selected_image_positions()
        if not positions:
            return False
        if hasattr(self, "has_lazy_tables") and self.has_lazy_tables():
            self.materialize_all_tables()
            positions = self.selected_image_positions()
            if not positions:
                return False
        self._deleted_image_selection = {"positions": positions, "urls": [self._image_format_at(position).name() for position in positions]}
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        for position in reversed(positions):
            cursor.setPosition(position)
            cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        cursor.endEditBlock()
        self.clear_image_selection()
        self.setTextCursor(cursor)
        return True

    def _image_format_at(self, position):
        document = self.document()
        if position < 0 or position >= document.characterCount() - 1 or document.characterAt(position) != "\ufffc":
            return None
        cursor = QTextCursor(document)
        cursor.setPosition(position + 1)
        fmt = cursor.charFormat()
        return fmt.toImageFormat() if fmt.isImageFormat() else None

    def image_rect(self, position):
        fmt = self._image_format_at(position)
        if fmt is None:
            return QRectF()
        cursor = QTextCursor(self.document())
        cursor.setPosition(position)
        before = self.cursorRect(cursor)
        size = self.image_layout.intrinsicSize(self.document(), position, fmt)
        line = cursor.block().layout().lineForTextPosition(cursor.positionInBlock())
        baseline = before.top() + line.ascent() if line.isValid() else before.bottom() + 1
        return QRectF(before.left(), baseline - size.height(), size.width(), size.height())

    def image_at_point(self, point):
        position = self.cursorForPosition(point).position()
        for candidate in (position, position - 1):
            if self.image_rect(candidate).contains(point):
                return candidate
        return None

    def preview_image(self, position=None):
        if position is None:
            positions = self.selected_image_positions()
            position = positions[0] if positions else self.textCursor().position()
        image_format = self._image_format_at(position)
        if image_format is None:
            return False
        image = self._image_resource(image_format.name())
        if image is None:
            self.errorOccurred.emit("图片不可用，无法放大")
            return False
        self.imagePreviewRequested.emit({"url": image_format.name(), "image": image, "position": position})
        self._show_media_viewer(image)
        return True

    def _show_media_viewer(self, image, title="图片", *, svg=None):
        if self._media_viewer is not None:
            self._media_viewer._suppress_restore = True
            self._media_viewer.close()
        viewer = MediaViewer(self, image, title, svg=svg)
        self._media_viewer = viewer
        owner_ref = weakref.ref(self)
        viewer_ref = weakref.ref(viewer)
        def _clear_viewer(*_args):
            owner = owner_ref()
            if owner is not None and owner._media_viewer is viewer_ref():
                owner._media_viewer = None
        viewer.destroyed.connect(_clear_viewer)
        viewer.show()

    def _paint_media_selection(self):
        selected = self.selected_image_positions()
        cursor = self.textCursor()
        if not selected and not cursor.hasSelection():
            return
        first, last = self._blocks_in_band(self.viewport().rect())
        start, end = first.position(), last.position() + last.length()
        if selected:
            selected = [position for position in selected if start <= position < end]
        else:
            start, end = max(start, cursor.selectionStart()), min(end, cursor.selectionEnd())
            selected = [position for position, _ in self._images_between(start, end)]
        if not selected:
            return
        painter = QPainter(self.viewport())
        accent = QColor(self.palette().color(self.palette().ColorRole.Link))
        fill = QColor(accent)
        fill.setAlpha(56)
        painter.setPen(QPen(accent, 2))
        painter.setBrush(fill)
        for position in selected:
            painter.drawRect(self.image_rect(position))

    def _media_press(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        point = event.position().toPoint()
        position = self.image_at_point(point)
        if position is not None:
            selected_positions = self.selected_image_positions()
            if event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
                selected = set(selected_positions)
                if position in selected:
                    selected.remove(position)
                else:
                    selected.add(position)
                self.select_images(selected)
            elif event.modifiers() & Qt.KeyboardModifier.ShiftModifier and selected_positions:
                anchor = selected_positions[0]
                cursor = QTextCursor(self.document())
                cursor.setPosition(min(anchor, position))
                cursor.setPosition(max(anchor, position) + 1, QTextCursor.MoveMode.KeepAnchor)
                self.clear_image_selection()
                self.setTextCursor(cursor)
            else:
                self._image_drag = {"anchor": position, "point": point, "before": self.textCursor(), "saved": self.selected_image_positions(), "active": False}
                self.select_images([position])
                cursor = QTextCursor(self.document())
                cursor.setPosition(position)
                self.setTextCursor(cursor)
            self.setFocus()
            return True
        # Starting from real glyphs belongs to normal text selection. Margin/
        # blank-space drags get a rectangle in document coordinates.
        cursor = self.cursorForPosition(point)
        block = cursor.block()
        glyph = self.cursorRect(cursor)
        outside_text = abs(point.x() - glyph.x()) > 10 or not block.text()
        if outside_text:
            self._marquee_origin = QPoint(point.x() + self.horizontalScrollBar().value(), point.y() + self.verticalScrollBar().value())
            self._marquee_before = self.textCursor()
            self._marquee_saved = self.selected_image_positions()
            self._marquee_last = point
            self._marquee_active = False
        else:
            self.clear_image_selection()
        return False

    def _media_move(self, event):
        if self._image_drag and event.buttons() & Qt.MouseButton.LeftButton:
            drag = self._image_drag
            point = event.position().toPoint()
            if not drag["active"] and (point - drag["point"]).manhattanLength() < QApplication.startDragDistance():
                return True
            drag["active"] = True
            target = self.image_at_point(point)
            endpoint = self.cursorForPosition(point).position() if target is None else target
            start, end = min(drag["anchor"], endpoint), max(drag["anchor"], endpoint)
            if target is not None or endpoint <= drag["anchor"]:
                end += 1
            cursor = QTextCursor(self.document())
            cursor.setPosition(start)
            cursor.setPosition(min(end, self.document().characterCount() - 1), QTextCursor.MoveMode.KeepAnchor)
            self.clear_image_selection()
            self.setTextCursor(cursor)
            return True
        if self._marquee_origin is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return False
        self._marquee_last = event.position().toPoint()
        current = QPoint(self._marquee_last.x() + self.horizontalScrollBar().value(), self._marquee_last.y() + self.verticalScrollBar().value())
        if not self._marquee_active and (current - self._marquee_origin).manhattanLength() < QApplication.startDragDistance():
            return False
        self._marquee_active = True
        self._marquee_timer.start()
        self._update_marquee()
        return True

    def _update_marquee(self):
        point = self._marquee_last
        origin = self._marquee_origin - QPoint(self.horizontalScrollBar().value(), self.verticalScrollBar().value())
        rectangle = QRect(origin, point).normalized()
        self._rubber_band.setGeometry(rectangle.intersected(self.viewport().rect()))
        self._rubber_band.show()
        first, last = self._blocks_in_band(rectangle)
        images = self._images_between(first.position(), last.position() + last.length())
        bounds = QRectF(rectangle)
        selected = [position for position, _ in images if self.image_rect(position).intersects(bounds)]
        if selected != self.selected_image_positions():
            self.select_images(selected)

    def _marquee_autoscroll(self):
        if not self._marquee_active:
            return
        y = self._marquee_last.y()
        delta = -18 if y < 24 else 18 if y > self.viewport().height() - 24 else 0
        if delta:
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() + delta)
            self._update_marquee()

    def _finish_marquee(self, cancel=False):
        active = self._marquee_active
        if self._image_drag:
            drag = self._image_drag
            if cancel:
                self.setTextCursor(drag["before"])
                self.select_images(drag["saved"])
            active = active or drag["active"]
            self._image_drag = None
        self._marquee_timer.stop()
        self._rubber_band.hide()
        if cancel and self._marquee_before is not None:
            self.setTextCursor(self._marquee_before)
            self.select_images(self._marquee_saved)
        elif self._marquee_active and self._marquee_before is not None:
            self.setTextCursor(self._marquee_before)
        elif not active and not cancel and self._marquee_origin is not None:
            self.clear_image_selection()
        self._marquee_origin = None
        self._marquee_before = None
        self._marquee_last = None
        self._marquee_active = False
        return active
