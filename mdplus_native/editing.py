"""Native writing commands and contextual controls for RichEditor."""

from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict
import re
import uuid

from pygments.lexers import get_lexer_by_name
from pygments.lexers.special import TextLexer
from pygments.token import Comment, Error, Generic, Keyword, Name, Number, Operator, String
from pygments.util import ClassNotFound

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import (
    QColor, QFont, QSyntaxHighlighter, QTextBlockFormat, QTextCharFormat,
    QTextCursor, QTextFormat, QTextListFormat, QTextTable,
)
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFormLayout, QInputDialog, QLineEdit, QListWidget, QVBoxLayout,
)

from . import semantic


SLASH_ITEMS = [
    ("h1", "一级标题", "heading title 标题 一级"),
    ("h2", "二级标题", "heading section 标题 二级"),
    ("h3", "三级标题", "heading subsection 标题 三级"),
    ("bullet", "无序列表", "ul bullet list 列表 无序"),
    ("ordered", "有序列表", "ol ordered number 列表 有序"),
    ("task", "任务列表", "todo task checkbox 任务 待办"),
    ("quote", "引用", "quote blockquote 引用"),
    ("table", "表格", "table grid 表格"),
    ("code", "代码块", "code codeblock fence 代码"),
    ("mermaid", "Mermaid 图表", "mermaid diagram flowchart 图表 流程图"),
    ("math", "数学公式块", "math katex latex formula 公式"),
    ("hr", "分割线", "hr divider line 分割线"),
    ("image", "插入图片", "image img photo picture 图片"),
]

_TOKEN_COLORS = (
    (Comment, "#94a3b8", "#68788b"), (Keyword, "#c8a9ff", "#7040a0"),
    (String, "#9bd5ae", "#28713e"), (Number, "#efb78d", "#a45524"),
    (Name.Tag, "#f099bd", "#a13565"), (Name.Attribute, "#a9c8ff", "#325e9b"),
    (Name.Function, "#93c9f5", "#286b9c"), (Name.Class, "#e1c47c", "#876815"),
    (Name.Builtin, "#8bd5cf", "#237b75"), (Name.Constant, "#efb78d", "#a45524"),
    (Operator, "#c8a9ff", "#7040a0"), (Generic.Heading, "#93c9f5", "#286b9c"),
    (Generic.Inserted, "#9bd5ae", "#28713e"), (Generic.Deleted, "#f099bd", "#a13565"),
    (Error, "#ff9e9e", "#b52d36"), (None, "#d9e2ef", "#263445"),
)
_TO_DARK = {QColor(light).rgb(): QColor(dark) for _, dark, light in _TOKEN_COLORS}
_TO_LIGHT = {QColor(dark).rgb(): QColor(light) for _, dark, light in _TOKEN_COLORS}

def filter_slash(query: str):
    query = query.strip().lower()
    return [(key, label) for key, label, keywords in SLASH_ITEMS if not query or query in key or query in label.lower() or query in keywords]


def selected_blocks(cursor):
    block = cursor.document().findBlock(cursor.selectionStart())
    end = cursor.selectionEnd()
    while block.isValid():
        yield block
        block = block.next()
        if not block.isValid() or block.position() >= end:
            break


_HEADING_SIZES = {1: 25.8, 2: 17.25, 3: 15, 4: 13.5, 5: 12, 6: 11.25}


def _lex_lines(lexer, lines):
    """Lex a list of lines once and return (per_line_utf16_spans, multiline_indices)."""
    starts, total = [], 0
    units_list = []
    for value in lines:
        starts.append(total)
        total += len(value) + 1
        if value.isascii() or len(value.encode("utf-16-le")) == len(value) * 2:
            units_list.append(None)
        else:
            u = [0]
            for char in value:
                u.append(u[-1] + (2 if ord(char) > 0xFFFF else 1))
            units_list.append(u)
    source = "\n".join(lines)
    spans = [[] for _ in lines]
    multiline = set()
    n = len(lines)
    for offset, token, value in lexer.get_tokens_unprocessed(source):
        end = min(len(source), offset + len(value))
        first_line = None
        while offset < end:
            line = bisect_right(starts, offset) - 1
            text = lines[line]
            start = offset - starts[line]
            finish = min(len(text), end - starts[line])
            if first_line is None:
                first_line = line
            elif line != first_line:
                multiline.add(first_line)
                multiline.add(line)
            if start < finish:
                u = units_list[line]
                if u is None:
                    spans[line].append((start, finish - start, token))
                else:
                    spans[line].append((u[start], u[finish] - u[start], token))
            offset = starts[line] + len(text) + 1
            if offset < end and line + 1 < n:
                multiline.add(line)
                multiline.add(line + 1)
    return spans, multiline


