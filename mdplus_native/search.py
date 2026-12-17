"""Native literal search and transactional replacement for both editor views."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
import json
import re
from typing import Callable

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .paths import APPLICATION_CONFIG

HIGHLIGHT_LIMIT = max(1, json.loads(APPLICATION_CONFIG.read_text(encoding="utf-8"))["limits"]["searchHighlightMatches"])


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass(frozen=True, slots=True)
class Match:
    start: int
    end: int


@dataclass(frozen=True)
class ReplaceResult:
    replaced: int = 0
    skipped: int = 0
    reason: str | None = None


def text_matches(text: str, keyword: str, case_sensitive: bool = False, offset: int = 0) -> list[Match]:
    """Literal, non-overlapping matches, expressed in QTextCursor UTF-16 units."""
    if not keyword:
        return []
    matches = re.finditer(re.escape(keyword), text, flags=0 if case_sensitive else re.IGNORECASE)
    if text.isascii() or len(text) == _utf16(text):
        return [Match(offset + found.start(), offset + found.end()) for found in matches]
    result = []
    previous = 0
    units = offset
    for found in matches:
        units += _utf16(text[previous:found.start()])
        end = units + _utf16(found.group())
        result.append(Match(units, end))
        units = end
        previous = found.end()
    return result


def editor_matches(editor, keyword: str, case_sensitive: bool = False) -> list[Match]:
    if not keyword:
        return []
    if isinstance(editor, QPlainTextEdit):
        return text_matches(editor.toPlainText(), keyword, case_sensitive)
    if any(separator in keyword for separator in "\u2029\ufdd0\ufdd1\ufffc"):
        return []
    return text_matches(editor.document().toRawText(), keyword, case_sensitive)


def replacement_format(document, match: Match) -> QTextCharFormat | None:
    """A replacement cannot assign one link/mark set to differently marked text."""
    block = document.findBlock(match.start)
    if not block.isValid() or document.findBlock(max(match.start, match.end - 1)) != block:
        return None
    iterator = block.begin()
    expected = None
    covered = 0
    while not iterator.atEnd():
        fragment = iterator.fragment()
        if fragment.isValid():
            start = max(match.start, fragment.position())
            end = min(match.end, fragment.position() + fragment.length())
            if end > start:
                fmt = fragment.charFormat()
                if fmt.isImageFormat() or fmt.objectType() != 0:
                    return None
                if expected is None:
                    expected = QTextCharFormat(fmt)
                elif expected != fmt:
                    return None
                covered += end - start
        iterator += 1
    return expected if covered == match.end - match.start else None


class CompositionTracker(QObject):
    """Track native preedit without committing it as a search side effect."""

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.InputMethod:
            watched.setProperty("mdplus_composing", bool(event.preeditString()))
        return False


class SearchController(QObject):
    updated = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.editor = None
        self.keyword = ""
        self.case_sensitive = False
        self.matches: list[Match] = []
        self.current = -1
        self._changing = False
        self._composition = CompositionTracker(self)
        self._refresh_timer = QTimer(self, singleShot=True, interval=75)
        self._refresh_timer.timeout.connect(self.refresh)
        self._scroll_timer = QTimer(self, singleShot=True, interval=40)
        self._scroll_timer.timeout.connect(lambda: self._highlight(scrolling=True))
        self._highlight_range = (0, 0)

    def set_editor(self, editor):
        if editor is self.editor:
            return
        if self.editor is not None:
            try:
                self.editor.textChanged.disconnect(self._schedule_refresh)
                for bar in (self.editor.verticalScrollBar(), self.editor.horizontalScrollBar()):
                    bar.valueChanged.disconnect(self._schedule_visible)
                    bar.rangeChanged.disconnect(self._schedule_visible)
                self.editor.destroyed.disconnect(self._editor_destroyed)
                self.editor.removeEventFilter(self._composition)
                self.editor.setExtraSelections([])
            except RuntimeError:
                pass
        self.editor = editor
        self.current = -1
        if editor is not None:
            editor.installEventFilter(self._composition)
            editor.textChanged.connect(self._schedule_refresh)
            for bar in (editor.verticalScrollBar(), editor.horizontalScrollBar()):
                bar.valueChanged.connect(self._schedule_visible)
                bar.rangeChanged.connect(self._schedule_visible)
            editor.destroyed.connect(self._editor_destroyed)
        self.refresh()

    def _editor_destroyed(self):
        self.editor = None
        self.refresh()

    def configure(self, keyword: str, case_sensitive: bool = False, *, defer=False):
        self.keyword = keyword
        self.case_sensitive = case_sensitive
        self.current = -1
        if defer and keyword and self.editor is not None:
            if self.matches:
                self.matches = []
                self.editor.setExtraSelections([])
            self._schedule_refresh()
        else:
            self.refresh()

    def _schedule_refresh(self):
        if self.keyword and not self._changing:
            self._scroll_timer.stop()
            self._refresh_timer.start()

    def _schedule_visible(self):
        if (not self._changing and len(self.matches) > HIGHLIGHT_LIMIT
                and not self._refresh_timer.isActive() and not self._scroll_timer.isActive()):
            self._scroll_timer.start()

    def flush(self):
        if self._refresh_timer.isActive():
            self.refresh()

    def refresh(self):
        if self._changing:
            return
        self._refresh_timer.stop()
        if self.editor and self.keyword and hasattr(self.editor, "materialize_all_tables") and self.editor.has_lazy_tables():
            self.editor.materialize_all_tables()
        self.matches = editor_matches(self.editor, self.keyword, self.case_sensitive) if self.editor and self.keyword else []
        if self.current >= len(self.matches):
            self.current = len(self.matches) - 1
        self._highlight()
        self.updated.emit()

    def _highlight(self, *, scrolling=False, navigating=False):
        self._scroll_timer.stop()
        if self.editor is None:
            return
        selections = []
        # Limit painting work only; navigation and replacement retain every hit.
        first, last = 0, len(self.matches)
        if last > HIGHLIGHT_LIMIT:
            bounds = self.editor.viewport().rect()
            top = self.editor.cursorForPosition(QPoint()).position()
            bottom = self.editor.cursorForPosition(bounds.bottomRight()).position()
            if hasattr(self.editor, "_blocks_in_band"):
                upper, lower = self.editor._blocks_in_band(bounds)
                if QTextCursor(upper).currentTable() is not None:
                    top = upper.position()
                if QTextCursor(lower).currentTable() is not None:
                    bottom = lower.position() + lower.length() - 1
            start = bisect_left(self.matches, top, key=lambda match: match.end)
            end = bisect_left(self.matches, bottom + 1, key=lambda match: match.start)
            padding = max(0, min(32, (HIGHLIGHT_LIMIT - (end - start)) // 2))
            first = max(0, start - padding)
            last = min(last, end + padding, first + HIGHLIGHT_LIMIT)
            if navigating and not first <= self.current < last:
                first = max(0, self.current - HIGHLIGHT_LIMIT // 2)
                last = min(len(self.matches), first + HIGHLIGHT_LIMIT)
        if scrolling and (first, last) == self._highlight_range:
            return
        self._highlight_range = first, last
        palette = self.editor.palette()
        dark = palette.base().color().lightness() < 128
        active_bg = QColor("#8f6720" if dark else "#edcb6d")
        other_bg = QColor("#4d3e1e" if dark else "#f4e6b5")
        match_fg = QColor("#fff8e6" if dark else "#252722")
        for index, match in enumerate(self.matches[first:last], first):
            selection = QTextEdit.ExtraSelection()
            cursor = QTextCursor(self.editor.document())
            cursor.setPosition(match.start)
            cursor.setPosition(match.end, QTextCursor.MoveMode.KeepAnchor)
            selection.cursor = cursor
            selection.format.setBackground(active_bg if index == self.current else other_bg)
            selection.format.setForeground(match_fg)
            selections.append(selection)
        self.editor.setExtraSelections(selections)

    def select(self, index: int) -> Match | None:
        if self.editor is None or self._composing():
            return None
        self.flush()
        if not self.matches:
            return None
        self.current = index % len(self.matches)
        match = self.matches[self.current]
        cursor = self.editor.textCursor()
        cursor.setPosition(match.start)
        cursor.setPosition(match.end, QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        self.editor.ensureCursorVisible()
        self._highlight(navigating=True)
        self.updated.emit()
        return match

    def step(self, direction: int = 1):
        self.flush()
        return self.select((self.current + direction) if self.current >= 0 else (0 if direction > 0 else -1))

    def _composing(self) -> bool:
        return bool(
            self.editor is not None and (
                self.editor.property("mdplus_composing")
                or getattr(self.editor, "_composing", False)
                or getattr(self.editor, "is_composing", False)
            )
        )

    def _unavailable_reason(self) -> str:
        if self.editor is None:
            return "no_editor"
        if self.editor.isReadOnly():
            return "readonly"
        if self._composing():
            return "unavailable"
        return ""

    def _available(self) -> bool:
        return not self._unavailable_reason()

    def replace(self, replacement: str, *, all_matches: bool = False) -> ReplaceResult:
        if reason := self._unavailable_reason():
            return ReplaceResult(reason=reason)
        self.refresh()
        if not self.matches:
            return ReplaceResult()
        editor = self.editor
        document = editor.document()
        cursor = editor.textCursor()
        if all_matches:
            frozen = list(self.matches)
        else:
            selected = next(
                (index for index, match in enumerate(self.matches)
                 if match.start == cursor.selectionStart() and match.end == cursor.selectionEnd()),
                max(0, self.current),
            )
            self.current = selected
            frozen = [self.matches[selected]]
        changes = []
        skipped = 0
        source = isinstance(editor, QPlainTextEdit)
        for match in frozen:
            fmt = QTextCharFormat() if source else replacement_format(document, match)
            if fmt is None:
                skipped += 1
                continue
            selected = QTextCursor(document)
            selected.setPosition(match.start)
            selected.setPosition(match.end, QTextCursor.MoveMode.KeepAnchor)
            if selected.selectedText().replace("\u2029", "\n") != replacement:
                changes.append((match, fmt))
        if not changes:
            if not all_matches:
                self.step(1)
            return ReplaceResult(skipped=skipped, reason=None if skipped else "unchanged")
        self._changing = True
        transaction = QTextCursor(document)
        transaction.beginEditBlock()
        try:
            for match, fmt in reversed(changes):
                transaction.setPosition(match.start)
                transaction.setPosition(match.end, QTextCursor.MoveMode.KeepAnchor)
                if replacement and source and hasattr(editor, "insert_source"):
                    editor.insert_source(transaction, replacement)
                elif replacement:
                    transaction.insertText(replacement, fmt)
                else:
                    transaction.removeSelectedText()
        finally:
            transaction.endEditBlock()
            self._changing = False
        editor.setTextCursor(cursor)
        self.refresh()
        if not all_matches:
            after = changes[0][0].start + _utf16(replacement)
            index = next((i for i, match in enumerate(self.matches) if match.start >= after), 0)
            if self.matches:
                self.select(index)
            else:
                cursor = editor.textCursor()
                cursor.setPosition(min(after, document.characterCount() - 1))
                editor.setTextCursor(cursor)
        return ReplaceResult(len(changes), skipped)


class SearchPanel(QWidget):
    closed = Signal()

    def __init__(self, editor_provider: Callable, parent=None):
        super().__init__(parent)
        self.editor_provider = editor_provider
        self._active = False
        self.controller = SearchController(self)
        self.controller.updated.connect(self._count)
        self._composition = CompositionTracker(self)
        self.setObjectName("nativeSearchPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 5, 8, 5)
        row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("查找…")
        self.query.setAccessibleName("搜索关键词")
        self.query.installEventFilter(self._composition)
        self.query.installEventFilter(self)
        self.case = QCheckBox("Aa")
        self.case.setToolTip("区分大小写")
        self.count = QLabel("")
        row.addWidget(self.query, 1)
        row.addWidget(self.case)
        row.addWidget(self.count)
        for label, callback in (("上一条", lambda: self._step(-1)), ("下一条", lambda: self._step(1))):
            button = QPushButton(label)
            button.clicked.connect(callback)
            row.addWidget(button)
        self.replace_toggle = QCheckBox("替换")
        self.replace_toggle.toggled.connect(self._toggle_replace)
        row.addWidget(self.replace_toggle)
        close = QPushButton("关闭")
        close.clicked.connect(self.dismiss)
        row.addWidget(close)
        layout.addLayout(row)
        self.replace_row = QWidget()
        replace_layout = QHBoxLayout(self.replace_row)
        replace_layout.setContentsMargins(0, 0, 0, 0)
        self.replacement = QLineEdit()
        self.replacement.setPlaceholderText("替换为（留空以删除）")
        self.replacement.setAccessibleName("替换为")
        self.replacement.installEventFilter(self._composition)
        self.replacement.installEventFilter(self)
        replace_layout.addWidget(self.replacement, 1)
        for label, all_matches in (("替换", False), ("全部替换", True)):
            button = QPushButton(label)
            button.clicked.connect(lambda checked=False, all_matches=all_matches: self.replace(all_matches))
            replace_layout.addWidget(button)
        layout.addWidget(self.replace_row)
        self.feedback = QLabel()
        self.feedback.hide()
        layout.addWidget(self.feedback)
        self.query.textChanged.connect(self._configure)
        self.case.toggled.connect(self._configure)
        self.replace_row.hide()
        self.hide()

    def _set_feedback(self, text: str = ""):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def open(self, replace: bool = False):
        self._active = True
        self.refresh_editor()
        self.replace_toggle.setChecked(replace)
        self.show()
        self.query.setFocus()
        self.query.selectAll()

    def refresh_editor(self):
        editor = self.editor_provider() if self._active else None
        if editor is not self.controller.editor:
            self._set_feedback("")
        self.controller.set_editor(editor)

    def _configure(self, *args):
        self._set_feedback("")
        self.count.clear()
        self.controller.configure(self.query.text(), self.case.isChecked(), defer=True)

    def _count(self):
        count = len(self.controller.matches)
        self.count.setText(f"{count} 处" if count else ("无匹配" if self.query.text() else ""))

    def _toggle_replace(self, enabled: bool):
        self.replace_row.setVisible(enabled)
        self._set_feedback("")

    def _step(self, direction):
        if not self.query.property("mdplus_composing") and not self.replacement.property("mdplus_composing"):
            self.refresh_editor()
            self.controller.step(direction)

    def replace(self, all_matches: bool):
        self.refresh_editor()
        if self.query.property("mdplus_composing") or self.replacement.property("mdplus_composing"):
            return
        result = self.controller.replace(self.replacement.text(), all_matches=all_matches)
        if result.reason == "no_editor":
            self._set_feedback("当前没有可替换的文稿。")
        elif result.reason == "readonly":
            self._set_feedback("只读预览模式下无法替换。")
        elif result.reason in ("composing", "unavailable"):
            self._set_feedback("当前无法替换，请先完成输入法组字。")
        elif result.reason == "unchanged":
            self._set_feedback("内容相同，无需替换")
        else:
            message = f"已替换 {result.replaced} 处"
            if result.skipped:
                message += f"，跳过 {result.skipped} 处混合格式"
            self._set_feedback(message)

    def dismiss(self):
        editor = self.controller.editor
        self._active = False
        self.controller.set_editor(None)
        if editor:
            editor.setFocus()
        self.hide()
        self.closed.emit()

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.FocusOut and self._active and watched is self.query:
            self.controller.flush()
        if event.type() == QEvent.Type.KeyPress:
            if watched.property("mdplus_composing"):
                return False
            if event.key() == Qt.Key.Key_Escape:
                self.dismiss()
                return True
            if event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
                if watched is self.replacement:
                    self.replace(bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier))
                else:
                    self._step(-1 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1)
                return True
        return super().eventFilter(watched, event)
