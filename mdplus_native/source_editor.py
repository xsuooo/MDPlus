"""Plain Markdown editing with the same protected media insertion entry points."""

from __future__ import annotations

import json
import re
from bisect import bisect_right

from PySide6.QtCore import QRect, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPalette, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QTextFormat
from PySide6.QtWidgets import QPlainTextEdit, QWidget

from .media import PositionLease
from .positions import index_at, units
from .editor import FRAGMENT_MIME, MAX_CLIPBOARD_BYTES


SOURCE_EOL = QTextFormat.Property.UserProperty + 1800
SOURCE_BREAK = SOURCE_EOL + 1
_BREAKS = re.compile(r"\r\n|[\r\n\u2029\ufdd0\ufdd1]")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s|$).*")
_MD_FENCE = re.compile(r"^\s{0,3}(?:`{3,}|~{3,})")
_MD_QUOTE = re.compile(r"^\s{0,3}>.*")
_MD_LIST = re.compile(r"^(\s*(?:[-+*]|\d{1,9}[.)])(?:\s+\[[ xX]\])?)\s")
_MD_HR = re.compile(r"^\s{0,3}(?:[-*_]\s*){3,}$")
_MD_CODE = re.compile(r"`[^`\n]+`")
_MD_STRONG = re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__")
_MD_LINK = re.compile(r"!?\[[^\]\n]*\]\([^)\n]*\)")


class _SourceHighlighter(QSyntaxHighlighter):
    """Lightweight display-only Markdown tinting for SourceEditor (never alters text or undo)."""

    def __init__(self, document):
        super().__init__(document)
        self._accent = QColor("#a63823")
        self._muted = QColor("#686c60")
        self._success = QColor("#456947")
        self._code_bg = QColor("#f6f5ee")
        self._build_formats()

    def _build_formats(self):
        self._fmt_heading = QTextCharFormat()
        self._fmt_heading.setForeground(self._accent)
        self._fmt_heading.setFontWeight(QFont.Weight.DemiBold)
        self._fmt_muted = QTextCharFormat()
        self._fmt_muted.setForeground(self._muted)
        self._fmt_quote = QTextCharFormat()
        self._fmt_quote.setForeground(self._muted)
        self._fmt_quote.setFontItalic(True)
        self._fmt_accent = QTextCharFormat()
        self._fmt_accent.setForeground(self._accent)
        self._fmt_link = QTextCharFormat()
        self._fmt_link.setForeground(self._success)
        self._fmt_bold = QTextCharFormat()
        self._fmt_bold.setFontWeight(QFont.Weight.Bold)
        self._fmt_code = QTextCharFormat()
        self._fmt_code.setBackground(self._code_bg)
        self._fmt_code.setForeground(self._accent)

    def set_palette_colors(self, accent: str, muted: str, dark: bool, success: str | None = None, chrome: str | None = None):
        accent_c = QColor(accent)
        muted_c = QColor(muted)
        success_c = QColor(success) if success else accent_c
        code_bg = QColor(chrome) if chrome else QColor("#252c36" if dark else "#f1f3f7")
        if (self._accent, self._muted, self._success, self._code_bg) == (accent_c, muted_c, success_c, code_bg):
            return
        self._accent, self._muted, self._success, self._code_bg = accent_c, muted_c, success_c, code_bg
        self._build_formats()
        self.rehighlight()

    def highlightBlock(self, text: str):  # noqa: N802
        in_fence = self.previousBlockState() == 1
        if _MD_FENCE.match(text):
            self.setFormat(0, len(text), self._fmt_muted)
            self.setCurrentBlockState(0 if in_fence else 1)
            return
        if in_fence:
            self.setFormat(0, len(text), self._fmt_muted)
            self.setCurrentBlockState(1)
            return
        self.setCurrentBlockState(0)
        if not text:
            return
        if _MD_HEADING.match(text):
            self.setFormat(0, len(text), self._fmt_heading)
            return
        if _MD_HR.match(text):
            self.setFormat(0, len(text), self._fmt_muted)
            return
        if _MD_QUOTE.match(text):
            self.setFormat(0, len(text), self._fmt_quote)
        elif m := _MD_LIST.match(text):
            self.setFormat(0, m.end(1), self._fmt_accent)
        if len(text) > 4000:
            return
        for m in _MD_STRONG.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self._fmt_bold)
        for m in _MD_LINK.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self._fmt_link)
        for m in _MD_CODE.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self._fmt_code)