class CodeHighlighter(QSyntaxHighlighter):
    """Language lexing and theme colors affect layout, never semantic history."""

    def __init__(self, document):
        super().__init__(document)
        self.code_families = ["Consolas"]
        self.scale = 1.0
        self.dark = False
        self.link_color = "#a63823"
        self._lexers = OrderedDict()
        self._lexed = OrderedDict()
        self._lex_doc = None
        self._table_cache_key = None
        self._table_ranges = ()
        self._table_nested = False
        self._table_hint = 0
        self._has_themed_blocks = False
        self.has_fences = False
        self.has_heading_rules = False
        self.has_quotes = False
        self.formats = {}
        self.palette_changed = False
        self._colored_view = None
        self._active_hint = None

    def setDocument(self, doc):  # noqa: N802
        self._lexed.clear()
        self._lex_doc = doc
        self._table_cache_key = None
        self._table_ranges = ()
        self._table_nested = False
        self._table_hint = 0
        self._colored_view = None
        self._active_hint = None
        super().setDocument(doc)

    def rehighlight(self):  # noqa: N802
        doc = self.document()
        hint = getattr(doc, "_mdplus_highlight_hint", None) if doc is not None else None
        if hint is not None and hint[0] == doc.revision():
            self._active_hint = hint[1:]
            if hint[3]:
                self._refresh_table_ranges(doc)
        else:
            self._active_hint = None
        try:
            super().rehighlight()
        finally:
            if self._active_hint is not None and doc is not None:
                doc._mdplus_highlight_hint = (doc.revision(), *self._active_hint)
            self._active_hint = None

    def rehighlight_range(self, first_block, last_block):
        """Highlight only newly materialized blocks without touching the rest of the document."""
        doc = self.document()
        if doc is None or first_block is None or last_block is None:
            return
        hint = getattr(doc, "_mdplus_highlight_hint", None)
        if hint is not None and hint[0] == doc.revision():
            self._active_hint = hint[1:]
        else:
            self._active_hint = None
        self._refresh_table_ranges(doc)
        try:
            end_num = last_block.blockNumber()
            block = first_block
            while block.isValid() and block.blockNumber() <= end_num:
                self.rehighlightBlock(block)
                block = block.next()
        finally:
            if self._active_hint is not None:
                doc._mdplus_highlight_hint = (doc.revision(), *self._active_hint)
            self._active_hint = None

    def _refresh_table_ranges(self, doc):
        self._table_cache_key = (doc, doc.revision())
        self._table_hint = 0
        self._table_nested = False
        ranges = []
        for frame in doc.rootFrame().childFrames():
            if not isinstance(frame, QTextTable) or frame.childFrames():
                self._table_nested = True
                break
            rows = frame.rows()
            first_pos = frame.firstPosition()
            last_pos = frame.lastPosition()
            has_header = frame.format().headerRowCount() > 0
            row1_pos = (frame.cellAt(1, 0).firstPosition() if rows > 1 else last_pos + 1) if has_header else first_pos
            ranges.append((first_pos, row1_pos, last_pos))
        self._table_ranges = tuple(ranges)

    def _heading_format(self, level):
        key = ("heading", level)
        fmt = self.formats.get(key)
        if fmt is None:
            fmt = QTextCharFormat()
            fmt.setFontPointSize(_HEADING_SIZES[level] * self.scale)
            fmt.setFontWeight(QFont.Weight.DemiBold)
            fmt.setFontLetterSpacingType(QFont.SpacingType.PercentageSpacing)
            fmt.setFontLetterSpacing(96.5 if level == 1 else 97.5)
            self.formats[key] = fmt
        return fmt

    def _table_format(self, header):
        key = ("table", header)
        fmt = self.formats.get(key)
        if fmt is None:
            fmt = QTextCharFormat()
            fmt.setFontPointSize((10.58 if header else 11.25) * self.scale)
            if header:
                fmt.setFontWeight(QFont.Weight.DemiBold)
            self.formats[key] = fmt
        return fmt

    def _table_row_info(self, block):
        """Return None outside tables, True in header row 0, False in body rows."""
        if self._active_hint is None:
            doc = self.document()
            key = (doc, doc.revision())
            if self._table_cache_key != key:
                self._refresh_table_ranges(doc)
        if self._table_nested:
            table = QTextCursor(block).currentTable()
            return None if table is None else (table.format().headerRowCount() > 0 and table.cellAt(block.position()).row() == 0)
        ranges = self._table_ranges
        if not ranges:
            return None
        pos = block.position()
        idx = self._table_hint
        count = len(ranges)
        while idx < count and pos > ranges[idx][2]:
            idx += 1
        if idx == count:
            self._table_hint = count - 1
            return None
        while idx > 0 and pos < ranges[idx][0]:
            idx -= 1
        self._table_hint = idx
        first_pos, row1_pos, last_pos = ranges[idx]
        if first_pos <= pos <= last_pos:
            return pos < row1_pos
        return None

    def set_theme(self, dark, accent=None):
        accent = accent or ("#ffb99a" if dark else "#a63823")
        if self.dark == bool(dark) and accent == self.link_color:
            return False
        self.dark, self.link_color = bool(dark), accent
        self.formats.clear()
        self.palette_changed = self._has_themed_blocks
        self._colored_view = None
        return self.palette_changed

    def recolor_view(self, editor):
        first, last = editor._blocks_in_band(editor.viewport().rect())
        visible = first.position(), last.position(), self.document().revision()
        previous = self._colored_view
        if visible == previous:
            return
        self._colored_view = visible
        colors = _TO_DARK if self.dark else _TO_LIGHT
        start, end = None, 0
        block = first
        while block.isValid() and block.position() <= last.position():
            if previous and previous[2] == visible[2] and previous[0] <= block.position() <= previous[1]:
                block = self.document().findBlock(previous[1]).next()
                continue
            if block.userState() >= 0:
                layout = block.layout()
                ranges = layout.formats()
                changed = False
                for span in ranges:
                    fmt = span.format
                    if fmt.underlineStyle() == QTextCharFormat.UnderlineStyle.SingleUnderline:
                        ink = QColor(self.link_color)
                        if ink != fmt.foreground().color():
                            fmt.setForeground(ink)
                            ink.setAlpha(52)
                            fmt.setUnderlineColor(ink)
                            changed = True
                    elif color := colors.get(fmt.foreground().color().rgb()):
                        fmt.setForeground(color)
                        if fmt.background().style() != Qt.BrushStyle.NoBrush:
                            fmt.setBackground(self._inline_code_bg())
                        changed = True
                    span.format = fmt
                if changed:
                    layout.setFormats(ranges)
                    start = block.position() if start is None else start
                    end = block.position() + block.length()
            block = block.next()
        if start is not None:
            self.document().markContentsDirty(start, end - start)

    def code_font(self):
        font = QFont()
        font.setFamilies(self.code_families)
        font.setPointSizeF(11 * self.scale)
        return font

    def _inline_code_bg(self):
        from PySide6.QtGui import QPalette
        app = QApplication.instance()
        if app is not None:
            btn = app.palette().color(QPalette.ColorRole.Button)
            if btn.isValid():
                return btn
        return QColor("#252c36" if self.dark else "#f1f3f7")

    def _format(self, token=None, inline=False):
        key = token, inline
        if key in self.formats:
            return self.formats[key]
        fmt = QTextCharFormat()
        fmt.setFont(self.code_font())
        if inline:
            fmt.setBackground(self._inline_code_bg())
        color = "#d9e2ef" if self.dark else "#263445"
        if token is not None:
            for family, dark, light in _TOKEN_COLORS:
                if family is None or token in family:
                    color = dark if self.dark else light
                    break
        fmt.setForeground(QColor(color))
        self.formats[key] = fmt
        return fmt

    def _lexer(self, language):
        language = language.split(maxsplit=1)[0].lower() if language.strip() else "text"
        lexer = self._lexers.get(language)
        if lexer is None:
            try:
                lexer = get_lexer_by_name(language, stripnl=False, ensurenl=False)
            except ClassNotFound:
                lexer = TextLexer(stripnl=False, ensurenl=False)
            self._lexers[language] = lexer
            while len(self._lexers) > 32:
                self._lexers.popitem(last=False)
        else:
            self._lexers.move_to_end(language)
        return lexer

    def _code_spans(self, block):
        language = str(block.blockFormat().property(semantic.CODE_LANGUAGE) or "")
        spans, _propagate = self._code_spans_and_propagate(block, language, block.text())
        return spans

    def _code_spans_and_propagate(self, block, language, text):
        doc = self.document()
        if doc is not self._lex_doc:
            self._lexed.clear()
            self._lex_doc = doc
        revision = doc.revision()
        identity = str(block.blockFormat().property(semantic.CODE_ID) or block.position())
        key = identity, language
        bnum = block.blockNumber()
        entry = self._lexed.get(key)

        # Case 1: Same document revision and block falls inside cached run.
        if entry is not None and entry["revision"] == revision:
            idx = bnum - entry["first_block"]
            if 0 <= idx < len(entry["lines"]) and entry["lines"][idx] == text:
                self._lexed.move_to_end(key)
                return entry["spans"][idx], entry["changed_after"][idx]

        # Case 2: Incremental single-line edit fast path with 3-line convergence check.
        if (entry is not None and entry["doc_blocks"] == doc.blockCount()
                and entry["first_block"] <= bnum < entry["first_block"] + len(entry["lines"])):
            first_block = entry["first_block"]
            idx = bnum - first_block
            n = len(entry["lines"])
            first = doc.findBlockByNumber(first_block)
            prev_of_first = first.previous()
            if (first.isValid()
                    and str(first.blockFormat().property(semantic.CODE_ID) or first.position()) == identity
                    and (not prev_of_first.isValid() or str(prev_of_first.blockFormat().property(semantic.CODE_ID) or prev_of_first.position()) != identity)
                    and idx not in entry["multiline"]
                    and (idx - 1) not in entry["multiline"]
                    and (idx + 1) not in entry["multiline"]
                    and (idx == 0 or block.previous().text() == entry["lines"][idx - 1])
                    and (idx + 1 == n or block.next().text() == entry["lines"][idx + 1])):
                lo = max(0, idx - 1)
                hi = min(n, idx + 2)
                window = list(entry["lines"][lo:hi])
                window[idx - lo] = text
                win_spans, win_multiline = _lex_lines(self._lexer(language), window)
                if (not win_multiline
                        and (lo == idx or win_spans[0] == entry["spans"][lo])
                        and (hi - 1 == idx or win_spans[-1] == entry["spans"][hi - 1])):
                    entry["lines"][idx] = text
                    entry["spans"][idx] = win_spans[idx - lo]
                    entry["revision"] = revision
                    entry["changed_after"][idx] = False
                    self._lexed.move_to_end(key)
                    return entry["spans"][idx], False

        # Case 3: Full-block lex with exact per-line convergence propagation.
        first = block
        while first.previous().isValid() and str(first.previous().blockFormat().property(semantic.CODE_ID) or first.previous().position()) == identity:
            first = first.previous()
        first_num = first.blockNumber()
        new_lines = []
        current = first
        while current.isValid() and str(current.blockFormat().property(semantic.CODE_ID) or current.position()) == identity:
            new_lines.append(current.text())
            current = current.next()
        new_spans, new_multiline = _lex_lines(self._lexer(language), new_lines)
        n = len(new_spans)
        changed_after = [False] * n
        if entry is not None and entry["first_block"] == first_num:
            old_spans = entry["spans"]
            old_n = len(old_spans)
            delta = n - old_n
            any_later = False
            for i in range(n - 1, -1, -1):
                changed_after[i] = any_later
                old_i = i - delta if i > bnum - first_num else i
                if not (0 <= old_i < old_n and new_spans[i] == old_spans[old_i]):
                    any_later = True
        self._lexed[key] = {
            "revision": revision,
            "doc_blocks": doc.blockCount(),
            "first_block": first_num,
            "lines": new_lines,
            "spans": new_spans,
            "multiline": new_multiline,
            "changed_after": changed_after,
        }
        self._lexed.move_to_end(key)
        while len(self._lexed) > 16:
            self._lexed.popitem(last=False)
        idx = bnum - first_num
        return new_spans[idx], changed_after[idx]

    def highlightBlock(self, text):  # noqa: N802
        active_hint = self._active_hint
        if active_hint is not None:
            if len(active_hint) == 5:
                has_code, has_headings, has_tables, has_quotes, styled_blocks = active_hint
            else:
                has_code, has_headings, has_tables, styled_blocks = active_hint
                has_quotes = False
            if has_quotes:
                self.has_quotes = True
            if not (has_code or has_headings or has_tables or styled_blocks):
                return
        else:
            doc = self.document()
            hint = getattr(doc, "_mdplus_highlight_hint", None)
            if hint is not None and hint[0] == doc.revision():
                if len(hint) == 6:
                    _, has_code, has_headings, has_tables, has_quotes, styled_blocks = hint
                else:
                    _, has_code, has_headings, has_tables, styled_blocks = hint
                    has_quotes = False
                if has_quotes:
                    self.has_quotes = True
                if not (has_code or has_headings or has_tables or styled_blocks):
                    return
            else:
                has_code = has_headings = has_tables = True
                styled_blocks = None

        block = self.currentBlock()
        bf = block.blockFormat() if (has_code or has_headings) else None
        if has_code and bf.property(semantic.KIND) == "code":
            self.has_fences = True
            self._has_themed_blocks = True
            self.setFormat(0, block.length() - 1, self._format())
            language = str(bf.property(semantic.CODE_LANGUAGE) or "")
            if isinstance(self._lexer(language), TextLexer):
                self.setCurrentBlockState(0)
                return
            prev_state = block.userState()
            spans, propagate = self._code_spans_and_propagate(block, language, text)
            for start, length, token in spans:
                self.setFormat(start, length, self._format(token))
            if propagate:
                self.setCurrentBlockState(2 if prev_state == 1 else 1)
            else:
                self.setCurrentBlockState(prev_state if prev_state in (1, 2) else 1)
            return

        if block.userState() != -1:
            self.setCurrentBlockState(-1)
        length = block.length() - 1
        if has_headings:
            heading = bf.headingLevel()
            if heading:
                if heading == 1:
                    self.has_heading_rules = True
                self.setFormat(0, length, self._heading_format(heading))
        if bf is None:
            bf = block.blockFormat()
        if bf.property(semantic.QUOTE) or bf.property(QTextFormat.Property.BlockQuoteLevel):
            self.has_quotes = True
        if has_tables:
            table_header = self._table_row_info(block)
            if table_header is not None:
                self.setFormat(0, length, self._table_format(table_header))
        if styled_blocks is not None and block.blockNumber() not in styled_blocks:
            return
        if length <= 0:
            return
        block_pos = block.position()
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                cf = fragment.charFormat()
                if cf.property(semantic.INLINE_CODE):
                    self._has_themed_blocks = True
                    self.setCurrentBlockState(0)
                    self.setFormat(fragment.position() - block_pos, fragment.length(), self._format(inline=True))
                if cf.isAnchor():
                    self._has_themed_blocks = True
                    self.setCurrentBlockState(0)
                    start = fragment.position() - block_pos
                    link = self.format(start)
                    ink = QColor(self.link_color)
                    link.setForeground(ink)
                    ink.setAlpha(52)
                    link.setUnderlineColor(ink)
                    link.setUnderlineStyle(QTextCharFormat.UnderlineStyle.SingleUnderline)
                    self.setFormat(start, fragment.length(), link)
            iterator += 1


