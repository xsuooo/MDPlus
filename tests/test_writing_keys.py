"""Writing keys retain the published editor's structure and native undo semantics."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from mdplus_native import semantic
from mdplus_native.editor import RichEditor
from test_document import FakeRenderer


class WritingKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = RichEditor(renderer=FakeRenderer())
        self.editor.resize(900, 650)
        self.editor.show()

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.app.processEvents()

    def load(self, markdown, needle=None, *, end=False):
        self.editor.set_markdown(markdown)
        cursor = self.editor.document().find(needle) if needle else self.editor.textCursor()
        self.assertFalse(cursor.isNull())
        cursor.setPosition(cursor.selectionEnd() if end else cursor.selectionStart())
        self.editor.setTextCursor(cursor)

    def key(self, key, modifiers=Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(self.editor, key, modifiers)
        self.app.processEvents()

    def blocks(self):
        return list(semantic.blocks(self.editor.document()))

    def assert_undo_source(self, source):
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_enter_before_heading_keeps_existing_title_and_inserts_plain_paragraph(self):
        source = "### Title"
        self.load(source, "Title")
        self.key(Qt.Key.Key_Return)
        first, title = self.blocks()
        self.assertEqual(first.blockFormat().headingLevel(), 0)
        self.assertEqual(title.blockFormat().headingLevel(), 3)
        self.assertEqual(title.text(), "Title")
        self.assertNotIn("**Title**", self.editor.markdown())
        self.assert_undo_source(source)

    def test_enter_in_heading_splits_into_headings_and_end_returns_to_body(self):
        source = "## Title"
        self.load(source, "Title")
        cursor = self.editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, n=2)
        self.editor.setTextCursor(cursor)
        self.key(Qt.Key.Key_Return)
        self.assertEqual([(b.text(), b.blockFormat().headingLevel()) for b in self.blocks()], [("Ti", 2), ("tle", 2)])
        self.assert_undo_source(source)
        self.load(source, "Title", end=True)
        self.key(Qt.Key.Key_Return)
        self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 0)
        QTest.keyClicks(self.editor, "body")
        self.assertIn("## Title\n\nbody", self.editor.markdown())

    def test_backspace_and_delete_at_heading_start_downgrade_without_deleting_text(self):
        source = "### **Strong** title"
        for key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            with self.subTest(key=key):
                self.load(source, "Strong")
                self.key(key)
                self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 2)
                self.assertEqual(self.editor.toPlainText(), "Strong title")
                self.assert_undo_source(source)
        self.load("# **Strong** title", "Strong")
        self.key(Qt.Key.Key_Backspace)
        self.assertEqual(self.editor.textCursor().blockFormat().headingLevel(), 0)
        self.assertIn("**Strong** title", self.editor.markdown())
        self.assertNotIn("**Strong title**", self.editor.markdown())

    def test_first_list_item_backspace_removes_visual_and_serialized_list_in_one_undo(self):
        for source in ("- item", "before\n\n- item", "- [x] item"):
            with self.subTest(source=source):
                self.load(source, "item")
                self.key(Qt.Key.Key_Backspace)
                self.assertIsNone(self.editor.textCursor().block().textList())
                self.assertIsNone(semantic.property_json(self.editor.textCursor().blockFormat(), semantic.LIST))
                parsed = semantic.parser().parse(self.editor.markdown())
                self.assertFalse(any(token.type.endswith("list_open") for token in parsed))
                self.assert_undo_source(source)

    def test_second_list_backspace_joins_previous_item_as_a_continuation_then_joins_text(self):
        source = "- first\n- second"
        self.load(source, "second")
        self.key(Qt.Key.Key_Backspace)
        tokens = semantic.parser().parse(self.editor.markdown())
        self.assertEqual(sum(t.type == "list_item_open" for t in tokens), 1)
        self.assertEqual(sum(t.type == "paragraph_open" for t in tokens), 2)
        self.assertEqual(self.editor.toPlainText(), "first\nsecond")
        self.key(Qt.Key.Key_Backspace)
        self.assertEqual(self.editor.toPlainText(), "firstsecond")
        self.editor.undo()
        self.assert_undo_source(source)

    def test_root_shift_tab_and_control_bracket_lift_list_and_preserve_undo(self):
        for key, modifiers in ((Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier), (Qt.Key.Key_BracketLeft, Qt.KeyboardModifier.ControlModifier)):
            with self.subTest(key=key):
                source = "- item"
                self.load(source, "item", end=True)
                self.key(key, modifiers)
                self.assertIsNone(self.editor.textCursor().block().textList())
                self.assertEqual(self.editor.markdown().strip(), "item")
                self.assert_undo_source(source)

    def test_list_indent_requires_previous_peer_and_moves_nested_children_with_parent(self):
        self.load("- first", "first", end=True)
        self.key(Qt.Key.Key_Tab)
        self.assertEqual(self.editor.textCursor().block().textList().format().indent(), 1)
        source = "- first\n- second\n  - child\n- third"
        self.load(source, "second")
        self.key(Qt.Key.Key_BracketRight, Qt.KeyboardModifier.ControlModifier)
        blocks = self.blocks()
        self.assertEqual([b.textList().format().indent() for b in blocks], [1, 2, 3, 1])
        parsed = semantic.parser().parse(self.editor.markdown())
        self.assertEqual(sum(t.type == "list_item_open" for t in parsed), 4)
        self.assert_undo_source(source)

    def test_empty_nested_list_enter_lifts_one_level_and_root_enter_exits(self):
        source = "- parent\n  - child"
        self.load(source, "child", end=True)
        self.key(Qt.Key.Key_Return)
        self.assertEqual(self.editor.textCursor().block().text(), "")
        self.key(Qt.Key.Key_Return)
        self.assertIsNotNone(self.editor.textCursor().block().textList())
        self.assertEqual(self.editor.textCursor().block().textList().format().indent(), 1)
        self.key(Qt.Key.Key_Return)
        self.assertIsNone(self.editor.textCursor().block().textList())
        QTest.keyClicks(self.editor, "after")
        tokens = semantic.parser().parse(self.editor.markdown())
        after = next(t for t in tokens if t.type == "inline" and t.content == "after")
        self.assertEqual(after.level, 1)

    def test_checked_task_enter_creates_unchecked_item_and_undo_restores_exact_source(self):
        source = "- [x] done"
        self.load(source, "done", end=True)
        self.key(Qt.Key.Key_Return)
        self.assertEqual(self.editor.textCursor().blockFormat().marker().name, "Unchecked")
        QTest.keyClicks(self.editor, "next")
        self.assertIn("- [ ] next", self.editor.markdown())
        self.editor.undo()
        self.assert_undo_source(source)

    def test_quote_empty_enter_exits_one_quote_level_and_serialized_text_is_outside(self):
        for source, expected_quote in (("> quote", 0), ("> > quote", 1)):
            with self.subTest(source=source):
                self.load(source, "quote", end=True)
                self.key(Qt.Key.Key_Return)
                self.key(Qt.Key.Key_Return)
                self.assertEqual(int(self.editor.textCursor().blockFormat().property(semantic.QUOTE) or 0), expected_quote)
                QTest.keyClicks(self.editor, "after")
                tokens = semantic.parser().parse(self.editor.markdown())
                after = next(t for t in tokens if t.type == "inline" and t.content == "after")
                self.assertEqual(after.level, expected_quote + 1)

    def test_table_enter_and_control_enter_exit_without_changing_cells(self):
        source = "| H | Q |\n| --- | --- |\n| a | b |"
        for modifiers in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ControlModifier):
            with self.subTest(modifiers=modifiers):
                self.load(source, "b", end=True)
                self.key(Qt.Key.Key_Return, modifiers)
                self.assertIsNone(self.editor.textCursor().currentTable())
                QTest.keyClicks(self.editor, "after")
                self.assertNotIn("<br>", self.editor.markdown())
                self.assertTrue(self.editor.markdown().strip().endswith("after"))
                self.editor.undo()
                self.assert_undo_source(source)

    def test_table_tab_creates_last_row_with_alignment_and_control_brackets_navigate(self):
        source = "| H | Q |\n| :--- | ---: |\n| a | b |"
        self.load(source, "b", end=True)
        self.key(Qt.Key.Key_Tab)
        table = self.editor.textCursor().currentTable()
        self.assertIsNotNone(table)
        self.assertEqual(table.rows(), 3)
        self.assertEqual(table.cellAt(self.editor.textCursor()).row(), 2)
        self.assertEqual(table.cellAt(2, 1).firstCursorPosition().blockFormat().alignment(), table.cellAt(1, 1).firstCursorPosition().blockFormat().alignment())
        self.assert_undo_source(source)
        self.load(source, "a")
        self.key(Qt.Key.Key_BracketRight, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.editor.textCursor().currentTable().cellAt(self.editor.textCursor()).column(), 1)
        self.key(Qt.Key.Key_BracketLeft, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.editor.textCursor().currentTable().cellAt(self.editor.textCursor()).column(), 0)

    def test_shift_enter_keeps_one_list_item_and_roundtrips_hard_break(self):
        source = "- item"
        self.load(source, "item", end=True)
        self.key(Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        QTest.keyClicks(self.editor, "next")
        result = self.editor.markdown()
        tokens = semantic.parser().parse(result)
        self.assertEqual(sum(t.type == "list_item_open" for t in tokens), 1)
        self.assertEqual(sum(c.type == "hardbreak" for t in tokens for c in t.children or []), 1)
        self.editor.set_markdown(result)
        self.assertEqual(self.editor.toPlainText(), "item\nnext")

    def test_body_command_on_code_removes_code_semantics_preserving_text_and_undo(self):
        source = "```python\nprint(1)\n```"
        self.load(source, "print(1)")
        self.editor.set_heading(0)
        self.assertIsNone(self.editor.code_context())
        self.assertNotIn("```", self.editor.markdown())
        self.assertEqual(self.editor.toPlainText(), "print(1)")
        self.assert_undo_source(source)

    def test_code_control_enter_exits_and_new_paragraph_has_no_code_format(self):
        source = "```python\nprint(1)\n```"
        self.load(source, "print(1)", end=True)
        self.key(Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        self.assertIsNone(self.editor.code_context())
        self.assertFalse(self.editor.currentCharFormat().fontFixedPitch())
        QTest.keyClicks(self.editor, "after")
        self.assertIn("```\n\nafter", self.editor.markdown())

    def test_structural_edit_keeps_unrelated_crlf_source_and_unicode_position_lease(self):
        source = "# 中文😀标题\r\n\r\n~~~rust metadata\r\nlet a = 1;\r\n~~~\r\n"
        self.load(source, "中文😀标题", end=True)
        lease = self.editor.capture_position()
        self.key(Qt.Key.Key_Return)
        self.assertEqual(lease.cursor().position(), self.editor.textCursor().position())
        self.assertIn("~~~rust metadata\r\nlet a = 1;\r\n~~~\r\n", self.editor.markdown())
        lease.release()
        self.assert_undo_source(source)

    def test_composition_and_read_only_do_not_apply_structure_commands(self):
        source = "## Title"
        self.load(source, "Title")
        QApplication.sendEvent(self.editor, QInputMethodEvent("组字", []))
        self.assertTrue(self.editor._composing)
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtCore import QEvent
        with patch.object(self.editor, "writing_key", wraps=self.editor.writing_key) as writing:
            self.key(Qt.Key.Key_Return)
            writing.assert_not_called()
        # The widget's preedit handler owns keys until composition completes.
        self.editor._composing = False
        self.load(source, "Title")
        self.editor.setReadOnly(True)
        event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backspace, Qt.KeyboardModifier.NoModifier)
        self.assertFalse(self.editor.writing_key(event))
        self.assertEqual(self.editor.markdown(), source)

    def test_heading_split_survives_mode_roundtrip_and_undo_keeps_original_source(self):
        from mdplus_native.app import DocumentPage
        page = DocumentPage("## 中文😀标题\n\ntext", Path.cwd(), FakeRenderer(), "test")
        try:
            cursor = page.rich.document().find("中文😀标题")
            cursor.setPosition(cursor.selectionStart() + 2)
            page.rich.setTextCursor(cursor)
            QTest.keyClick(page.rich, Qt.Key.Key_Return)
            changed = page.markdown()
            self.assertEqual(changed.count("## "), 2)
            page.set_source_mode(True)
            self.assertEqual(page.markdown(), changed)
            page.set_source_mode(False)
            self.assertEqual(page.markdown(), changed)
            page.rich.undo()
            self.assertEqual(page.markdown(), "## 中文😀标题\n\ntext")
        finally:
            page.close()
            page.deleteLater()
            self.app.processEvents()

    def test_new_list_item_clears_marks_but_preserves_existing_marked_text(self):
        source = "- **bold**"
        self.load(source, "bold", end=True)
        self.key(Qt.Key.Key_Return)
        QTest.keyClicks(self.editor, "plain")
        result = self.editor.markdown()
        self.assertIn("- **bold**\n- plain", result)
        self.editor.undo()
        self.assert_undo_source(source)

    def test_heading_edit_retains_explicit_strong_mark(self):
        source = "# Title **Strong**"
        self.load(source, "Title", end=True)
        QTest.keyClicks(self.editor, "s")
        self.assertIn("# Titles **Strong**", self.editor.markdown())
        self.assert_undo_source(source)

    def test_exit_table_does_not_reformat_following_heading_or_code(self):
        table = "| H | Q |\n| --- | --- |\n| a | b |"
        for following in ("## Heading", "```python\nprint(1)\n```"):
            with self.subTest(following=following):
                source = table + "\n\n" + following
                self.load(source, "b", end=True)
                self.key(Qt.Key.Key_Return)
                QTest.keyClicks(self.editor, "between")
                result = self.editor.markdown()
                self.assertIn("between", result)
                self.assertIn(following, result)
                self.editor.undo()
                self.assert_undo_source(source)

    def test_code_exit_keeps_its_quote_or_list_container(self):
        sources = (
            "> ```python\n> code\n> ```",
            "- item\n\n  ```python\n  code\n  ```",
        )
        for source in sources:
            with self.subTest(source=source):
                self.load(source, "code", end=True)
                self.key(Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
                self.assertIsNone(self.editor.code_context())
                QTest.keyClicks(self.editor, "after")
                parsed = semantic.parser().parse(self.editor.markdown())
                after = next(t for t in parsed if t.type == "inline" and t.content == "after")
                self.assertGreater(after.level, 1)
                self.editor.undo()
                self.assert_undo_source(source)

    def test_outdent_or_indent_in_plain_paragraph_never_mutates_distant_list(self):
        source = "First paragraph\n\nSecond paragraph\n\n- Distant list item\n"
        for key, mods in (
            (Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier),
            (Qt.Key.Key_BracketLeft, Qt.KeyboardModifier.ControlModifier),
            (Qt.Key.Key_BracketRight, Qt.KeyboardModifier.ControlModifier),
        ):
            with self.subTest(key=key):
                self.load(source, "First")
                self.key(key, mods)
                self.assertEqual(self.editor.markdown(), source)

    def test_delete_at_column_zero_of_list_deletes_first_char_only(self):
        self.load("- List item\n", "List item")
        cur = self.editor.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.StartOfBlock)
        self.editor.setTextCursor(cur)
        self.key(Qt.Key.Key_Delete)
        self.assertEqual(self.editor.markdown(), "- ist item\n")


if __name__ == "__main__":
    unittest.main()
