"""Controls and horizontal scrolling for visible fences in the native text layout."""

import math

from PySide6.QtCore import QPointF, QRect, Qt, QSignalBlocker
from PySide6.QtGui import QPalette, QTextBlockUserData, QTextCursor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QScrollBar, QToolButton

from . import semantic


class _FencePlace(QTextBlockUserData):
    offset = 0


class FenceControls:
    def __init__(self, editor):
        self.editor = editor
        self.header = QFrame(editor.viewport())
        self.header.setObjectName("codeHeader")
        row = QHBoxLayout(self.header)
        row.setContentsMargins(9, 2, 9, 2)
        row.setSpacing(6)
        self.language = QToolButton()
        self.language.setAccessibleName("更改代码语言")
        self.language.clicked.connect(self.choose_language)
        row.addWidget(self.language)
        row.addStretch()
        self.wrap_toggle = QToolButton()
        self.wrap_toggle.setText("横滚")
        self.wrap_toggle.setObjectName("wrapCode")
        self.wrap_toggle.setAccessibleName("切换代码折行或横向滚动")
        self.wrap_toggle.setToolTip("切换按版心自动折行 / 横向滚动")
        self.wrap_toggle.clicked.connect(self.toggle_wrap)
        row.addWidget(self.wrap_toggle)
        self.copy = QToolButton()
        self.copy.setText("复制")
        self.copy.setObjectName("copyCode")
        self.copy.setAccessibleName("复制代码")
        self.copy.clicked.connect(self.copy_code)
        row.addWidget(self.copy)
        self.scroll = QScrollBar(Qt.Orientation.Horizontal, editor.viewport())
        self.scroll.setObjectName("codeScroll")
        self.scroll.setAccessibleName("横向滚动代码块")
        self.scroll.valueChanged.connect(self.scroll_to)
        self.key = None
        self.dirty_lines = set()
        self.scroll_mode = False

    def copy_code(self):
        if self.first.isValid():
            self.editor.copy_code(self.first.position())

    def choose_language(self):
        if self.first.isValid():
            self.editor.choose_code_language(self.first.position())

    def toggle_wrap(self, *, scroll=None):
        if not self.first.isValid():
            return
        identity = self.first.blockFormat().property(semantic.CODE_ID)
        if not identity:
            return
        target_scroll = (not bool(self.first.blockFormat().property(semantic.CODE_SCROLL))) if scroll is None else bool(scroll)
        doc = self.editor.document()
        was_modified = doc.isModified()
        rev_before = doc.revision()
        clean_history = not (doc.isUndoAvailable() or doc.isRedoAvailable())
        join_previous = doc.isUndoAvailable() and not doc.isRedoAvailable()
        with QSignalBlocker(self.editor), QSignalBlocker(doc):
            if clean_history:
                doc.setUndoRedoEnabled(False)
            tx = QTextCursor(doc)
            if join_previous:
                tx.joinPreviousEditBlock()
            else:
                tx.beginEditBlock()
            block = self.first
            while block.isValid() and block.blockFormat().property(semantic.CODE_ID) == identity:
                nxt = block.next()
                fmt = block.blockFormat()
                semantic.style_fenced_line(
                    fmt,
                    first=(block == self.first),
                    last=(not nxt.isValid() or nxt.blockFormat().property(semantic.CODE_ID) != identity),
                    scroll=target_scroll,
                )
                QTextCursor(block).setBlockFormat(fmt)
                block = nxt
            tx.endEditBlock()
            if clean_history:
                doc.setUndoRedoEnabled(True)
            doc.setModified(was_modified)
        cache = getattr(self.editor, "_table_serialization", None)
        if cache is not None and cache.revision == rev_before:
            cache.revision = doc.revision()
        if self.first.userData() is not None:
            self.first.userData().offset = 0
        self.key = None
        self.editor.viewport().update()

    def scroll_to(self, offset):
        if self.first.isValid():
            self.first.userData().offset = offset
            self.editor.viewport().update()

    @staticmethod
    def _line_width(block, layout):
        layout.blockBoundingRect(block)
        text = block.layout()
        return max((text.lineAt(index).naturalTextWidth() for index in range(text.lineCount())), default=0)

    def inline_edit(self, document, position):
        if self.key is None or self.revision + 1 != document.revision():
            return
        if not self.first.isValid() or not self.last.isValid() or self.block_count != document.blockCount():
            return
        if self.first.position() <= position < self.last.position() + self.last.length():
            self.dirty_lines.add(document.findBlock(position).blockNumber() - self.first.blockNumber())
        self.revision = document.revision()

    def measure(self, block, identity, layout):
        document = self.editor.document()
        scroll_mode = bool(block.blockFormat().property(semantic.CODE_SCROLL))
        key = (identity, scroll_mode, document.defaultFont().key(), self.editor.code_font().key())
        if (self.key == key and self.revision == document.revision() and self.first.isValid() and self.last.isValid()
                and self.first.position() <= block.position() <= self.last.position()):
            if self.dirty_lines:
                if scroll_mode:
                    for index in self.dirty_lines:
                        changed = document.findBlockByNumber(self.first.blockNumber() + index)
                        self.widths[index] = self._line_width(changed, layout)
                    self.width = max(self.widths)
                self.dirty_lines.clear()
            return
        self.key = key
        self.scroll_mode = scroll_mode
        self.revision = document.revision()
        self.block_count = document.blockCount()
        self.dirty_lines.clear()
        while block.previous().isValid() and block.previous().blockFormat().property(semantic.CODE_ID) == identity:
            block = block.previous()
        self.first = block
        if block.userData() is None:
            block.setUserData(_FencePlace())
        lang_text = str(block.blockFormat().property(semantic.CODE_LANGUAGE) or "纯文本") + "  ▾"
        if self.language.text() != lang_text:
            self.language.setText(lang_text)
        wrap_text = "折行" if scroll_mode else "横滚"
        if self.wrap_toggle.text() != wrap_text:
            self.wrap_toggle.setText(wrap_text)
        self.widths = []
        while block.isValid() and block.blockFormat().property(semantic.CODE_ID) == identity:
            if scroll_mode:
                self.widths.append(self._line_width(block, layout))
            self.last = block
            block = block.next()
        self.width = max(self.widths, default=0)

    def display(self, visible, end, layout, painter, follow_cursor):
        editor = self.editor
        viewport = editor.viewport().rect()
        top = editor.verticalScrollBar().value()
        start_rect = layout.blockBoundingRect(self.first)
        finish_rect = layout.blockBoundingRect(self.last)
        indent = self.first.blockFormat().leftMargin()
        left = round(start_rect.left() + indent) - editor.horizontalScrollBar().value()
        text_width = max(1, viewport.width() - left - round(editor.document().documentMargin()))
        place = self.first.userData()
        if self.scroll_mode:
            maximum = max(0, math.ceil(self.width - text_width))
            place.offset = min(place.offset, maximum)
            cursor = editor.textCursor()
            if follow_cursor and self.first.position() <= cursor.position() < self.last.position() + self.last.length():
                line = cursor.block().layout().lineForTextPosition(cursor.positionInBlock())
                if line.isValid():
                    if line.x() != 0:
                        line.setPosition(QPointF(0, line.y()))
                    x = round(line.cursorToX(cursor.positionInBlock())[0])
                    place.offset = max(0, min(maximum, x, max(place.offset, x - text_width + 2)))
            while visible.isValid() and visible.position() <= min(self.last.position(), end):
                text = visible.layout()
                for index in range(text.lineCount()):
                    line = text.lineAt(index)
                    target_x = indent - place.offset
                    if line.x() != target_x:
                        line.setPosition(QPointF(target_x, line.y()))
                visible = visible.next()
        else:
            maximum = 0
            place.offset = 0
        header_y = round(start_rect.top()) - top - 39
        body_end = math.ceil(finish_rect.bottom()) - top + 7
        card = QRect(left - 9, header_y - 1, text_width + 18, body_end - header_y + (12 if maximum else 1))
        palette = editor.palette()
        painter.setPen(palette.color(QPalette.ColorRole.Mid))
        painter.setBrush(palette.button())
        # A long fence can be taller than QPainter's coordinate range.
        painter.drawRoundedRect(card.intersected(viewport.adjusted(-8, -8, 8, 8)), 6, 6)
        header_rect = QRect(card.x() + 1, header_y, card.width() - 2, 32)
        if self.header.geometry() != header_rect:
            self.header.setGeometry(header_rect)
        if self.language.isEnabled() == editor.isReadOnly():
            self.language.setEnabled(not editor.isReadOnly())
        show_header = header_rect.intersects(viewport)
        if self.header.isVisible() != show_header:
            self.header.setVisible(show_header)
        with QSignalBlocker(self.scroll):
            if self.scroll.maximum() != maximum:
                self.scroll.setRange(0, maximum)
            if self.scroll.pageStep() != text_width:
                self.scroll.setPageStep(text_width)
            if self.scroll.value() != place.offset:
                self.scroll.setValue(place.offset)
        scroll_rect = QRect(left, body_end, text_width, 10)
        if self.scroll.geometry() != scroll_rect:
            self.scroll.setGeometry(scroll_rect)
        show_scroll = bool(maximum) and scroll_rect.intersects(viewport)
        if self.scroll.isVisible() != show_scroll:
            self.scroll.setVisible(show_scroll)
        return card

    def hide(self):
        if self.header.isVisible():
            self.header.hide()
        if self.scroll.isVisible():
            self.scroll.hide()