class WritingTools:
    def __init__(self, editor):
        self.editor = editor
        self.slash = QListWidget(editor.viewport())
        self.slash.setObjectName("slashMenu")
        self.slash.setAccessibleName("插入内容")
        self.slash.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slash.itemClicked.connect(lambda item: editor.execute_slash(item.data(Qt.ItemDataRole.UserRole)))
        self.slash.hide()
        self.query = None
        self.timer = QTimer(editor)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.update)
        editor.selectionChanged.connect(self.schedule)
        editor.cursorPositionChanged.connect(self.schedule)
        editor.textChanged.connect(self.schedule)
        editor.verticalScrollBar().valueChanged.connect(self.scrolled)
        editor.horizontalScrollBar().valueChanged.connect(self.scrolled)

    def scrolled(self, _value):
        if self.slash.isVisible():
            self.schedule()

    def schedule(self, *args):
        self.timer.start(0)

    def update(self):
        editor = self.editor
        if editor.isReadOnly() or getattr(editor, "_composing", False) or not editor.isVisible():
            self.slash.hide()
            return
        trigger = editor.slash_trigger()
        if trigger:
            cursor = editor.textCursor()
            current_key = (cursor.blockNumber(), cursor.block().text())
            if getattr(self, "_dismissed_slash", None) == current_key:
                self.slash.hide()
                return
            self._dismissed_slash = None
            query = trigger["query"]
            if self.query != query:
                self.slash.clear()
                for key, label in filter_slash(query):
                    self.slash.addItem(label)
                    self.slash.item(self.slash.count() - 1).setData(Qt.ItemDataRole.UserRole, key)
                self.slash.setCurrentRow(0)
            self.query = query
            if self.slash.count():
                rect = editor.cursorRect()
                self.slash.resize(240, min(290, self.slash.count() * 28 + 8))
                self.slash.move(max(0, min(rect.left(), editor.viewport().width() - 240)), max(0, min(rect.bottom() + 6, editor.viewport().height() - self.slash.height())))
                self.slash.show()
                self.slash.raise_()
                return
        self._dismissed_slash = None
        self.query = None
        self.slash.hide()

    def key(self, event):
        if not self.slash.isVisible() or self.editor._composing:
            return False
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            delta = 1 if event.key() == Qt.Key.Key_Down else -1
            self.slash.setCurrentRow((self.slash.currentRow() + delta) % self.slash.count())
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab):
            item = self.slash.currentItem()
            if item:
                self.editor.execute_slash(item.data(Qt.ItemDataRole.UserRole))
        elif event.key() == Qt.Key.Key_Escape:
            cursor = self.editor.textCursor()
            self._dismissed_slash = (cursor.blockNumber(), cursor.block().text())
            self.slash.hide()
        else:
            return False
        return True


