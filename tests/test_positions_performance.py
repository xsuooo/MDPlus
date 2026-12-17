"""Position capture and restoration regressions for both native editors."""

import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTextEdit

from mdplus_native import positions
from mdplus_native.positions import capture_editor, index_at, restore_editor, resolve_anchor, text_anchor, units


APP = QApplication.instance() or QApplication([])


class PositionRegressionTests(unittest.TestCase):
    def test_local_stats_match_whole_text_at_word_and_chunk_boundaries(self):
        def expected(text):
            return {"chars": units(re.sub(r"[\s\ufeff]+", "", text)),
                    "words": len(re.findall(r"[a-zA-Z]+|[\u4e00-\u9fa5]", text)),
                    "lines": text.count("\n") + 1}

        previous = "a" * 33000 + "\ufeff\t\u3000中文🙂\r\n" * 1100
        stats = positions.compute_stats(previous)
        self.assertEqual(stats, expected(previous))
        for start, removed, inserted in ((2048, 0, " 中🙂 "), (16384, 3, "\r\n"), (32768, 1, "AZ"),
                                         (33014, 5, ""), (0, 1, "\ufeff"), (len(previous), 0, "end")):
            current = previous[:start] + inserted + previous[start + removed:]
            with patch.object(positions, "compute_stats", wraps=positions.compute_stats) as count:
                updated = positions.update_stats(current, previous, stats)
                self.assertTrue(all(len(call.args[0]) < 4200 for call in count.call_args_list))
            self.assertEqual(updated, expected(current))
            self.assertEqual(positions.update_stats(previous, current, updated), stats)

    def editor(self, editor_type):
        editor = editor_type()
        self.addCleanup(editor.deleteLater)
        self.addCleanup(editor.close)
        return editor

    def test_utf16_index_and_anchor_never_split_surrogate_pairs(self):
        text = "a🙂中😀b"
        self.assertEqual([index_at(text, offset) for offset in range(units(text) + 1)], [0, 1, 1, 2, 3, 3, 4, 5])
        self.assertEqual(index_at(text, -1), 0)
        self.assertEqual(index_at(text, 10**10), len(text))
        self.assertEqual(resolve_anchor(text, {"offset": 10**10}), units(text))
        for offset in range(units(text) + 1):
            anchor = text_anchor(text, offset)
            self.assertEqual(anchor["offset"], units(text[:index_at(text, offset)]))
            self.assertEqual(resolve_anchor(text, anchor), anchor["offset"])

    def test_restore_preserves_backward_selection_direction(self):
        editor = self.editor(QPlainTextEdit)
        editor.setPlainText("前言🙂一段文字\n第二行\n末尾")
        cursor = editor.textCursor()
        cursor.setPosition(13)
        cursor.setPosition(4, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        expected_anchor, expected_position = cursor.anchor(), cursor.position()
        place = capture_editor(editor)
        self.assertEqual(place["direction"], "backward")
        editor.setPlainText("前言🙂一段文字\n第二行\n末尾")
        restore_editor(editor, place)
        restored = editor.textCursor()
        self.assertEqual(restored.anchor(), expected_anchor)
        self.assertEqual(restored.position(), expected_position)
        self.assertTrue(restored.hasSelection())

    def test_table_positions_match_plain_text_with_and_without_soft_breaks(self):
        editor = self.editor(QTextEdit)
        for extra in ("", "<br/>软换行"):
            editor.setHtml(f"<p>开🙂</p><table><tr><td>中文🙂{extra}</td><td>hello</td></tr>"
                           "<tr><td>😊</td><td>x</td></tr></table><p>终</p>")
            text = editor.toPlainText()
            for offset in range(editor.document().characterCount()):
                with self.subTest(extra=extra, offset=offset):
                    cursor = QTextCursor(editor.document())
                    cursor.setPosition(offset)
                    editor.setTextCursor(cursor)
                    self.assertEqual(capture_editor(editor)["start"], text_anchor(text, offset))

    def test_plain_text_anchor_matches_full_text_at_every_utf16_position(self):
        editor = self.editor(QPlainTextEdit)
        editor.setPlainText("前言🙂一段文字\n第二行 中文😀\n末尾")
        text = editor.toPlainText()
        for offset in range(units(text) + 1):
            with self.subTest(offset=offset):
                self.assertEqual(positions._plain_text_anchor(editor, offset), text_anchor(text, offset))

    def test_plain_text_anchor_preserves_soft_breaks_as_newlines(self):
        editor = self.editor(QPlainTextEdit)
        editor.setPlainText("第一行\u2028软换行🙂\r\n第二行\u00a0值\ufdd0第三\ufdd1行")
        text = editor.toPlainText()
        for offset in range(units(text) + 1):
            with self.subTest(offset=offset):
                self.assertEqual(positions._plain_text_anchor(editor, offset), text_anchor(text, offset))

    def test_plain_text_context_keeps_the_original_utf16_window_at_surrogate_edges(self):
        editor = self.editor(QPlainTextEdit)
        editor.setPlainText("a" * 39 + "🙂" + "b" * 39 + "\n尾")
        text = editor.toPlainText()
        for offset in range(units(text) + 1):
            with self.subTest(offset=offset):
                self.assertEqual(positions._plain_text_anchor(editor, offset), text_anchor(text, offset))

    def test_rich_editor_place_survives_wrapping_and_soft_breaks(self):
        editor = self.editor(QTextEdit)
        editor.resize(280, 180)
        editor.setPlainText("标题\n长段落🙂中文文字 " * 80 + "\u2028软换行\n结尾")
        editor.show()
        APP.processEvents()
        cursor = editor.textCursor()
        cursor.setPosition(120)
        cursor.setPosition(80, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        expected_anchor, expected_position = cursor.anchor(), cursor.position()
        editor.verticalScrollBar().setValue(editor.verticalScrollBar().maximum() // 2)
        place = capture_editor(editor)
        self.assertGreater(place["top"], 0)
        editor.setTextCursor(QTextCursor(editor.document()))
        editor.verticalScrollBar().setValue(0)
        restore_editor(editor, place)
        restored = editor.textCursor()
        self.assertEqual(restored.anchor(), expected_anchor)
        self.assertEqual(restored.position(), expected_position)
        self.assertEqual(editor.verticalScrollBar().value(), place["top"])
        self.assertEqual(editor.cursorForPosition(QPoint(2, 2)).position(), place["scroll"]["anchor"]["offset"])

    def test_large_plain_text_capture_avoids_a_full_document_snapshot(self):
        text = ("第 1 节🙂 中文内容 and ASCII words\n" * 5000) + "末尾"
        editor = self.editor(QPlainTextEdit)
        editor.setPlainText(text)
        cursor = editor.textCursor()
        cursor.setPosition(editor.document().characterCount() - 2)
        editor.setTextCursor(cursor)
        with patch.object(editor, "toPlainText", wraps=editor.toPlainText) as snapshot:
            place = capture_editor(editor)
            snapshot.assert_not_called()
            editor.setTextCursor(QTextCursor(editor.document()))
            restore_editor(editor, place)
            snapshot.assert_called_once_with()
        self.assertEqual(editor.textCursor().position(), cursor.position())
        self.assertEqual(place["start"], text_anchor(text, cursor.position()))
        self.assertLessEqual(units(place["start"]["before"]), 40)
        self.assertLessEqual(units(place["start"]["after"]), 40)

    def test_resolve_anchor_trailing_newline_and_capture_recaches_breaks_absent(self):
        from mdplus_native.source_editor import SourceEditor

        text = "first line\nsecond line\n"
        # Trailing empty line (line=2, col=0) must resolve to EOF, not start of line 1.
        offset = resolve_anchor(text, {"offset": 999, "before": "nope", "after": "nope", "line": 2, "column": 0})
        self.assertEqual(offset, units(text))

        editor = self.editor(SourceEditor)
        editor.setPlainText("alpha\nbeta\ngamma")
        editor._position_breaks_absent = False
        cur = editor.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        editor.setTextCursor(cur)
        capture_editor(editor)
        self.assertTrue(editor._position_breaks_absent)


if __name__ == "__main__":
    unittest.main()
