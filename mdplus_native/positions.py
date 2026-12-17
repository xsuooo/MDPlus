"""Bounded text anchors and UTF-16 positions shared by both native editors."""

from __future__ import annotations

import re

from PySide6.QtCore import QPoint
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QPlainTextEdit


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def index_at(text: str, offset: int) -> int:
    if offset <= 0:
        return 0
    if text.isascii() or offset >= len(text) * 2:
        return min(offset, len(text))
    encoded = text[:offset].encode("utf-16-le")
    if len(encoded) <= offset * 2:
        return min(offset, len(text))
    return len(encoded[:offset * 2].decode("utf-16-le", errors="ignore"))


def text_anchor(text: str, offset: int) -> dict:
    return _encoded_anchor(text.encode("utf-16-le"), offset)


def _byte_offset(encoded, offset):
    at = min(len(encoded), max(0, 2 * offset))
    if at < len(encoded) and 0xdc <= encoded[at + 1] <= 0xdf:
        at -= 2
    return at


def _encoded_anchor(encoded, offset, document=None):
    at = _byte_offset(encoded, offset)
    if document is not None:
        block = document.findBlock(at // 2)
        line, column = block.blockNumber(), at // 2 - block.position()
    else:
        prefix = encoded[:at].decode("utf-16-le")
        line, column = prefix.count("\n"), units(prefix[prefix.rfind("\n") + 1:])
    return {"offset": at // 2,
            "before": encoded[max(0, at - 80):at].decode("utf-16-le", errors="ignore"),
            "after": encoded[at:at + 80].decode("utf-16-le", errors="ignore"),
            "line": line, "column": column}


def _plain_text_anchor(editor, offset, *, soft_breaks=None):
    document = editor.document()
    limit = document.characterCount() - 1
    offset = min(limit, max(0, offset))
    current = document.characterAt(offset) if offset < limit else ""
    previous = document.characterAt(offset - 1) if offset else ""
    if current and previous and 0xdc00 <= ord(current) <= 0xdfff and 0xd800 <= ord(previous) <= 0xdbff:
        offset -= 1

    def select(start, end):
        if start and start < limit:
            before, current = document.characterAt(start - 1), document.characterAt(start)
            if 0xd800 <= ord(before) <= 0xdbff and 0xdc00 <= ord(current) <= 0xdfff:
                start += 1
        if end and end < limit:
            previous, current = document.characterAt(end - 1), document.characterAt(end)
            if 0xd800 <= ord(previous) <= 0xdbff and 0xdc00 <= ord(current) <= 0xdfff:
                end -= 1
        cursor = QTextCursor(document)
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        return (cursor.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")
                .replace("\u00a0", " "))

    before = select(max(0, offset - 40), offset)
    after = select(offset, min(limit, offset + 40))
    block = document.findBlock(offset)
    within = select(block.position(), offset)
    extra = 0
    if soft_breaks is None:
        if offset:
            found = document.find("\u2028", 0)
            while not found.isNull() and found.selectionStart() < offset:
                extra += 1
                found = document.find("\u2028", found.selectionEnd())
    elif soft_breaks:
        for pos in soft_breaks:
            if pos < offset:
                extra += 1
            else:
                break
    line = block.blockNumber() + extra
    column = units(within.rsplit("\n", 1)[-1])
    return {"offset": offset, "before": before, "after": after,
            "line": line, "column": column}


def _integer(value, default=0):
    return value if type(value) is int else default


def resolve_anchor(text: str, anchor: dict) -> int:
    return _resolve_anchor(text, text.encode("utf-16-le"), anchor)


def _resolve_anchor(text, encoded, anchor):
    if not isinstance(anchor, dict):
        anchor = {}
    at = _byte_offset(encoded, _integer(anchor.get("offset")))
    offset = at // 2
    before, after = anchor.get("before", ""), anchor.get("after", "")
    if not isinstance(before, str) or not isinstance(after, str) or units(before) > 40 or units(after) > 40:
        return offset
    if encoded.endswith(before.encode("utf-16-le"), 0, at) and encoded.startswith(after.encode("utf-16-le"), at):
        return offset
    index = offset if len(encoded) == len(text) * 2 else len(encoded[:at].decode("utf-16-le"))
    def utf16_at(candidate):
        if candidate < index:
            return offset - units(text[candidate:index])
        return offset + units(text[index:candidate])
    def nearest(needle, delta):
        if not needle:
            return None
        # Only the closest occurrence on either side can win, even in a long
        # run of overlapping matches. Compare their distances in cursor units.
        pivot = max(0, index - delta)
        starts = (text.rfind(needle, 0, pivot + len(needle)), text.find(needle, pivot))
        candidates = (utf16_at(start + delta) for start in starts if start >= 0)
        return min(candidates, key=lambda value: abs(value - offset), default=None)
    combined = nearest(before + after, len(before))
    if combined is not None:
        return combined
    candidates = [value for value in (nearest(after, 0), nearest(before, len(before))) if value is not None]
    if candidates:
        return min(candidates, key=lambda value: abs(value - offset))
    raw_lines = text.split("\n")
    line = min(len(raw_lines) - 1, max(0, _integer(anchor.get("line"))))
    if line < 0:
        return 0
    prefix = "\n".join(raw_lines[:line]) + ("\n" if line > 0 else "")
    content = raw_lines[line].rstrip("\r")
    column = min(units(content), max(0, _integer(anchor.get("column"))))
    return units(prefix) + units(content[:index_at(content, column)])


def capture_editor(editor) -> dict:
    if isinstance(editor, QPlainTextEdit):
        cursor = editor.textCursor()
        top = editor.cursorForPosition(QPoint(2, 2))
        scroll = editor.verticalScrollBar()
        if getattr(editor, "_position_breaks_absent", False):
            soft_breaks = ()
        else:
            document = editor.document()
            max_offset = max(cursor.anchor(), cursor.position(), top.position())
            found_positions = []
            if max_offset:
                found = document.find("\u2028", 0)
                if found.isNull() and hasattr(editor, "_position_breaks_absent"):
                    editor._position_breaks_absent = True
                while not found.isNull() and found.selectionStart() < max_offset:
                    found_positions.append(found.selectionStart())
                    found = document.find("\u2028", found.selectionEnd())
            soft_breaks = tuple(found_positions)
        start = _plain_text_anchor(editor, cursor.anchor(), soft_breaks=soft_breaks)
        return {
            "start": start,
            "end": _plain_text_anchor(editor, cursor.position(), soft_breaks=soft_breaks) if cursor.hasSelection() else start,
            "direction": "backward" if cursor.position() < cursor.anchor() else "forward",
            "top": scroll.value(), "left": editor.horizontalScrollBar().value(),
            "scroll": {"anchor": _plain_text_anchor(editor, top.position(), soft_breaks=soft_breaks), "gap": editor.cursorRect(top).top(),
                       "fraction": scroll.value() / max(1, scroll.maximum())},
        }
    text, cursor = editor.toPlainText(), editor.textCursor()
    encoded = text.encode("utf-16-le")
    document = editor.document() if text.count("\n") + 1 == editor.document().blockCount() else None
    scroll = editor.verticalScrollBar()
    if scroll.value() <= scroll.minimum():
        top = QTextCursor(editor.document())
    else:
        top = editor.cursorForPosition(QPoint(2, 2))
    start = _encoded_anchor(encoded, cursor.anchor(), document)
    return {
        "start": start, "end": _encoded_anchor(encoded, cursor.position(), document) if cursor.hasSelection() else start,
        "direction": "backward" if cursor.position() < cursor.anchor() else "forward",
        "top": scroll.value(), "left": editor.horizontalScrollBar().value(),
        "scroll": {"anchor": _encoded_anchor(encoded, top.position(), document), "gap": editor.cursorRect(top).top(),
                   "fraction": scroll.value() / max(1, scroll.maximum())},
    }


def restore_editor(editor, place: dict):
    if not isinstance(place, dict):
        return
    if hasattr(editor, "materialize_all_tables") and editor.has_lazy_tables():
        start_off = _integer((place.get("start") or {}).get("offset")) if isinstance(place.get("start"), dict) else 0
        end_off = _integer((place.get("end") or {}).get("offset")) if isinstance(place.get("end"), dict) else 0
        scroll_info = place.get("scroll") if isinstance(place.get("scroll"), dict) else {}
        scroll_off = _integer((scroll_info.get("anchor") or {}).get("offset")) if isinstance(scroll_info.get("anchor"), dict) else 0
        if max(start_off, end_off, scroll_off) > 0 or _integer(place.get("top")) > 0:
            editor.materialize_all_tables()
    text = editor.toPlainText()
    encoded = text.encode("utf-16-le")
    limit = editor.document().characterCount() - 1
    cursor = QTextCursor(editor.document())
    cursor.setPosition(min(limit, _resolve_anchor(text, encoded, place.get("start", {}))))
    cursor.setPosition(min(limit, _resolve_anchor(text, encoded, place.get("end", {}))), QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    scroll = place.get("scroll")
    if isinstance(scroll, dict) and isinstance(scroll.get("anchor"), dict):
        top = QTextCursor(editor.document())
        top.setPosition(min(limit, _resolve_anchor(text, encoded, scroll["anchor"])))
        gap = max(-100000, min(100000, _integer(scroll.get("gap"))))
        restore_reading_anchor(editor, top, gap)
    else:
        editor.verticalScrollBar().setValue(max(0, min(2147483647, _integer(place.get("top")))))
    editor.horizontalScrollBar().setValue(max(0, min(2147483647, _integer(place.get("left")))))


def restore_reading_anchor(editor, top: QTextCursor, gap: int):
    """Keep a text anchor near its old viewport y after layout changes."""
    scroll = editor.verticalScrollBar()
    if isinstance(editor, QPlainTextEdit):
        # QPlainTextEdit scrolls in visual lines, not pixels. Lay out the target
        # block before resolving its wrapped line; font/width changes invalidate it.
        block = top.block()
        editor.document().documentLayout().blockBoundingRect(block)
        line = block.layout().lineForTextPosition(top.position() - block.position())
        if line.isValid():
            scroll.setValue(block.firstLineNumber() + line.lineNumber())
    else:
        scroll.setValue(scroll.value() + editor.cursorRect(top).top() - gap)


def compute_stats(markdown: str) -> dict:
    chars = words = 0
    for start in range(0, len(markdown), 16384):
        part = markdown[start:start + 16384]
        chars += units("".join(part.replace("\ufeff", " ").split()))
        words += len(re.findall(r"[a-zA-Z]+|[\u4e00-\u9fa5]", part))
        if start and re.fullmatch(r"[a-zA-Z]{2}", markdown[start - 1:start + 1]):
            words -= 1
    return {"chars": chars, "words": words, "lines": markdown.count("\n") + 1}


def update_stats(markdown: str, previous: str, stats: dict) -> dict:
    """Keep one unchanged character at each cut so split ASCII words count correctly."""
    if markdown == previous:
        return stats
    limit = min(len(previous), len(markdown))
    start = suffix = 0
    step = 2048
    while start + step <= limit and markdown.startswith(previous[start:start + step], start):
        start += step
    while start + suffix + step <= limit and markdown.endswith(previous[len(previous) - suffix - step:len(previous) - suffix], 0, len(markdown) - suffix):
        suffix += step
    start, suffix = max(0, start - 1), max(0, suffix - 1)
    if start + suffix <= len(previous) // 2:
        return compute_stats(markdown)
    removed = compute_stats(previous[start:len(previous) - suffix])
    inserted = compute_stats(markdown[start:len(markdown) - suffix])
    return {key: stats[key] - removed[key] + inserted[key] for key in stats}
