"""CommonMark source blocks mapped to undoable Qt structure.

Markdown-it supplies the syntax tree and source ranges. Qt is only the editable
layout: neither Qt's Markdown reader nor its writer defines persisted Markdown.
Unchanged source groups retain their raw text; changed groups use the explicit
serializer below, including list starts/spacing, link titles, code and alignment.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import threading
import uuid

from markdown_it import MarkdownIt
from markdown_it.common.normalize_url import validateLink as _validate_link
from markdown_it.common.utils import isStrSpace as _is_str_space, mdTrim as _md_trim
from markdown_it.rules_block.reference import reference as _markdown_reference
from markdown_it.rules_block.table import (
    MAX_AUTOCOMPLETED_CELLS as _MAX_TABLE_AUTO,
    escapedSplit as _table_escaped_split,
    headerLineRe as _TABLE_HEADER_RE,
    table as _markdown_table,
)
from markdown_it.rules_core.text_join import _join_text_tokens as _join_inline_text
from markdown_it.rules_inline.image import image as _markdown_image
from markdown_it.rules_inline.link import link as _markdown_link
from markdown_it.token import Token as _MdToken
from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor, QFont, QTextBlockFormat, QTextCharFormat, QTextCursor,
    QTextDocument, QTextFormat, QTextFrameFormat, QTextImageFormat, QTextLength, QTextListFormat,
    QTextTable, QTextTableFormat,
)

from .document import SpecialNode


_BASE = int(QTextFormat.Property.UserProperty) + 800
GROUP = _BASE
KIND = _BASE + 1
QUOTE = _BASE + 2
LIST = _BASE + 3
CODE_ID = _BASE + 4
CODE_LANGUAGE = _BASE + 5
CODE_FENCE = _BASE + 6
LINK_TITLE = _BASE + 7
INLINE_CODE = _BASE + 8
SOFTBREAK = _BASE + 9
SPACER = _BASE + 10
TAIL = _BASE + 11
IMAGE_ALT = _BASE + 12
IMAGE_TITLE = _BASE + 13
EXPLICIT_STRONG = _BASE + 14
SOURCE_META = _BASE + 15
IMAGE_SOURCE = _BASE + 16
LINK_REFERENCE = _BASE + 17
REFERENCE_SCOPE = _BASE + 18
TABLE_BAND = _BASE + 19
TABLE_BAND_SEAM = _BASE + 20
TABLE_LAZY_PLACEHOLDER = _BASE + 21
CODE_SCROLL = _BASE + 22
TABLE_LAZY_START = _BASE + 23

# Partition large Markdown tables into contiguous native QTextTable bands so Qt's
# frame-level layout stays O(band) (~3-4 ms) on typing/undo and paints the first
# screen lazily instead of reshaping all R*C cells on every keystroke.
TABLE_BAND_THRESHOLD = 48
TABLE_BAND_SIZE = 32
TABLE_LAZY_THRESHOLD = 192
TABLE_LAZY_INITIAL_BANDS = 2
_DEFAULT_EST_ROW_HEIGHT = 46.5


@dataclass
class LazyTablePayload:
    """Deferred rows for off-screen bands of a large Markdown table."""
    lazy_id: str
    band_id: str
    group: str
    quote: int
    aligns: list[str]
    raw_rows: list[list[str]]
    row_strings: list[str] | None
    constraints: list
    next_row: int
    total_rows: int
    placeholder_block: int
    est_row_height: float = _DEFAULT_EST_ROW_HEIGHT
    md_env: dict | None = None
    special_format: object = None
    reference_scope: str = ""

    def rows_from(self, start_row: int) -> list[str]:
        start = max(0, min(self.total_rows, int(start_row)))
        if self.row_strings is not None:
            return self.row_strings[start:]
        prefix = "> " * self.quote
        return [
            prefix + "| " + " | ".join(val.replace("|", r"\|") for val in row) + " |"
            for row in self.raw_rows[start:]
        ]

    def remaining_row_strings(self) -> list[str]:
        return self.rows_from(self.next_row)


def _lazy_payload(document, lazy_id: str) -> LazyTablePayload | None:
    lazy_map = getattr(document, "_mdplus_lazy_tables", None)
    if lazy_map and lazy_id in lazy_map:
        return lazy_map[lazy_id]
    archive = getattr(document, "_mdplus_lazy_archive", None)
    if archive and lazy_id in archive:
        return archive[lazy_id]
    return None


def _placeholder_start_row(block, payload: LazyTablePayload) -> int:
    stored = block.blockFormat().property(TABLE_LAZY_START)
    if stored is not None:
        return int(stored)
    return payload.next_row


def sync_lazy_tables_after_history(document) -> None:
    """Keep active _mdplus_lazy_tables synced with live placeholders after Undo/Redo."""
    archive = getattr(document, "_mdplus_lazy_archive", None)
    if not archive:
        return
    from dataclasses import replace as _dc_replace
    active: dict[str, LazyTablePayload] = {}
    block = document.begin()
    while block.isValid():
        lazy_id = block.blockFormat().property(TABLE_LAZY_PLACEHOLDER)
        if lazy_id and lazy_id in archive:
            base = archive[lazy_id]
            start_row = _placeholder_start_row(block, base)
            if start_row < base.total_rows:
                active[lazy_id] = _dc_replace(base, next_row=start_row, placeholder_block=block.blockNumber())
        block = block.next()
    document._mdplus_lazy_tables = active


def has_lazy_tables(document) -> bool:
    return bool(getattr(document, "_mdplus_lazy_tables", None))


def _placeholder_block_format(group, band_id, lazy_id, remaining_rows, est_row_height, start_row: int | None = None):
    fmt = QTextBlockFormat()
    fmt.setProperty(GROUP, group)
    fmt.setProperty(TABLE_BAND, band_id)
    fmt.setProperty(TABLE_LAZY_PLACEHOLDER, lazy_id)
    if start_row is not None:
        fmt.setProperty(TABLE_LAZY_START, int(start_row))
    fmt.setTopMargin(0)
    fmt.setBottomMargin(max(0.0, remaining_rows * est_row_height))
    fmt.setLineHeight(0, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
    return fmt


def _find_placeholder_block(document, payload: LazyTablePayload):
    candidate = document.findBlockByNumber(payload.placeholder_block)
    if candidate.isValid() and candidate.blockFormat().property(TABLE_LAZY_PLACEHOLDER) == payload.lazy_id:
        return candidate
    block = document.begin()
    while block.isValid():
        if block.blockFormat().property(TABLE_LAZY_PLACEHOLDER) == payload.lazy_id:
            payload.placeholder_block = block.blockNumber()
            return block
        block = block.next()
    return None


def _fill_table_band(
    importer, table, raw_rows, row_start, chunk, columns, aligns,
    col_aligns, plain, stripe, header, body, header_code, body_code,
    prefix, md, env, *, compute_strings=True,
):
    cur = table.firstCursorPosition()
    block_num = cur.blockNumber()
    cell_at = table.cellAt
    special_search = _INLINE_SPECIAL_RE.search
    parse_inline = md.inline.parse
    next_block_op = QTextCursor.MoveOperation.NextBlock
    styled_blocks: set[int] = set()
    styled_add = styled_blocks.add
    b_lines: list[str] = []
    all_simple = compute_strings

    for local_row in range(chunk):
        global_row = row_start + local_row
        is_hdr = global_row == 0
        row_style = stripe if (is_hdr or global_row % 2) else plain
        text_fmt = header if is_hdr else body
        code_fmt = header_code if is_hdr else body_code
        row_vals = raw_rows[global_row]
        row_cells = [] if all_simple else None

        for col in range(columns):
            cell_at(local_row, col).setFormat(row_style)
            if local_row or col:
                cur.movePosition(next_block_op)
            cur.setBlockFormat(col_aligns[col])
            val = row_vals[col]
            if not val:
                cur.setCharFormat(text_fmt)
                if all_simple:
                    row_cells.append("")
            elif special_search(val) is None:
                cur.insertText(val, text_fmt)
                if all_simple:
                    if " " in val or "￼" in val:
                        all_simple = False
                    elif ">" in val or "|" in val:
                        row_cells.append(_escape(val).replace("|", r"\|"))
                    else:
                        row_cells.append(val)
            elif len(val) >= 3 and val[0] == "`" and val[-1] == "`" and "`" not in val[1:-1]:
                inner = val[1:-1]
                if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
                    inner = inner[1:-1]
                styled_add(block_num)
                cur.insertText(inner, code_fmt)
                if all_simple:
                    pad = " " if (inner[0] == " " or inner[-1] == " ") else ""
                    cell_md = "`" + pad + inner + pad + "`"
                    if "|" in cell_md:
                        cell_md = cell_md.replace("|", r"\|")
                    row_cells.append(cell_md)
            else:
                children = []
                parse_inline(val, md, env, children)
                children = _join_inline_text(children)
                importer.cursor = cur
                importer.cursor.setCharFormat(text_fmt)
                importer.inline(children)
                cur = importer.cursor
                all_simple = False
            block_num += 1

        if all_simple:
            b_lines.append(prefix + "| " + " | ".join(row_cells) + " |")

    return b_lines, all_simple, styled_blocks


def _canonical_row_strings_if_simple(raw_rows, start_row, prefix):
    """Precompute canonical Markdown lines for deferred rows without building Qt blocks."""
    special_search = _INLINE_SPECIAL_RE.search
    result: list[str] = []
    for row_vals in raw_rows[start_row:]:
        row_cells: list[str] = []
        for val in row_vals:
            if not val:
                row_cells.append("")
            elif special_search(val) is None:
                if " " in val or "￼" in val:
                    return None
                if ">" in val or "|" in val:
                    row_cells.append(_escape(val).replace("|", r"\|"))
                else:
                    row_cells.append(val)
            elif len(val) >= 3 and val[0] == "`" and val[-1] == "`" and "`" not in val[1:-1]:
                inner = val[1:-1]
                if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
                    inner = inner[1:-1]
                pad = " " if (inner[0] == " " or inner[-1] == " ") else ""
                cell_md = "`" + pad + inner + pad + "`"
                if "|" in cell_md:
                    cell_md = cell_md.replace("|", r"\|")
                row_cells.append(cell_md)
            else:
                return None
        result.append(prefix + "| " + " | ".join(row_cells) + " |")
    return result


def materialize_lazy_table(document, lazy_id: str, *, max_bands: int | None = None):
    """Materialize up to max_bands deferred bands for lazy_id inside document."""
    lazy_map = getattr(document, "_mdplus_lazy_tables", None)
    if not lazy_map or lazy_id not in lazy_map:
        return [], set(), None, None, {}
    payload: LazyTablePayload = lazy_map[lazy_id]
    placeholder = _find_placeholder_block(document, payload)
    start_from = _placeholder_start_row(placeholder, payload) if placeholder is not None else payload.total_rows
    if placeholder is None or start_from >= payload.total_rows:
        lazy_map.pop(lazy_id, None)
        return [], set(), None, None, {}
    payload.next_row = start_from
    archive = getattr(document, "_mdplus_lazy_archive", None)
    if archive is None:
        archive = document._mdplus_lazy_archive = {}
    if lazy_id not in archive:
        from dataclasses import replace as _dc_replace
        archive[lazy_id] = _dc_replace(payload)

    columns = len(payload.aligns)
    band_size = TABLE_BAND_SIZE
    remaining_rows = payload.total_rows - payload.next_row
    remaining_bands = (remaining_rows + band_size - 1) // band_size
    bands_to_build = remaining_bands if max_bands is None else min(max_bands, remaining_bands)
    if bands_to_build <= 0:
        return [], set(), None, None, {}

    importer = _Importer(document, payload.special_format)
    importer.group = payload.group
    importer.quote = payload.quote
    importer.reference_scope = payload.reference_scope or str(
        document.rootFrame().frameFormat().property(REFERENCE_SCOPE) or ""
    )

    body, header = QTextCharFormat(), QTextCharFormat()
    header.setFontWeight(QFont.Weight.Bold)
    body_code = QTextCharFormat()
    body_code.setProperty(INLINE_CODE, True)
    body_code.setFontFixedPitch(True)
    body_code.setFontFamilies(["Consolas"])
    header_code = QTextCharFormat(body_code)
    header_code.setFontWeight(QFont.Weight.Bold)
    align = Qt.AlignmentFlag
    align_left = QTextBlockFormat()
    align_left.setProperty(GROUP, payload.group)
    align_left.setLineHeight(120, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
    align_left.setAlignment(align.AlignLeft)
    align_center = QTextBlockFormat(align_left)
    align_center.setAlignment(align.AlignHCenter)
    align_right = QTextBlockFormat(align_left)
    align_right.setAlignment(align.AlignRight)
    col_aligns = [
        align_center if a == "center" else align_right if a == "right" else align_left
        for a in payload.aligns
    ]
    prefix = "> " * payload.quote
    seam_bf = _seam_block_format(payload.group, payload.band_id)
    seam_cf = _seam_char_format()
    next_block_op = QTextCursor.MoveOperation.NextBlock
    md = _cached_parser()
    env = payload.md_env if payload.md_env is not None else {}

    new_tables: list[QTextTable] = []
    new_styled: set[int] = set()
    new_band_lines: dict[int, list[str]] = {}
    plain = stripe = None

    # Use placeholder block as the insertion seam right after the previous band.
    cursor = QTextCursor(placeholder)
    first_new_block_num = None
    last_new_block_num = None

    cursor.beginEditBlock()
    try:
        for step in range(bands_to_build):
            row_start = payload.next_row
            chunk = min(band_size, payload.total_rows - row_start)
            is_last = row_start + chunk >= payload.total_rows
            cursor.setBlockFormat(seam_bf)
            cursor.setCharFormat(seam_cf)
            tf = table_format(payload.group)
            tf.setProperty(QUOTE, payload.quote)
            tf.setProperty(TABLE_BAND, payload.band_id)
            tf.setColumnWidthConstraints(payload.constraints)
            tf.setTopMargin(0)
            tf.setBottomMargin(36 if is_last else 0)
            tf.setBorder(0)
            tf.setHeaderRowCount(0)
            table = cursor.insertTable(chunk, columns, tf)
            new_tables.append(table)
            if first_new_block_num is None:
                first_new_block_num = table.firstCursorPosition().block().blockNumber()
            if plain is None:
                first_cell = table.cellAt(0, 0)
                plain, stripe = _table_cell_style(first_cell, False), _table_cell_style(first_cell, True)

            b_lines, ok, styled = _fill_table_band(
                importer, table, payload.raw_rows, row_start, chunk, columns,
                payload.aligns, col_aligns, plain, stripe, header, body,
                header_code, body_code, prefix, md, env,
                compute_strings=(payload.row_strings is None),
            )
            new_styled.update(styled)
            new_styled.update(importer.inline_styled_blocks)
            importer.inline_styled_blocks.clear()
            if payload.row_strings is not None:
                new_band_lines[table.objectIndex()] = payload.row_strings[row_start:row_start + chunk]
            elif ok:
                new_band_lines[table.objectIndex()] = b_lines
            last_new_block_num = table.lastCursorPosition().block().blockNumber()
            payload.next_row = row_start + chunk
            cursor = table.lastCursorPosition()
            cursor.movePosition(next_block_op)

        if payload.next_row < payload.total_rows:
            rem = payload.total_rows - payload.next_row
            cursor.setBlockFormat(_placeholder_block_format(
                payload.group, payload.band_id, payload.lazy_id, rem, payload.est_row_height,
                start_row=payload.next_row,
            ))
            cursor.setCharFormat(seam_cf)
            payload.placeholder_block = cursor.blockNumber()
        else:
            spacer = QTextBlockFormat()
            spacer.setProperty(GROUP, payload.group)
            spacer.setProperty(SPACER, True)
            cursor.setBlockFormat(spacer)
            cursor.setCharFormat(QTextCharFormat())
            lazy_map.pop(lazy_id, None)
    finally:
        cursor.endEditBlock()

    first_blk = document.findBlockByNumber(first_new_block_num) if first_new_block_num is not None else None
    last_blk = document.findBlockByNumber(last_new_block_num) if last_new_block_num is not None else None
    return new_tables, new_styled, first_blk, last_blk, new_band_lines


def materialize_all_lazy_tables(document):
    """Materialize every remaining deferred table band in document."""
    lazy_map = getattr(document, "_mdplus_lazy_tables", None)
    if not lazy_map:
        return [], set(), [], {}
    all_tables: list[QTextTable] = []
    all_styled: set[int] = set()
    ranges = []
    all_band_lines: dict[int, list[str]] = {}
    for lazy_id in list(lazy_map):
        tables, styled, first_blk, last_blk, band_lines = materialize_lazy_table(document, lazy_id)
        all_tables.extend(tables)
        all_styled.update(styled)
        if first_blk is not None and last_blk is not None:
            ranges.append((first_blk, last_blk))
        all_band_lines.update(band_lines)
    return all_tables, all_styled, ranges, all_band_lines


def table_bands(document, table):
    """Return all contiguous QTextTable bands belonging to the same logical table."""
    band_id = table.format().property(TABLE_BAND)
    if not band_id:
        return [table], 0
    parent = table.parentFrame()
    if parent is None:
        return [table], 0
    bands = [
        frame for frame in parent.childFrames()
        if isinstance(frame, QTextTable) and frame.format().property(TABLE_BAND) == band_id
    ]
    if not bands:
        return [table], 0
    try:
        index = bands.index(table)
    except ValueError:
        index = 0
    return bands, index


def _seam_block_format(group, band_id):
    fmt = QTextBlockFormat()
    fmt.setProperty(GROUP, group)
    fmt.setProperty(SPACER, True)
    fmt.setProperty(TABLE_BAND_SEAM, band_id)
    fmt.setTopMargin(0)
    fmt.setBottomMargin(0)
    fmt.setLineHeight(0, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
    return fmt


def _seam_char_format():
    fmt = QTextCharFormat()
    fmt.setFontPointSize(0.1)
    return fmt


def _text_visual_weight(text: str, *, code: bool = False) -> float:
    if not text:
        return 0.0
    if text.isascii():
        return len(text) * (1.1 if code else 1.0)
    # UTF-8 encodes ASCII as 1 byte and CJK ideographs as 3 bytes (~1.85 cols).
    return len(text) + (len(text.encode("utf-8")) - len(text)) * 0.425


def _band_column_constraints(col_weights: list[float], columns: int) -> list[QTextLength]:
    if columns <= 0:
        return []
    floor_pct = min(100.0 / columns, max(6.0, 40.0 / columns))
    weights = [min(64.0, max(4.0, w)) + 4.5 for w in col_weights[:columns]]
    while len(weights) < columns:
        weights.append(8.5)
    total = sum(weights) or float(columns)
    pcts = [max(floor_pct, 100.0 * w / total) for w in weights]
    pct_sum = sum(pcts)
    pcts = [100.0 * p / pct_sum for p in pcts]
    return [QTextLength(QTextLength.Type.PercentageLength, p) for p in pcts]


def table_format(group):
    fmt = QTextTableFormat()
    fmt.setProperty(GROUP, group)
    fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
    # Unconstrained columns use Qt's intrinsic layout, including after typing,
    # zoom, resize, paste and undo. No width metadata enters editing history.
    # Keep borderCollapse off in the live editor: Qt recomputes collapsed edges
    # across every cell on every layout pass and paint, more than doubling cost.
    # RichEditor paints crisp 1px inner grid lines only for visible rows, and
    # export snapshots restore collapsed native borders before HTML/PDF output.
    fmt.setBorderCollapse(False)
    fmt.setBorder(1)
    fmt.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
    fmt.setBorderBrush(QColor(128, 134, 140, 68))
    fmt.setCellSpacing(0)
    fmt.setBottomMargin(36)
    fmt.setHeaderRowCount(1)
    return fmt


def _table_cell_style(cell, striped, *, borders=False):
    fmt = cell.format().toTableCellFormat()
    fmt.setLeftPadding(14)
    fmt.setRightPadding(14)
    fmt.setTopPadding(9)
    fmt.setBottomPadding(12)
    fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
    if borders:
        fmt.setBorder(1)
        fmt.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
        fmt.setBorderBrush(QColor(128, 134, 140, 68))
    else:
        fmt.setBorder(0)
        fmt.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_None)
    if striped:
        fmt.setBackground(QColor(128, 134, 140, 22))
    else:
        fmt.clearBackground()
    return fmt


def style_table_cells(table, start_row=0, start_col=0, end_col=None, *, borders=False, global_row_offset=0):
    """Restyle live cells without erasing their other format properties."""
    for row in range(start_row, table.rows()):
        global_row = global_row_offset + row
        striped = global_row == 0 or bool(global_row % 2)
        for col in range(start_col, end_col if end_col is not None else table.columns()):
            cell = table.cellAt(row, col)
            fmt = _table_cell_style(cell, striped, borders=borders)
            if fmt != cell.format():
                cell.setFormat(fmt)


def _merge_banded_tables_for_export(frame):
    """Coalesce banded QTextTables into single unified tables on detached export clones."""
    children = list(frame.childFrames())
    index = 0
    while index < len(children):
        child = children[index]
        if not isinstance(child, QTextTable):
            _merge_banded_tables_for_export(child)
            index += 1
            continue
        band_id = child.format().property(TABLE_BAND)
        if not band_id:
            _merge_banded_tables_for_export(child)
            index += 1
            continue
        end = index + 1
        while (end < len(children) and isinstance(children[end], QTextTable)
               and children[end].format().property(TABLE_BAND) == band_id):
            end += 1
        bands = children[index:end]
        if len(bands) > 1:
            first = bands[0]
            cols = first.columns()
            extra_rows = sum(b.rows() for b in bands[1:])
            if extra_rows > 0:
                base_row = first.rows()
                first.appendRows(extra_rows)
                dst_row = base_row
                for band in bands[1:]:
                    for r in range(band.rows()):
                        for c in range(min(cols, band.columns())):
                            src_cell = band.cellAt(r, c)
                            dst_cell = first.cellAt(dst_row, c)
                            dst_cell.setFormat(src_cell.format())
                            src_cur = QTextCursor(src_cell.firstCursorPosition())
                            src_cur.setPosition(src_cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
                            dst_cur = dst_cell.firstCursorPosition()
                            dst_cur.setBlockFormat(src_cell.firstCursorPosition().blockFormat())
                            dst_cur.insertFragment(src_cur.selection())
                        dst_row += 1
                # Remove the now-copied trailing bands and their seam blocks.
                remove = QTextCursor(frame.document())
                remove.setPosition(first.lastPosition() + 1)
                remove.setPosition(bands[-1].lastPosition() + 1, QTextCursor.MoveMode.KeepAnchor)
                remove.removeSelectedText()
        tf = bands[0].format()
        tf.clearProperty(TABLE_BAND)
        tf.setBorder(1)
        tf.setBottomMargin(36)
        bands[0].setFormat(tf)
        index = end


def enable_export_table_borders(document):
    """Restore native collapsed cell borders on detached export/clipboard clones."""
    if has_lazy_tables(document):
        materialize_all_lazy_tables(document)
    _merge_banded_tables_for_export(document.rootFrame())
    def walk(frame):
        for child in frame.childFrames():
            if isinstance(child, QTextTable):
                tf = child.format()
                tf.setBorderCollapse(True)
                tf.setBorder(1)
                child.setFormat(tf)
                style_table_cells(child, borders=True)
            walk(child)
    walk(document.rootFrame())


def paragraph_spacing(fmt, level):
    fmt.setTopMargin(32 if level else 0)
    fmt.setBottomMargin(38 if level == 1 else 12 if level else 14)
    fmt.setLineHeight(114 if level else 138, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)


def style_fenced_line(fmt, *, first, last, scroll=None):
    use_scroll = bool(fmt.property(CODE_SCROLL)) if scroll is None else bool(scroll)
    if use_scroll:
        fmt.setProperty(CODE_SCROLL, True)
        fmt.setNonBreakableLines(True)
        # The code line scrolls inside the reading column. Its natural width
        # must not contribute to the minimum width of the whole page.
        fmt.setRightMargin(-16777215)  # QWIDGETSIZE_MAX
    else:
        fmt.clearProperty(CODE_SCROLL)
        fmt.setNonBreakableLines(False)
        fmt.clearProperty(QTextFormat.Property.BlockRightMargin)
    fmt.setTopMargin(68 if first else 0)
    fmt.setBottomMargin(28 if last else 0)
    fmt.clearBackground()
    fmt.setLineHeight(122, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)


def clear_fence_layout(fmt):
    fmt.setNonBreakableLines(False)
    fmt.clearProperty(CODE_SCROLL)
    for prop in (QTextFormat.Property.BlockRightMargin, QTextFormat.Property.BlockTopMargin,
                 QTextFormat.Property.BlockBottomMargin):
        fmt.clearProperty(prop)


def refresh_fence_edges(document, start, end):
    """Repair the affected boundaries inside the same text edit/undo command."""
    last_pos = max(0, document.characterCount() - 1)
    block = document.findBlock(max(0, min(start, last_pos)))
    if block.previous().isValid():
        block = block.previous()
    last_block = document.findBlock(max(0, min(end, last_pos)))
    if last_block.next().isValid():
        last_block = last_block.next()
    limit = last_block.position()
    seen = set()
    while block.isValid() and block.position() <= limit:
        fmt = block.blockFormat()
        identity = fmt.property(CODE_ID)
        if identity:
            previous, following = block.previous(), block.next()
            first = not previous.isValid() or previous.blockFormat().property(CODE_ID) != identity
            if first and identity in seen:
                replacement = uuid.uuid4().hex
                current = block
                while current.isValid() and current.blockFormat().property(CODE_ID) == identity:
                    current_fmt = current.blockFormat()
                    current_next = current.next()
                    current_last = not current_next.isValid() or current_next.blockFormat().property(CODE_ID) != identity
                    current_fmt.setProperty(CODE_ID, replacement)
                    style_fenced_line(current_fmt, first=(current == block), last=current_last)
                    QTextCursor(current).setBlockFormat(current_fmt)
                    current = current_next
                seen.add(replacement)
                block = current
                continue
            seen.add(identity)
            last = not following.isValid() or following.blockFormat().property(CODE_ID) != identity
            style_fenced_line(fmt, first=first, last=last)
            if block.blockFormat() != fmt:
                QTextCursor(block).setBlockFormat(fmt)
        block = block.next()


def prepare_fence_removal(document, cursor, start, end):
    """Style the surviving edges before a native selection deletion joins blocks."""
    first, last = document.findBlock(start), document.findBlock(end)
    if first == last:
        return
    following = last.next()
    anchor, position = cursor.anchor(), cursor.position()
    for block, previous, next_block in ((first, first.previous(), following),
                                        (following, first, following.next())):
        if not block.isValid():
            continue
        fmt = block.blockFormat()
        identity = fmt.property(CODE_ID)
        if identity:
            style_fenced_line(fmt,
                              first=not previous.isValid() or previous.blockFormat().property(CODE_ID) != identity,
                              last=not next_block.isValid() or next_block.blockFormat().property(CODE_ID) != identity)
            if block.blockFormat() != fmt:
                cursor.setPosition(block.position())
                cursor.setBlockFormat(fmt)
    cursor.setPosition(anchor)
    cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)


@dataclass(frozen=True)
class SourceGroup:
    raw: str
    prefix: str
    canonical: str


def _math_inline(state, silent: bool) -> bool:
    start = state.pos
    if state.src[start] != "$" or start + 1 >= state.posMax:
        return False
    if state.src[start + 1].isspace() or state.src[start + 1] == "$":
        return False
    at = start + 1
    while at < state.posMax:
        if state.src[at] == "\n":
            return False
        if state.src[at] == "\\":
            at += 2
            continue
        if state.src[at] == "$" and not state.src[at - 1].isspace():
            if not silent:
                token = state.push("math_inline", "math", 0)
                token.content = state.src[start + 1:at]
                token.meta["raw"] = state.src[start:at + 1]
            state.pos = at + 1
            return True
        at += 1
    return False


def _math_block(state, start: int, end: int, silent: bool) -> bool:
    begin = state.bMarks[start] + state.tShift[start]
    line = state.src[begin:state.eMarks[start]]
    if not line.startswith("$$") or state.sCount[start] - state.blkIndent >= 4:
        return False
    rest = line[2:]
    if rest.endswith("$$") and len(rest) >= 2:
        finish, content = start + 1, rest[:-2]
    elif not rest.strip():
        finish = start + 1
        while finish < end:
            value = state.src[state.bMarks[finish] + state.tShift[finish]:state.eMarks[finish]]
            if value.strip() == "$$":
                break
            finish += 1
        if finish == end:
            return False
        content = state.getLines(start + 1, finish, state.blkIndent, False).rstrip("\r\n")
        finish += 1
    else:
        return False
    if silent:
        return True
    token = state.push("math_block", "math", 0)
    token.block = True
    token.map = [start, finish]
    token.content = content
    token.meta["raw"] = state.getLines(start, finish, state.blkIndent, False).rstrip("\r\n")
    state.line = finish
    return True


_IMAGE_DATA = re.compile(r"^data:image/(?:png|jpe?g|gif|webp|svg\+xml|bmp)[;,]", re.I)
_LOCAL_FILE_LINK = re.compile(r"^(?:file:|[a-z]:[\\/])", re.I)


def _validate_document_link(url: str) -> bool:
    return bool(_LOCAL_FILE_LINK.match(url.strip())) or _validate_link(url)


def _validate_image_url(url: str) -> bool:
    return bool(_IMAGE_DATA.match(url)) or _validate_document_link(url)


class _LinkReferences:
    """The link rule only calls get(); images use the complete reference map."""

    def __init__(self, references):
        self.images = references

    def get(self, label, default=None):
        reference = self.images.get(label)
        return reference if reference and _validate_document_link(reference["href"]) else default


def _reference_block(state, start: int, end: int, silent: bool) -> bool:
    validate = state.md.validateLink
    state.md.validateLink = _validate_image_url
    try:
        return _markdown_reference(state, start, end, silent)
    finally:
        state.md.validateLink = validate


def _link_inline(state, silent: bool) -> bool:
    if state.src[state.pos] != "[":
        return False
    start, first_token = state.pos, len(state.tokens)
    references = state.env.get("references")
    validate = state.md.validateLink
    # Reference definitions may contain image-only URLs. The upstream link
    # rule trusts definitions, so give it a filtered view without copying them.
    if references is not None and not isinstance(references, _LinkReferences):
        state.env["references"] = _LinkReferences(references)
    state.md.validateLink = _validate_document_link
    try:
        matched = _markdown_link(state, silent)
    finally:
        if references is not None:
            state.env["references"] = references
        state.md.validateLink = validate
    if matched and not silent:
        # push() may emit pending text before the opening anchor.
        opening = next(token for token in state.tokens[first_token:] if token.type == "link_open")
        if opening.meta.get("label"):
            end = state.md.helpers.parseLinkLabel(state, start, True)
            label = state.src[start + 1:end]
            suffix = state.src[end + 1:state.pos]
            opening.meta["reference"] = (label, suffix)
    return matched


def _image_inline(state, silent: bool) -> bool:
    """Keep syntax offsets once, while Markdown-it has the exact inline input."""
    start = state.pos
    if state.src[start] != "!":
        return False
    references = state.env.get("references")
    if isinstance(references, _LinkReferences):
        state.env["references"] = references.images
    validate = state.md.validateLink
    state.md.validateLink = _validate_image_url
    try:
        matched = _markdown_image(state, silent)
    finally:
        if isinstance(references, _LinkReferences):
            state.env["references"] = references
        state.md.validateLink = validate
    if not matched:
        return False
    if silent:
        return True
    token = state.tokens[-1]
    label_end = state.md.helpers.parseLinkLabel(state, start + 1, False)
    position = label_end + 1
    if position < len(state.src) and state.src[position] == "(":
        position += 1
        while position < state.pos and state.src[position] in " \t\n":
            position += 1
        destination = state.md.helpers.parseLinkDestination(state.src, position, state.pos)
        # Empty destinations are valid too; replacement inserts at that point.
        end = destination.pos if destination.ok else position
        token.meta["image_span"] = {
            "start": position, "end": end, "kind": "destination",
            "angle": state.src[position:position + 1] == "<",
        }
    else:
        # Rewrite only a reference image's suffix. Its label and a shared
        # reference definition also used by ordinary links remain untouched.
        token.meta["image_span"] = {
            "start": position, "end": state.pos, "kind": "reference",
        }
    return True


_PARSER_LOCAL = threading.local()
_JSON_ENCODE = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
_INLINE_SPECIAL_RE = re.compile(r"[\n\r\\`*_[\]!<&~$]")
_ESCAPE_RE = re.compile(r"([\\`*_\[\]~<>$])")
_ESCAPE_ANY = re.compile(r"[&\\`*_\[\]~<>$]")
_PARA_HEADING_RE = re.compile(r"^(\s{0,3})(#{1,6}|[-+])(?=\s|$)")
_PARA_ORDERED_RE = re.compile(r"^(\s{0,3}\d{1,9})([.)])(?=\s)")
_PARA_HR_RE = re.compile(r"\s{0,3}(?:-{3,}|={3,})\s*")
_BACKTICK_RE = re.compile(r"`+")
_TASK_RE = re.compile(r"^\[([ xX])\](?:[ \t]+|$)")


def _fast_inline_core(state) -> None:
    """Bypass full inline tokenization for plain text and single clean code spans."""
    md = state.md
    env = state.env
    parse_inline = md.inline.parse
    special = _INLINE_SPECIAL_RE.search
    for token in state.tokens:
        if token.type != "inline":
            continue
        content = token.content
        if not content:
            token.children = []
            continue
        if special(content) is None:
            token.children = [_MdToken("text", "", 0, content=content)]
            continue
        if (len(content) >= 3 and content[0] == "`" and content[-1] == "`"
                and "`" not in content[1:-1] and "\n" not in content and "\r" not in content):
            inner = content[1:-1]
            if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
                inner = inner[1:-1]
            token.children = [_MdToken("code_inline", "code", 0, content=inner, markup="`")]
            continue
        children = token.children
        if children is None:
            token.children = children = []
        parse_inline(content, md, env, children)


def _fast_table_block(state, startLine: int, endLine: int, silent: bool) -> bool:
    """Emit one compact fast_table token for image-free GFM tables during import."""
    if startLine + 2 > endLine:
        return False
    nextLine = startLine + 1
    if state.sCount[nextLine] < state.blkIndent or state.is_code_block(nextLine):
        return False
    src = state.src
    bMarks = state.bMarks
    tShift = state.tShift
    eMarks = state.eMarks
    pos = bMarks[nextLine] + tShift[nextLine]
    end_pos = eMarks[nextLine]
    if pos >= end_pos:
        return False
    first_ch = src[pos]
    pos += 1
    if first_ch not in ("|", "-", ":") or pos >= end_pos:
        return False
    second_ch = src[pos]
    pos += 1
    if second_ch not in ("|", "-", ":") and not _is_str_space(second_ch):
        return False
    if first_ch == "-" and _is_str_space(second_ch):
        return False
    while pos < end_pos:
        ch = src[pos]
        if ch not in ("|", "-", ":") and not _is_str_space(ch):
            return False
        pos += 1

    sep_line = src[bMarks[nextLine] + tShift[nextLine]:end_pos]
    aligns = []
    sep_cols = sep_line.split("|")
    last_sep = len(sep_cols) - 1
    for i, raw_col in enumerate(sep_cols):
        t = _md_trim(raw_col)
        if not t:
            if i == 0 or i == last_sep:
                continue
            return False
        if not _TABLE_HEADER_RE.search(t):
            return False
        if t[-1] == ":":
            aligns.append("center" if t[0] == ":" else "right")
        elif t[0] == ":":
            aligns.append("left")
        else:
            aligns.append("")

    header_line = _md_trim(src[bMarks[startLine] + tShift[startLine]:eMarks[startLine]])
    if "|" not in header_line or state.is_code_block(startLine):
        return False
    header_cols = header_line.split("|") if "\\" not in header_line else _table_escaped_split(header_line)
    if header_cols and header_cols[0] == "":
        header_cols.pop(0)
    if header_cols and header_cols[-1] == "":
        header_cols.pop()
    columnCount = len(header_cols)
    if columnCount == 0 or columnCount != len(aligns):
        return False
    if silent:
        return True

    # Tables containing images need per-cell inline tokens for _source_image_patches.
    if "![" in header_line:
        return _markdown_table(state, startLine, endLine, silent)

    raw_rows = [[_md_trim(c) for c in header_cols]]
    oldParentType = state.parentType
    state.parentType = "table"
    terminatorRules = state.md.block.ruler.getRules("blockquote")
    sCount = state.sCount
    blkIndent = state.blkIndent
    is_code_block = state.is_code_block
    escapedSplit = _table_escaped_split
    max_auto = _MAX_TABLE_AUTO
    autocompleted_cells = 0
    nextLine = startLine + 2

    while nextLine < endLine:
        if sCount[nextLine] < blkIndent:
            break
        line_start = bMarks[nextLine] + tShift[nextLine]
        line_end = eMarks[nextLine]
        if line_start >= line_end:
            break
        if src[line_start] != "|":
            terminate = False
            for rule in terminatorRules:
                if rule(state, nextLine, endLine, True):
                    terminate = True
                    break
            if terminate:
                break
        lineText = _md_trim(src[line_start:line_end])
        if not lineText or is_code_block(nextLine):
            break
        if "![" in lineText:
            state.parentType = oldParentType
            return _markdown_table(state, startLine, endLine, silent)
        cols = lineText.split("|") if "\\" not in lineText else escapedSplit(lineText)
        if cols and cols[0] == "":
            cols.pop(0)
        if cols and cols[-1] == "":
            cols.pop()
        autocompleted_cells += columnCount - len(cols)
        if autocompleted_cells > max_auto:
            break
        if len(cols) == columnCount:
            raw_rows.append([_md_trim(c) for c in cols])
        elif len(cols) > columnCount:
            raw_rows.append([_md_trim(cols[i]) for i in range(columnCount)])
        else:
            row_vals = [_md_trim(c) for c in cols]
            row_vals.extend([""] * (columnCount - len(cols)))
            raw_rows.append(row_vals)
        nextLine += 1

    token = state.push("fast_table", "table", 0)
    token.block = True
    token.map = [startLine, nextLine]
    token.meta["aligns"] = aligns
    token.meta["rows"] = raw_rows
    token.meta["md"] = state.md
    token.meta["env"] = state.env
    state.parentType = oldParentType
    state.line = nextLine
    return True


def parser() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": True, "store_labels": True}).enable(["table", "strikethrough"])
    md.core.ruler.at("inline", _fast_inline_core)
    md.block.ruler.at("reference", _reference_block)
    md.inline.ruler.at("link", _link_inline)
    md.inline.ruler.at("image", _image_inline)
    md.inline.ruler.before("escape", "math_inline", _math_inline)
    md.block.ruler.before("fence", "math_block", _math_block, {"alt": ["paragraph", "reference", "blockquote", "list"]})
    return md


def _cached_parser() -> MarkdownIt:
    md = getattr(_PARSER_LOCAL, "md", None)
    if md is None:
        md = _PARSER_LOCAL.md = parser()
    return md


def _populate_parser() -> MarkdownIt:
    md = getattr(_PARSER_LOCAL, "populate_md", None)
    if md is None:
        md = parser()
        md.block.ruler.at("table", _fast_table_block, {"alt": ["paragraph", "reference"]})
        _PARSER_LOCAL.populate_md = md
    return md


def image_token(document, url: str) -> str:
    resolver = getattr(document, "_mdplus_image_to_token", None)
    return str(resolver(url) or url) if resolver is not None else url


def image_url(document, token: str, original: str | None = None) -> str:
    resolver = getattr(document, "_mdplus_image_to_url", None)
    if resolver is None or not token.startswith("mdplus-image:"):
        return token
    return str(resolver(token, original or token) or original or token)


def _image_formats(document):
    for block in blocks(document):
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.charFormat().isImageFormat():
                yield fragment.charFormat().toImageFormat()
            iterator += 1


def copy_image_resolvers(source, destination, *, freeze=False):
    destination._mdplus_image_to_token = getattr(source, "_mdplus_image_to_token", None)
    resolver = getattr(source, "_mdplus_image_to_url", None)
    if not freeze or resolver is None:
        destination._mdplus_image_to_url = resolver
        return
    resolved = {}
    for fmt in _image_formats(destination):
        name, original = fmt.name(), str(fmt.property(IMAGE_SOURCE) or fmt.name())
        resolved[name, original] = image_url(source, name, original)
    destination._mdplus_image_to_url = lambda name, original: resolved.get((name, original), original or name)


def _source_lines(source):
    # Markdown-it treats only CR/LF as source lines; str.splitlines would also
    # split literal U+2028 and other characters inside the Markdown text.
    if "\r" not in source:
        parts = source.split("\n")
        if len(parts) == 1:
            return parts
        result = [line + "\n" for line in parts[:-1]]
        result.append(parts[-1])
        return result
    return re.split(r"(?<=\n)|(?<=\r)(?!\n)", source)


def _inline_source_locations(token, lines, offsets, table, scans):
    locations = []
    parts = token.content.split("\n")
    for index, content in enumerate(parts):
        line_index = token.map[0] + index
        if line_index >= len(lines) or line_index >= token.map[1]:
            return []
        raw = lines[line_index].rstrip("\r\n").replace("\0", "\ufffd")
        indexes = range(len(raw))
        candidate = raw
        if table and "\\|" in raw:
            # GFM removes the slash before an escaped cell delimiter.
            indexes = [at for at in indexes if not raw.startswith("\\|", at)]
            candidate = "".join(raw[at] for at in indexes)
        begin = candidate.find(content, scans.get(line_index, 0) if table else 0)
        if begin < 0:
            return []
        scans[line_index] = begin + len(content)
        if len(parts) == 1 and isinstance(indexes, range):
            # An inline data URL can contain millions of bytes. Its offsets
            # are contiguous, including the boundary after the last byte.
            base = offsets[line_index] + begin
            return range(base, base + len(content) + 1)
        locations.extend(offsets[line_index] + indexes[at] for at in range(begin, begin + len(content)))
        if index + 1 < len(parts):
            locations.append(offsets[line_index] + len(raw))
    if locations:
        locations.append(locations[-1] + 1)
    elif token.content == "":
        locations.append(offsets[token.map[0]])
    return locations


def _source_image_patches(document, tokens, lines, offsets, start, end):
    """Map parsed image destinations to raw source without reparsing on typing."""
    if not any(t.type == "inline" and any(c.type == "image" for c in t.children or ()) for t in tokens):
        return [], True
    group_offset = offsets[start]
    group_length = sum(len(line) for line in lines[start:end])
    scans = {}
    table = False
    patches, complete = [], True
    for token in tokens:
        if token.type == "table_open":
            table = True
        elif token.type == "table_close":
            table = False
        if token.type != "inline":
            continue
        image_tokens = [child for child in token.children or [] if child.type == "image"]
        for image in image_tokens:
            original = image.attrGet("src") or ""
            image.meta["image_token"] = image_token(document, original)
        if not token.map:
            complete = complete and not image_tokens
            continue
        locations = _inline_source_locations(token, lines, offsets, table, scans)
        for image in image_tokens:
            span = image.meta.get("image_span")
            if not span or not locations or span["end"] >= len(locations):
                complete = False
                continue
            patch = dict(span)
            patch.update(
                start=locations[span["start"]] - group_offset,
                end=locations[span["end"]] - group_offset,
                token=image.meta["image_token"],
                original=image.attrGet("src") or "",
                title=image.attrGet("title") or "",
            )
            # Never permit an uncertain mapping to touch a neighboring group.
            if not 0 <= patch["start"] <= patch["end"] <= group_length:
                complete = False
                continue
            patches.append(patch)
    return patches, complete


def property_json(fmt, prop: int, default=None):
    value = fmt.property(prop)
    if not value:
        return default
    try:
        return json.loads(str(value))
    except (ValueError, TypeError):
        return default


def set_json(fmt, prop: int, value) -> None:
    fmt.setProperty(prop, _JSON_ENCODE(value))


def blocks(document):
    block = document.begin()
    while block.isValid():
        yield block
        block = block.next()


def object_positions(fragment):
    position = fragment.position()
    for char in fragment.text():
        if char == "\ufffc":
            yield position
        position += 2 if ord(char) > 0xFFFF else 1


def _source_groups(tokens):
    at = 0
    while at < len(tokens):
        token = tokens[at]
        finish = at + 1
        if token.nesting == 1:
            depth = 1
            while finish < len(tokens) and depth:
                depth += tokens[finish].nesting
                finish += 1
        if token.map:
            yield token.map, tokens[at:finish]
        at = finish


class _Importer:
    def __init__(self, document, special_format, *, defer_lazy=True):
        self.document = document
        self.cursor = QTextCursor(document)
        self.special_format = special_format
        self.defer_lazy = defer_lazy
        self.reference_scope = uuid.uuid4().hex
        self.used = False
        self.group = ""
        self.quote = 0
        self.lists = []
        self.items = []
        self.table_entries = {}
        self.group_entries = {}
        self.has_code = False
        self.has_headings = False
        self.has_tables = False
        self.has_quotes = False
        self.inline_styled_blocks = set()
        self._plain_char = QTextCharFormat()
        self._paragraph_fmt = QTextBlockFormat()
        self._paragraph_fmt.setProperty(KIND, "paragraph")
        self._paragraph_fmt.setProperty(QUOTE, 0)
        self._paragraph_fmt.setHeadingLevel(0)
        paragraph_spacing(self._paragraph_fmt, 0)

    def simple_block(self, heading, val, identity, raw, prefix):
        if self.used:
            self.cursor.insertBlock()
        self.used = True
        if heading:
            self.has_headings = True
            fmt = QTextBlockFormat()
            fmt.setProperty(KIND, "paragraph")
            fmt.setProperty(QUOTE, 0)
            fmt.setHeadingLevel(heading)
            paragraph_spacing(fmt, heading)
            char = QTextCharFormat()
            char.setFontWeight(QFont.Weight.Bold)
            char.setFontPointSize({1: 24, 2: 19, 3: 15, 4: 13, 5: 12, 6: 11}[heading])
            canonical = ("#" * heading + " " + _escape(val)).strip("\n") + "\n"
        else:
            fmt = QTextBlockFormat(self._paragraph_fmt)
            char = self._plain_char
            canonical = _paragraph_literal(_escape(val)).strip("\n") + "\n"
        fmt.setProperty(GROUP, identity)
        set_json(fmt, SOURCE_META, {
            "identity": identity, "raw": raw, "prefix": prefix,
            "canonical": _fingerprint(canonical, []),
            "images": [], "images_complete": True,
        })
        self.cursor.setBlockFormat(fmt)
        self.cursor.insertText(val, char)
        self.cursor.setCharFormat(char)
        return self.cursor.blockNumber()

    def start(self, kind="paragraph", *, heading=0, loose=False):
        if self.used:
            self.cursor.insertBlock()
        self.used = True
        if kind == "code":
            self.has_code = True
        if heading:
            self.has_headings = True
        fmt = QTextBlockFormat()
        fmt.setProperty(GROUP, self.group)
        fmt.setProperty(KIND, kind)
        fmt.setProperty(QUOTE, self.quote)
        fmt.setHeadingLevel(heading)
        fmt.setTopMargin(8 if kind != "code" else 0)
        fmt.setBottomMargin(8 if kind != "code" else 0)
        if kind == "paragraph" and not self.lists:
            paragraph_spacing(fmt, heading)
        if self.quote:
            fmt.setLeftMargin(24 * self.quote)
            fmt.setProperty(QTextFormat.Property.BlockQuoteLevel, self.quote)
        self.cursor.setBlockFormat(fmt)
        if heading:
            char = QTextCharFormat()
            char.setFontWeight(QFont.Weight.Bold)
            char.setFontPointSize({1: 24, 2: 19, 3: 15, 4: 13, 5: 12, 6: 11}[heading])
            self.cursor.setCharFormat(char)
        else:
            self.cursor.setCharFormat(self._plain_char)
        if self.lists:
            context, item = self.lists[-1], self.items[-1]
            meta = {
                "depth": len(self.lists), "kind": context["kind"],
                "start": context["start"], "loose": loose,
                "continuation": item["used"], "marker": context["marker"],
            }
            fmt = self.cursor.blockFormat()
            set_json(fmt, LIST, meta)
            self.cursor.setBlockFormat(fmt)
            if not item["used"]:
                if context["qt"] is None:
                    lf = QTextListFormat()
                    lf.setStyle(QTextListFormat.Style.ListDecimal if context["kind"] == "ordered" else QTextListFormat.Style.ListDisc)
                    lf.setStart(context["start"])
                    lf.setIndent(len(self.lists))
                    context["qt"] = self.cursor.createList(lf)
                else:
                    context["qt"].add(self.cursor.block())
                item["used"] = True
            else:
                fmt = self.cursor.blockFormat()
                fmt.setIndent(len(self.lists))
                self.cursor.setBlockFormat(fmt)
        return self.cursor

    def inline(self, tokens, *, task=False):
        stack = [QTextCharFormat(self.cursor.charFormat())]
        for token in tokens:
            kind = token.type
            fmt = QTextCharFormat(stack[-1])
            if kind in ("strong_open", "em_open", "s_open", "link_open"):
                if kind == "strong_open":
                    fmt.setFontWeight(QFont.Weight.Bold)
                    fmt.setProperty(EXPLICIT_STRONG, True)
                elif kind == "em_open":
                    fmt.setFontItalic(True)
                elif kind == "s_open":
                    fmt.setFontStrikeOut(True)
                else:
                    self.inline_styled_blocks.add(self.cursor.blockNumber())
                    fmt.setAnchor(True)
                    fmt.setAnchorHref(token.attrGet("href") or "")
                    fmt.setProperty(LINK_TITLE, token.attrGet("title") or "")
                    if reference := token.meta.get("reference"):
                        fmt.setProperty(LINK_REFERENCE, [self.reference_scope, uuid.uuid4().hex, *reference])
                stack.append(fmt)
            elif kind in ("strong_close", "em_close", "s_close", "link_close"):
                if len(stack) > 1:
                    stack.pop()
            elif kind == "text":
                text = token.content
                if task and self.lists and self.cursor.positionInBlock() == 0:
                    match = re.match(r"^\[([ xX])\](?:[ \t]+|$)", text)
                    if match:
                        block_format = self.cursor.blockFormat()
                        block_format.setMarker(QTextBlockFormat.MarkerType.Checked if match[1].lower() == "x" else QTextBlockFormat.MarkerType.Unchecked)
                        self.cursor.setBlockFormat(block_format)
                        text = text[match.end():]
                self.cursor.insertText(text, fmt)
            elif kind == "code_inline":
                self.inline_styled_blocks.add(self.cursor.blockNumber())
                fmt.setProperty(INLINE_CODE, True)
                fmt.setFontFixedPitch(True)
                fmt.setFontFamilies(["Consolas"])
                self.cursor.insertText(token.content, fmt)
            elif kind in ("softbreak", "hardbreak"):
                fmt.setProperty(SOFTBREAK, kind == "softbreak")
                self.cursor.insertText("\u2028", fmt)
            elif kind == "image":
                image = QTextImageFormat()
                image.merge(fmt)
                original = token.attrGet("src") or ""
                image.setName(token.meta["image_token"] if "image_token" in token.meta else image_token(self.document, original))
                image.setProperty(IMAGE_SOURCE, original)
                image.setProperty(IMAGE_ALT, token.content)
                image.setProperty(IMAGE_TITLE, token.attrGet("title") or "")
                image.setProperty(QTextFormat.Property.ImageAltText, token.content)
                image.setProperty(QTextFormat.Property.ImageTitle, token.attrGet("title") or "")
                self.cursor.insertImage(image)
            elif kind == "math_inline":
                self.cursor.insertText("\ufffc", self.special_format(SpecialNode("math", token.content, False, token.meta.get("raw", "")), fmt))
            elif kind == "html_inline":
                # Keep source visible/editable instead of executing document HTML.
                self.cursor.insertText(token.content, fmt)
        self.cursor.setCharFormat(stack[0])

    def code(self, source, language="", fence="```"):
        identity = uuid.uuid4().hex
        lines = source.removesuffix("\n").split("\n")
        for index, line in enumerate(lines):
            cursor = self.start("code")
            bf = cursor.blockFormat()
            bf.setProperty(CODE_ID, identity)
            bf.setProperty(CODE_LANGUAGE, language)
            bf.setProperty(CODE_FENCE, fence)
            bf.setProperty(QTextFormat.Property.BlockCodeLanguage, language)
            style_fenced_line(bf, first=index == 0, last=index == len(lines) - 1)
            cursor.setBlockFormat(bf)
            char = QTextCharFormat()
            char.setFontFamilies(["Consolas"])
            char.setFontFixedPitch(True)
            cursor.insertText(line, char)
            cursor.setCharFormat(char)

    def table(self, tokens):
        # Size the native rectangle, then fill it directly from the parser's
        # tokens. No second Python row/cell tree and no separate styling pass.
        rows = columns = width = 0
        for token in tokens:
            if token.type == "tr_open":
                rows += 1
                width = 0
            elif token.type in ("th_open", "td_open"):
                width += 1
            elif token.type == "tr_close":
                columns = max(columns, width)
        if not rows or not columns:
            return
        self.has_tables = True
        banded = rows > TABLE_BAND_THRESHOLD
        band_id = uuid.uuid4().hex if banded else None
        constraints = None
        if banded:
            col_weights = [0.0] * columns
            c_idx = -1
            for token in tokens:
                tk = token.type
                if tk == "tr_open":
                    c_idx = -1
                elif tk in ("th_open", "td_open"):
                    c_idx += 1
                elif tk == "inline" and 0 <= c_idx < columns:
                    children = token.children or ()
                    if len(children) == 1 and children[0].type == "code_inline":
                        w = _text_visual_weight(children[0].content, code=True)
                    else:
                        w = _text_visual_weight(token.content)
                    if w > col_weights[c_idx]:
                        col_weights[c_idx] = w
            constraints = _band_column_constraints(col_weights, columns)

        if self.used:
            self.cursor.insertBlock()
        spacer = QTextBlockFormat()
        spacer.setProperty(GROUP, self.group)
        spacer.setProperty(SPACER, True)
        self.cursor.setBlockFormat(spacer)

        seam_bf = _seam_block_format(self.group, band_id) if banded else None
        seam_cf = _seam_char_format() if banded else None

        def _make_band(band_idx: int, chunk_rows: int, is_last: bool) -> QTextTable:
            tf = table_format(self.group)
            tf.setProperty(QUOTE, self.quote)
            if banded:
                tf.setProperty(TABLE_BAND, band_id)
                tf.setColumnWidthConstraints(constraints)
                tf.setTopMargin(0)
                tf.setBottomMargin(36 if is_last else 0)
                tf.setBorder(0)
                tf.setHeaderRowCount(1 if band_idx == 0 else 0)
            return self.cursor.insertTable(chunk_rows, columns, tf)

        band_size = TABLE_BAND_SIZE if banded else rows
        table = _make_band(0, min(band_size, rows), rows <= band_size)
        bands = [table]
        band_idx = 0
        band_start = 0

        first = table.cellAt(0, 0)
        plain, stripe = _table_cell_style(first, False), _table_cell_style(first, True)
        body, header = QTextCharFormat(), QTextCharFormat()
        header.setFontWeight(QFont.Weight.Bold)
        body_code = QTextCharFormat()
        body_code.setProperty(INLINE_CODE, True)
        body_code.setFontFixedPitch(True)
        body_code.setFontFamilies(["Consolas"])
        header_code = QTextCharFormat(body_code)
        header_code.setFontWeight(QFont.Weight.Bold)
        align = Qt.AlignmentFlag
        align_left = QTextBlockFormat()
        align_left.setProperty(GROUP, self.group)
        align_left.setLineHeight(120, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        align_left.setAlignment(align.AlignLeft)
        align_center = QTextBlockFormat(align_left)
        align_center.setAlignment(align.AlignHCenter)
        align_right = QTextBlockFormat(align_left)
        align_right.setAlignment(align.AlignRight)
        prefix = "> " * self.quote
        all_simple = True
        row_strings = []
        band_row_strings: list[list[str]] = [[]]
        row_cells = []
        header_alignments = [":---"] * columns
        row = -1
        local_row = -1
        column = 0
        for token in tokens:
            kind = token.type
            if kind == "tr_open":
                row += 1
                if banded and row >= band_start + band_size:
                    self.cursor = table.lastCursorPosition()
                    self.cursor.movePosition(QTextCursor.MoveOperation.NextBlock)
                    self.cursor.setBlockFormat(seam_bf)
                    self.cursor.setCharFormat(seam_cf)
                    band_idx += 1
                    band_start = row
                    chunk = min(band_size, rows - row)
                    table = _make_band(band_idx, chunk, row + chunk >= rows)
                    bands.append(table)
                    band_row_strings.append([])
                local_row = row - band_start
                column = 0
                row_style = stripe if row == 0 or row % 2 else plain
                row_cells = []
            elif kind in ("th_open", "td_open"):
                cell = table.cellAt(local_row, column)
                col_index = column
                column += 1
                cell.setFormat(row_style)
                self.cursor = cell.firstCursorPosition()
                style = token.attrGet("style") or ""
                if "center" in style:
                    self.cursor.setBlockFormat(align_center)
                    if row == 0:
                        header_alignments[col_index] = ":---:"
                elif "right" in style:
                    self.cursor.setBlockFormat(align_right)
                    if row == 0:
                        header_alignments[col_index] = "---:"
                else:
                    self.cursor.setBlockFormat(align_left)
                self.cursor.setCharFormat(header if row == 0 else body)
            elif kind == "inline":
                children = token.children or ()
                if not children:
                    if all_simple:
                        row_cells.append("")
                elif len(children) == 1 and children[0].type == "text":
                    val = children[0].content
                    self.cursor.insertText(val, header if row == 0 else body)
                    if all_simple:
                        if " " in val or "￼" in val:
                            all_simple = False
                        else:
                            row_cells.append(_escape(val).replace("|", r"\|").replace("\n", "<br>"))
                elif len(children) == 1 and children[0].type == "code_inline":
                    val = children[0].content
                    self.inline_styled_blocks.add(self.cursor.blockNumber())
                    self.cursor.insertText(val, header_code if row == 0 else body_code)
                    if all_simple:
                        runs = _BACKTICK_RE.findall(val)
                        fence = "`" * (max(map(len, runs), default=0) + 1)
                        padding = " " if val.startswith(("`", " ")) or val.endswith(("`", " ")) else ""
                        row_cells.append((fence + padding + val + padding + fence).replace("|", r"\|").replace("\n", "<br>"))
                else:
                    self.inline(children)
                    all_simple = False
            elif kind == "tr_close":
                for missing in range(column, columns):
                    table.cellAt(local_row, missing).setFormat(row_style)
                    if all_simple:
                        row_cells.append("")
                if all_simple:
                    if len(row_cells) != columns:
                        all_simple = False
                    else:
                        line = prefix + "| " + " | ".join(row_cells) + " |"
                        row_strings.append(line)
                        band_row_strings[-1].append(line)
        if all_simple and len(row_strings) == rows:
            if banded:
                for b_tbl, b_lines in zip(bands, band_row_strings):
                    self.table_entries[b_tbl.objectIndex()] = b_lines
                row_strings.insert(1, prefix + "| " + " | ".join(header_alignments) + " |")
                canonical = "\n".join(row_strings) + "\n"
                self.group_entries[self.group] = (canonical, [], _fingerprint(canonical, []))
            else:
                row_strings.insert(1, prefix + "| " + " | ".join(header_alignments) + " |")
                canonical = "\n".join(row_strings) + "\n"
                self.table_entries[table.objectIndex()] = (canonical, [], _fingerprint(canonical, []))
        self.cursor = table.lastCursorPosition()
        self.cursor.movePosition(QTextCursor.MoveOperation.NextBlock)
        self.cursor.setBlockFormat(spacer)
        self.cursor.setCharFormat(QTextCharFormat())
        self.used = False

    def fast_table(self, aligns, raw_rows, md, env):
        """Fill native table band(s) directly from parsed cell strings without intermediate tokens."""
        rows = len(raw_rows)
        columns = len(aligns)
        if not rows or not columns:
            return
        self.has_tables = True
        banded = rows > TABLE_BAND_THRESHOLD
        band_id = uuid.uuid4().hex if banded else None
        constraints = None
        if banded:
            col_weights = [0.0] * columns
            for row_vals in raw_rows:
                for c_idx, val in enumerate(row_vals):
                    if not val:
                        continue
                    n = len(val)
                    if val.isascii():
                        w = (n - 2) * 1.1 if (n >= 3 and val[0] == "`" and val[-1] == "`") else float(n)
                    else:
                        w = n + (len(val.encode("utf-8")) - n) * 0.425
                    if w > col_weights[c_idx]:
                        col_weights[c_idx] = w
            constraints = _band_column_constraints(col_weights, columns)

        if self.used:
            self.cursor.insertBlock()
        spacer = QTextBlockFormat()
        spacer.setProperty(GROUP, self.group)
        spacer.setProperty(SPACER, True)
        self.cursor.setBlockFormat(spacer)

        seam_bf = _seam_block_format(self.group, band_id) if banded else None
        seam_cf = _seam_char_format() if banded else None

        def _make_band(band_idx: int, chunk_rows: int, is_last: bool) -> QTextTable:
            tf = table_format(self.group)
            tf.setProperty(QUOTE, self.quote)
            if banded:
                tf.setProperty(TABLE_BAND, band_id)
                tf.setColumnWidthConstraints(constraints)
                tf.setTopMargin(0)
                tf.setBottomMargin(36 if is_last else 0)
                tf.setBorder(0)
                tf.setHeaderRowCount(1 if band_idx == 0 else 0)
            return self.cursor.insertTable(chunk_rows, columns, tf)

        band_size = TABLE_BAND_SIZE if banded else rows
        body, header = QTextCharFormat(), QTextCharFormat()
        header.setFontWeight(QFont.Weight.Bold)
        body_code = QTextCharFormat()
        body_code.setProperty(INLINE_CODE, True)
        body_code.setFontFixedPitch(True)
        body_code.setFontFamilies(["Consolas"])
        header_code = QTextCharFormat(body_code)
        header_code.setFontWeight(QFont.Weight.Bold)
        align = Qt.AlignmentFlag
        align_left = QTextBlockFormat()
        align_left.setProperty(GROUP, self.group)
        align_left.setLineHeight(120, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        align_left.setAlignment(align.AlignLeft)
        align_center = QTextBlockFormat(align_left)
        align_center.setAlignment(align.AlignHCenter)
        align_right = QTextBlockFormat(align_left)
        align_right.setAlignment(align.AlignRight)
        col_aligns = [
            align_center if a == "center" else align_right if a == "right" else align_left
            for a in aligns
        ]
        header_alignments = [
            ":---:" if a == "center" else "---:" if a == "right" else ":---"
            for a in aligns
        ]
        prefix = "> " * self.quote
        special_search = _INLINE_SPECIAL_RE.search
        parse_inline = md.inline.parse
        next_block_op = QTextCursor.MoveOperation.NextBlock
        styled_add = self.inline_styled_blocks.add

        bands = []
        band_row_strings: list[list[str]] = []
        row_strings: list[str] = []
        all_simple = True
        plain = stripe = None
        table = None

        defer_remaining = False
        eager_rows = rows
        deferred_tail_strings = None
        if self.defer_lazy and banded and rows > TABLE_LAZY_THRESHOLD:
            candidate_eager = min(rows, band_size * TABLE_LAZY_INITIAL_BANDS)
            if candidate_eager < rows:
                tail_strings = _canonical_row_strings_if_simple(raw_rows, candidate_eager, prefix)
                if tail_strings is not None:
                    defer_remaining = True
                    eager_rows = candidate_eager
                    deferred_tail_strings = tail_strings

        row_start = 0
        band_idx = 0
        while row_start < eager_rows:
            chunk = min(band_size, eager_rows - row_start)
            is_last = (not defer_remaining) and (row_start + chunk >= rows)
            if band_idx > 0:
                self.cursor = table.lastCursorPosition()
                self.cursor.movePosition(next_block_op)
                self.cursor.setBlockFormat(seam_bf)
                self.cursor.setCharFormat(seam_cf)
            table = _make_band(band_idx, chunk, is_last)
            bands.append(table)
            if plain is None:
                first_cell = table.cellAt(0, 0)
                plain, stripe = _table_cell_style(first_cell, False), _table_cell_style(first_cell, True)

            b_lines, band_ok, styled = _fill_table_band(
                self, table, raw_rows, row_start, chunk, columns, aligns,
                col_aligns, plain, stripe, header, body, header_code, body_code,
                prefix, md, env, compute_strings=all_simple,
            )
            self.inline_styled_blocks.update(styled)
            if all_simple and band_ok:
                band_row_strings.append(b_lines)
                row_strings.extend(b_lines)
            else:
                all_simple = False
                band_row_strings.append([])

            row_start += chunk
            band_idx += 1

        if defer_remaining:
            lazy_id = uuid.uuid4().hex
            full_row_strings = (row_strings + deferred_tail_strings) if all_simple else None
            self.cursor = table.lastCursorPosition()
            self.cursor.movePosition(next_block_op)
            self.cursor.setBlockFormat(_placeholder_block_format(
                self.group, band_id, lazy_id, rows - eager_rows, _DEFAULT_EST_ROW_HEIGHT,
                start_row=eager_rows,
            ))
            self.cursor.setCharFormat(seam_cf)
            placeholder_num = self.cursor.blockNumber()
            lazy_map = getattr(self.document, "_mdplus_lazy_tables", None)
            if lazy_map is None:
                lazy_map = self.document._mdplus_lazy_tables = {}
            payload = LazyTablePayload(
                lazy_id=lazy_id,
                band_id=band_id,
                group=self.group,
                quote=self.quote,
                aligns=list(aligns),
                raw_rows=raw_rows,
                row_strings=full_row_strings,
                constraints=constraints,
                next_row=eager_rows,
                total_rows=rows,
                placeholder_block=placeholder_num,
                md_env=dict(env) if env else None,
                special_format=self.special_format,
                reference_scope=self.reference_scope,
            )
            lazy_map[lazy_id] = payload
            archive = getattr(self.document, "_mdplus_lazy_archive", None)
            if archive is None:
                archive = self.document._mdplus_lazy_archive = {}
            from dataclasses import replace as _dc_replace
            archive[lazy_id] = _dc_replace(payload)
            if all_simple and full_row_strings is not None and len(full_row_strings) == rows:
                for b_tbl, b_lines in zip(bands, band_row_strings):
                    self.table_entries[b_tbl.objectIndex()] = b_lines
                canonical_lines = list(full_row_strings)
                canonical_lines.insert(1, prefix + "| " + " | ".join(header_alignments) + " |")
                canonical = "\n".join(canonical_lines) + "\n"
                self.group_entries[self.group] = (canonical, [], _fingerprint(canonical, []))
            self.cursor.insertBlock(spacer, QTextCharFormat())
            self.used = False
            return

        if all_simple and len(row_strings) == rows:
            if banded:
                for b_tbl, b_lines in zip(bands, band_row_strings):
                    self.table_entries[b_tbl.objectIndex()] = b_lines
                row_strings.insert(1, prefix + "| " + " | ".join(header_alignments) + " |")
                canonical = "\n".join(row_strings) + "\n"
                self.group_entries[self.group] = (canonical, [], _fingerprint(canonical, []))
            else:
                row_strings.insert(1, prefix + "| " + " | ".join(header_alignments) + " |")
                canonical = "\n".join(row_strings) + "\n"
                self.table_entries[table.objectIndex()] = (canonical, [], _fingerprint(canonical, []))
        self.cursor = table.lastCursorPosition()
        self.cursor.movePosition(next_block_op)
        self.cursor.setBlockFormat(spacer)
        self.cursor.setCharFormat(QTextCharFormat())
        self.used = False

    def render(self, tokens):
        at = 0
        while at < len(tokens):
            token = tokens[at]
            kind = token.type
            if kind == "blockquote_open":
                self.quote += 1
                self.has_quotes = True
            elif kind == "blockquote_close":
                self.quote -= 1
            elif kind in ("bullet_list_open", "ordered_list_open"):
                self.lists.append({"kind": "ordered" if kind == "ordered_list_open" else "bullet", "start": int(token.attrGet("start") or 1), "qt": None, "marker": token.markup})
            elif kind in ("bullet_list_close", "ordered_list_close"):
                self.lists.pop()
            elif kind == "list_item_open":
                self.items.append({"used": False})
            elif kind == "list_item_close":
                self.items.pop()
            elif kind in ("paragraph_open", "heading_open"):
                self.start(heading=int(token.tag[1]) if kind == "heading_open" else 0, loose=not token.hidden)
            elif kind == "inline":
                self.inline(token.children or [], task=bool(re.match(r"^\[[ xX]\](?:[ \t]+|$)", token.content)))
            elif kind in ("fence", "code_block"):
                language = token.info.strip()
                if language.split(maxsplit=1)[:1] == ["mermaid"]:
                    self.start("special")
                    self.cursor.insertText("\ufffc", self.special_format(SpecialNode("mermaid", token.content.removesuffix("\n"))))
                else:
                    self.code(token.content, language, token.markup or "```")
            elif kind == "math_block":
                self.start("special")
                self.cursor.insertText("\ufffc", self.special_format(SpecialNode("math", token.content, True, token.meta.get("raw", ""))))
            elif kind == "hr":
                self.start("hr")
                bf = self.cursor.blockFormat()
                bf.setProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth, QTextLength(QTextLength.Type.PercentageLength, 100))
                self.cursor.setBlockFormat(bf)
            elif kind == "html_block":
                self.start("html")
                self.cursor.insertText(token.content.rstrip("\n").replace("\n", "\u2028"))
            elif kind == "fast_table":
                self.fast_table(token.meta["aligns"], token.meta["rows"], token.meta["md"], token.meta["env"])
            elif kind == "table_open":
                finish = at + 1
                while finish < len(tokens) and tokens[finish].type != "table_close":
                    finish += 1
                self.table(tokens[at:finish + 1])
                at = finish
            at += 1


def populate(document: QTextDocument, source: str, special_format, node_reader, *, tokens=None, cancelled=None,
             initial_tables=None, initial_paragraphs=None, defer_lazy=True):
    if tokens is None:
        tokens = _populate_parser().parse(source)
    document.clear()
    if hasattr(document, "_mdplus_lazy_tables"):
        document._mdplus_lazy_tables.clear()
    if hasattr(document, "_mdplus_lazy_archive"):
        document._mdplus_lazy_archive.clear()
    # Present one complete tree to Qt's layout and syntax highlighter. Each
    # inserted line/cell would otherwise reshape the partially built document.
    transaction = QTextCursor(document)
    transaction.beginEditBlock()
    try:
        pending, precomputed_tables, precomputed_groups, hints = _populate_groups(
            document, source, tokens, special_format, cancelled, initial_paragraphs, defer_lazy=defer_lazy,
        )
    finally:
        transaction.endEditBlock()
    # QTextTable publishes its frame/cell tree when the transaction closes.
    # Fingerprint that committed tree before attaching exact source slices.
    if pending:
        transaction.beginEditBlock()
        try:
            _record_source_groups(
                document, pending, node_reader, initial_tables, initial_paragraphs,
                precomputed_tables, precomputed_groups,
            )
        finally:
            transaction.endEditBlock()
    document._mdplus_highlight_hint = (document.revision(), *hints)


def _populate_groups(document, source, tokens, special_format, cancelled=None, initial_paragraphs=None, *, defer_lazy=True):
    lines = _source_lines(source)
    offsets, total = [], 0
    for line in lines:
        offsets.append(total)
        total += len(line)
    importer = _Importer(document, special_format, defer_lazy=defer_lazy)
    pending = {}
    had_group = False
    previous = 0
    for (start, end), children in _source_groups(tokens):
        if cancelled and cancelled():
            from concurrent.futures import CancelledError
            raise CancelledError()
        had_group = True
        identity = uuid.uuid4().hex
        importer.group = identity
        prefix = "".join(lines[previous:start])
        raw = "".join(lines[start:end])
        if (len(children) == 3
                and children[0].type in ("paragraph_open", "heading_open")
                and children[1].type == "inline"
                and (inline_children := children[1].children)
                and len(inline_children) == 1
                and inline_children[0].type == "text"
                and " " not in inline_children[0].content
                and "￼" not in inline_children[0].content
                and "\n" not in inline_children[0].content
                and "\r" not in inline_children[0].content):
            heading = int(children[0].tag[1]) if children[0].type == "heading_open" else 0
            block_number = importer.simple_block(heading, inline_children[0].content, identity, raw, prefix)
            if initial_paragraphs is not None:
                initial_paragraphs[block_number] = (identity, prefix, raw)
            previous = end
            continue
        patches, complete = _source_image_patches(document, children, lines, offsets, start, end)
        importer.render(children)
        pending[identity] = (raw, prefix, patches, complete)
        previous = end
    if not had_group:
        # A document containing only whitespace/reference definitions has no
        # parsed block. Retain its exact source in the root tail nonetheless.
        identity = uuid.uuid4().hex
        fmt = document.begin().blockFormat()
        fmt.setProperty(GROUP, identity)
        QTextCursor(document).setBlockFormat(fmt)
        pending[identity] = ("", "", [], True)
    root = document.rootFrame()
    fmt = root.frameFormat()
    fmt.setProperty(TAIL, "".join(lines[previous:]))
    fmt.setProperty(REFERENCE_SCOPE, importer.reference_scope)
    root.setFrameFormat(fmt)
    hints = (importer.has_code, importer.has_headings, importer.has_tables, importer.has_quotes, frozenset(importer.inline_styled_blocks))
    return pending, importer.table_entries, importer.group_entries, hints


def _is_banded_group(items) -> bool:
    if len(items) < 2 or not isinstance(items[0], QTextTable):
        return False
    band_id = items[0].format().property(TABLE_BAND)
    if not band_id:
        return False
    for index, item in enumerate(items):
        if isinstance(item, QTextTable):
            if item.format().property(TABLE_BAND) != band_id:
                return False
        elif index == len(items) - 1 and not isinstance(item, int):
            fmt = item.blockFormat()
            if fmt.property(TABLE_BAND) != band_id or not fmt.property(TABLE_LAZY_PLACEHOLDER):
                return False
        else:
            return False
    return True


def _record_source_groups(document, pending, node_reader, initial_tables=None, initial_paragraphs=None,
                          precomputed_tables=None, precomputed_groups=None):
    canonical = {}
    single_blocks = {}
    for identity, items in _group_items(document):
        if identity not in pending:
            continue
        banded = _is_banded_group(items)
        if banded and precomputed_groups is not None and identity in precomputed_groups:
            entry = precomputed_groups[identity]
        elif (precomputed_tables is not None and len(items) == 1 and isinstance(items[0], QTextTable)
                and items[0].objectIndex() in precomputed_tables):
            entry = precomputed_tables[items[0].objectIndex()]
        else:
            entry = _group_entry(items, node_reader)
        canonical[identity] = entry[2]
        # This is the editor's existing initial table record. Produce it while
        # fingerprinting the committed cells, not by serializing them again.
        if initial_tables is not None and banded and precomputed_tables is not None:
            for tbl in items:
                if isinstance(tbl, QTextTable) and tbl.objectIndex() in precomputed_tables:
                    initial_tables[tbl.objectIndex()] = precomputed_tables[tbl.objectIndex()]
        elif initial_tables is not None and len(items) == 1 and isinstance(items[0], QTextTable):
            initial_tables[items[0].objectIndex()] = entry
        elif initial_paragraphs is not None and len(items) == 1 and not isinstance(items[0], QTextTable) and not entry[1]:
            single_blocks[identity] = items[0]
    recorded = set()
    for identity, item in _items(document):
        if identity in recorded or identity not in pending:
            continue
        recorded.add(identity)
        raw, prefix, patches, complete = pending[identity]
        fmt = item.format() if isinstance(item, QTextTable) else item.blockFormat()
        # Source fidelity belongs to the same native undo records as the blocks.
        # Discarded redo branches and document resets release their source too.
        # Store a digest rather than a second full canonical Markdown copy.
        set_json(fmt, SOURCE_META, {
            "identity": identity, "raw": raw, "prefix": prefix,
            "canonical": canonical[identity],
            "images": patches, "images_complete": complete,
        })
        if isinstance(item, QTextTable):
            item.setFormat(fmt)
        else:
            QTextCursor(item).setBlockFormat(fmt)
            if (initial_paragraphs is not None and identity in single_blocks
                    and not patches and not fmt.property(SPACER) and item.textList() is None):
                initial_paragraphs[item.blockNumber()] = (identity, prefix, raw)


def _escape(text: str) -> str:
    if not _ESCAPE_ANY.search(text):
        return text
    return _ESCAPE_RE.sub(r"\\\1", text.replace("&", "&amp;"))


def _paragraph_literal(value: str) -> str:
    """Typed punctuation must not turn into a different block on next import."""
    if "\n" not in value and (not value or value[0] not in " \t#-+0123456789="):
        return value
    lines = value.split("\n")
    result = []
    for line in lines:
        line = _PARA_HEADING_RE.sub(r"\1\\\2", line)
        line = _PARA_ORDERED_RE.sub(r"\1\\\2", line)
        if _PARA_HR_RE.fullmatch(line):
            line = "\\" + line
        if line.startswith("    "):
            line = "&#32;" + line[1:]
        result.append(line)
    return "\n".join(result)


def _destination(value: str) -> str:
    if any(char.isspace() for char in value) or "(" in value or ")" in value:
        return "<" + value.replace("<", "%3C").replace(">", "%3E") + ">"
    return value.replace("\\", "\\\\")


def _title(value: str) -> str:
    return (' "' + value.replace("\\", "\\\\").replace('"', '\\"') + '"') if value else ""


def inline_markdown(block, node_reader, *, table=False, header=False, resolve_image=None, origins=None) -> str:
    result = []
    active = None
    active_inline_link = None
    label_parts = []
    inline_link_parts = []

    def emit(value):
        result.append(value.replace("|", r"\|").replace("\n", "<br>") if table else value)

    def finish_reference():
        label = "".join(label_parts)
        original, suffix = active[2:]
        if suffix in ("", "[]") and label != original:
            suffix = "[" + original + "]"
        emit("[" + label + "]" + suffix)
        label_parts.clear()

    def finish_inline_link():
        href, title = active_inline_link
        label = "".join(inline_link_parts)
        emit("[" + label + "](" + _destination(href) + _title(title) + ")")
        inline_link_parts.clear()

    def wrap_marks(text_value: str, fmt: QTextCharFormat) -> str:
        if fmt.fontStrikeOut():
            text_value = "~~" + text_value + "~~"
        if fmt.fontItalic():
            text_value = "*" + text_value + "*"
        if fmt.fontWeight() >= QFont.Weight.Bold and (not block.blockFormat().headingLevel() or fmt.property(EXPLICIT_STRONG)) and (not header or fmt.property(EXPLICIT_STRONG)):
            text_value = "**" + text_value + "**"
        return text_value

    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        iterator += 1
        if not fragment.isValid():
            continue
        fmt, text = fragment.charFormat(), fragment.text()
        reference = fmt.property(LINK_REFERENCE) if fmt.isAnchor() else None
        if reference and reference[0] != block.document().rootFrame().frameFormat().property(REFERENCE_SCOPE):
            reference = None
        inline_link = (
            (fmt.anchorHref(), str(fmt.property(LINK_TITLE) or ""))
            if (not reference and fmt.isAnchor() and fmt.anchorHref())
            else None
        )
        if active and reference != active:
            finish_reference()
        if active_inline_link and (inline_link != active_inline_link or fmt.isImageFormat()):
            finish_inline_link()
        active = reference
        active_inline_link = None if fmt.isImageFormat() else inline_link
        node = node_reader(fmt)
        if node:
            value = "".join(node.markdown() for _ in object_positions(fragment))
        elif fmt.isImageFormat():
            image = fmt.toImageFormat()
            alt = str(image.property(IMAGE_ALT) or image.property(QTextFormat.Property.ImageAltText) or "")
            title = str(image.property(IMAGE_TITLE) or image.property(QTextFormat.Property.ImageTitle) or "")
            original = str(image.property(IMAGE_SOURCE) or image.name())
            url = resolve_image(image.name(), original) if resolve_image is not None else image.name()
            value = "![" + _escape(alt) + "](" + _destination(url) + _title(title) + ")"
            count = sum(1 for _ in object_positions(fragment))
            if origins is not None:
                name = image.name()
                for _ in range(count):
                    origins.append((name, original))
            value = value * count
        elif fmt.property(INLINE_CODE) or (fmt.fontFixedPitch() and block.blockFormat().property(KIND) != "code"):
            runs = _BACKTICK_RE.findall(text)
            fence = "`" * (max(map(len, runs), default=0) + 1)
            padding = " " if text.startswith(("`", " ")) or text.endswith(("`", " ")) else ""
            value = wrap_marks(fence + padding + text + padding + fence, fmt)
        else:
            value = _escape(text)
            value = value.replace("\u2028", "\n" if fmt.property(SOFTBREAK) else "  \n")
            # Keep spaces outside delimiters so CommonMark actually parses marks.
            stripped = value.strip()
            if stripped:
                start = len(value) - len(value.lstrip())
                before, after = value[:start], value[start + len(stripped):]
                value = before + wrap_marks(stripped, fmt) + after
        if active:
            label_parts.append(value)
            continue
        if active_inline_link:
            inline_link_parts.append(value)
            continue
        if inline_link:
            href, title = inline_link
            value = "[" + value + "](" + _destination(href) + _title(title) + ")"
        emit(value)
    if active:
        finish_reference()
    if active_inline_link:
        finish_inline_link()
    return "".join(result)


def _items(document, paragraphs=None):
    count = document.blockCount()
    if paragraphs and len(paragraphs) > count // 2:
        frames = document.rootFrame().childFrames()
        if all(isinstance(frame, QTextTable) and not frame.childFrames() for frame in frames):
            tables = {frame.firstCursorPosition().block().blockNumber(): frame for frame in frames}
            number = 0
            while number < count:
                table = tables.get(number)
                if table is not None:
                    yield str(table.format().property(GROUP) or ""), table
                    number = table.lastCursorPosition().block().blockNumber() + 1
                    continue
                entry = paragraphs.get(number)
                if entry is not None:
                    yield entry[0], number
                else:
                    block = document.findBlockByNumber(number)
                    fmt = block.blockFormat()
                    if not (fmt.property(SPACER) and not block.text()):
                        yield str(fmt.property(GROUP) or ""), block
                number += 1
            return
    iterator = document.rootFrame().begin()
    while not iterator.atEnd():
        frame = iterator.currentFrame()
        block = iterator.currentBlock()
        if isinstance(frame, QTextTable):
            yield str(frame.format().property(GROUP) or ""), frame
        elif block.isValid() and not (block.blockFormat().property(SPACER) and not block.text()):
            yield str(block.blockFormat().property(GROUP) or ""), block
        iterator += 1


def _table_row(table, row, prefix, node_reader, resolve_image=None, origins=None, *, is_header_band=True):
    cells = []
    for col in range(table.columns()):
        cell = table.cellAt(row, col)
        block, end = cell.firstCursorPosition().block(), cell.lastCursorPosition().position()
        values = []
        while block.isValid() and block.position() <= end:
            values.append(inline_markdown(block, node_reader, table=True, header=(is_header_band and row == 0),
                                          resolve_image=resolve_image, origins=origins))
            block = block.next()
        cells.append("<br>".join(values))
    return prefix + "| " + " | ".join(cells) + " |"


def _table_alignment(table, prefix):
    alignments = []
    for col in range(table.columns()):
        alignment = table.cellAt(0, col).firstCursorPosition().blockFormat().alignment()
        alignments.append(":---:" if alignment & Qt.AlignmentFlag.AlignHCenter else "---:" if alignment & Qt.AlignmentFlag.AlignRight else ":---")
    return prefix + "| " + " | ".join(alignments) + " |"


def _table_string(table, node_reader, resolve_image=None, origins=None):
    prefix = "> " * int(table.format().property(QUOTE) or 0)
    rows = [_table_row(table, row, prefix, node_reader, resolve_image, origins=origins) for row in range(table.rows())]
    rows.insert(1, _table_alignment(table, prefix))
    return "\n".join(rows)


def _banded_table_string(items, node_reader, resolve_image=None, origins=None):
    first = items[0]
    prefix = "> " * int(first.format().property(QUOTE) or 0)
    rows = []
    band_idx = 0
    for item in items:
        if isinstance(item, QTextTable):
            is_first = band_idx == 0
            for row in range(item.rows()):
                rows.append(_table_row(item, row, prefix, node_reader, resolve_image, origins=origins, is_header_band=is_first))
            band_idx += 1
        else:
            lazy_id = item.blockFormat().property(TABLE_LAZY_PLACEHOLDER)
            payload = _lazy_payload(item.document(), lazy_id) if lazy_id else None
            if payload is not None:
                rows.extend(payload.rows_from(_placeholder_start_row(item, payload)))
    rows.insert(1, _table_alignment(first, prefix))
    return "\n".join(rows)


def _render_items(items, node_reader, resolve_image=None, *, trim=True, origins=None):
    output = []
    at = 0
    previous_list = None
    list_indents = {1: ""}
    list_widths = {}
    while at < len(items):
        item = items[at]
        if isinstance(item, QTextTable):
            if output and output[-1] != "":
                output.append("")
            band_id = item.format().property(TABLE_BAND)
            if band_id:
                finish = at + 1
                while finish < len(items):
                    nxt = items[finish]
                    if isinstance(nxt, QTextTable) and nxt.format().property(TABLE_BAND) == band_id:
                        finish += 1
                    elif (not isinstance(nxt, QTextTable) and not isinstance(nxt, int)
                          and nxt.blockFormat().property(TABLE_BAND) == band_id
                          and nxt.blockFormat().property(TABLE_LAZY_PLACEHOLDER)):
                        finish += 1
                        break
                    else:
                        break
                if finish - at > 1:
                    output.append(_banded_table_string(items[at:finish], node_reader, resolve_image, origins=origins))
                    previous_list = None
                    at = finish
                    continue
            output.append(_table_string(item, node_reader, resolve_image, origins=origins))
            previous_list = None
            at += 1
            continue
        fmt = item.blockFormat()
        kind = str(fmt.property(KIND) or "paragraph")
        quote = int(fmt.property(QUOTE) or fmt.property(QTextFormat.Property.BlockQuoteLevel) or 0)
        meta = property_json(fmt, LIST)
        qlist = item.textList()
        if qlist is not None:
            if meta is None:
                meta = {"depth": qlist.format().indent(), "kind": "ordered" if qlist.format().style() == QTextListFormat.Style.ListDecimal else "bullet", "start": qlist.format().start(), "loose": False}
            meta = dict(meta)
            meta["continuation"] = False
            number = qlist.format().start() + qlist.itemNumber(item)
        else:
            number = int((meta or {}).get("start", 1))
        if kind == "code":
            identity = fmt.property(CODE_ID)
            code_lines = [item.text().replace("\u2028", "\n")]
            finish = at + 1
            while finish < len(items) and not isinstance(items[finish], QTextTable) and items[finish].blockFormat().property(KIND) == "code" and items[finish].blockFormat().property(CODE_ID) == identity:
                code_lines.append(items[finish].text().replace("\u2028", "\n"))
                finish += 1
            source = "\n".join(code_lines)
            fence = str(fmt.property(CODE_FENCE) or "```")
            marker = fence[0] if fence[0] in "`~" else "`"
            fence = marker * max(3, len(fence), max((len(run) + 1 for run in re.findall(re.escape(marker) + "+", source)), default=0))
            value = fence + str(fmt.property(CODE_LANGUAGE) or fmt.property(QTextFormat.Property.BlockCodeLanguage) or "") + "\n" + source + "\n" + fence
            at = finish
        else:
            value = "---" if kind == "hr" else item.text().replace("\u2028", "\n") if kind == "html" else inline_markdown(item, node_reader, resolve_image=resolve_image, origins=origins)
            if fmt.headingLevel():
                value = "#" * fmt.headingLevel() + " " + value
            elif kind == "paragraph" and not meta:
                value = _paragraph_literal(value)
            at += 1
        if meta:
            depth = max(1, int(meta.get("depth", 1)))
            indent = "" if depth == 1 else list_indents.get(depth - 1, "    " * (depth - 2)) + " " * max(4, list_widths.get(depth - 1, 4))
            list_indents[depth] = indent
            if meta.get("continuation"):
                width = max(4, list_widths.get(depth, 4))
                prefix = indent + " " * width
            else:
                marker = str(meta.get("marker") or "-") if meta.get("kind") != "ordered" else str(number) + "."
                prefix = indent + marker + " "
                width = len(marker) + 1
                list_widths[depth] = width
                if fmt.marker() == QTextBlockFormat.MarkerType.Checked:
                    prefix += "[x] "
                elif fmt.marker() == QTextBlockFormat.MarkerType.Unchecked:
                    prefix += "[ ] "
            lines = value.split("\n")
            value = prefix + lines[0] + "".join("\n" + indent + " " * max(4, width) + line for line in lines[1:])
            if output and (meta.get("loose") or previous_list is None):
                output.append("")
            previous_list = meta
        else:
            if output:
                output.append("")
            previous_list = None
        output.append("\n".join("> " * quote + line for line in value.split("\n")))
    value = "\n".join(output)
    return value.strip("\n") + "\n" if trim else value


def _group_items(document, paragraphs=None):
    group, values = None, []
    for identity, item in _items(document, paragraphs):
        if group is not None and identity != group:
            yield group, values
            values = []
        group = identity
        values.append(item)
    if values:
        yield group or "", values


def group_strings(document, node_reader):
    for identity, items in _group_items(document):
        yield identity, _render_items(items, node_reader)


def _item_image_origins(items):
    for item in items:
        if isinstance(item, QTextTable):
            block, end = item.firstCursorPosition().block(), item.lastCursorPosition().position()
        else:
            block, end = item, item.position()
        while block.isValid() and block.position() <= end:
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().isImageFormat():
                    fmt = fragment.charFormat().toImageFormat()
                    original = str(fmt.property(IMAGE_SOURCE) or fmt.name())
                    for _ in object_positions(fragment):
                        yield fmt.name(), original
                iterator += 1
            block = block.next()


def _group_entry(items, node_reader):
    origins = []
    canonical = _render_items(items, node_reader, origins=origins)
    return canonical, origins, _fingerprint(canonical, origins)


def _fingerprint(canonical, origins):
    digest = hashlib.sha256(canonical.encode("utf-8"))
    # Equal pixel tokens may have distinct original URLs. Reordering those
    # nodes must not incorrectly reuse source recorded in the previous order.
    digest.update(b"[]" if not origins else _JSON_ENCODE(origins).encode("utf-8"))
    return digest.hexdigest()


def _resolved_raw(original, resolve_image):
    value = original["raw"]
    for patch in sorted(original.get("images", []), key=lambda item: item["start"], reverse=True):
        destination = resolve_image(patch["token"], patch["original"])
        if destination == patch["original"]:
            continue
        target = _destination(destination)
        if patch.get("angle") and not target.startswith("<"):
            target = "<" + target.replace("<", "%3C").replace(">", "%3E") + ">"
        if patch["kind"] == "reference":
            target = "(" + target + _title(patch.get("title", "")) + ")"
        value = value[:patch["start"]] + target + value[patch["end"]:]
    return value


class TableSerializationCache:
    """Reuse independent Markdown paragraphs and rows until the Qt structure changes."""
    def __init__(self, document, tables=None, paragraphs=None):
        self.document = document
        self.revision = document.revision()
        self.block_count = document.blockCount()
        self.tables = {} if tables is None else tables
        self.rows = {}
        self.paragraphs = {} if paragraphs is None else paragraphs
        self.dirty = set()
        document.contentsChange.connect(self.invalidate)

    def invalidate(self, position, removed, added):
        self.revision = self.document.revision()
        previous_count, self.block_count = self.block_count, self.document.blockCount()
        block = self.document.findBlock(position)
        last_position = min(position + added, self.document.characterCount() - 1)
        last = self.document.findBlock(last_position)
        if not block.isValid() or not last.isValid():
            self.paragraphs.clear()
            self.dirty.clear()
            self.tables.clear()
            self.rows.clear()
            return
        first_number, last_number = block.blockNumber(), last.blockNumber()
        delta = self.block_count - previous_count
        if delta or first_number != last_number:
            frames = self.document.rootFrame().childFrames()
            if self.paragraphs and all(isinstance(frame, QTextTable) for frame in frames):
                self._shift_paragraphs(first_number, last_number, delta)
            else:
                self.paragraphs.clear()
            self.dirty.clear()
            untouched = {frame.objectIndex() for frame in frames if isinstance(frame, QTextTable)
                         and (frame.lastPosition() < position or frame.firstPosition() > last_position)}
            self.tables = {key: entry for key, entry in self.tables.items() if key in untouched}
            self.rows = {key: rows for key, rows in self.rows.items() if key in self.tables}
            return
        if first_number in self.paragraphs:
            self.dirty.add(first_number)
        if self.tables:
            table = QTextCursor(block).currentTable()
            if table is not None:
                key = table.objectIndex()
                entry = self.tables.get(key)
                cell = table.cellAt(position)
                if ((isinstance(entry, list) or (isinstance(entry, tuple) and not entry[1]))
                        and "\ufffc" not in block.text() and cell.isValid()
                        and cell.rowSpan() == 1 and not table.childFrames()):
                    self.rows.setdefault(key, set()).add(cell.row())
                else:
                    self.tables.pop(key, None)
                    self.rows.pop(key, None)
                parent = table.parentFrame()
                while isinstance(parent, QTextTable):
                    self.tables.pop(parent.objectIndex(), None)
                    self.rows.pop(parent.objectIndex(), None)
                    parent = parent.parentFrame()

    def _shift_paragraphs(self, first, last, delta):
        """Retain unchanged paragraphs across edits that add or remove blocks."""
        retained = {}
        for index, entry in self.paragraphs.items():
            if index in self.dirty:
                continue
            if index < first - 1:
                retained[index] = entry
            elif index + delta > last + 1:
                retained[index + delta] = entry
        self.paragraphs = retained

    def table_entry(self, table, node_reader):
        key = table.objectIndex()
        entry = self.tables.get(key)
        if isinstance(entry, list):
            entry = None
        changed = self.rows.get(key)
        if entry is not None and changed:
            lines = entry[0].removesuffix("\n").split("\n")
            if len(lines) != table.rows() + 1:
                entry = None
            else:
                prefix = "> " * int(table.format().property(QUOTE) or 0)
                for row in changed:
                    lines[row + 1 if row else 0] = _table_row(table, row, prefix, node_reader)
                if 0 in changed:
                    lines[1] = _table_alignment(table, prefix)
                canonical = "\n".join(lines) + "\n"
                entry = canonical, [], _fingerprint(canonical, [])
        if entry is None:
            entry = _group_entry([table], node_reader)
        self.tables[key] = entry
        self.rows.pop(key, None)
        return entry

    def banded_table_entry(self, items, node_reader):
        first = items[0]
        prefix = "> " * int(first.format().property(QUOTE) or 0)
        all_lines = []
        origins = []
        band_idx = 0
        for item in items:
            if not isinstance(item, QTextTable):
                lazy_id = item.blockFormat().property(TABLE_LAZY_PLACEHOLDER)
                payload = _lazy_payload(self.document, lazy_id) if lazy_id else None
                if payload is not None:
                    all_lines.extend(payload.rows_from(_placeholder_start_row(item, payload)))
                continue
            table = item
            is_first = band_idx == 0
            band_idx += 1
            key = table.objectIndex()
            entry = self.tables.get(key)
            changed = self.rows.get(key)
            if isinstance(entry, list) and len(entry) == table.rows():
                if changed:
                    for row in changed:
                        entry[row] = _table_row(table, row, prefix, node_reader, is_header_band=is_first)
                all_lines.extend(entry)
            else:
                band_origins = []
                lines = [
                    _table_row(table, row, prefix, node_reader, origins=band_origins, is_header_band=is_first)
                    for row in range(table.rows())
                ]
                if band_origins:
                    origins.extend(band_origins)
                    self.tables.pop(key, None)
                else:
                    self.tables[key] = lines
                all_lines.extend(lines)
            self.rows.pop(key, None)
        all_lines.insert(1, _table_alignment(first, prefix))
        canonical = "\n".join(all_lines) + "\n"
        return canonical, origins, _fingerprint(canonical, origins)

    def refresh_paragraphs(self, node_reader):
        for number in self.dirty:
            if self.paragraphs[number][1] is None:
                del self.paragraphs[number]
                continue
            block = self.document.findBlockByNumber(number)
            identity = str(block.blockFormat().property(GROUP) or "")
            prefix, value, reusable = _serialize_group(self.document, identity, [block], node_reader, True, self)
            if reusable and identity == self.paragraphs[number][0]:
                self.paragraphs[number] = identity, prefix, value
            else:
                self.paragraphs.pop(number, None)
        self.dirty.clear()

    def split_group(self, identity, items, node_reader):
        """A null prefix marks a paragraph inside one shared source group."""
        parts = []
        pending = []
        for item in items:
            if isinstance(item, int):
                entry = self.paragraphs.get(item)
                if entry is None or entry[0] != identity:
                    item = self.document.findBlockByNumber(item)
                else:
                    _, prefix, value = entry
                    if prefix is None:
                        parts.append(value)
                        continue
                    item = self.document.findBlockByNumber(item)
            if isinstance(item, QTextTable):
                break
            fmt = item.blockFormat()
            if (fmt.property(KIND) not in (None, "paragraph") or fmt.property(SPACER)
                    or fmt.property(LIST) or item.textList() is not None or "\ufffc" in item.text()):
                break
            value = _render_items([item], node_reader, trim=False)
            pending.append((item.blockNumber(), value))
            parts.append(value)
        else:
            for number, value in pending:
                self.paragraphs[number] = identity, None, value
            canonical = "\n\n".join(parts).strip("\n") + "\n"
            return canonical, [], _fingerprint(canonical, [])
        for item in items:
            if isinstance(item, int):
                entry = self.paragraphs.get(item)
                if entry is not None and entry[0] == identity and entry[1] is None:
                    self.paragraphs.pop(item, None)
        return None


def _serialize_group(document, identity, items, node_reader, preserve, table_cache):
    table = items[0] if len(items) == 1 and isinstance(items[0], QTextTable) else None
    banded = _is_banded_group(items)
    entry = None
    if table_cache is not None:
        if table is not None:
            entry = table_cache.table_entry(table, node_reader)
        elif banded:
            entry = table_cache.banded_table_entry(items, node_reader)
        elif len(items) > 1:
            entry = table_cache.split_group(identity, items, node_reader)
        if entry is None and any(isinstance(item, int) for item in items):
            items = [document.findBlockByNumber(item) if isinstance(item, int) else item for item in items]
            for item in items:
                if not isinstance(item, QTextTable):
                    table_cache.paragraphs.pop(item.blockNumber(), None)
    canonical, origins, digest = entry or _group_entry(items, node_reader)
    resolve_image = lambda name, original: image_url(document, name, original)
    original = None
    reusable = False
    if preserve and identity:
        for item in items:
            if isinstance(item, int):
                item = document.findBlockByNumber(item)
            fmt = item.format() if isinstance(item, QTextTable) else item.blockFormat()
            metadata = property_json(fmt, SOURCE_META)
            if metadata and metadata.get("identity") == identity:
                original = metadata
                reusable = (len(items) == 1 and table is None and not origins and not original.get("images")
                            and not fmt.property(SPACER) and item.textList() is None)
                break
    prefix = original["prefix"] if original else None
    if original and original["canonical"] == digest:
        if original.get("images_complete", True):
            return prefix, _resolved_raw(original, resolve_image), reusable
        if all(resolve_image(name, source) == source for name, source in origins):
            return prefix, original["raw"], reusable
    if any(resolve_image(name, source) != name for name, source in origins):
        canonical = _render_items(items, node_reader, resolve_image)
    return prefix, canonical, reusable


def _group_separator(previous, prefix):
    # Original prefixes can start with a reference definition immediately
    # after a heading. A pasted paragraph needs a blank line before it.
    if prefix and re.match(r"[ \t]*[\r\n]", prefix):
        return ""
    ending = previous[-4:].replace("\r\n", "\n").replace("\r", "\n")
    if ending.endswith("\n\n"):
        return ""
    if not ending.endswith("\n"):
        return "\n\n"
    return "\r" if previous.endswith("\r") else "\n"


def serialize(document, node_reader, *, preserve=True, table_cache=None) -> str:
    result = []
    seen = set()
    # Qt emits contentsChange at the end of an edit block. An explicit read
    # inside the transaction must see live cells before that signal arrives.
    if table_cache is not None and (not preserve or table_cache.revision != document.revision()):
        table_cache = None
    tail = str(document.rootFrame().frameFormat().property(TAIL) or "") if preserve else ""
    if table_cache is not None:
        table_cache.refresh_paragraphs(node_reader)
        if len(table_cache.paragraphs) == document.blockCount():
            entries = [table_cache.paragraphs[number] for number in range(document.blockCount())]
            if (all(entry[0] and entry[1] is not None for entry in entries)
                    and len({entry[0] for entry in entries}) == len(entries)):
                return "".join(part for entry in entries for part in entry[1:]) + tail
    paragraphs = table_cache.paragraphs if table_cache is not None else None
    previous_generated = False
    for identity, items in _group_items(document, paragraphs):
        number = None
        if len(items) == 1 and not isinstance(items[0], QTextTable):
            number = items[0] if isinstance(items[0], int) else items[0].blockNumber()
        entry = paragraphs.get(number) if paragraphs is not None else None
        if entry is not None and (identity in seen or entry[0] != identity or entry[1] is None):
            paragraphs.pop(number, None)
            entry = None
        if entry is None:
            prefix, rendered, reusable = _serialize_group(document, identity, items, node_reader,
                                                          preserve and identity not in seen, table_cache)
            if table_cache is not None and number is not None:
                if reusable:
                    paragraphs[number] = identity, prefix, rendered
                else:
                    paragraphs.pop(number, None)
        else:
            _, prefix, rendered = entry
        seen.add(identity)
        if result and (prefix is None or previous_generated):
            result.append(_group_separator(result[-1], prefix))
        if prefix is not None:
            result.append(prefix)
        result.append(rendered)
        previous_generated = prefix is None
    if previous_generated and tail.strip():
        result.append(_group_separator(result[-1], tail))
    result.append(tail)
    return "".join(result)


def copy_metadata(source, destination):
    # Block/table metadata is copied by QTextDocumentFragment and clone().
    # The trailing source is root-frame state and needs explicit propagation.
    frame = destination.rootFrame()
    fmt = frame.frameFormat()
    fmt.setProperty(TAIL, source.rootFrame().frameFormat().property(TAIL) or "")
    fmt.setProperty(REFERENCE_SCOPE, source.rootFrame().frameFormat().property(REFERENCE_SCOPE))
    frame.setFrameFormat(fmt)
    from dataclasses import replace as _dc_replace
    lazy_map = getattr(source, "_mdplus_lazy_tables", None)
    if lazy_map:
        destination._mdplus_lazy_tables = {k: _dc_replace(v) for k, v in lazy_map.items()}
    elif hasattr(destination, "_mdplus_lazy_tables"):
        destination._mdplus_lazy_tables.clear()
    archive = getattr(source, "_mdplus_lazy_archive", None)
    if archive:
        destination._mdplus_lazy_archive = {k: _dc_replace(v) for k, v in archive.items()}
    elif hasattr(destination, "_mdplus_lazy_archive"):
        destination._mdplus_lazy_archive.clear()
    copy_image_resolvers(source, destination)


def merge_metadata(source, destination):
    from dataclasses import replace as _dc_replace
    previous_archive = dict(getattr(destination, "_mdplus_lazy_archive", None) or {})
    copy_metadata(source, destination)
    if previous_archive:
        merged = getattr(destination, "_mdplus_lazy_archive", None)
        if merged is None:
            merged = destination._mdplus_lazy_archive = {}
        for k, v in previous_archive.items():
            merged.setdefault(k, _dc_replace(v))


def discard_metadata(document):
    """A copied selection must not reuse the full source group or references."""
    for _identity, item in _items(document):
        fmt = item.format() if isinstance(item, QTextTable) else item.blockFormat()
        if not fmt.hasProperty(SOURCE_META):
            continue
        fmt.clearProperty(SOURCE_META)
        if isinstance(item, QTextTable):
            item.setFormat(fmt)
        else:
            QTextCursor(item).setBlockFormat(fmt)
    frame = document.rootFrame()
    fmt = frame.frameFormat()
    fmt.clearProperty(TAIL)
    fmt.clearProperty(REFERENCE_SCOPE)
    frame.setFrameFormat(fmt)


def adopt_html(document):
    """Give Qt's external HTML fragment the semantic attributes we persist."""
    code_id = None
    for block in blocks(document):
        cursor = QTextCursor(block)
        fmt = block.blockFormat()
        if fmt.nonBreakableLines():
            first = code_id is None
            code_id = code_id or uuid.uuid4().hex
            fmt.setProperty(KIND, "code")
            fmt.setProperty(CODE_ID, code_id)
            fmt.setProperty(CODE_FENCE, "```")
            following = block.next()
            style_fenced_line(fmt, first=first, last=not following.isValid() or not following.blockFormat().nonBreakableLines())
            cursor.setBlockFormat(fmt)
        else:
            code_id = None
        changes = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                char = fragment.charFormat()
                changed = False
                if char.isAnchor() and char.toolTip():
                    char.setProperty(LINK_TITLE, char.toolTip())
                    changed = True
                if char.fontWeight() >= QFont.Weight.Bold:
                    char.setProperty(EXPLICIT_STRONG, True)
                    changed = True
                if not code_id and any(family.lower() in ("monospace", "courier", "courier new") for family in char.fontFamilies() or []):
                    char.setProperty(INLINE_CODE, True)
                    changed = True
                if changed:
                    changes.append((fragment.position(), fragment.length(), char))
            iterator += 1
        for position, length, char in changes:
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.setCharFormat(char)