_BLOCK_INPUT_RULES = (
    ("heading", re.compile(r"^(#{1,6})\s$")),
    ("quote", re.compile(r"^\s*>\s$")),
    ("bullet", re.compile(r"^\s*([-+*])\s$")),
    ("ordered", re.compile(r"^\s*(\d{1,9})\.\s$")),
    ("task", re.compile(r"^\[([ xX])\]\s$")),
    ("code", re.compile(r"^(`{3,}|~{3,})([a-zA-Z0-9_+#.-]*)\s$")),
    ("hr", re.compile(r"^(?:---|___\s|\*\*\*\s)$")),
    ("table", re.compile(r"^\|(\d{1,3})[xX](\d{1,3})\|\s$")),
    ("math", re.compile(r"^\$\$\s$")),
)
_INLINE_INPUT_RULES = (
    ("bold", re.compile(r"(?<![\w:/\\*])\*\*([^*\n]+)\*\*$"), 2),
    ("bold", re.compile(r"(?<![\w:/\\_])__([^_\n]+)__$"), 2),
    ("italic", re.compile(r"(?<![\w:/\\*])\*([^*\n]+)\*$"), 1),
    ("italic", re.compile(r"(?<![\w:/\\_])_([^_\n]+)_$"), 1),
    ("strike", re.compile(r"(?<![\w:/\\~])~~([^~\n]+)~~$"), 2),
    ("strike", re.compile(r"(?<![\w:/\\~])~([^~\n]+)~$"), 1),
    ("code", re.compile(r"(?<![\\`])`([^`\n]+)`$"), 1),
    ("math", re.compile(r"(?<![\\$])\$([^$\n]+)\$$"), 1),
)


