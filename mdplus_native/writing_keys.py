"""Block and table writing keys, with explicit semantic and undo transactions."""

from __future__ import annotations

import uuid

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextFormat, QTextListFormat

from . import semantic


def _list_metadata(block):
    meta = semantic.property_json(block.blockFormat(), semantic.LIST)
    qlist = block.textList()
    if meta is None and qlist is None:
        return None
    result = dict(meta or {})
    if qlist is not None:
        result.update({
            "depth": qlist.format().indent(),
            "kind": "ordered" if qlist.format().style() == QTextListFormat.Style.ListDecimal else "bullet",
            "start": qlist.format().start(),
            "continuation": False,
        })
    result.setdefault("depth", 1)
    result.setdefault("kind", "bullet")
    result.setdefault("start", 1)
    return result


def _remove_list(block):
    old = block.textList()
    if old is not None:
        old.remove(block)
    cursor = QTextCursor(block)
    fmt = block.blockFormat()
    fmt.clearProperty(semantic.LIST)
    fmt.setIndent(0)
    fmt.setMarker(QTextBlockFormat.MarkerType.NoMarker)
    cursor.setBlockFormat(fmt)


def _same_list_type(qlist, meta):
    return (
        qlist is not None
        and qlist.format().indent() == meta["depth"]
        and (qlist.format().style() == QTextListFormat.Style.ListDecimal) == (meta["kind"] == "ordered")
    )


def _install_list(block, meta, *, marker=None, qlist=None):
    old = block.textList()
    if old is not None:
        old.remove(block)
    cursor = QTextCursor(block)
    fmt = block.blockFormat()
    semantic.set_json(fmt, semantic.LIST, meta)
    fmt.setIndent(meta["depth"] if meta.get("continuation") else 0)
    if marker is not None:
        fmt.setMarker(marker)
    cursor.setBlockFormat(fmt)
    if meta.get("continuation"):
        return
    if not _same_list_type(qlist, meta):
        previous = block.previous()
        while previous.isValid():
            previous_meta = _list_metadata(previous)
            if previous_meta is None or previous_meta["depth"] < meta["depth"]:
                break
            if previous_meta["depth"] == meta["depth"]:
                qlist = previous.textList() if _same_list_type(previous.textList(), meta) else None
                break
            previous = previous.previous()
    if _same_list_type(qlist, meta):
        qlist.add(block)
    else:
        lf = QTextListFormat()
        lf.setIndent(meta["depth"])
        lf.setStart(meta.get("start", 1))
        lf.setStyle(QTextListFormat.Style.ListDecimal if meta["kind"] == "ordered" else QTextListFormat.Style.ListDisc)
        cursor.createList(lf)


