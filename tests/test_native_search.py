import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QFont, QInputMethodEvent, QTextCursor
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTextEdit
from mdplus_native.editor import RichEditor
from mdplus_native.search import HIGHLIGHT_LIMIT, SearchController, SearchPanel, editor_matches, text_matches

APP = QApplication.instance() or QApplication([])


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.widgets = []

    def tearDown(self):
        for widget in self.widgets:
            widget.deleteLater()
        APP.processEvents()

    def editor(self, source=False):
        editor = QPlainTextEdit() if source else QTextEdit()
        self.widgets.append(editor)
        return editor

    def test_literal_unicode_offsets_and_multiline_source(self):
        self.assertEqual([(match.start, match.end) for match in text_matches("😀a+b A+B", "a+b")], [(2, 5), (6, 9)])
        editor = self.editor(True)
        editor.setPlainText("a+b\n```\na+b\n```\n$a+b$")
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("a+b", True)
        result = controller.replace("a+b a+b", all_matches=True)
        self.assertEqual(result.replaced, 3)
        self.assertEqual(len(controller.matches), 6)
        editor.undo()
        self.assertEqual(editor.toPlainText(), "a+b\n```\na+b\n```\n$a+b$")

    def test_mixed_formats_skipped_but_uniform_mark_preserved(self):
        editor = self.editor()
        editor.setHtml("<p><b>needle</b> <b>nee</b>dle <a href='https://example.com'>needle</a></p>")
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("needle")
        result = controller.replace("updated", all_matches=True)
        self.assertEqual((result.replaced, result.skipped), (2, 1))
        self.assertEqual(editor.toPlainText(), "updated needle updated")
        cursor = editor.document().find("updated")
        self.assertGreaterEqual(cursor.charFormat().fontWeight(), QFont.Weight.Bold)
        link = editor.document().find("updated", cursor)
        self.assertEqual(link.charFormat().anchorHref(), "https://example.com")
        editor.undo()
        self.assertEqual(editor.toPlainText(), "needle needle needle")

    def test_empty_replacement_keeps_blocks_and_one_undo(self):
        editor = self.editor()
        editor.setHtml("<h1>needle</h1><p>needle</p><pre>needle</pre>")
        before = editor.document().blockCount()
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("needle")
        self.assertEqual(controller.replace("", all_matches=True).replaced, 3)
        self.assertEqual(editor.document().blockCount(), before)
        self.assertEqual(editor.document().begin().blockFormat().headingLevel(), 1)
        editor.undo()
        self.assertEqual(editor.toPlainText(), "needle\nneedle\nneedle")

    def test_current_skips_introduced_matches_and_typing_history_isolated(self):
        editor = self.editor(True)
        editor.setPlainText("needle needle")
        editor.moveCursor(QTextCursor.MoveOperation.End)
        editor.insertPlainText(" before")
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("needle")
        controller.select(0)
        self.assertEqual(controller.replace("needle needle").replaced, 1)
        self.assertEqual(editor.textCursor().selectionStart(), 14)
        editor.moveCursor(QTextCursor.MoveOperation.End)
        editor.insertPlainText(" after")
        editor.undo()
        self.assertEqual(editor.toPlainText(), "needle needle needle before")
        editor.undo()
        self.assertEqual(editor.toPlainText(), "needle needle before")
        editor.undo()
        self.assertEqual(editor.toPlainText(), "needle needle")

    def test_native_preedit_prevents_replacement(self):
        editor = self.editor(True)
        editor.setPlainText("needle")
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("needle")
        APP.sendEvent(editor, QInputMethodEvent("ni", []))
        self.assertIsNone(controller.step())
        self.assertFalse(editor.textCursor().hasSelection())
        self.assertEqual(controller.replace("updated").reason, "unavailable")
        self.assertEqual(editor.toPlainText(), "needle")
        commit = QInputMethodEvent()
        commit.setCommitString("你")
        APP.sendEvent(editor, commit)
        self.assertEqual(controller.replace("updated").replaced, 1)
        self.assertIn("你", editor.toPlainText())

    def test_rich_matches_keep_inline_breaks_unicode_and_object_boundaries(self):
        editor = self.editor()
        editor.setHtml("<p>😀A<br/>B</p><p>C&nbsp;D</p><table><tr><td>first</td><td>last</td></tr></table>"
                       "<p>left<img src='image'/>right</p>")
        controller = SearchController()
        controller.set_editor(editor)
        for keyword in ("A\u2028B", "C\xa0D", "first", "last", "right"):
            controller.configure(keyword)
            self.assertEqual(len(controller.matches), 1, keyword)
            controller.step()
            self.assertEqual(editor.textCursor().selectedText(), keyword)
        for keyword in ("A\nB", "B\u2029C", "first\ufdd0last", "left\ufffcright", "\ufffc"):
            self.assertFalse(editor_matches(editor, keyword), keyword)

    def test_panel_coalesces_queries_and_body_changes_and_empty_query_never_scans(self):
        editor = self.editor()
        panel = SearchPanel(lambda: editor)
        self.widgets.append(panel)
        with patch("mdplus_native.search.editor_matches", wraps=editor_matches) as scan:
            panel.open()
            editor.setPlainText("needle\n" * 4000)
            scan.assert_not_called()
            QTest.keyClicks(panel.query, "needle")
            scan.assert_not_called()
            self.assertTrue(QSignalSpy(panel.controller.updated).wait(1000))
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(panel.count.text(), "4000 处")
            for text in ("n", "ee", "dle"):
                editor.insertPlainText(text)
            self.assertEqual(scan.call_count, 1)
            self.assertTrue(QSignalSpy(panel.controller.updated).wait(1000))
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(panel.count.text(), "4001 处")
            panel.query.clear()
            self.assertFalse(editor.extraSelections())
            editor.insertPlainText("anything")
            self.assertEqual(scan.call_count, 2)
            panel.dismiss()

    def test_pending_search_uses_latest_input_for_navigation_replacement_and_close(self):
        first, second = self.editor(), self.editor(True)
        first.setPlainText("needle first")
        second.setPlainText("needle second")
        active = [first]
        panel = SearchPanel(lambda: active[0])
        self.widgets.append(panel)
        panel.open(True)
        panel.query.setText("needle")
        APP.sendEvent(panel.query, QInputMethodEvent("ni", []))
        panel.replacement.setText("new")
        panel.replace(True)
        self.assertEqual(first.toPlainText(), "needle first")
        APP.sendEvent(panel.query, QInputMethodEvent())
        QTest.keyClick(panel.query, Qt.Key.Key_Return)
        self.assertEqual(first.textCursor().selectedText(), "needle")
        first.setPlainText("😀 needle first")
        QTest.keyClick(panel.query, Qt.Key.Key_Return)
        self.assertEqual(first.textCursor().selectionStart(), 3)
        first.insertPlainText("another")
        active[0] = second
        panel.refresh_editor()
        self.assertFalse(first.extraSelections())
        self.assertEqual(panel.count.text(), "1 处")
        second.setPlainText("new needle second needle")
        panel.replace(True)
        self.assertEqual(second.toPlainText(), "new new second new")
        panel.query.setText("new")
        panel.dismiss()
        self.assertFalse(QSignalSpy(panel.controller.updated).wait(150))
        self.assertFalse(first.extraSelections() or second.extraSelections())

    def test_dense_results_follow_the_viewport_and_keep_all_matches_for_replacement(self):
        editor = self.editor()
        count = HIGHLIGHT_LIMIT * 3
        editor.setPlainText("needle\n" * count)
        editor.show()
        APP.processEvents()
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("needle")
        self.assertEqual(len(controller.matches), count)
        self.assertLessEqual(len(editor.extraSelections()), HIGHLIGHT_LIMIT)
        last = controller.step(-1)
        self.assertEqual(last, controller.matches[-1])
        self.assertIn(last.start, [selection.cursor.selectionStart() for selection in editor.extraSelections()])
        editor.verticalScrollBar().setValue(0)
        QTest.qWait(100)
        self.assertIn(0, [selection.cursor.selectionStart() for selection in editor.extraSelections()])
        self.assertEqual(controller.replace("new", all_matches=True).replaced, count)
        editor.undo()
        self.assertEqual(editor.toPlainText(), "needle\n" * count)

    def test_destroying_the_editor_cancels_pending_search(self):
        editor = QTextEdit()
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("needle")
        editor.setPlainText("needle")
        editor.deleteLater()
        QCoreApplication.sendPostedEvents(editor, QEvent.Type.DeferredDelete)
        self.assertIsNone(controller.editor)
        self.assertFalse(controller.matches)
        self.assertFalse(QSignalSpy(controller.updated).wait(150))

    @patch("mdplus_native.search.HIGHLIGHT_LIMIT", 64)
    def test_dense_table_search_highlights_visible_cells_after_scroll(self):
        editor = RichEditor()
        self.widgets.append(editor)
        editor.resize(760, 380)
        editor.set_markdown("| A | B |\n|---|---|\n" + "| hit | hit |\n" * 120)
        editor.show()
        APP.processEvents()
        controller = SearchController()
        controller.set_editor(editor)
        controller.configure("hit")
        bar = editor.verticalScrollBar()
        bar.setValue(bar.maximum() * 3 // 4)
        QTest.qWait(100)
        first, last = editor._blocks_in_band(editor.viewport().rect())
        visible = {match.start for match in controller.matches
                   if first.position() <= match.start < last.position() + last.length()}
        highlighted = {entry.cursor.selectionStart() for entry in editor.extraSelections()}
        self.assertTrue(visible)
        self.assertLessEqual(len(highlighted), 64)
        self.assertTrue(visible <= highlighted)

    def test_panel_switches_current_document_and_closes_to_editor(self):
        first, second = self.editor(True), self.editor(True)
        first.setPlainText("needle first")
        second.setPlainText("needle second")
        active = [first]
        panel = SearchPanel(lambda: active[0])
        self.widgets.append(panel)
        panel.open(True)
        panel.query.setText("needle")
        panel.replacement.setText("updated")
        active[0] = second
        panel.refresh_editor()
        panel.replace(True)
        self.assertEqual(first.toPlainText(), "needle first")
        self.assertEqual(second.toPlainText(), "updated second")
        QTest.keyClick(panel.query, Qt.Key.Key_Escape)
        self.assertFalse(panel.isVisible())
        second.insertPlainText(" needle")
        panel.refresh_editor()
        self.assertEqual(second.extraSelections(), [])
        self.assertIsNone(panel.controller.editor)
        panel.open()
        self.assertIs(panel.controller.editor, second)
        self.assertTrue(second.extraSelections())

    def test_replace_reports_distinct_reasons_for_readonly_and_composing(self):
        editor = RichEditor()
        editor.set_markdown("hello world\n")
        panel = SearchPanel(lambda: editor)
        panel.open(replace=True)
        panel.query.setText("hello")
        panel.replacement.setText("hi")
        editor.setReadOnly(True)
        panel.replace(all_matches=False)
        self.assertIn("只读", panel.feedback.text())
        self.assertNotIn("输入法", panel.feedback.text())
        editor.setReadOnly(False)
        editor._composing = True
        panel.replace(all_matches=False)
        self.assertIn("输入法", panel.feedback.text())
        editor._composing = False
        editor.deleteLater()
        panel.deleteLater()


if __name__ == "__main__":
    unittest.main()
