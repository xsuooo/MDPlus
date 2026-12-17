"""Native regressions translated from production writing/media contracts."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, QPointF, Qt, QTimer, QMimeData, QUrl
from PySide6.QtGui import QImage, QInputMethodEvent, QTextBlock, QTextCursor, QTextDocument, QTextFormat, QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit

from mdplus_native import semantic
from mdplus_native.editor import RichEditor, FRAGMENT_MIME, document_markdown
from test_document import FakeRenderer


COMPLEX = """# Original title

Ordinary **bold** and [reference][doc].

~~~typescript meta-info
const value = "<unchanged>";
~~~

3. first

4. second
   - child
     - [x] done
     - [ ] next

> quote with [link](<target with space.md> "a title")
>
> more quote

| Left | Center | Right |
| :--- | :----: | ----: |
| one | two | three |

![alt text][pic]

```mermaid
flowchart LR
A-->B
```

$$
\\frac{a}{b}
$$

[doc]: ./other.md "document title"
[pic]: ./assets/local.png "picture title"
"""


class EditorFeatureTests(unittest.TestCase):
    def test_table_cache_reads_exact_live_cells_during_transactions_undo_and_restructure(self):
        self.editor.set_markdown("| H | J |\r\n|---|---|\r\n| a | b |\r\n\r\nTail\r\n")
        doc = self.editor.document()
        table = doc.rootFrame().childFrames()[0]
        cell = table.cellAt(1, 0).firstCursorPosition()
        cell.beginEditBlock()
        try:
            cell.insertText("一")
            self.assertEqual(self.editor.markdown(), document_markdown(doc))
            cell.insertText("二")
            self.assertEqual(self.editor.markdown(), document_markdown(doc))
        finally:
            cell.endEditBlock()
        self.editor.setTextCursor(cell)
        self.assertTrue(self.editor.table_action("addRowAfter"))
        for action in (self.editor.undo, self.editor.undo, self.editor.redo, self.editor.redo):
            action()
            self.assertEqual(self.editor.markdown(), document_markdown(doc))

    def test_paragraph_cache_survives_line_edits_undo_and_formatting(self):
        source = "\n\n".join(f"Paragraph {index} 中文" for index in range(600))
        self.editor.set_markdown(source)
        doc = self.editor.document()
        cache = self.editor._table_serialization
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)

        cursor = QTextCursor(doc.findBlockByNumber(180))
        cursor.setPosition(cursor.block().position() + 5)
        self.editor.setTextCursor(cursor)
        self.editor.insertPlainText("前\n中\n后")
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)
        with patch.object(doc, "findBlockByNumber", wraps=doc.findBlockByNumber) as find_block:
            self.assertEqual(self.editor.markdown(), document_markdown(doc))
            self.assertLess(find_block.call_count, 12)

        self.editor.undo()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)
        self.editor.redo()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))

        target = QTextCursor(doc.findBlockByNumber(360))
        self.editor.setTextCursor(target)
        self.editor.set_heading(2)
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))

        first = doc.findBlockByNumber(450).position()
        last = doc.findBlockByNumber(454).position()
        target = QTextCursor(doc)
        target.setPosition(first)
        target.setPosition(last, QTextCursor.MoveMode.KeepAnchor)
        target.removeSelectedText()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))

    def test_multiline_paste_reuses_paragraphs_through_edit_undo_and_redo(self):
        source = "\n".join(f"Paragraph {number} **bold** 中文" for number in range(320))
        self.editor.set_markdown("")
        incoming = QMimeData()
        incoming.setText(source)
        self.editor.insertFromMimeData(incoming)

        doc = self.editor.document()
        cache = self.editor._table_serialization
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)

        cursor = QTextCursor(doc)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.editor.setTextCursor(cursor)
        with patch.object(semantic, "_render_items", wraps=semantic._render_items) as render:
            self.editor.insertPlainText(" added")
            updated = self.editor.markdown()
            self.assertLessEqual(render.call_count, 2)
        self.assertEqual(updated, document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)

        self.editor.undo()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.assertGreater(len(cache.paragraphs), doc.blockCount() // 2)
        self.editor.redo()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))

    def test_mixed_quote_list_group_does_not_keep_partial_paragraph_cache(self):
        source = "> first\n>\n> - item\n>\n> last\n"
        self.editor.set_markdown(source)
        self.assertEqual(self.editor.markdown(), source)
        self.assertEqual(document_markdown(self.editor.document()), source)
        self.assertTrue(all(entry[1] is not None for entry in self.editor._table_serialization.paragraphs.values()))

    def test_text_edits_outside_a_table_preserve_both_serialization_caches(self):
        paragraphs = "\n\n".join(f"Paragraph {index} 中文" for index in range(320))
        table = "| A | B |\n| --- | --- |\n" + "| cell | value |\n" * 60
        self.editor.set_markdown(paragraphs + "\n\n" + table + "\n\n## Tail")
        doc = self.editor.document()
        cursor = QTextCursor(doc.findBlockByNumber(160))
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        self.editor.setTextCursor(cursor)
        for action in (lambda: self.editor.insertPlainText("\ncontinued\nagain"), self.editor.undo, self.editor.redo):
            action()
            with patch.object(semantic, "_table_row", wraps=semantic._table_row) as row, \
                    patch.object(semantic, "inline_markdown", wraps=semantic.inline_markdown) as inline:
                actual = self.editor.markdown()
                row.assert_not_called()
                self.assertLess(inline.call_count, 12)
            self.assertEqual(actual, document_markdown(doc))

        frames = doc.rootFrame().childFrames()
        frame = frames[0]
        frame.cellAt(20, 1).firstCursorPosition().insertText("新")
        frame.cellAt(0, 0).firstCursorPosition().insertText("标题")
        with patch.object(semantic, "_table_row", wraps=semantic._table_row) as row:
            actual = self.editor.markdown()
            self.assertCountEqual([call.args[1] for call in row.call_args_list], [0, 20])
        self.assertEqual(actual, document_markdown(doc))
        frame.cellAt(20, 1).lastCursorPosition().insertBlock()
        self.assertEqual(self.editor.markdown(), document_markdown(doc))
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), actual)

    def test_large_banded_table_navigation_commands_undo_and_export(self):
        from PySide6.QtGui import QTextTable
        rows = 96
        body = "\n".join(
            f"| Row {i} | {i} | 中文 {i} | `code_{i}` |"
            for i in range(rows)
        )
        source = "# Big Table\n\n| Name | Num | Notes | Code |\n| :--- | ---: | :---: | :--- |\n" + body + "\n\nAfter\n"
        self.editor.set_markdown(source)
        self.assertEqual(self.editor.markdown(), source)
        doc = self.editor.document()
        tables = [f for f in doc.rootFrame().childFrames() if isinstance(f, QTextTable)]
        self.assertGreater(len(tables), 1)
        self.assertEqual(sum(t.rows() for t in tables), rows + 1)
        self.assertEqual(tables[0].format().headerRowCount(), 1)
        self.assertTrue(all(t.format().headerRowCount() == 0 for t in tables[1:]))

        # Bold text in Band 1 local row 0 (data row 32) must serialize as **bold**.
        band1 = tables[1]
        c = band1.cellAt(0, 0).firstCursorPosition()
        c.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(c)
        self.editor.toggle_mark("bold")
        self.assertIn("| **Row 31** |", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

        # Tab / Shift+Tab and Up / Down cross band seams seamlessly.
        b0 = tables[0]
        self.editor.setTextCursor(b0.cellAt(b0.rows() - 1, b0.columns() - 1).firstCursorPosition())
        QTest.keyClick(self.editor, Qt.Key.Key_Tab)
        self.assertEqual(self.editor.textCursor().currentTable(), tables[1])
        self.assertEqual(tables[1].cellAt(self.editor.textCursor()).row(), 0)
        self.assertEqual(tables[1].cellAt(self.editor.textCursor()).column(), 0)
        QTest.keyClick(self.editor, Qt.Key.Key_Backtab)
        self.assertEqual(self.editor.textCursor().currentTable(), tables[0])
        self.assertEqual(tables[0].cellAt(self.editor.textCursor()).row(), b0.rows() - 1)

        self.editor.setTextCursor(b0.cellAt(b0.rows() - 1, 2).firstCursorPosition())
        QTest.keyClick(self.editor, Qt.Key.Key_Down)
        self.assertEqual(self.editor.textCursor().currentTable(), tables[1])
        self.assertEqual(tables[1].cellAt(self.editor.textCursor()).row(), 0)
        self.assertEqual(tables[1].cellAt(self.editor.textCursor()).column(), 2)
        QTest.keyClick(self.editor, Qt.Key.Key_Up)
        self.assertEqual(self.editor.textCursor().currentTable(), tables[0])
        self.assertEqual(tables[0].cellAt(self.editor.textCursor()).row(), b0.rows() - 1)
        self.assertEqual(tables[0].cellAt(self.editor.textCursor()).column(), 2)

        # Logical table_context and table_action across bands + single-step undo.
        self.editor.setTextCursor(tables[1].cellAt(0, 1).firstCursorPosition())
        ctx = self.editor.table_context()
        self.assertEqual((ctx["row"], ctx["rows"], ctx["col"], ctx["cols"]), (b0.rows(), rows + 1, 1, 4))
        self.assertTrue(self.editor.table_action("deleteRow"))
        self.assertEqual(self.editor.table_context()["rows"], rows)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

        self.editor.setTextCursor(tables[1].cellAt(0, 1).firstCursorPosition())
        self.assertTrue(self.editor.table_action("addColAfter"))
        self.assertEqual(self.editor.table_context()["cols"], 5)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

        # Enter exits past the final band, never into a seam block.
        self.editor.setTextCursor(tables[1].cellAt(2, 0).firstCursorPosition())
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        self.assertIsNone(self.editor.textCursor().currentTable())
        self.assertGreater(self.editor.textCursor().position(), tables[-1].lastPosition())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

        # Export merges bands into a single unified HTML <table> (excluding Qt's root frame wrapper).
        html_out = self.editor.export_html()
        self.assertEqual(html_out.count('<table border="1"'), 1)
        self.assertIn("Row 95", html_out)
        self.assertIn("code_95", html_out)

        # deleteTable removes all bands in one undo step.
        self.editor.setTextCursor(tables[1].cellAt(0, 0).firstCursorPosition())
        self.assertTrue(self.editor.table_action("deleteTable"))
        self.assertNotIn("Row 0", self.editor.markdown())
        self.assertNotIn("Row 95", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_deferred_offscreen_table_bands_preserve_markdown_export_scroll_and_undo(self):
        from PySide6.QtGui import QTextTable
        from mdplus_native.search import SearchController
        rows = 400
        body = "\n".join(f"| Row {i} | {i} | 中文 {i} | `val_{i}` |" for i in range(rows))
        source = "# Deferred Table\n\n| Name | Num | Notes | Code |\n| :--- | ---: | :---: | :--- |\n" + body + "\n\nTail\n"
        self.editor.set_markdown(source)
        doc = self.editor.document()
        initial_tables = [f for f in doc.rootFrame().childFrames() if isinstance(f, QTextTable)]
        self.assertTrue(self.editor.has_lazy_tables())
        self.assertEqual(len(initial_tables), semantic.TABLE_LAZY_INITIAL_BANDS)
        self.assertEqual(sum(t.rows() for t in initial_tables), semantic.TABLE_BAND_SIZE * semantic.TABLE_LAZY_INITIAL_BANDS)

        # Serialization and HTML export preserve all 401 rows without dirtying or materializing live editor.
        self.assertEqual(self.editor.markdown(), source)
        self.assertTrue(self.editor.has_lazy_tables())
        self.editor.setTextCursor(initial_tables[0].cellAt(0, 0).firstCursorPosition())
        self.assertEqual(self.editor.table_context()["rows"], rows + 1)
        html_out = self.editor.export_html()
        self.assertEqual(html_out.count('<table border="1"'), 1)
        self.assertIn("Row 399", html_out)
        self.assertTrue(self.editor.has_lazy_tables())
        self.assertFalse(doc.isUndoAvailable())
        self.assertFalse(doc.isModified())

        # Scrolling materializes on demand with zero undo entries and zero dirty state.
        sb = self.editor.verticalScrollBar()
        sb.setValue(sb.maximum() // 3)
        self.app.processEvents()
        after_scroll = [f for f in doc.rootFrame().childFrames() if isinstance(f, QTextTable)]
        self.assertGreater(len(after_scroll), len(initial_tables))
        self.assertFalse(doc.isUndoAvailable())
        self.assertFalse(doc.isModified())
        self.assertEqual(self.editor.markdown(), source)

        # First edit cleanly materializes remaining bands before Undo Step #1 so Ctrl+Z restores exact source.
        self.editor.setTextCursor(after_scroll[0].cellAt(1, 0).firstCursorPosition())
        QTest.keyClicks(self.editor, "Z")
        self.assertFalse(self.editor.has_lazy_tables())
        self.assertIn("| ZRow 0 |", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)
        self.assertFalse(doc.isUndoAvailable())

        # Search finds matches deep in deferred rows cleanly.
        self.editor.set_markdown(source)
        self.assertTrue(self.editor.has_lazy_tables())
        search = SearchController()
        search.set_editor(self.editor)
        search.configure("Row 399")
        self.assertEqual(len(search.matches), 1)
        self.assertFalse(self.editor.has_lazy_tables())

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = RichEditor(renderer=FakeRenderer())
        self.editor.resize(950, 700)
        self.editor.show()

    def tearDown(self):
        if self.editor._media_viewer:
            self.editor._media_viewer.close()
        self.editor.close()
        self.editor.deleteLater()
        self.app.processEvents()

    def select(self, needle):
        cursor = self.editor.document().find(needle)
        self.assertFalse(cursor.isNull(), needle)
        self.editor.setTextCursor(cursor)
        return cursor

    def caret(self, needle, *, end=False):
        cursor = self.select(needle)
        cursor.setPosition(cursor.selectionEnd() if end else cursor.selectionStart())
        self.editor.setTextCursor(cursor)
        return cursor

    def test_unrelated_edit_preserves_every_other_source_block_exactly(self):
        self.editor.set_markdown(COMPLEX)
        self.select("Original").insertText("Changed")
        markdown = self.editor.markdown()
        self.assertEqual(markdown[markdown.index("\n\n"):], COMPLEX[COMPLEX.index("\n\n"):])
        self.assertIn("# Changed title", markdown)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), COMPLEX)

    def test_changed_list_keeps_start_looseness_nesting_and_task_states(self):
        self.editor.set_markdown(COMPLEX)
        self.select("first").insertText("edited")
        tokens = semantic.parser().parse(self.editor.markdown())
        ordered = next(token for token in tokens if token.type == "ordered_list_open")
        self.assertEqual(ordered.attrGet("start"), 3)
        self.assertGreaterEqual(sum(token.type == "bullet_list_open" for token in tokens), 2)
        self.assertIn("[x] done", self.editor.markdown())
        self.assertIn("[ ] next", self.editor.markdown())
        self.assertIn("3. edited\n\n4. second", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), COMPLEX)

    def test_code_text_edit_retains_language_metadata_tabs_and_blank_lines(self):
        source = "before\n\n~~~~typescript meta\n\tconst x = 1;\n\nline\n~~~~\n\nafter"
        self.editor.set_markdown(source)
        self.select("x").insertText("answer")
        result = self.editor.markdown()
        self.assertIn("~~~~typescript meta\n\tconst answer = 1;\n\nline\n~~~~", result)
        self.assertTrue(result.startswith("before\n\n"))
        self.assertTrue(result.endswith("\n\nafter"))

    def test_changed_reference_link_retains_destination_title_and_marks(self):
        self.editor.set_markdown(COMPLEX)
        self.select("Ordinary").insertText("Edited")
        markdown = self.editor.markdown()
        tokens = semantic.parser().parse(markdown)
        links = [child for token in tokens for child in (token.children or []) if child.type == "link_open"]
        self.assertTrue(any(token.attrGet("href") == "./other.md" and token.attrGet("title") == "document title" for token in links))
        self.assertIn('![alt text][pic]', markdown)
        self.assertIn('[pic]: ./assets/local.png "picture title"', markdown)
        self.assertIn("**bold**", markdown)

    def test_table_cell_edit_keeps_column_alignments_and_other_blocks_raw(self):
        self.editor.set_markdown(COMPLEX)
        self.select("two").insertText("changed")
        tokens = semantic.parser().parse(self.editor.markdown())
        header = [token.attrGet("style") for token in tokens if token.type == "th_open"]
        self.assertEqual(header, ["text-align:left", "text-align:center", "text-align:right"])
        self.assertIn("~~~typescript meta-info\n", self.editor.markdown())
        self.assertIn("3. first\n\n4. second\n   - child", self.editor.markdown())

    def test_nested_special_nodes_and_literals_do_not_interfere(self):
        source = '> - [x] $x$ with `$skip$`\n>\n>   ```mermaid\n>   graph TD\n>   A-->B\n>   ```\n\n```python\nprint("$not$")\n```\n'
        self.editor.set_markdown(source)
        self.assertEqual([node["kind"] for node in self.editor.special_nodes()], ["math", "mermaid"])
        self.select("with").insertText("and")
        self.assertIn('print("$not$")', self.editor.markdown())
        self.assertIn("`$skip$`", self.editor.markdown())
        self.assertIn("```mermaid", self.editor.markdown())

    def test_escaped_task_and_plain_text_punctuation_remain_literal(self):
        self.editor.set_markdown("- \\[x] literal\n- [x] actual\n\nliteral \\$math\\$ &amp; value\n")
        self.select("literal").insertText("changed")
        markdown = self.editor.markdown()
        self.assertIn(r"\[x\] changed", markdown)
        self.assertIn("- [x] actual", markdown)
        self.select("value").insertText("updated")
        self.assertIn(r"\$math\$", self.editor.markdown())
        self.assertIn("&amp;", self.editor.markdown())
        self.editor.set_markdown("start")
        self.select("start").insertText("1234. plain text")
        self.assertIn(r"1234\. plain text", self.editor.markdown())
        tokens = semantic.parser().parse(self.editor.markdown())
        self.assertFalse(any(token.type == "ordered_list_open" for token in tokens))

    def test_wide_ordered_marker_keeps_nested_list_on_edit(self):
        self.editor.set_markdown("1234. parent\n      - child\n\n1235. second\n")
        self.select("parent").insertText("edited")
        tokens = semantic.parser().parse(self.editor.markdown())
        nested = next(token for token in tokens if token.type == "bullet_list_open")
        self.assertGreater(nested.level, 0)
        self.assertIn("1234. edited", self.editor.markdown())

    def test_link_create_inspect_edit_remove_and_activate(self):
        self.editor.set_markdown("Hello world")
        self.select("Hello")
        self.editor.toggle_mark("bold")
        self.assertTrue(self.editor.apply_link("https://example.com/a", "caption"))
        self.caret("Hello")
        self.assertEqual(self.editor.link_range()["title"], "caption")
        spy = QSignalSpy(self.editor.linkActivated)
        self.assertTrue(self.editor.activate_link())
        self.assertEqual(spy.at(0)[0], "https://example.com/a")
        self.assertTrue(self.editor.apply_link("./next.md"))
        self.assertIn('](./next.md "caption")', self.editor.markdown())
        self.assertFalse(self.editor.apply_link(" javascript:alert(1)"))
        self.assertTrue(self.editor.remove_link())
        self.assertNotIn("](", self.editor.markdown())
        self.assertIn("**Hello**", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.link_range()["href"], "./next.md")

    def test_quote_and_task_commands_are_undoable_and_checkbox_is_semantic(self):
        self.editor.set_markdown("task")
        self.editor.set_list("task")
        self.assertIn("- [ ] task", self.editor.markdown())
        self.assertTrue(self.editor.toggle_task())
        self.assertIn("- [x] task", self.editor.markdown())
        self.editor.set_quote(1)
        self.assertIn("> - [x] task", self.editor.markdown())
        self.editor.undo()
        self.assertNotIn(">", self.editor.markdown())
        self.editor.undo()
        self.assertIn("- [ ] task", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), "task")

    def test_code_language_copy_latest_content_and_mermaid_conversion(self):
        self.editor.set_markdown("```typescript\nconst x = 1;\n\nline\n```\n")
        self.caret("const")
        self.assertEqual(self.editor.code_context()["language"], "typescript")
        self.select("x").insertText("updated")
        self.assertTrue(self.editor.copy_code())
        self.assertEqual(QApplication.clipboard().text(), "const updated = 1;\n\nline")
        self.assertTrue(self.editor.set_code_language("python"))
        self.assertIn("```python", self.editor.markdown())
        self.assertTrue(self.editor.set_code_language("mermaid"))
        self.assertEqual(len(self.editor.special_nodes()), 1)
        self.assertEqual(self.editor.special_nodes()[0]["source"], "const updated = 1;\n\nline")
        self.editor.undo()
        self.assertIn("```python", self.editor.markdown())

    def test_table_commands_protect_header_and_preserve_column_alignment(self):
        source = "| A | B |\n| --- | --- |\n| one | two |\n"
        self.editor.set_markdown(source)
        self.caret("A")
        self.assertFalse(self.editor.table_action("deleteRow"))
        self.editor.table_action("addRowBefore")
        self.assertEqual(self.editor.textCursor().currentTable().rows(), 3)
        self.caret("one")
        self.editor.table_action("addColAfter")
        self.assertEqual(self.editor.textCursor().currentTable().columns(), 3)
        self.editor.table_action("alignCenter")
        styles = [token.attrGet("style") for token in semantic.parser().parse(self.editor.markdown()) if token.type in ("th_open", "td_open")]
        self.assertEqual(styles[::3], ["text-align:center"] * 3)
        self.editor.table_action("deleteTable")
        self.assertNotIn("| A", self.editor.markdown())
        self.editor.undo()
        self.assertIn("| A", self.editor.markdown())

    def test_slash_menu_filters_and_enter_replaces_trigger_in_one_undo(self):
        self.editor.set_markdown("")
        self.editor.setFocus()
        QTest.keyClicks(self.editor, "/tab")
        self.app.processEvents()
        self.assertTrue(self.editor.writing_tools.slash.isVisible())
        self.assertEqual(self.editor.writing_tools.slash.count(), 1)
        self.assertEqual(self.editor.writing_tools.slash.item(0).text(), "表格")
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        self.assertIsNotNone(self.editor.textCursor().currentTable())
        self.assertNotIn("/tab", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), "/tab")

    def test_composition_does_not_execute_slash_or_shortcuts(self):
        self.editor.set_markdown("/table")
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        QApplication.sendEvent(self.editor, QInputMethodEvent("中", []))
        self.assertIsNone(self.editor.slash_trigger())
        self.assertFalse(self.editor.execute_slash("table"))
        commit = QInputMethodEvent()
        commit.setCommitString("文")
        QApplication.sendEvent(self.editor, commit)
        self.assertIn("文", self.editor.markdown())

    def test_special_unchanged_clear_cancel_and_undo(self):
        source = "```mermaid\ngraph TD\nA-->B\n```\n"
        self.editor.set_markdown(source)
        position = self.editor.special_nodes()[0]["position"]
        self.assertTrue(self.editor.commit_special(position, "graph TD\nA-->B"))
        self.assertFalse(self.editor.document().isUndoAvailable())
        self.editor.commit_special(position, "")
        self.assertEqual(self.editor.special_nodes()[0]["source"], "")
        self.assertIn("```mermaid\n\n```", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)
        def cancel_dialog():
            dialog = self.editor.findChild(QDialog)
            dialog.findChild(QPlainTextEdit, "specialSource").setPlainText("draft")
            self.assertIn("draft", self.editor.markdown())
            dialog.reject()
        QTimer.singleShot(0, cancel_dialog)
        self.editor.edit_special(position)
        self.assertEqual(self.editor.markdown(), source)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_batch_images_natural_order_partial_failure_position_and_single_undo(self):
        self.editor.set_markdown("before after")
        self.caret("after")
        lease = self.editor.capture_position()
        self.caret("before")
        self.editor.textCursor().insertText("PREFIX ")
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for number in (10, 2):
                image = QImage(number + 10, 8, QImage.Format.Format_RGB32)
                image.fill(number * 1000)
                path = Path(directory) / f"image{number}.png"
                image.save(str(path), "PNG")
                paths.append(path)
            spy = QSignalSpy(self.editor.imagesInserted)
            result = self.editor.insert_images([*paths, Path(directory) / "missing.png"], position_lease=lease)
        self.assertEqual(len(result["inserted"]), 2)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual([record["image"].width() for record in result["inserted"]], [12, 20])
        self.assertEqual(spy.count(), 1)
        self.assertEqual(self.editor.toPlainText(), "PREFIX before \ufffc\ufffcafter")
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), "PREFIX before after")
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), "before after")

    def test_cancelled_position_lease_cannot_insert_after_mode_replace(self):
        self.editor.set_markdown("before")
        lease = self.editor.capture_position()
        self.editor.set_markdown("source mode changed", reset_history=False)
        image = QImage(5, 5, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        result = self.editor.insert_images([image], position_lease=lease)
        self.assertTrue(result["cancelled"])
        self.assertEqual(self.editor.image_nodes(), [])

    def test_discrete_media_copy_delete_undo_preserves_intervening_text(self):
        self.editor.set_markdown("first\n\nKEEP-ROW\n\nlast")
        for needle in ("first", "last"):
            self.caret(needle, end=True)
            image = QImage(20, 12, QImage.Format.Format_RGB32)
            image.fill(Qt.GlobalColor.blue)
            self.editor.insert_image(image)
        self.editor.document().clearUndoRedoStacks()
        positions = [item["position"] for item in self.editor.image_nodes()]
        self.editor.select_images(positions)
        mime = self.editor.createMimeDataFromSelection()
        self.assertTrue(mime.hasFormat(FRAGMENT_MIME))
        self.assertEqual(mime.text().count("data:image/png"), 2)
        self.assertNotIn("KEEP-ROW", mime.text())
        self.assertTrue(self.editor.delete_selected_images())
        self.assertIn("KEEP-ROW", self.editor.toPlainText())
        self.assertEqual(self.editor.image_nodes(), [])
        self.editor.undo()
        self.assertEqual(len(self.editor.image_nodes()), 2)
        self.assertEqual(self.editor.selected_image_positions(), positions)
        self.editor.redo()
        self.assertEqual(self.editor.image_nodes(), [])

    def test_saved_image_rewrites_keep_previous_resources_and_undo(self):
        self.editor.set_markdown("image")
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        image = QImage(20, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        self.editor.insert_image(image)
        original = self.editor.markdown()
        old = self.editor.image_nodes()[0]["url"]
        self.assertTrue(self.editor.rewrite_image_urls({old: "mdplus-image:stash-one"}))
        self.assertIn("mdplus-image:stash-one", self.editor.markdown())
        urls = {item["url"] for item in self.editor.image_resources(include_history=True)}
        self.assertEqual(urls, {old, "mdplus-image:stash-one"})
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), original)
        self.assertFalse(self.editor._image_resource(old).isNull())
        self.editor.redo()
        self.assertIn("data:image/png", self.editor.export_html())

    def test_image_viewer_zoom_preserves_document_selection_and_scroll(self):
        self.editor.set_markdown("image")
        image = QImage(100, 60, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        self.editor.insert_image(image)
        position = self.editor.image_nodes()[0]["position"]
        self.editor.select_images([position])
        before = self.editor.markdown()
        cursor = self.editor.textCursor()
        self.assertTrue(self.editor.preview_image(position))
        self.app.processEvents()
        viewer = self.editor._media_viewer
        self.assertEqual(viewer.zoom, 1)
        viewer.set_zoom(viewer.zoom * 1.25)
        self.assertEqual(viewer.output.text(), "125%")
        viewer.close()
        self.assertEqual(self.editor.markdown(), before)
        self.assertEqual(self.editor.textCursor().position(), cursor.position())
        self.assertEqual(self.editor.selected_image_positions(), [position])

    def test_native_mouse_ctrl_selection_and_rectangular_selection(self):
        self.editor.set_markdown("first\n\nKEEP-ROW\n\nlast")
        for needle in ("first", "last"):
            self.caret(needle, end=True)
            image = QImage(100, 55, QImage.Format.Format_RGB32)
            image.fill(Qt.GlobalColor.blue)
            self.editor.insert_image(image)
        self.app.processEvents()
        positions = [item["position"] for item in self.editor.image_nodes()]
        rectangles = [self.editor.image_rect(position) for position in positions]
        QTest.mouseClick(self.editor.viewport(), Qt.MouseButton.LeftButton, pos=rectangles[0].center().toPoint())
        QTest.mouseClick(self.editor.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, rectangles[1].center().toPoint())
        self.assertEqual(self.editor.selected_image_positions(), positions)
        self.editor.clear_image_selection()
        start = QPoint(5, int(rectangles[0].top()) - 4)
        finish = QPoint(int(max(rect.right() for rect in rectangles)) + 10, int(rectangles[-1].bottom()) + 4)
        QTest.mousePress(self.editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.editor.viewport(), finish, delay=1)
        self.assertTrue(self.editor._rubber_band.isVisible())
        QTest.mouseRelease(self.editor.viewport(), Qt.MouseButton.LeftButton, pos=finish)
        self.assertFalse(self.editor._rubber_band.isVisible())
        self.assertEqual(self.editor.selected_image_positions(), positions)
        self.assertNotIn("KEEP-ROW", self.editor.createMimeDataFromSelection().text())

    def test_typography_is_presentation_only(self):
        self.editor.set_markdown("# H\n\n```python\nprint(1)\n```\n\n`inline`\n")
        before = self.editor.markdown()
        self.editor.set_typography(["Arial"], ["Consolas"], 1.4)
        self.assertEqual(self.editor.markdown(), before)
        self.assertFalse(self.editor.document().isUndoAvailable())
        self.caret("print")
        self.assertEqual(self.editor.code_context()["language"], "python")

    def test_inline_formula_to_block_splits_native_paragraph_and_undo_restores(self):
        source = "before $x$ after\n"
        self.editor.set_markdown(source)
        position = self.editor.special_nodes()[0]["position"]
        self.editor.commit_special(position, "y", True)
        self.assertEqual(self.editor.toPlainText(), "before \n\ufffc\n after")
        self.assertIn("$$\ny\n$$", self.editor.markdown())
        self.assertEqual(len([token for token in semantic.parser().parse(self.editor.markdown()) if token.type == "math_block"]), 1)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)
        self.editor.redo()
        position = self.editor.special_nodes()[0]["position"]
        self.editor.commit_special(position, "z", False)
        self.assertIn("$z$", self.editor.markdown())
        self.assertNotIn("$$", self.editor.markdown())

    def test_snapshot_freezes_stashed_image_pixels_and_live_special_draft(self):
        self.editor.set_markdown("before $x$ after")
        position = self.editor.special_nodes()[0]["position"]
        image = QImage(20, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.insert_image(image)
        old = self.editor.image_nodes()[0]["url"]
        self.editor.rewrite_image_urls({old: "mdplus-image:frozen"})
        self.editor.selectAll()
        def cancel_with_snapshot():
            dialog = self.editor.findChild(QDialog)
            dialog.findChild(QPlainTextEdit, "specialSource").setPlainText("draft")
            snapshot = self.editor.snapshot_document()
            selected = self.editor.snapshot_document(selection=True)
            self.assertIn("$draft$", document_markdown(snapshot))
            self.assertIn("$draft$", document_markdown(selected))
            self.assertIn("$draft$", self.editor.portable_markdown())
            self.assertIn('alt="draft"', self.editor.export_html())
            changed = QImage(image)
            changed.fill(Qt.GlobalColor.red)
            self.editor.document().addResource(QTextDocument.ResourceType.ImageResource, "mdplus-image:frozen", changed)
            frozen = snapshot.resource(QTextDocument.ResourceType.ImageResource, "mdplus-image:frozen")
            self.assertEqual(frozen.pixelColor(0, 0), image.pixelColor(0, 0))
            snapshot.deleteLater()
            selected.deleteLater()
            dialog.reject()
        QTimer.singleShot(0, cancel_with_snapshot)
        self.editor.edit_special(position)
        self.assertNotIn("$draft$", self.editor.markdown())

    def test_batch_image_inside_code_keeps_both_code_sides_and_one_undo(self):
        source = "```python\nbeforeAFTER\n```\n"
        for needle in ("before", "AFTER"):
            with self.subTest(needle=needle):
                self.editor.set_markdown(source)
                self.caret(needle)
                image = QImage(12, 8, QImage.Format.Format_RGB32)
                image.fill(Qt.GlobalColor.blue)
                result = self.editor.insert_images([image, image])
                self.assertEqual(len(result["inserted"]), 2)
                markdown = self.editor.markdown()
                tokens = semantic.parser().parse(markdown)
                images = [child for token in tokens for child in token.children or [] if child.type == "image"]
                self.assertEqual(len(images), 2)
                codes = [token for token in tokens if token.type == "fence"]
                self.assertEqual("".join(token.content.rstrip("\n") for token in codes), "beforeAFTER")
                self.assertTrue(all(token.info == "python" for token in codes))
                self.editor.undo()
                self.assertEqual(self.editor.markdown(), source)

    def test_clipboard_import_hooks_keep_selection_mapped_until_commit(self):
        self.editor.set_markdown("prefix SELECT suffix")
        self.select("SELECT")
        captured = []
        self.editor.fragment_importer = lambda source, lease: captured.append((source, lease))
        mime = QMimeData()
        mime.setHtml('<p><strong>replacement</strong> <a href="./other.md" title="title">link</a></p>')
        self.editor.insertFromMimeData(mime)
        self.assertEqual(len(captured), 1)
        self.assertIn('](./other.md "title")', captured[0][0])
        self.caret("prefix")
        self.editor.textCursor().insertText("NEW ")
        self.assertTrue(self.editor.insert_markdown(captured[0][0], position_lease=captured[0][1]))
        self.assertIn("NEW prefix replacement link suffix", self.editor.toPlainText())
        self.assertNotIn("SELECT", self.editor.toPlainText())
        captured_images = []
        self.editor.image_importer = lambda values, lease: captured_images.append((values, lease))
        image = QImage(12, 8, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        mime = QMimeData()
        mime.setImageData(image)
        self.editor.insertFromMimeData(mime)
        self.assertEqual(len(captured_images), 1)
        self.assertEqual(self.editor.image_nodes(), [])
        self.editor.insert_images(captured_images[0][0], position_lease=captured_images[0][1])
        self.assertEqual(len(self.editor.image_nodes()), 1)

    def test_external_html_preserves_native_list_code_and_inline_marks(self):
        self.editor.set_markdown("")
        mime = QMimeData()
        mime.setHtml('<h2>Heading</h2><p><strong>bold</strong> <em>italic</em> <code>inline</code></p><pre>line\nnext</pre><ol start="7"><li>seven</li><li>eight</li></ol>')
        self.editor.insertFromMimeData(mime)
        markdown = self.editor.markdown()
        self.assertIn("## Heading", markdown)
        self.assertIn("**bold** *italic* `inline`", markdown)
        self.assertIn("```\nline\nnext\n```", markdown)
        ordered = next(token for token in semantic.parser().parse(markdown) if token.type == "ordered_list_open")
        self.assertEqual(ordered.attrGet("start"), 7)

    def test_pasted_headings_keep_only_explicit_bold(self):
        self.editor.set_markdown("")
        mime = QMimeData()
        mime.setHtml("".join(
            f'<h{level}>Plain <strong>strong</strong> and <span style="font-weight:700">styled</span></h{level}>'
            for level in range(1, 7)
        ))
        self.editor.insertFromMimeData(mime)
        self.assertEqual(
            self.editor.markdown().strip().split("\n\n"),
            ["#" * level + " Plain **strong** and **styled**" for level in range(1, 7)],
        )

    def test_image_drag_and_reverse_select_native_range_with_intervening_text(self):
        self.editor.set_markdown("first\n\nKEEP-ROW\n\nlast")
        for needle in ("first", "last"):
            self.caret(needle, end=True)
            image = QImage(100, 55, QImage.Format.Format_RGB32)
            image.fill(Qt.GlobalColor.blue)
            self.editor.insert_image(image)
        self.app.processEvents()
        positions = [item["position"] for item in self.editor.image_nodes()]
        for order in (positions, list(reversed(positions))):
            with self.subTest(order=order):
                start, finish = [self.editor.image_rect(position).center().toPoint() for position in order]
                QTest.mousePress(self.editor.viewport(), Qt.MouseButton.LeftButton, pos=start)
                QTest.mouseMove(self.editor.viewport(), finish, delay=1)
                QTest.mouseRelease(self.editor.viewport(), Qt.MouseButton.LeftButton, pos=finish)
                cursor = self.editor.textCursor()
                self.assertEqual((cursor.selectionStart(), cursor.selectionEnd()), (positions[0], positions[-1] + 1))
                self.assertIn("KEEP-ROW", self.editor.createMimeDataFromSelection().text())
                self.assertEqual(self.editor.selected_image_positions(), [])

    def test_diagram_click_select_copy_delete_undo_and_zoom_preview(self):
        source = "```mermaid\ngraph LR\nA-->B\n```\n"
        self.editor.set_markdown(source)
        self.app.processEvents()
        position = self.editor.special_nodes()[0]["position"]
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(position)
        rectangle = self.editor.cursorRect(cursor)
        point = QPoint(rectangle.left() + 10, rectangle.center().y())
        QTest.mouseClick(self.editor.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(self.editor.textCursor().selectedText(), "\ufffc")
        self.assertIn("graph LR", self.editor.createMimeDataFromSelection().text())
        self.assertTrue(self.editor.preview_special(position))
        self.assertEqual(self.editor._media_viewer.windowTitle(), "Mermaid")
        self.editor._media_viewer.close()
        QTest.keyClick(self.editor, Qt.Key.Key_Delete)
        self.assertEqual(self.editor.special_nodes(), [])
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_new_document_releases_old_history_image_resources(self):
        image = QImage(20, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        self.editor.insert_image(image)
        self.assertEqual(len(self.editor.image_resources(include_history=True)), 1)
        self.editor.set_markdown("new")
        self.assertEqual(self.editor.image_resources(include_history=True), [])

    def test_consecutive_image_insert_keeps_caret_after_each_distinct_image(self):
        self.editor.set_markdown("before ")
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        previous = self.editor.textCursor().position()
        for color in (Qt.GlobalColor.blue, Qt.GlobalColor.red):
            image = QImage(20, 12, QImage.Format.Format_RGB32)
            image.fill(color)
            self.editor.insert_image(image)
            cursor = self.editor.textCursor()
            self.assertFalse(cursor.hasSelection())
            self.assertFalse(cursor.keepPositionOnInsert())
            self.assertEqual(cursor.position(), previous + 1)
            previous = cursor.position()
        self.assertEqual(len({item["url"] for item in self.editor.image_nodes()}), 2)

    def test_typed_block_rules_have_explicit_undo_and_backspace(self):
        cases = [
            ("## ", lambda: self.editor.textCursor().blockFormat().headingLevel() == 2),
            ("> ", lambda: self.editor.textCursor().blockFormat().property(semantic.QUOTE) == 1),
            ("- ", lambda: self.editor.textCursor().block().textList() is not None),
            ("7. ", lambda: self.editor.textCursor().block().textList().format().start() == 7),
            ("```python ", lambda: self.editor.code_context()["language"] == "python"),
            ("~~~rust ", lambda: self.editor.code_context()["language"] == "rust"),
            ("---", lambda: any(block.blockFormat().property(semantic.KIND) == "hr" for block in semantic.blocks(self.editor.document()))),
            ("|3x2| ", lambda: self.editor.textCursor().currentTable().columns() == 3 and self.editor.textCursor().currentTable().rows() == 2),
            ("$$ ", lambda: self.editor.special_nodes()[0]["kind"] == "math"),
            ("```mermaid ", lambda: self.editor.special_nodes()[0]["kind"] == "mermaid"),
        ]
        for typed, active in cases:
            with self.subTest(typed=typed):
                self.editor.set_markdown("")
                QTest.keyClicks(self.editor, typed)
                self.assertTrue(active())
                QTest.keyClick(self.editor, Qt.Key.Key_Backspace)
                self.assertEqual(self.editor.toPlainText(), typed)
                self.assertIsNone(self.editor.textCursor().currentTable())
                self.assertEqual(self.editor.special_nodes(), [])
                self.editor.redo()
                self.assertTrue(active())

    def test_typed_task_and_heading_prefix_preserve_existing_text(self):
        self.editor.set_markdown("")
        QTest.keyClicks(self.editor, "- [x] ")
        self.assertIn("- [x]", self.editor.markdown())
        QTest.keyClicks(self.editor, "done")
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        QTest.keyClicks(self.editor, "next")
        self.assertIn("done", self.editor.markdown())
        self.assertIn("next", self.editor.markdown())
        self.editor.set_markdown("existing")
        QTest.keyClicks(self.editor, "### ")
        self.assertEqual(self.editor.toPlainText(), "existing")
        self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 3)
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), "### existing")

    def test_typed_inline_rules_keep_unicode_formats_and_clear_next_character_marks(self):
        for typed, markdown in (
            ("**bold**", "**bold**"), ("__bold__", "**bold**"),
            ("*italic*", "*italic*"), ("_italic_", "*italic*"),
            ("~~gone~~", "~~gone~~"), ("`code`", "`code`"), ("$x$", "$x$"),
        ):
            with self.subTest(typed=typed):
                self.editor.set_markdown("前文😀")
                self.editor.moveCursor(QTextCursor.MoveOperation.End)
                QTest.keyClicks(self.editor, " " + typed)
                self.assertIn(markdown, self.editor.markdown())
                self.assertNotIn(typed, self.editor.toPlainText())
                QTest.keyClicks(self.editor, " after")
                self.assertIn(" after", self.editor.markdown())
                self.assertFalse(self.editor.currentCharFormat().fontItalic())
                self.editor.undo()
                self.editor.undo()
                self.assertEqual(self.editor.toPlainText(), "前文😀 " + typed)
                self.editor.redo()
                self.assertIn(markdown, self.editor.markdown())

    def test_input_rules_skip_preedit_code_paths_and_escape_then_run_on_commit(self):
        self.editor.set_markdown("```text\n\n```\n")
        QTest.keyClicks(self.editor, "# ")
        self.assertEqual(self.editor.code_context()["source"], "# ")
        self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 0)
        for text in (r"\# ", "path**file**", r"\*literal*"):
            self.editor.set_markdown("")
            QTest.keyClicks(self.editor, text)
            self.assertEqual(self.editor.toPlainText(), text)
        self.editor.set_markdown("")
        QApplication.sendEvent(self.editor, QInputMethodEvent("# ", []))
        self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 0)
        commit = QInputMethodEvent()
        commit.setCommitString("# ")
        QApplication.sendEvent(self.editor, commit)
        self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 1)
        QTest.keyClick(self.editor, Qt.Key.Key_Backspace)
        self.assertEqual(self.editor.toPlainText(), "# ")

    def test_enter_completes_fence_and_undo_returns_literal(self):
        self.editor.set_markdown("")
        QTest.keyClicks(self.editor, "```python")
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        self.assertEqual(self.editor.code_context()["language"], "python")
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), "```python")

    def test_source_metadata_tracks_native_undo_beyond_bounded_snapshot_cache(self):
        versions = [f"TITLE {number}\n=======\n\n~~~python extra\nx = {number}\n~~~\n\n[ref]: other.md\n" for number in range(45)]
        self.editor.set_markdown(versions[0])
        for source in versions[1:]:
            self.editor.set_markdown(source, reset_history=False)
        self.assertLessEqual(len(self.editor._source_snapshots), 32)
        self.assertFalse(hasattr(self.editor.document(), "_mdplus_ledger"))
        for source in reversed(versions[:-1]):
            self.editor.undo()
            self.assertEqual(self.editor.markdown(), source)
        self.select("TITLE").insertText("Changed")
        self.assertFalse(self.editor.document().isRedoAvailable())
        self.assertIn("~~~python extra\nx = 0\n~~~", self.editor.markdown())

    def test_reference_selection_copies_resolved_link_without_unselected_source(self):
        self.editor.set_markdown('before\n\n[link][ref]\n\n[ref]: ./next.md "title"\n')
        self.select("link")
        copied = self.editor.selection_markdown()
        self.assertEqual(copied, '[link](./next.md "title")\n')

    def test_image_resolvers_preserve_original_aliases_and_save_without_undo(self):
        source = (
            "# Picture\r\n\r\n"
            "![same]( <assets/first.png> 'one' ) ![same](assets/second.png)\r\n\r\n"
            "[ordinary](assets/first.png) and `![code](assets/first.png)` "
            "and $![math](assets/first.png)$\r\n"
        )
        token = "mdplus-image:" + "a" * 32
        aliases = {"assets/first.png": token, "assets/second.png": token}
        saved = {}
        self.editor.set_image_resolvers(lambda url: aliases.get(url, url), lambda name, original: saved.get(name, original))
        self.editor.set_markdown(source)
        self.assertEqual([item["url"] for item in self.editor.image_nodes()], [token, token])
        self.assertEqual(self.editor.markdown(), source)
        self.select("Picture").insertText("Changed")
        self.select("ordinary")
        position = (self.editor.textCursor().anchor(), self.editor.textCursor().position())
        before_undo = self.editor.document().availableUndoSteps()
        changed = QSignalSpy(self.editor.textChanged)
        saved[token] = "new/picture.png"
        self.editor.set_image_resolvers(lambda url: aliases.get(url, url), lambda name, original: saved.get(name, original))
        self.assertEqual(changed.count(), 0)
        self.assertEqual(self.editor.document().availableUndoSteps(), before_undo)
        self.assertEqual((self.editor.textCursor().anchor(), self.editor.textCursor().position()), position)
        value = self.editor.markdown()
        self.assertIn("![same]( <new/picture.png> 'one' ) ![same](new/picture.png)", value)
        self.assertIn("[ordinary](assets/first.png)", value)
        self.assertIn("`![code](assets/first.png)`", value)
        self.assertIn("$![math](assets/first.png)$", value)
        self.editor.undo()
        expected = source.replace("<assets/first.png>", "<new/picture.png>").replace("![same](assets/second.png)", "![same](new/picture.png)")
        self.assertEqual(self.editor.markdown(), expected)
        self.assertFalse(self.editor.document().isUndoAvailable())
        self.assertEqual([item["url"] for item in self.editor.image_nodes()], [token, token])

    def test_image_reference_save_as_keeps_shared_links_code_and_formula_source(self):
        source = (
            "> ![full][shared] and ![collapsed][] and ![short]\n"
            ">\n> [ordinary][shared]\n\n"
            "```md\n![full][shared]\n```\n\n"
            "```mermaid\nflowchart LR\nA[\"![full][shared]\"] --> B\n```\n\n"
            "$$\n![full][shared]\n$$\n\n"
            "[shared]: old.png 'shared title'\n"
            "[collapsed]: old.png\n"
            "[short]: old.png\n"
        )
        token = "mdplus-image:" + "b" * 32
        saved = {}
        self.editor.set_image_resolvers(lambda url: token if url == "old.png" else url, lambda name, original: saved.get(name, original))
        self.editor.set_markdown(source)
        self.assertEqual(self.editor.markdown(), source)
        saved[token] = "elsewhere/new.png"
        expected = source.replace(
            "> ![full][shared] and ![collapsed][] and ![short]",
            '> ![full](elsewhere/new.png "shared title") and ![collapsed](elsewhere/new.png) and ![short](elsewhere/new.png)',
            1,
        )
        self.assertEqual(self.editor.markdown(), expected)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_image_raw_destinations_map_in_nested_lists_tables_and_multiline_labels(self):
        source = (
            "- first ![list](old.png)\n"
            "  > ![quoted](old.png)\n\n"
            "| ![h](old.png) | ![h](old.png) |\n"
            "| --- | --- |\n"
            "| ![a\\|b](old.png) | `![a](old.png)` |\n\n"
            "> ![line one\n> line two][shared]\n\n"
            "[shared]: old.png\n"
        )
        token = "mdplus-image:" + "c" * 32
        saved = {}
        self.editor.set_image_resolvers(lambda url: token if url == "old.png" else url, lambda name, original: saved.get(name, original))
        self.editor.set_markdown(source)
        self.assertEqual(self.editor.markdown(), source)
        self.assertEqual(len(self.editor.image_nodes()), 6)
        saved[token] = "folder/new.png"
        expected = (
            source.replace("![list](old.png)", "![list](folder/new.png)")
            .replace("![quoted](old.png)", "![quoted](folder/new.png)")
            .replace("![h](old.png)", "![h](folder/new.png)")
            .replace("![a\\|b](old.png)", "![a\\|b](folder/new.png)")
            .replace("line two][shared]", "line two](folder/new.png)")
        )
        self.assertEqual(self.editor.markdown(), expected)

    def test_source_history_keeps_image_tokens_and_pixels_after_multiple_save_as(self):
        first, second = "mdplus-image:" + "d" * 32, "mdplus-image:" + "e" * 32
        aliases = {"old/one.png": first, "other/two.png": second}
        saved = {}
        self.editor.set_image_resolvers(lambda url: aliases.get(url, url), lambda name, original: saved.get(name, original))
        self.editor.set_markdown("before ![one](old/one.png)\n")
        image = QImage(13, 9, QImage.Format.Format_RGB32)
        image.fill(0x336699)
        self.editor.document().addResource(QTextDocument.ResourceType.ImageResource, QUrl(first), image)
        self.editor._known_image_resources[first] = image
        saved[first] = "save-one/one.png"
        self.editor.set_markdown("after ![two](other/two.png)\n", reset_history=False)
        saved.update({first: "save-two/one.png", second: "save-two/two.png"})
        self.assertEqual(self.editor.markdown(), "after ![two](save-two/two.png)\n")
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), "before ![one](save-two/one.png)\n")
        self.assertEqual(self.editor.image_nodes()[0]["url"], first)
        self.assertEqual(self.editor._image_resource(first).size(), image.size())
        self.assertFalse(self.editor.document().isUndoAvailable())
        self.editor.redo()
        self.assertEqual(self.editor.image_nodes()[0]["url"], second)
        self.assertEqual(self.editor.markdown(), "after ![two](save-two/two.png)\n")

    def test_image_snapshot_freezes_disk_mapping_and_portable_clipboard_keeps_pixels(self):
        token = "mdplus-image:" + "f" * 32
        saved = {token: "first/pic.png"}
        self.editor.set_image_resolvers(lambda url: token if url == "old.png" else url, lambda name, original: saved.get(name, original))
        self.editor.set_markdown("![photo](old.png)\n")
        image = QImage(14, 11, QImage.Format.Format_RGB32)
        image.fill(0x775533)
        self.editor.document().addResource(QTextDocument.ResourceType.ImageResource, QUrl(token), image)
        self.editor._known_image_resources[token] = image
        snapshot = self.editor.snapshot_document()
        saved[token] = "second/pic.png"
        try:
            self.assertEqual(document_markdown(snapshot), "![photo](first/pic.png)\n")
            self.assertEqual(self.editor.markdown(), "![photo](second/pic.png)\n")
            self.editor.selectAll()
            mime = self.editor.createMimeDataFromSelection()
            self.assertIn("data:image/png;base64", mime.text())
            self.assertNotIn("mdplus-image:", mime.text())
            self.assertNotIn("second/pic.png", mime.text())
        finally:
            snapshot.deleteLater()

    def test_typing_serializes_image_mapping_without_reparsing_source(self):
        token = "mdplus-image:" + "1" * 32
        self.editor.set_image_resolvers(lambda url: token if url == "old.png" else url, lambda name, original: "saved/new.png")
        self.editor.set_markdown("![image](old.png)\n\nparagraph\n")
        with patch("mdplus_native.semantic.parser", side_effect=AssertionError("typing must not reparse Markdown")):
            cursor = self.caret("paragraph", end=True)
            for value in "中文追加":
                cursor.insertText(value)
                self.assertIn("![image](saved/new.png)", self.editor.markdown())

    def test_explicit_image_token_insertion_avoids_embedded_source_and_extra_undo(self):
        token = "mdplus-image:" + "2" * 32
        image = QImage(12, 8, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.green)
        self.editor.set_markdown("before")
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        with patch("mdplus_native.editor._image_data_url", side_effect=AssertionError("prepared images must not be encoded again")):
            self.editor.insert_image(image, url=token)
        self.assertIn(token, self.editor.markdown())
        self.assertNotIn("data:", self.editor.markdown())
        self.assertEqual(self.editor.image_nodes()[0]["url"], token)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), "before")
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_language_lexing_and_dark_theme_are_presentation_only(self):
        def color_at(needle):
            cursor = self.editor.document().find(needle)
            self.assertFalse(cursor.isNull())
            at = cursor.selectionStart() - cursor.block().position()
            return next(part.format.foreground().color().name() for part in cursor.block().layout().formats() if part.start <= at < part.start + part.length)

        cases = [
            ("sql", "SELECT id FROM users WHERE id = 42; -- comment", "SELECT", "42"),
            ("html", '<section class="card">hello</section>', "section", "class"),
            ("css", ".card { color: red; margin: 2px; }", "card", "color"),
        ]
        for language, code, first, second in cases:
            with self.subTest(language=language):
                source = f"```{language}\n{code}\n```\n"
                self.editor.set_markdown(source)
                self.editor.code_highlighter.rehighlight()
                self.assertNotEqual(color_at(first), color_at(second))
                light = color_at(first)
                self.editor.set_code_theme(True)
                self.assertNotEqual(color_at(first), light)
                self.assertEqual(self.editor.markdown(), source)
                self.assertFalse(self.editor.document().isUndoAvailable())
                self.editor.set_code_theme(False)
        self.caret("color")
        self.editor.set_code_language("text")
        self.editor.code_highlighter.rehighlight()
        self.assertEqual(color_at("card"), color_at("color"))
        self.editor.undo()
        self.editor.code_highlighter.rehighlight()
        self.assertNotEqual(color_at("card"), color_at("color"))

    def test_multiline_lexer_rehighlights_following_lines_after_delimiter_edit(self):
        self.editor.set_markdown("```python\nvalue = '''first\nSELECT is still a string\n'''\nreturn value\n```\n")
        self.editor.code_highlighter.rehighlight()

        def word_color(needle):
            cursor = self.editor.document().find(needle)
            at = cursor.selectionStart() - cursor.block().position()
            return next(part.format.foreground().color().name() for part in cursor.block().layout().formats() if part.start <= at < part.start + part.length)

        before = word_color("SELECT")
        self.select("'''first").removeSelectedText()
        self.app.processEvents()
        self.assertNotEqual(word_color("SELECT"), before)
        self.editor.undo()
        self.app.processEvents()
        self.assertEqual(word_color("SELECT"), before)

    def test_media_viewer_fine_zoom_drag_keyboard_and_fit_limits(self):
        self.editor.set_markdown("before")
        self.caret("before", end=True)
        image = QImage(1400, 1000, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        self.editor.insert_image(image)
        position = self.editor.image_nodes()[0]["position"]
        self.assertTrue(self.editor.preview_image(position))
        viewer = self.editor._media_viewer
        self.app.processEvents()
        fitted = viewer.zoom
        self.assertLess(fitted, 1)
        viewer.set_zoom(2)
        self.app.processEvents()
        area = viewer.area
        area.horizontalScrollBar().setValue(300)
        area.verticalScrollBar().setValue(250)
        point = QPoint(220, 180)
        origin = viewer.label.mapTo(area.viewport(), QPoint())
        coordinate = QPointF(point - origin) / viewer.zoom
        event = QWheelEvent(QPointF(point), QPointF(area.viewport().mapToGlobal(point)), QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(area.viewport(), event)
        self.app.processEvents()
        self.assertAlmostEqual(viewer.zoom, 2.01)
        new_origin = viewer.label.mapTo(area.viewport(), QPoint())
        after = QPointF(point - new_origin) / viewer.zoom
        self.assertLess(abs(after.x() - coordinate.x()), 2)
        self.assertLess(abs(after.y() - coordinate.y()), 2)
        left, top = area.horizontalScrollBar().value(), area.verticalScrollBar().value()
        QTest.mousePress(area.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        QTest.mouseMove(area.viewport(), point + QPoint(40, 30))
        QTest.mouseRelease(area.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point + QPoint(40, 30))
        self.assertAlmostEqual(area.horizontalScrollBar().value(), left - 40, delta=1)
        self.assertAlmostEqual(area.verticalScrollBar().value(), top - 30, delta=1)
        viewer.set_zoom(1)
        QTest.keyClick(viewer, Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier)
        self.assertAlmostEqual(viewer.zoom, 1.25)
        QTest.keyClick(viewer, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
        self.assertAlmostEqual(viewer.zoom, 1)
        viewer.set_zoom(0.01)
        self.assertAlmostEqual(viewer.zoom, 0.1)
        self.assertLess(viewer.zoom, fitted)
        viewer.set_zoom(20)
        self.assertAlmostEqual(viewer.zoom, 4)
        QTest.keyClick(viewer, Qt.Key.Key_Escape)
        self.assertFalse(viewer.isVisible())

    def test_insert_markdown_without_trailing_newline_keeps_following_block_separated(self):
        for source, prefix in (("First\n\nSecond\n", ""), ("# First\nSecond\n", "# ")):
            with self.subTest(source=source):
                self.editor.set_markdown(source)
                self.caret("First", end=True)
                self.assertTrue(self.editor.insert_markdown("P1\n\nP2"))
                result = self.editor.markdown()
                self.assertEqual(result, prefix + "FirstP1\n\nP2\n\nSecond\n")
                self.editor.undo()
                self.assertEqual(self.editor.markdown(), source)
                self.editor.set_markdown(result)
                self.assertEqual(self.editor.toPlainText(), "FirstP1\nP2\nSecond")
                self.assertEqual(self.editor.document().blockCount(), 3)

    def test_paste_after_unchanged_last_paragraph_supplies_missing_line_breaks(self):
        for ending in ("", "\r", "\n", "\r\n"):
            with self.subTest(ending=ending):
                source = "First\r\n\r\nSecond" + ending
                self.editor.set_markdown(source)
                self.select("Second")
                self.assertTrue(self.editor.insert_markdown("Second\n\nThird"))
                result = self.editor.markdown()
                self.assertTrue(result.startswith(source))
                self.editor.undo()
                self.assertEqual(self.editor.markdown(), source)
                self.editor.set_markdown(result)
                self.assertEqual(self.editor.document().blockCount(), 3)
                self.assertEqual(self.editor.toPlainText(), "First\nSecond\nThird")

    def test_paste_after_heading_keeps_following_reference_definition_separate(self):
        for following in ("", "\n[Second][ref]\n"):
            with self.subTest(following=following):
                suffix = "[ref]: doc.md\n" + following
                self.editor.set_markdown("# First\n" + suffix)
                self.caret("First", end=True)
                self.assertTrue(self.editor.insert_markdown("P1\n\nP2"))
                self.assertEqual(self.editor.markdown(), "# FirstP1\n\nP2\n\n" + suffix)

    def test_insert_code_block_without_selection_preserves_preceding_paragraph(self):
        for prefix in ("Para 1\n\n", "[ref]: doc.md\r\n\r\n[Para 1][ref]\r\n\r\n", "Para 1\n\n[ref]: doc.md\n\n"):
            with self.subTest(prefix=prefix):
                source = prefix + "Para 2\n"
                self.editor.set_markdown(source)
                self.caret("Para 2")
                self.editor.insert_code_block()
                self.assertEqual(self.editor.markdown(), prefix + "```\nPara 2\n```\n")
                self.editor.undo()
                self.assertEqual(self.editor.markdown(), source)

    def test_pasting_html_with_text_inside_code_fence_keeps_single_fence(self):
        source = "```python\nprint(1)\nprint(2)\n```\n"
        self.editor.set_markdown(source)
        self.caret("print(1)", end=True)
        mime = QMimeData()
        mime.setText("a = 1\r\n\r\n\tb = 2")
        mime.setHtml("<div><div>a = 1</div><div>b = 2</div></div>")
        self.editor.insertFromMimeData(mime)
        expected = "print(1)a = 1\n\n\tb = 2\nprint(2)"
        self.assertEqual(self.editor.markdown(), f"```python\n{expected}\n```\n")
        self.assertEqual(self.editor.code_context()["source"], expected)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_cached_highlighting_does_not_walk_back_to_the_fence_for_every_line(self):
        self.editor.set_markdown("```python\n" + "value = 1\n\n" * 50 + "return value\n```\n")
        highlighter = self.editor.code_highlighter
        document = self.editor.document()
        highlighter._code_spans(document.begin())
        with patch.object(QTextBlock, "previous", side_effect=AssertionError("cached line walked backwards")):
            self.assertEqual(highlighter._code_spans(document.begin().next()), [])
            self.assertTrue(highlighter._code_spans(document.lastBlock()))

    def test_backspace_on_first_fence_line_repairs_surviving_top_margin(self):
        self.editor.set_markdown("Para\n\n```python\nline1\nline2\n```\n")
        cursor = self.editor.document().find("line1")
        cursor.setPosition(cursor.block().position())
        self.editor.setTextCursor(cursor)
        QTest.keyClick(self.editor, Qt.Key.Key_Backspace)
        surviving = self.editor.document().find("line2").block()
        self.assertEqual(surviving.blockFormat().topMargin(), 68.0)

    def test_splitting_code_fence_with_image_special_or_heading_repairs_edges_and_highlighting(self):
        image = QImage(16, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        source = "```python\nfirst = 1\nmiddle = 2\nreturn first\n```\n"
        for action in ("image", "special", "inline", "heading"):
            with self.subTest(action=action):
                self.editor.set_markdown(source)
                cursor = self.editor.document().find("middle")
                cursor.setPosition(cursor.selectionStart() + 3)
                self.editor.setTextCursor(cursor)
                if action == "image":
                    self.editor.insert_image(image)
                elif action in ("special", "inline"):
                    self.editor.insert_special("math", "x^2", display=action == "special")
                else:
                    self.editor.set_heading(2)
                result = self.editor.markdown()
                fences = [token for token in semantic.parser().parse(result) if token.type == "fence"]
                self.assertEqual([token.info for token in fences], ["python", "python"])
                expected = (["first = 1\n", "return first\n"] if action == "heading" else
                            ["first = 1\nmid\n", "dle = 2\nreturn first\n"])
                self.assertEqual([token.content for token in fences], expected)
                upper = self.editor.document().find("first = 1").block()
                lower = self.editor.document().find("return first").block()
                upper_last = upper
                while (upper_last.next().isValid()
                       and upper_last.next().blockFormat().property(semantic.CODE_ID) == upper.blockFormat().property(semantic.CODE_ID)):
                    upper_last = upper_last.next()
                lower_first = lower
                while (lower_first.previous().isValid()
                       and lower_first.previous().blockFormat().property(semantic.CODE_ID) == lower.blockFormat().property(semantic.CODE_ID)):
                    lower_first = lower_first.previous()
                self.assertEqual(upper_last.blockFormat().bottomMargin(), 28.0)
                self.assertEqual(lower_first.blockFormat().topMargin(), 68.0)
                self.assertNotEqual(
                    upper.blockFormat().property(semantic.CODE_ID),
                    lower.blockFormat().property(semantic.CODE_ID),
                )
                self.editor.code_highlighter.rehighlight()
                self.assertTrue(self.editor.code_highlighter._code_spans(lower))
                self.editor.undo()
                self.assertEqual(self.editor.markdown(), source)
                self.assertFalse(self.editor.document().isUndoAvailable())
                self.editor.redo()
                self.assertEqual(self.editor.markdown(), result)

    def test_display_object_between_code_lines_preserves_both_lines(self):
        source = "~~~python\nfirst()\nsecond()\n~~~\n"
        for line, end in (("first()", True), ("second()", False)):
            with self.subTest(line=line):
                self.editor.set_markdown(source)
                self.caret(line, end=end)
                self.editor.insert_special("math", "x")
                self.assertEqual(self.editor.markdown(),
                                 "~~~python\nfirst()\n~~~\n\n$$\nx\n$$\n\n~~~python\nsecond()\n~~~\n")
                self.editor.undo()
                self.assertEqual(self.editor.markdown(), source)

    def test_escape_and_empty_ime_on_cross_block_fence_selection_do_not_mutate(self):
        self.editor.set_markdown("Para\n\n```python\nline1\nline2\n```\n")
        start = self.editor.document().find("Para").selectionStart()
        end = self.editor.document().find("line1").selectionEnd()
        cursor = self.editor.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        self.assertFalse(self.editor.document().isModified())
        QTest.keyClick(self.editor, Qt.Key.Key_Escape)
        QApplication.sendEvent(self.editor, QInputMethodEvent())
        line2 = self.editor.document().find("line2").block()
        self.assertEqual(line2.blockFormat().topMargin(), 0.0)
        self.assertFalse(self.editor.document().isModified())
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_special_source_uses_code_font_preference(self):
        self.editor.set_markdown("paragraph\n\n$x$\n")
        self.editor.set_typography(["Arial"], ["Courier New"], 1.3)
        observed = []
        def inspect_dialog():
            dialog = self.editor.findChild(QDialog)
            source = dialog.findChild(QPlainTextEdit, "specialSource")
            observed.append((source.font().families(), source.font().pointSizeF()))
            dialog.reject()
        QTimer.singleShot(0, inspect_dialog)
        self.editor.edit_special(self.editor.special_nodes()[0]["position"])
        self.assertEqual(observed[0][0], ["Courier New"])
        self.assertAlmostEqual(observed[0][1], 14.3)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_cross_band_table_selection_delete_cut_and_type_keep_surrounding_rows(self):
        rows = ["| H1 | H2 |", "| --- | --- |"] + [f"| r{i:03d}a | r{i:03d}b |" for i in range(1, 70)]
        source = "\n".join(rows) + "\n"
        self.editor.set_markdown(source)
        # Row 31 is last row of Band 0 (header + 31 data rows = 32 rows); row 32 is first row of Band 1.
        start = self.editor.document().find("r031a")
        self.assertFalse(start.isNull())
        caret = QTextCursor(self.editor.document())
        caret.setPosition(start.selectionStart())
        self.editor.setTextCursor(caret)
        QTest.keyClick(self.editor, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
        self.assertTrue(self.editor.textCursor().hasSelection())
        # Press Delete across the band seam: must NOT wipe whole bands or the header.
        QTest.keyClick(self.editor, Qt.Key.Key_Delete)
        after_delete = self.editor.markdown()
        self.assertIn("| H1 | H2 |", after_delete)
        self.assertIn("| r001a | r001b |", after_delete)
        self.assertIn("| r030a | r030b |", after_delete)
        self.assertIn("| r033a | r033b |", after_delete)
        self.assertIn("| r069a | r069b |", after_delete)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)
        # Also verify typing across band seam replaces selected cells cleanly in one undo step.
        caret = QTextCursor(self.editor.document())
        caret.setPosition(self.editor.document().find("r031a").selectionStart())
        self.editor.setTextCursor(caret)
        QTest.keyClick(self.editor, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
        QTest.keyClicks(self.editor, "Z")
        after_type = self.editor.markdown()
        self.assertIn("| H1 | H2 |", after_type)
        self.assertIn("Z", after_type)
        self.assertIn("| r069a | r069b |", after_type)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_lazy_table_undo_after_materialization_and_source_sync_preserves_all_rows(self):
        rows = ["| C1 | C2 |", "| --- | --- |"] + [f"| row{i:03d} | val{i:03d} |" for i in range(1, 230)]
        source = "- item\n\n" + "\n".join(rows) + "\n"
        self.editor.set_markdown(source)
        self.assertTrue(self.editor.has_lazy_tables())
        # Force an undoable edit BEFORE materializing (simulates an entry point that created undo history).
        first_cur = self.editor.document().find("item")
        first_cur.setPosition(first_cur.selectionEnd())
        first_cur.insertText("!")
        self.assertTrue(self.editor.document().isUndoAvailable())
        # Now materialize while undo history already exists, then undo past materialization.
        self.assertTrue(self.editor.materialize_all_tables())
        self.assertFalse(self.editor.has_lazy_tables())
        while self.editor.document().isUndoAvailable():
            self.editor.undo()
        restored = self.editor.markdown()
        self.assertIn("| row001 | val001 |", restored)
        self.assertIn("| row150 | val150 |", restored)
        self.assertIn("| row229 | val229 |", restored)
        # Also verify set_markdown(reset_history=False) followed by undo preserves deferred rows.
        self.editor.set_markdown(source)
        self.assertTrue(self.editor.has_lazy_tables())
        self.editor.set_markdown("# Replaced\n", reset_history=False)
        self.assertFalse(self.editor.has_lazy_tables())
        self.editor.undo()
        undone = self.editor.markdown()
        self.assertIn("| row229 | val229 |", undone)

    def test_nested_inline_link_and_formatted_inline_code_serialize_intact(self):
        source = "See [Click **here** now](https://example.com) and **`code`** with *`it`*.\n"
        self.editor.set_markdown(source)
        # Edit an adjacent character to force full inline_markdown serialization of the paragraph.
        cur = self.editor.document().find("See")
        cur.setPosition(cur.selectionStart())
        cur.insertText("X")
        serialized = self.editor.markdown()
        self.assertIn("[Click **here** now](https://example.com)", serialized)
        self.assertIn("**`code`**", serialized)
        self.assertIn("*`it`*", serialized)

    def test_code_card_horizontal_scroll_returns_left_on_home(self):
        long_line = "x = " + ("abcdef0123456789" * 20)
        self.editor.resize(480, 320)
        self.editor.show()
        self.editor.set_markdown(f"```python\n{long_line}\nshort\n```\n")
        self.app.processEvents()
        code_block = self.editor.document().find("abcdef0123456789").block()
        self.editor.viewport().repaint()
        self.app.processEvents()
        card = self.editor.code_cards.controls[0]
        card.toggle_wrap(scroll=True)
        self.app.processEvents()
        # Move caret to end of long line -> scrolls right.
        end_cur = QTextCursor(code_block)
        end_cur.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        self.editor.setTextCursor(end_cur)
        self.editor.viewport().repaint()
        self.app.processEvents()
        self.assertGreater(code_block.userData().offset, 0)
        # Move caret to start of line (Home) -> must scroll back to offset 0.
        home_cur = QTextCursor(code_block)
        self.editor.setTextCursor(home_cur)
        self.editor.viewport().repaint()
        self.app.processEvents()
        self.assertEqual(code_block.userData().offset, 0)

    def test_escape_dismisses_slash_menu_without_reexecuting_on_enter(self):
        self.editor.resize(600, 320)
        self.editor.show()
        self.editor.set_markdown("")
        QTest.keyClicks(self.editor, "/h")
        self.editor.writing_tools.update()
        self.assertTrue(self.editor.writing_tools.slash.isVisible())
        QTest.keyClick(self.editor, Qt.Key.Key_Escape)
        self.assertFalse(self.editor.writing_tools.slash.isVisible())
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        self.assertFalse(self.editor.writing_tools.slash.isVisible())
        self.assertIn("/h", self.editor.markdown())
        self.assertNotIn("# ", self.editor.markdown())

    def test_lazy_table_tab_and_down_with_undo_history_materialize_without_bogus_row(self):
        rows = ["| C1 | C2 |", "| --- | --- |"] + [f"| row{i:03d} | val{i:03d} |" for i in range(1, 220)]
        source = "Intro\n\n" + "\n".join(rows) + "\n"
        self.editor.set_markdown(source)
        self.assertTrue(self.editor.has_lazy_tables())
        # Create an undo entry without materializing lazy tables.
        intro = self.editor.document().find("Intro")
        intro.setPosition(intro.selectionEnd())
        intro.insertText("!")
        self.assertTrue(self.editor.document().isUndoAvailable())
        # Move to last cell of Band 1 (row063 / val063) and press Tab: must advance to row064, not insert a blank row.
        last_loaded = self.editor.document().find("val063")
        self.assertFalse(last_loaded.isNull())
        caret = QTextCursor(self.editor.document())
        caret.setPosition(last_loaded.selectionEnd())
        self.editor.setTextCursor(caret)
        QTest.keyClick(self.editor, Qt.Key.Key_Tab)
        self.assertEqual(self.editor.textCursor().block().text(), "row064")
        self.assertNotIn("|  |  |", self.editor.markdown())

    def test_image_selection_clears_on_select_all_typing_and_shift_click_survives_stale_cursor(self):
        self.editor.set_markdown("hello\n\nworld\n")
        image = QImage(20, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        cur = self.editor.document().find("hello")
        cur.setPosition(cur.selectionEnd())
        self.editor.setTextCursor(cur)
        self.editor.insert_image(image)
        pos = self.editor.image_nodes()[0]["position"]
        self.editor.select_images([pos])
        self.assertEqual(self.editor.selected_image_positions(), [pos])
        # selectAll() must clear stale image selection so Ctrl+C copies text instead of just the image.
        self.editor.selectAll()
        self.assertEqual(self.editor.selected_image_positions(), [])
        # Typing also clears image selection so Backspace edits text instead of deleting an off-screen image.
        self.editor.select_images([pos])
        end_cur = QTextCursor(self.editor.document())
        end_cur.movePosition(QTextCursor.MoveOperation.End)
        self.editor.setTextCursor(end_cur)
        QTest.keyClicks(self.editor, "X")
        self.assertEqual(self.editor.selected_image_positions(), [])
        # Collapsed cursor in _selected_images must not falsely select an image or crash Shift+Click.
        stale = QTextCursor(self.editor.document())
        stale.setPosition(pos)
        self.editor._selected_images = [stale]
        self.assertEqual(self.editor.selected_image_positions(), [])

    def test_image_layout_in_list_and_blockquote_subtracts_indent_and_rejects_oversized_decode(self):
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QImageReader
        from mdplus_native.media import MAX_DECODED_IMAGE_BYTES, decode_image_bytes

        self.editor.set_markdown("- - item\n")
        self.editor.document().setTextWidth(600)
        image = QImage(600, 300, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        cur = self.editor.document().find("item")
        cur.setPosition(cur.selectionEnd())
        self.editor.setTextCursor(cur)
        self.editor.insert_image(image)
        node = self.editor.image_nodes()[0]
        fitted = self.editor.image_layout.intrinsicSize(self.editor.document(), node["position"], node["format"])
        # Nested list indent must shrink fitted width strictly below raw textWidth - 2*margin.
        self.assertLess(fitted.width(), 600 - 2 * self.editor.document().documentMargin() - 20)
        # Decompression-bomb dimensions exceeding imageMemoryBytes must be rejected before reader.read().
        with patch.object(QImageReader, "size", return_value=QSize(20000, 20000)), \
             patch.object(QImageReader, "read", side_effect=AssertionError("must not decode oversized image")):
            self.assertIsNone(decode_image_bytes(b"fake-png-header"))
        self.assertGreater(20000 * 20000 * 4, MAX_DECODED_IMAGE_BYTES)

    def test_viewer_close_preserves_new_cursor_position_after_user_moves(self):
        # Non-modal MediaViewer close must not clobber a cursor moved by the user while open.
        self.editor.set_markdown("first\n\n" + "line\n\n" * 30 + "last\n")
        img = QImage(20, 12, QImage.Format.Format_RGB32)
        img.fill(Qt.GlobalColor.blue)
        self.editor.insert_image(img)
        pos = self.editor.image_nodes()[0]["position"]
        self.assertTrue(self.editor.preview_image(pos))
        viewer = self.editor._media_viewer
        end_cur = QTextCursor(self.editor.document())
        end_cur.movePosition(QTextCursor.MoveOperation.End)
        self.editor.setTextCursor(end_cur)
        moved_pos = self.editor.textCursor().position()
        viewer.close()
        self.app.processEvents()
        self.assertEqual(self.editor.textCursor().position(), moved_pos)


if __name__ == "__main__":
    unittest.main()