class CodeCards:
    def __init__(self, editor):
        self.editor = editor
        self.controls = []
        self.follow_cursor = True
        self.gutters = []
        self.document = None
        editor.cursorPositionChanged.connect(self.cursor_moved)

    def cursor_moved(self):
        self.follow_cursor = True

    def document_changed(self, position, removed, added):
        for controls in self.controls:
            if removed and added:
                controls.key = None
            else:
                controls.inline_edit(self.document, position)

    def paint(self, painter, first, end, layout):
        if self.document is not self.editor.document():
            self.document = self.editor.document()
            self.document.contentsChange.connect(self.document_changed)
            for controls in self.controls:
                controls.key = None
        used = 0
        self.gutters.clear()
        block = first
        while block.isValid() and block.position() <= end:
            identity = block.blockFormat().property(semantic.CODE_ID)
            if identity:
                if used == len(self.controls):
                    self.controls.append(FenceControls(self.editor))
                controls = self.controls[used]
                controls.measure(block, identity, layout)
                card = controls.display(block, end, layout, painter, self.follow_cursor)
                if controls.scroll.maximum():
                    self.gutters.append(card)
                used += 1
                block = controls.last
            block = block.next()
        for controls in self.controls[used:]:
            controls.hide()
        self.follow_cursor = False

    def clip_overflow(self, painter):
        viewport = self.editor.viewport().rect()
        palette = self.editor.palette()
        for card in self.gutters:
            band = card.intersected(viewport)
            for x, width in ((0, card.left()), (card.right() + 1, viewport.width() - card.right() - 1)):
                painter.fillRect(QRect(x, band.top(), width, band.height()), palette.base())
            # Native glyphs and selection highlights scroll underneath the card edges.
            for x in (card.left() + 1, card.right() - 8):
                painter.fillRect(QRect(x, band.top() + 1, 8, max(0, band.height() - 2)), palette.button())
            painter.setPen(palette.color(QPalette.ColorRole.Mid))
            for x in (card.left(), card.right()):
                painter.drawLine(x, band.top() + 3, x, band.bottom() - 3)