class _LineNumberArea(QWidget):
    def __init__(self, editor: "SourceEditor"):
        super().__init__(editor)
        self._editor = editor
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def sizeHint(self):  # noqa: N802
        return QSize(self._editor.line_number_width(), 0)

    def paintEvent(self, event):  # noqa: N802
        self._editor._paint_line_numbers(event)


class SourceEditor(QPlainTextEdit):
    files_dropped = Signal(list, object)
    link_activated = Signal(str)
    link_context_requested = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.document().setDocumentMargin(16)
        self._lease_epoch = 0
        self._has_break_overrides = False
        self._position_breaks_absent = False
        self._hover_link = ""
        self._press_pos = None
        self.image_importer = None
        self.fragment_importer = None
        self._line_numbers = _LineNumberArea(self)
        self._highlighter = _SourceHighlighter(self.document())
        self.document().contentsChange.connect(self._position_breaks_changed)
        self.blockCountChanged.connect(self._update_line_number_geometry)
        self.updateRequest.connect(self._on_update_request)
        self.viewport().setMouseTracking(True)
        self.setAcceptDrops(True)

    def line_number_width(self) -> int:
        digits = max(2, len(str(max(1, self.blockCount()))))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_line_number_geometry(self, *_args):
        cr = self.contentsRect()
        margins = self.viewportMargins()
        w = self.line_number_width()
        if w > margins.left():
            self.setViewportMargins(w, margins.top(), margins.right(), margins.bottom())
            margins = self.viewportMargins()
        x = max(cr.left(), cr.left() + margins.left() - w)
        self._line_numbers.setGeometry(QRect(x, cr.top(), w, cr.height()))
        self._line_numbers.update()

    def _on_update_request(self, rect, dy):
        if dy:
            self._line_numbers.scroll(0, dy)
        else:
            self._line_numbers.update(0, rect.y(), self._line_numbers.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_line_number_geometry()

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._update_line_number_geometry()

    def _paint_line_numbers(self, event):
        painter = QPainter(self._line_numbers)
        painter.fillRect(event.rect(), self.palette().color(QPalette.ColorRole.Base))
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        muted = QColor(self.palette().color(QPalette.ColorRole.Dark))
        muted.setAlpha(150)
        painter.setPen(muted)
        font = QFont(self.font())
        font.setPointSizeF(max(8.0, font.pointSizeF() * 0.88))
        painter.setFont(font)
        right_pad = 10
        width = self._line_numbers.width() - right_pad
        line_h = self.fontMetrics().height()
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.drawText(0, top, width, line_h, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(number + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            number += 1
        painter.end()

    def set_source_theme(self, dark: bool, accent: str, muted: str, success: str | None = None, chrome: str | None = None):
        with QSignalBlocker(self):
            self._highlighter.set_palette_colors(accent, muted, dark, success=success, chrome=chrome)
        self._line_numbers.update()

    def _position_breaks_changed(self, _position, _removed, _added):
        self._position_breaks_absent = False

    def markdown(self):
        document = self.document()
        ending = document.rootFrame().frameFormat().property(SOURCE_EOL) or "\n"
        if not self._has_break_overrides:
            return document.toRawText().replace("\u2029", ending)
        block = document.begin()
        parts = [block.text()]
        block = block.next()
        while block.isValid():
            parts.extend((block.charFormat().property(SOURCE_BREAK) or ending, block.text()))
            block = block.next()
        return "".join(parts)

    def _mark_breaks(self, source, first_block, ending):
        if not _BREAKS.search(source.replace(ending, "")):
            return
        # The first character format of a Qt block owns the preceding break.
        # Its spelling therefore moves, disappears and undoes with that break.
        for number, match in enumerate(_BREAKS.finditer(source), first_block + 1):
            if match[0] != ending:
                block = self.document().findBlockByNumber(number)
                fmt = block.charFormat()
                fmt.setProperty(SOURCE_BREAK, match[0])
                QTextCursor(block).setBlockCharFormat(fmt)
                self._has_break_overrides = True

    def set_markdown(self, source, *, reset_history=False):
        document = self.document()
        first = re.search(r"\r\n|[\r\n]", source)
        ending = first[0] if first else "\n"
        if reset_history:
            self._lease_epoch += 1
            self._has_break_overrides = False
            document.setUndoRedoEnabled(False)
            self.setPlainText(source)
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        try:
            if not reset_history:
                cursor.select(QTextCursor.SelectionType.Document)
                cursor.insertText(source, QTextCharFormat())
            frame = document.rootFrame()
            fmt = frame.frameFormat()
            fmt.setProperty(SOURCE_EOL, ending)
            frame.setFrameFormat(fmt)
            self._mark_breaks(source, 0, ending)
        finally:
            cursor.endEditBlock()
            if reset_history:
                document.setUndoRedoEnabled(True)
        self._position_breaks_absent = "\u2028" not in source

    def insert_source(self, cursor, text):
        first_block = self.document().findBlock(cursor.selectionStart()).blockNumber()
        cursor.insertText(text, QTextCharFormat())
        ending = self.document().rootFrame().frameFormat().property(SOURCE_EOL) or "\n"
        self._mark_breaks(text, first_block, ending)

    def selected_source(self):
        cursor, document = self.textCursor(), self.document()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        block = document.findBlock(start)
        ending = document.rootFrame().frameFormat().property(SOURCE_EOL) or "\n"
        parts = []
        while block.isValid() and block.position() <= end:
            position = block.position()
            if position > start:
                parts.append(block.charFormat().property(SOURCE_BREAK) or ending)
            text = block.text()
            if position < start or end < position + block.length() - 1:
                raw = text.encode("utf-16-le")
                text = raw[max(0, start - position) * 2:(end - position) * 2].decode("utf-16-le", errors="ignore")
            parts.append(text)
            block = block.next()
        return "".join(parts)

    def createMimeDataFromSelection(self):  # noqa: N802
        mime = super().createMimeDataFromSelection()
        # QTextEditMimeData populates all formats lazily on its first read.
        mime.text()
        mime.setText(self.selected_source())
        return mime

    def apply_rewrite(self, source: str, spans):
        """Apply source URL spans without replacing unrelated live cursors."""
        ends, previous, position = [], 0, 0
        for match in re.finditer(r"\r\n", source):
            position += units(source[previous:match.end()])
            ends.append(position)
            previous = match.end()
        edits = [
            {"start": edit["start"] - bisect_right(ends, edit["start"]),
             "end": edit["end"] - bisect_right(ends, edit["end"]),
             "text": edit["text"]}
            for edit in spans
        ]
        if not edits:
            return
        def mapped(offset):
            delta = 0
            for edit in edits:
                if offset <= edit["start"]:
                    break
                length = units(edit["text"])
                if offset < edit["end"]:
                    return edit["start"] + delta + min(offset - edit["start"], length)
                delta += length - (edit["end"] - edit["start"])
            return max(0, offset + delta)
        selection = self.textCursor()
        anchor, position = mapped(selection.anchor()), mapped(selection.position())
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        try:
            for edit in reversed(edits):
                cursor.setPosition(edit["start"])
                cursor.setPosition(edit["end"], QTextCursor.MoveMode.KeepAnchor)
                self.insert_source(cursor, edit["text"])
        finally:
            cursor.endEditBlock()
        selection.setPosition(anchor)
        selection.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(selection)

    def capture_position(self, position=None, selection=False):
        return PositionLease(self, position, selection=selection)

    def canInsertFromMimeData(self, source):  # noqa: N802
        return source.hasImage() or source.hasFormat(FRAGMENT_MIME) or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):  # noqa: N802
        if self.fragment_importer and source.hasFormat(FRAGMENT_MIME):
            raw = bytes(source.data(FRAGMENT_MIME))
            if len(raw) > MAX_CLIPBOARD_BYTES:
                return
            try:
                payload = json.loads(raw)
                if payload.get("version") != 1 or not isinstance(payload.get("markdown"), str):
                    return
            except (ValueError, AttributeError, TypeError):
                return
            self.fragment_importer(payload["markdown"], self.capture_position(selection=True))
            return
        if source.hasImage() and self.image_importer:
            image = source.imageData()
            image = image if isinstance(image, QImage) else QImage(image)
            if not image.isNull():
                self.image_importer([image], self.capture_position())
            return
        if source.hasText():
            cursor = self.textCursor()
            cursor.beginEditBlock()
            try:
                self.insert_source(cursor, source.text())
            finally:
                cursor.endEditBlock()
            self.setTextCursor(cursor)
            return
        super().insertFromMimeData(source)

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):  # noqa: N802
        self.dragEnterEvent(event)

    def dropEvent(self, event):  # noqa: N802
        lease = self.capture_position(self.cursorForPosition(event.position().toPoint()).position())
        if event.mimeData().hasUrls():
            paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
            if paths:
                self.files_dropped.emit(paths, lease)
                event.acceptProposedAction()
                return
        if event.mimeData().hasImage() and self.image_importer:
            image = event.mimeData().imageData()
            self.image_importer([image if isinstance(image, QImage) else QImage(image)], lease)
            event.acceptProposedAction()
            return
        lease.release()
        super().dropEvent(event)

    def _resolve_ref_definition(self, label: str) -> str | None:
        key = " ".join(label.strip().split()).casefold()
        if not key:
            return None
        block = self.document().begin()
        pattern = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(<[^>\n]+>|[^\s]+)")
        while block.isValid():
            match = pattern.match(block.text())
            if match and " ".join(match[1].strip().split()).casefold() == key:
                return match[2].strip("<>")
            block = block.next()
        return None

    def _link_at_cursor(self, cursor: QTextCursor) -> str | None:
        line = cursor.block().text()
        at = index_at(line, cursor.positionInBlock())
        # 1. Inline links [text](dest "title") with angle brackets or one-level nested parens
        inline_re = re.compile(r"(?<!!)\[[^\]\n]*\]\((<[^>\n]+>|(?:[^\s()]+|\([^\s()]*\))+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\)")
        for match in inline_re.finditer(line):
            if match.start() <= at <= match.end():
                return match[1].strip("<>")
        # 2. Angle-bracket autolinks <https://...> or <file:///...>
        for match in re.finditer(r"<((?:https?|file)://[^>\s]+)>", line, re.I):
            if match.start() <= at <= match.end():
                return match[1]
        # 3. Reference definitions [id]: target
        ref_def = re.match(r"^\s{0,3}\[([^\]]+)\]:\s*(<[^>\n]+>|[^\s]+)", line)
        if ref_def and ref_def.start(2) <= at <= ref_def.end(2):
            return ref_def[2].strip("<>")
        # 4. Full or collapsed reference links [label][id] / [label][]
        for match in re.finditer(r"(?<!!)\[([^\]\n]+)\]\[([^\]\n]*)\]", line):
            if match.start() <= at <= match.end():
                ref_label = match[2] or match[1]
                if target := self._resolve_ref_definition(ref_label):
                    return target
        # 5. Bare http(s):// URLs
        for match in re.finditer(r"https?://[^\s<>)\"']+", line, re.I):
            if match.start() <= at <= match.end():
                return match[0].rstrip(".,;:!?")
        return None

    def activate_link(self):
        target = self._link_at_cursor(self.textCursor())
        if target:
            self.link_activated.emit(target)
            return True
        return False

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # noqa: N802
        point = event.position().toPoint()
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        href = self._link_at_cursor(self.cursorForPosition(point)) if ctrl else None
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if href else Qt.CursorShape.IBeamCursor)
        if (href or "") != self._hover_link:
            self._hover_link = href or ""
            self.viewport().setToolTip(f"{href}\nCtrl+单击打开" if href else "")
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hover_link = ""
        self.viewport().setToolTip("")
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        point = event.position().toPoint()
        pressed = self._press_pos
        self._press_pos = None
        dragged = pressed is not None and (point - pressed).manhattanLength() > 6
        if (event.button() == Qt.MouseButton.LeftButton and not dragged
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            href = self._link_at_cursor(self.cursorForPosition(point))
            if href:
                self.link_activated.emit(href)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):  # noqa: N802
        menu = self.createStandardContextMenu(event.pos())
        href = self._link_at_cursor(self.cursorForPosition(event.pos()))
        if href:
            from PySide6.QtWidgets import QApplication
            first = menu.actions()[0] if menu.actions() else None
            open_act = menu.addAction("打开链接")
            open_act.triggered.connect(lambda _=False, target=href: self.link_activated.emit(target))
            reveal_act = menu.addAction("在资源管理器中显示位置")
            reveal_act.triggered.connect(lambda _=False, target=href: self.link_context_requested.emit("reveal", target))
            sys_act = menu.addAction("用系统默认程序打开")
            sys_act.triggered.connect(lambda _=False, target=href: self.link_context_requested.emit("system", target))
            copy_act = menu.addAction("复制链接地址")
            copy_act.triggered.connect(lambda _=False, target=href: QApplication.clipboard().setText(target))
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

    def keyPressEvent(self, event):  # noqa: N802
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and mods == Qt.KeyboardModifier.ControlModifier and not self.property("mdplus_composing"):
            if self.activate_link():
                event.accept()
                return
        super().keyPressEvent(event)