class EditingMixin:
    def apply_input_rule(self, *, ending=""):
        """Apply the production Markdown typing rules as one reversible edit."""
        cursor = self.textCursor()
        if (self._composing or cursor.hasSelection() or self.isReadOnly()
                or cursor.positionInBlock() > 1000 or cursor.blockFormat().property(semantic.KIND) == "code"):
            return False
        prefix = cursor.block().text().encode("utf-16-le")[:cursor.positionInBlock() * 2].decode("utf-16-le")
        if len(prefix) > 500:
            return False
        text = prefix + ending
        block = None
        if not cursor.currentTable():
            for name, pattern in _BLOCK_INPUT_RULES:
                match = pattern.fullmatch(text)
                if match is not None:
                    if name == "task" and cursor.block().textList() is None:
                        continue
                    if name == "table" and not 1 <= int(match[1]) * max(2, int(match[2])) <= 10000:
                        continue
                    block = (name, match)
                    break
        if block:
            name, match = block
            level = cursor.blockFormat().headingLevel()
            quote = int(cursor.blockFormat().property(semantic.QUOTE) or 0)
            cursor.beginEditBlock()
            cursor.setPosition(cursor.block().position(), QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            self.setTextCursor(cursor)
            if name == "heading":
                self.set_heading(min(6, level + len(match[1])))
            elif name == "quote":
                self.set_quote(quote + 1)
            elif name in ("bullet", "ordered"):
                self.set_list(name, start=int(match[1]) if name == "ordered" else 1)
            elif name == "task":
                fmt = cursor.blockFormat()
                fmt.setMarker(QTextBlockFormat.MarkerType.Checked if match[1].lower() == "x" else QTextBlockFormat.MarkerType.Unchecked)
                cursor.setBlockFormat(fmt)
            elif name == "code":
                if match[2].casefold() == "mermaid":
                    self.insert_special("mermaid", "", True)
                else:
                    self.insert_code_block(language=match[2])
            elif name == "hr":
                self.execute_slash("hr")
            elif name == "table":
                self.insert_table(max(2, int(match[2])), int(match[1]))
            elif name == "math":
                self.insert_special("math", "", True)
            cursor.endEditBlock()
            self._input_rule_state = (self.document().revision(), self.textCursor().position())
            return True
        if ending or self.currentCharFormat().property(semantic.INLINE_CODE):
            return False
        for name, pattern, delimiters in _INLINE_INPUT_RULES:
            match = pattern.search(text)
            if match is None or "\ufffc" in match[1] or not match[1].strip():
                continue
            start = cursor.block().position() + len(prefix[:match.start()].encode("utf-16-le")) // 2
            before = QTextCharFormat(self.currentCharFormat())
            cursor.beginEditBlock()
            cursor.setPosition(self.textCursor().position() - delimiters)
            cursor.setPosition(self.textCursor().position(), QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.setPosition(start)
            cursor.setPosition(start + delimiters, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.setPosition(start)
            cursor.setPosition(start + len(match[1].encode("utf-16-le")) // 2, QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(cursor)
            if name == "math":
                self.insert_special("math", match[1], False)
                cursor = self.textCursor()
            else:
                self.toggle_mark(name)
                cursor.clearSelection()
                cursor.setCharFormat(before)
                self.setTextCursor(cursor)
            cursor.endEditBlock()
            self._input_rule_state = (self.document().revision(), self.textCursor().position())
            return True
        return False

    def link_range(self):
        cursor = self.textCursor()
        position = cursor.selectionStart()
        block = self.document().findBlock(position)
        runs = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            fmt = fragment.charFormat()
            if fmt.isAnchor() and fmt.anchorHref():
                href, title = fmt.anchorHref(), str(fmt.property(semantic.LINK_TITLE) or "")
                if runs and runs[-1]["to"] == fragment.position() and runs[-1]["href"] == href and runs[-1]["title"] == title:
                    runs[-1]["to"] += fragment.length()
                else:
                    runs.append({"from": fragment.position(), "to": fragment.position() + fragment.length(), "href": href, "title": title})
            iterator += 1
        for item in runs:
            if item["from"] <= position < item["to"] or (not cursor.hasSelection() and position == item["to"]):
                return item
        return None

    def apply_link(self, href: str, title: str | None = None, *, label: str | None = None) -> bool:
        href = href.strip()
        if re.match(r"(?i)^(?:javascript|vbscript|data):", href):
            self.errorOccurred.emit("不支持此链接协议")
            return False
        if not href:
            return self.remove_link()
        cursor = self.textCursor()
        existing = self.link_range()
        if not cursor.hasSelection() and existing:
            cursor.setPosition(existing["from"])
            cursor.setPosition(existing["to"], QTextCursor.MoveMode.KeepAnchor)
        if cursor.blockFormat().property(semantic.CODE_ID) or not cursor.hasSelection() and label is None:
            return False
        fmt = QTextCharFormat()
        fmt.setAnchor(True)
        fmt.setAnchorHref(href)
        fmt.setProperty(semantic.LINK_REFERENCE, "")
        fmt.setProperty(semantic.LINK_TITLE, title if title is not None else (existing or {}).get("title", ""))
        cursor.beginEditBlock()
        if cursor.hasSelection():
            cursor.mergeCharFormat(fmt)
        else:
            original = cursor.charFormat()
            linked = QTextCharFormat(original)
            linked.merge(fmt)
            cursor.insertText(label or href, linked)
            cursor.setCharFormat(original)
            self.setTextCursor(cursor)
        cursor.endEditBlock()
        self.setFocus()
        return True

    def remove_link(self) -> bool:
        cursor = self.textCursor()
        existing = self.link_range()
        if not cursor.hasSelection() and existing:
            cursor.setPosition(existing["from"])
            cursor.setPosition(existing["to"], QTextCursor.MoveMode.KeepAnchor)
        if not cursor.hasSelection():
            return False
        fmt = QTextCharFormat()
        fmt.setAnchor(False)
        fmt.setAnchorHref("")
        fmt.setProperty(semantic.LINK_REFERENCE, "")
        fmt.setProperty(semantic.LINK_TITLE, "")
        fmt.setFontUnderline(False)
        cursor.beginEditBlock()
        cursor.mergeCharFormat(fmt)
        cursor.endEditBlock()
        self.setFocus()
        return True

    def edit_link(self):
        if self.textCursor().blockFormat().property(semantic.CODE_ID):
            return False
        existing = self.link_range() or {}
        dialog = QDialog(self)
        dialog.setWindowTitle("编辑链接" if existing else "插入链接")
        dialog.resize(440, 175)
        layout = QFormLayout(dialog)
        href = QLineEdit(existing.get("href", ""))
        href.setObjectName("linkHref")
        href.setPlaceholderText("https://…、相对路径、本地路径或 #标题")
        title = QLineEdit(existing.get("title", ""))
        title.setObjectName("linkTitle")
        layout.addRow("地址", href)
        label = None
        if not self.textCursor().hasSelection() and not existing:
            label = QLineEdit()
            label.setPlaceholderText("默认使用链接地址")
            layout.addRow("显示文字", label)
        layout.addRow("标题", title)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        href.setFocus()
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return self.apply_link(href.text(), title.text(), label=label.text() if label else None)
            return False
        finally:
            dialog.deleteLater()

    def activate_link(self):
        link = self.link_range()
        if link:
            self.linkActivated.emit(link["href"])
            return True
        return False

    def set_quote(self, level: int | None = None):
        cursor = self.textCursor()
        if level is None:
            level = 0 if cursor.blockFormat().property(semantic.QUOTE) else 1
        cursor.beginEditBlock()
        for block in selected_blocks(cursor):
            target = QTextCursor(block)
            fmt = block.blockFormat()
            fmt.setProperty(semantic.QUOTE, max(0, level))
            fmt.setProperty(QTextFormat.Property.BlockQuoteLevel, max(0, level))
            fmt.setLeftMargin(24 * max(0, level))
            target.setBlockFormat(fmt)
        cursor.endEditBlock()
        self.setFocus()

    def set_list(self, kind: str | None = "bullet", *, start=1, depth=None):
        if kind not in (None, "bullet", "ordered", "task"):
            raise ValueError("未知列表类型")
        cursor = self.textCursor()
        affected = list(selected_blocks(cursor))
        cursor.beginEditBlock()
        qlist = None
        for block in affected:
            target = QTextCursor(block)
            old = block.textList()
            indent = depth or (old.format().indent() if old else 1)
            fmt = block.blockFormat()
            if kind is None:
                if old:
                    old.remove(block)
                fmt.clearProperty(semantic.LIST)
                fmt.setIndent(0)
                fmt.setMarker(QTextBlockFormat.MarkerType.NoMarker)
            else:
                semantic.set_json(fmt, semantic.LIST, {"kind": "ordered" if kind == "ordered" else "bullet", "depth": indent, "start": start, "loose": False, "continuation": False, "marker": "-"})
                fmt.setHeadingLevel(0)
                fmt.setMarker(QTextBlockFormat.MarkerType.Unchecked if kind == "task" else QTextBlockFormat.MarkerType.NoMarker)
            target.setBlockFormat(fmt)
            if kind:
                if qlist is None:
                    lf = QTextListFormat()
                    lf.setIndent(indent)
                    lf.setStart(start)
                    lf.setStyle(QTextListFormat.Style.ListDecimal if kind == "ordered" else QTextListFormat.Style.ListDisc)
                    qlist = target.createList(lf)
                else:
                    qlist.add(block)
        cursor.endEditBlock()
        self.setFocus()

    def toggle_task(self, position: int | None = None):
        cursor = QTextCursor(self.document().findBlock(position)) if position is not None else self.textCursor()
        fmt = cursor.blockFormat()
        if fmt.marker() not in (QTextBlockFormat.MarkerType.Checked, QTextBlockFormat.MarkerType.Unchecked):
            return False
        fmt.setMarker(QTextBlockFormat.MarkerType.Unchecked if fmt.marker() == QTextBlockFormat.MarkerType.Checked else QTextBlockFormat.MarkerType.Checked)
        cursor.beginEditBlock()
        cursor.setBlockFormat(fmt)
        cursor.endEditBlock()
        return True

    def code_context(self, position=None):
        block = self.document().findBlock(position) if position is not None else self.textCursor().block()
        if block.blockFormat().property(semantic.KIND) != "code":
            return None
        identity = block.blockFormat().property(semantic.CODE_ID)
        first, last = block, block
        while first.previous().isValid() and first.previous().blockFormat().property(semantic.CODE_ID) == identity:
            first = first.previous()
        while last.next().isValid() and last.next().blockFormat().property(semantic.CODE_ID) == identity:
            last = last.next()
        text, current = [], first
        while current.isValid():
            text.append(current.text())
            if current == last:
                break
            current = current.next()
        return {"from": first.position(), "to": last.position() + last.length() - 1, "source": "\n".join(text), "language": str(first.blockFormat().property(semantic.CODE_LANGUAGE) or ""), "id": identity}

    def insert_code_block(self, source: str | None = None, language=""):
        cursor = self.textCursor()
        if source is None:
            source = cursor.selectedText().replace("\u2029", "\n") if cursor.hasSelection() else cursor.block().text()
        cursor.beginEditBlock()
        if not cursor.hasSelection():
            cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        start = cursor.selectionStart()
        cursor.removeSelectedText()
        identity = uuid.uuid4().hex
        original = cursor.blockFormat()
        group = str(original.property(semantic.GROUP) or "")
        lines = source.split("\n")
        for index, line in enumerate(lines):
            if index:
                cursor.insertBlock()
            fmt = QTextBlockFormat()
            fmt.setProperty(semantic.GROUP, group)
            if index == 0 and original.hasProperty(semantic.SOURCE_META):
                fmt.setProperty(semantic.SOURCE_META, original.property(semantic.SOURCE_META))
            fmt.setProperty(semantic.KIND, "code")
            fmt.setProperty(semantic.CODE_ID, identity)
            fmt.setProperty(semantic.CODE_LANGUAGE, language)
            fmt.setProperty(semantic.CODE_FENCE, "```")
            fmt.setProperty(QTextFormat.Property.BlockCodeLanguage, language)
            semantic.style_fenced_line(fmt, first=index == 0, last=index == len(lines) - 1)
            cursor.setBlockFormat(fmt)
            char = QTextCharFormat()
            char.setFontFamilies(["Consolas"])
            char.setFontFixedPitch(True)
            cursor.insertText(line, char)
            cursor.setCharFormat(char)
        semantic.refresh_fence_edges(self.document(), start, cursor.position())
        cursor.endEditBlock()
        self.setTextCursor(cursor)
        self.setFocus()

    def choose_code_language(self, position=None):
        block = self.document().findBlock(position) if position is not None else self.textCursor().block()
        fmt = block.blockFormat()
        identity = fmt.property(semantic.CODE_ID)
        if not identity or self.property("mdplus_composing") or self.isReadOnly():
            return
        current = str(fmt.property(semantic.CODE_LANGUAGE) or "")
        choices = list(dict.fromkeys([current, "", "text", "python", "typescript", "javascript", "json",
                                      "rust", "cpp", "html", "css", "bash", "sql", "mermaid"]))
        dialog = QInputDialog(self)
        dialog.setWindowTitle("更改代码语言")
        dialog.setLabelText("代码语言")
        dialog.setComboBoxItems(choices)
        dialog.setComboBoxEditable(True)
        dialog.setOkButtonText("确定")
        dialog.setCancelButtonText("取消")
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and block.isValid() and block.blockFormat().property(semantic.CODE_ID) == identity:
                self.set_code_language(dialog.textValue().strip(), block.position())
        finally:
            dialog.deleteLater()

    def set_code_language(self, language: str, position=None):
        context = self.code_context(position)
        if context is None or "\n" in language or "\r" in language or "`" in language or len(language) > 100:
            return False
        if context["language"] == language:
            return True
        cursor = QTextCursor(self.document())
        cursor.setPosition(context["from"])
        cursor.setPosition(context["to"], QTextCursor.MoveMode.KeepAnchor)
        cursor.beginEditBlock()
        if language.lower() == "mermaid":
            self.setTextCursor(cursor)
            self.insert_special("mermaid", context["source"], True)
        else:
            for block in selected_blocks(cursor):
                target = QTextCursor(block)
                fmt = block.blockFormat()
                fmt.setProperty(semantic.CODE_LANGUAGE, language)
                fmt.setProperty(QTextFormat.Property.BlockCodeLanguage, language)
                target.setBlockFormat(fmt)
        cursor.endEditBlock()
        self.setFocus()
        return True

    def copy_code(self, position=None):
        context = self.code_context(position)
        if context is None:
            return False
        try:
            QApplication.clipboard().setText(context["source"])
            return True
        except RuntimeError as error:
            self.errorOccurred.emit(f"复制失败：{error}")
            return False

    def table_context(self):
        cursor = self.textCursor()
        table = cursor.currentTable()
        if table is None:
            return None
        cell = table.cellAt(cursor)
        bands, band_index = semantic.table_bands(self.document(), table)
        row_offset = sum(b.rows() for b in bands[:band_index])
        total_rows = row_offset + sum(b.rows() for b in bands[band_index:])
        band_id = table.format().property(semantic.TABLE_BAND)
        if band_id:
            lazy_map = getattr(self.document(), "_mdplus_lazy_tables", None)
            if lazy_map:
                for payload in lazy_map.values():
                    if payload.band_id == band_id:
                        total_rows += max(0, payload.total_rows - payload.next_row)
                        break
        alignment = cell.firstCursorPosition().blockFormat().alignment()
        return {
            "row": row_offset + cell.row(), "col": cell.column(),
            "rows": total_rows, "cols": table.columns(),
            "alignment": "center" if alignment & Qt.AlignmentFlag.AlignHCenter else "right" if alignment & Qt.AlignmentFlag.AlignRight else "left",
        }

    def table_action(self, action: str):
        if hasattr(self, "materialize_all_tables") and self.has_lazy_tables():
            self.materialize_all_tables()
        cursor = self.textCursor()
        table = cursor.currentTable()
        context = self.table_context()
        if context is None:
            return False
        bands, band_index = semantic.table_bands(self.document(), table)
        cell = table.cellAt(cursor)
        local_row, col = cell.row(), cell.column()
        row, total_rows = context["row"], context["rows"]
        if action == "deleteRow" and (row == 0 or total_rows <= 2):
            return False
        if action == "deleteCol" and table.columns() <= 1:
            return False
        allowed = {"addRowBefore", "addRowAfter", "addColBefore", "addColAfter", "deleteRow", "deleteCol", "deleteTable", "alignLeft", "alignCenter", "alignRight"}
        if action not in allowed:
            return False

        def _restyle_from(start_band_index, first_local_row):
            offset = sum(b.rows() for b in bands[:start_band_index])
            for idx in range(start_band_index, len(bands)):
                b = bands[idx]
                semantic.style_table_cells(b, first_local_row if idx == start_band_index else 0, global_row_offset=offset)
                offset += b.rows()

        def _sync_band_column_constraints(target_bands, new_cols):
            if len(target_bands) <= 1:
                return
            from PySide6.QtGui import QTextLength
            pct = 100.0 / max(1, new_cols)
            constraints = [QTextLength(QTextLength.Type.PercentageLength, pct)] * new_cols
            for b in target_bands:
                tf = b.format()
                tf.setColumnWidthConstraints(constraints)
                b.setFormat(tf)

        cursor.beginEditBlock()
        if action == "addRowBefore":
            insert_at = max(1, local_row) if band_index == 0 else local_row
            table.insertRows(insert_at, 1)
            _restyle_from(band_index, insert_at)
        elif action == "addRowAfter":
            table.insertRows(local_row + 1, 1)
            _restyle_from(band_index, local_row + 1)
        elif action == "addColBefore":
            offset = 0
            for b in bands:
                b.insertColumns(col, 1)
                semantic.style_table_cells(b, start_col=col, end_col=col + 1, global_row_offset=offset)
                offset += b.rows()
            _sync_band_column_constraints(bands, bands[0].columns())
        elif action == "addColAfter":
            offset = 0
            for b in bands:
                b.insertColumns(col + 1, 1)
                semantic.style_table_cells(b, start_col=col + 1, end_col=col + 2, global_row_offset=offset)
                offset += b.rows()
            _sync_band_column_constraints(bands, bands[0].columns())
        elif action == "deleteRow":
            if table.rows() == 1 and len(bands) > 1:
                # Removing the sole row of a non-first band deletes that band and its preceding seam.
                is_last = band_index == len(bands) - 1
                remove = QTextCursor(self.document())
                remove.setPosition(table.firstPosition() - 1)
                remove.setPosition(table.lastPosition() + 1, QTextCursor.MoveMode.KeepAnchor)
                remove.removeSelectedText()
                bands.pop(band_index)
                if is_last and bands:
                    tf = bands[-1].format()
                    tf.setBottomMargin(36)
                    bands[-1].setFormat(tf)
                if band_index < len(bands):
                    _restyle_from(band_index, 0)
                dest_band = bands[min(band_index, len(bands) - 1)]
                dest_row = 0 if band_index < len(bands) else dest_band.rows() - 1
                self.setTextCursor(dest_band.cellAt(dest_row, min(col, dest_band.columns() - 1)).firstCursorPosition())
            else:
                table.removeRows(local_row, 1)
                _restyle_from(band_index, local_row)
                self.setTextCursor(table.cellAt(min(local_row, table.rows() - 1), min(col, table.columns() - 1)).firstCursorPosition())
        elif action == "deleteCol":
            for b in bands:
                b.removeColumns(col, 1)
            _sync_band_column_constraints(bands, bands[0].columns())
        elif action == "deleteTable":
            cursor.setPosition(bands[0].firstPosition() - 1)
            cursor.setPosition(bands[-1].lastPosition() + 1, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        else:
            alignment = {"alignLeft": Qt.AlignmentFlag.AlignLeft, "alignCenter": Qt.AlignmentFlag.AlignHCenter, "alignRight": Qt.AlignmentFlag.AlignRight}[action]
            for b in bands:
                for index in range(b.rows()):
                    target = b.cellAt(index, col).firstCursorPosition()
                    end = b.cellAt(index, col).lastCursorPosition().position()
                    target.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                    fmt = QTextBlockFormat()
                    fmt.setAlignment(alignment)
                    target.mergeBlockFormat(fmt)
        cursor.endEditBlock()
        self.setFocus()
        return True

    def slash_trigger(self):
        cursor = self.textCursor()
        if (cursor.hasSelection() or cursor.currentTable() or cursor.blockFormat().property(semantic.KIND) == "code"
                or cursor.blockFormat().headingLevel() or self._composing):
            return None
        if cursor.positionInBlock() != cursor.block().length() - 1:
            return None
        match = re.fullmatch(r"/([a-zA-Z0-9\u4e00-\u9fff_-]{0,20})", cursor.block().text())
        return {"from": cursor.block().position(), "to": cursor.position(), "query": match[1]} if match else None

    def filter_slash(self, query):
        return filter_slash(query)

    def execute_slash(self, command: str):
        if command not in {item[0] for item in SLASH_ITEMS} or self._composing:
            return False
        trigger = self.slash_trigger()
        cursor = self.textCursor()
        cursor.beginEditBlock()
        if trigger:
            cursor.setPosition(trigger["from"])
            cursor.setPosition(trigger["to"], QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            self.setTextCursor(cursor)
        if command in ("h1", "h2", "h3"):
            self.set_heading(int(command[1]))
        elif command in ("bullet", "ordered", "task"):
            self.set_list(command)
        elif command == "quote":
            self.set_quote(1)
        elif command == "table":
            self.insert_table()
        elif command == "code":
            self.insert_code_block("", "")
        elif command == "mermaid":
            self.insert_special("mermaid", "graph TD\n  A[开始] --> B[结束]")
        elif command == "math":
            self.insert_special("math", "E = mc^2")
        elif command == "hr":
            from PySide6.QtGui import QTextLength
            fmt = self.textCursor().blockFormat()
            fmt.setProperty(semantic.KIND, "hr")
            fmt.setProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth,
                            QTextLength(QTextLength.Type.PercentageLength, 100))
            target = self.textCursor()
            target.setBlockFormat(fmt)
            target.insertBlock(QTextBlockFormat())
            self.setTextCursor(target)
        elif command == "image":
            self.imageInsertRequested.emit(self.capture_position())
        cursor.endEditBlock()
        self.writing_tools.slash.hide()
        self.setFocus()
        return True