def _paragraph_format(block_format=None, *, group=None):
    fmt = QTextBlockFormat(block_format) if block_format is not None else QTextBlockFormat()
    if fmt.property(semantic.KIND) == "code":
        semantic.clear_fence_layout(fmt)
        fmt.clearBackground()
        semantic.paragraph_spacing(fmt, 0)
    for prop in (semantic.LIST, semantic.CODE_ID, semantic.CODE_LANGUAGE, semantic.CODE_FENCE,
                 semantic.SPACER, QTextFormat.Property.BlockCodeLanguage,
                 QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
        fmt.clearProperty(prop)
    fmt.setObjectIndex(-1)
    fmt.setHeadingLevel(0)
    fmt.setMarker(QTextBlockFormat.MarkerType.NoMarker)
    fmt.setIndent(0)
    fmt.setNonBreakableLines(False)
    fmt.setProperty(semantic.KIND, "paragraph")
    if group is not None:
        fmt.setProperty(semantic.GROUP, group)
        fmt.clearProperty(semantic.SOURCE_META)
    return fmt


def _body_char(editor, previous=None):
    fmt = QTextCharFormat(previous) if previous is not None else QTextCharFormat()
    font = editor.document().defaultFont()
    fmt.setFontFamilies(font.families())
    fmt.setFontPointSize(font.pointSizeF())
    fmt.setFontFixedPitch(False)
    fmt.clearProperty(semantic.INLINE_CODE)
    fmt.setFontWeight(QFont.Weight.Bold if fmt.property(semantic.EXPLICIT_STRONG) else QFont.Weight.Normal)
    return fmt


class WritingKeysMixin:
    def _list_subtree(self, cursor):
        first = self.document().findBlock(cursor.selectionStart())
        end = cursor.selectionEnd()
        selected = []
        block = first
        while block.isValid() and (block == first or block.position() < end):
            meta = _list_metadata(block)
            if meta is not None:
                selected.append((block, meta, block.blockFormat().marker()))
            block = block.next()
        if not selected:
            return []
        last_depth = selected[-1][1]["depth"]
        while block.isValid():
            meta = _list_metadata(block)
            if meta is None or meta["depth"] <= last_depth:
                break
            selected.append((block, meta, block.blockFormat().marker()))
            block = block.next()
        return selected

    def change_list_depth(self, delta):
        cursor = self.textCursor()
        selected = self._list_subtree(cursor)
        if not selected:
            return False
        first, meta, _marker = selected[0]
        if delta > 0:
            previous = first.previous()
            while previous.isValid():
                candidate = _list_metadata(previous)
                if candidate is None or candidate["depth"] < meta["depth"]:
                    return True
                if candidate["depth"] == meta["depth"]:
                    break
                previous = previous.previous()
            if not previous.isValid():
                return True
        cursor.beginEditBlock()
        for block, old_meta, marker in selected:
            depth = old_meta["depth"] + delta
            if depth < 1:
                _remove_list(block)
            else:
                updated = dict(old_meta, depth=depth)
                _install_list(block, updated, marker=marker)
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def _list_backspace(self):
        cursor = self.textCursor()
        block = cursor.block()
        meta = _list_metadata(block)
        if meta is None:
            return False
        previous = block.previous()
        previous_meta = _list_metadata(previous) if previous.isValid() else None
        if meta.get("continuation") and previous_meta is not None:
            cursor.beginEditBlock()
            cursor.deletePreviousChar()
            cursor.endEditBlock()
        elif previous_meta is not None and previous_meta["depth"] == meta["depth"]:
            # Milkdown joins list items first, retaining the second paragraph.
            cursor.beginEditBlock()
            updated = dict(meta, continuation=True, loose=True)
            _install_list(block, updated, marker=QTextBlockFormat.MarkerType.NoMarker)
            fmt = block.blockFormat()
            fmt.setProperty(semantic.GROUP, previous.blockFormat().property(semantic.GROUP) or "")
            QTextCursor(block).setBlockFormat(fmt)
            cursor.endEditBlock()
        else:
            return self.change_list_depth(-1)
        self.setTextCursor(cursor)
        return True

    def _list_enter(self):
        cursor = self.textCursor()
        block = cursor.block()
        meta = _list_metadata(block)
        if meta is None:
            return False
        if not block.text() and not cursor.hasSelection():
            return self.change_list_depth(-1)
        marker = block.blockFormat().marker()
        at_end = cursor.selectionEnd() == block.position() + block.length() - 1
        char = QTextCharFormat() if at_end else QTextCharFormat(cursor.charFormat())
        fmt = QTextBlockFormat(block.blockFormat())
        qlist = block.textList()
        cursor.beginEditBlock()
        if cursor.hasSelection():
            cursor.removeSelectedText()
        cursor.insertBlock(fmt, char)
        updated = dict(meta, continuation=False)
        next_marker = QTextBlockFormat.MarkerType.Unchecked if marker != QTextBlockFormat.MarkerType.NoMarker else marker
        _install_list(cursor.block(), updated, marker=next_marker, qlist=qlist)
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def _heading_enter(self):
        cursor = self.textCursor()
        old = cursor.blockFormat()
        level = old.headingLevel()
        if not level:
            return False
        at_start = cursor.selectionStart() == cursor.block().position()
        at_end = cursor.selectionEnd() == cursor.block().position() + cursor.block().length() - 1
        cursor.beginEditBlock()
        if cursor.hasSelection():
            cursor.removeSelectedText()
        char = QTextCharFormat(cursor.charFormat())
        cursor.insertBlock(old, char)
        self.setTextCursor(cursor)
        if at_end:
            self.set_heading(0)
            cursor = self.textCursor()
            cursor.setCharFormat(_body_char(self))
            self.setTextCursor(cursor)
        elif at_start:
            previous = QTextCursor(cursor.block().previous())
            self.setTextCursor(previous)
            self.set_heading(0)
            self.setTextCursor(cursor)
        cursor.endEditBlock()
        return True

    def _quote_enter(self):
        cursor = self.textCursor()
        fmt = cursor.blockFormat()
        quote = int(fmt.property(semantic.QUOTE) or fmt.property(QTextFormat.Property.BlockQuoteLevel) or 0)
        if not quote:
            return False
        cursor.beginEditBlock()
        if not cursor.block().text() and not cursor.hasSelection():
            quote -= 1
            fmt.setProperty(semantic.QUOTE, quote)
            fmt.setProperty(QTextFormat.Property.BlockQuoteLevel, quote)
            fmt.setLeftMargin(24 * quote)
            cursor.setBlockFormat(fmt)
            cursor.setCharFormat(_body_char(self))
        else:
            cursor.insertBlock(fmt, QTextCharFormat())
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def _table_exit(self):
        cursor = self.textCursor()
        table = cursor.currentTable()
        if table is None:
            return False
        bands, _ = semantic.table_bands(self.document(), table)
        cursor.beginEditBlock()
        cursor.setPosition(bands[-1].lastPosition() + 1)
        if cursor.block().blockFormat().property(semantic.TABLE_LAZY_PLACEHOLDER):
            if cursor.block().next().isValid():
                cursor.setPosition(cursor.block().next().position())
        fmt = _paragraph_format(group=uuid.uuid4().hex)
        if cursor.block().text():
            cursor.insertBlock(cursor.blockFormat(), cursor.charFormat())
            cursor.movePosition(QTextCursor.MoveOperation.PreviousBlock)
        cursor.setBlockFormat(fmt)
        cursor.setCharFormat(_body_char(self))
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        return True

    def _table_move(self, direction):
        cursor = self.textCursor()
        table = cursor.currentTable()
        if table is None:
            return False
        bands, band_index = semantic.table_bands(self.document(), table)
        cell = table.cellAt(cursor)
        index = cell.row() * table.columns() + cell.column() + direction
        if index < 0:
            if band_index > 0:
                previous = bands[band_index - 1]
                self.setTextCursor(previous.cellAt(previous.rows() - 1, previous.columns() - 1).firstCursorPosition())
            return True
        if index == table.rows() * table.columns():
            if band_index + 1 < len(bands):
                self.setTextCursor(bands[band_index + 1].cellAt(0, 0).firstCursorPosition())
                return True
            after_band = self.document().findBlock(bands[-1].lastPosition() + 1)
            lazy_id = after_band.blockFormat().property(semantic.TABLE_LAZY_PLACEHOLDER) if after_band.isValid() else None
            if lazy_id:
                materialized = bool(
                    hasattr(self, "materialize_lazy_band") and self.materialize_lazy_band(lazy_id, max_bands=2)
                )
                if not materialized and hasattr(self, "materialize_all_tables"):
                    materialized = bool(self.materialize_all_tables())
                if materialized:
                    bands, band_index = semantic.table_bands(self.document(), table)
                    if band_index + 1 < len(bands):
                        self.setTextCursor(bands[band_index + 1].cellAt(0, 0).firstCursorPosition())
                        return True
                return True
            row_offset = sum(b.rows() for b in bands[:band_index])
            cursor.beginEditBlock()
            row = table.rows()
            table.insertRows(row, 1)
            semantic.style_table_cells(table, row, global_row_offset=row_offset)
            for col in range(table.columns()):
                fmt = table.cellAt(row - 1, col).firstCursorPosition().blockFormat()
                target = table.cellAt(row, col).firstCursorPosition()
                target.setBlockFormat(fmt)
                target.setCharFormat(QTextCharFormat())
            cursor.endEditBlock()
        row, col = divmod(index, table.columns())
        self.setTextCursor(table.cellAt(row, col).firstCursorPosition())
        return True

    def writing_key(self, event):
        if self.isReadOnly():
            return False
        key, modifiers = event.key(), event.modifiers()
        cursor = self.textCursor()
        control = modifiers == Qt.KeyboardModifier.ControlModifier
        plain = modifiers == Qt.KeyboardModifier.NoModifier
        shift = modifiers == Qt.KeyboardModifier.ShiftModifier
        if (key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and (plain or shift)
                or control and key in (Qt.Key.Key_BracketLeft, Qt.Key.Key_BracketRight)):
            direction = -1 if key in (Qt.Key.Key_Backtab, Qt.Key.Key_BracketLeft) or shift else 1
            if cursor.currentTable() is not None:
                return self._table_move(direction)
            return self.change_list_depth(direction)
        if plain and key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete) and not cursor.hasSelection() and cursor.positionInBlock() == 0:
            level = cursor.blockFormat().headingLevel()
            if level:
                self.set_heading(level - 1)
                return True
            if key == Qt.Key.Key_Backspace and _list_metadata(cursor.block()) is not None:
                return self._list_backspace()
        if key not in (Qt.Key.Key_Return, Qt.Key.Key_Enter) or not (plain or control):
            return False
        if cursor.currentTable() is not None:
            return self._table_exit()
        if control:
            context = self.code_context()
            if context:
                cursor.beginEditBlock()
                old_format = cursor.blockFormat()
                group = old_format.property(semantic.GROUP) or ""
                meta = _list_metadata(cursor.block())
                cursor.setPosition(context["to"])
                cursor.insertBlock(_paragraph_format(old_format, group=group), _body_char(self))
                if meta is not None:
                    _install_list(cursor.block(), dict(meta, continuation=True), marker=QTextBlockFormat.MarkerType.NoMarker)
                cursor.endEditBlock()
                self.setTextCursor(cursor)
                return True
            return False
        if (cursor.blockFormat().property(semantic.KIND) == "code"
                or self.document().findBlock(cursor.selectionEnd()).blockFormat().property(semantic.CODE_ID)):
            cursor.beginEditBlock()
            start = cursor.selectionStart()
            cursor.removeSelectedText()
            # A selection can start in an ordinary paragraph. Let the surviving
            # block own the new paragraph's format, then repair actual fences.
            semantic.refresh_fence_edges(self.document(), start, cursor.position())
            fmt, char = cursor.blockFormat(), cursor.charFormat()
            if fmt.property(semantic.KIND) == "code":
                first, last = fmt.topMargin() > 0, fmt.bottomMargin() > 0
                semantic.style_fenced_line(fmt, first=first, last=False)
                cursor.setBlockFormat(fmt)
                semantic.style_fenced_line(fmt, first=False, last=last)
            # Finish with the text split so native redo restores its caret.
            cursor.insertBlock(fmt, char)
            cursor.endEditBlock()
            self.setTextCursor(cursor)
            return True
        return self._list_enter() or self._heading_enter() or self._quote_enter()
