"""Bound native editor paint and hit-testing work to the affected text."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QTextCursor, QTextTable
from PySide6.QtWidgets import QApplication

from mdplus_native import editing as editing_module
from mdplus_native import editor as editor_module
from mdplus_native.editor import RichEditor
from test_animations import ANIMATED_SVG


class EditorPaintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = RichEditor()
        self.editor.resize(700, 380)
        self.editor.show()

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.app.processEvents()

    def test_table_paint_uses_whole_visible_rows_without_traversing_the_table(self):
        editor = self.editor
        editor.set_markdown("# Title\n\n```text\ncode\n```\n\n| A | B | C |\n|---|---|---|\n"
                            + "| left | `middle` | right |\n" * 150 + "\nend")
        editor.selectAll()
        self.app.processEvents()
        scroll = editor.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        self.app.processEvents()
        first, last = editor._blocks_in_band(editor.viewport().rect())
        first_table = QTextCursor(first).currentTable()
        last_table = QTextCursor(last).currentTable()
        self.assertEqual(first_table.cellAt(first.position()).column(), 0)
        self.assertEqual(last_table.cellAt(last.position()).column(), 2)
        bands, band_idx = editor_module.semantic.table_bands(editor.document(), first_table)
        logical_first_row = sum(b.rows() for b in bands[:band_idx]) + first_table.cellAt(first.position()).row()
        self.assertGreater(logical_first_row, 1)
        self.assertLess(last.blockNumber() - first.blockNumber(), 90)
        with patch.object(editor.code_cards, "paint", wraps=editor.code_cards.paint) as cards, \
                patch.object(editor, "_images_between", wraps=editor._images_between) as images:
            editor.set_code_theme(True)
            editor.viewport().repaint()
        self.assertEqual(cards.call_args.args[1], first.previous())
        self.assertEqual(cards.call_args.args[2], last.position() + last.length() - 1)
        self.assertEqual(images.call_args.args, (first.position(), last.position() + last.length()))
        self.assertEqual(editor.code_highlighter._colored_view[:2], (first.position(), last.position()))
        self.assertFalse(editor.document().isUndoAvailable())

    def test_marquee_keeps_offscreen_origin_and_skips_distant_images(self):
        editor = self.editor
        editor.set_markdown("start\n\n" + "paragraph\n\n" * 35 + "middle\n\n" + "tail\n\n" * 60 + "end")
        image = QImage(20, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        for word in ("start", "middle", "end"):
            cursor = editor.document().find(word)
            cursor.clearSelection()
            editor.setTextCursor(cursor)
            editor.insert_image(image)
        self.app.processEvents()
        positions = [item["position"] for item in editor.image_nodes()]
        editor.verticalScrollBar().setValue(0)
        first = editor.image_rect(positions[0])
        editor._marquee_origin = QPoint(1, int(first.top()) - 2)
        editor.setTextCursor(editor.document().find("middle"))
        editor.ensureCursorVisible()
        self.assertGreater(editor.verticalScrollBar().value(), editor._marquee_origin.y())
        middle = editor.image_rect(positions[1])
        editor._marquee_last = QPoint(editor.viewport().width() - 2, int(middle.bottom()) + 2)
        with patch.object(editor, "image_nodes", side_effect=AssertionError("full document scan")), \
                patch.object(editor, "image_rect", wraps=editor.image_rect) as measured:
            editor._update_marquee()
            self.assertEqual([call.args[0] for call in measured.call_args_list], positions[:2])
            self.assertEqual(editor.selected_image_positions(), positions[:2])
            self.assertEqual(editor.select_images([-1, 0, positions[-1], editor.document().characterCount()]), positions[-1:])
        editor._finish_marquee()

    def test_animated_preview_batch_checks_visibility_once_after_layout(self):
        editor = self.editor
        editor.set_markdown("paragraph\n\n" * 120)
        self.app.processEvents()
        renderer = editor.object_renderer
        with patch.object(editor_module, "special_nodes", wraps=editor_module.special_nodes) as scan:
            previews = [renderer._install(("mermaid", str(index), True), {"svg": ANIMATED_SVG}) for index in range(4)]
            scan.assert_not_called()
            self.app.processEvents()
            self.assertEqual(scan.call_count, 1)
            self.assertLess(scan.call_args.kwargs["end"], editor.document().characterCount() // 2)
        self.assertFalse(any(item.renderer.isAnimationEnabled() for item in previews))

    def test_plain_fence_inline_edits_remeasure_only_the_changed_line(self):
        editor = self.editor
        source = "```text\n" + "plain\n" * 160 + "```\n\nAfter"
        editor.set_markdown(source)
        self.app.processEvents()
        controls = editor.code_cards.controls[0]
        # Switch this fence to horizontal scroll mode to verify single-line width remeasure.
        controls.toggle_wrap(scroll=True)
        editor.viewport().repaint()
        editor.setTextCursor(QTextCursor(controls.first.next()))
        with patch.object(controls, "_line_width", wraps=controls._line_width) as widths, \
                patch.object(editor.code_highlighter, "_code_spans", wraps=editor.code_highlighter._code_spans) as lex:
            editor.insertPlainText("x" * 200)
            editor.viewport().repaint()
            self.assertGreater(controls.scroll.maximum(), 0)
            editor.undo()
            editor.viewport().repaint()
            self.assertEqual(controls.scroll.maximum(), 0)
            self.assertEqual(widths.call_count, 2)
            lex.assert_not_called()
        self.assertEqual(editor.markdown(), source)

    def test_fence_language_structure_and_font_changes_refresh_layout(self):
        editor = self.editor
        editor.set_markdown("```text\nprint(1)\nshort\n```\n\nAfter")
        self.app.processEvents()
        controls = editor.code_cards.controls[0]
        controls.toggle_wrap(scroll=True)
        editor.viewport().repaint()
        editor.setTextCursor(QTextCursor(controls.first))
        self.assertTrue(editor.set_code_language("python"))
        editor.viewport().repaint()
        self.assertIn("python", controls.language.text())
        self.assertGreater(len(controls.first.layout().formats()), 1)
        editor.undo()
        editor.viewport().repaint()
        self.assertIn("text", controls.language.text())
        self.assertEqual(len(controls.first.layout().formats()), 1)
        editor.insertPlainText("wide" * 40 + "\n")
        editor.viewport().repaint()
        width = controls.width
        self.assertEqual(controls.last.blockNumber() - controls.first.blockNumber(), 2)
        editor.set_typography(["Arial"], ["Consolas"], 1.5)
        editor.viewport().repaint()
        self.assertGreater(controls.width, width)
        editor.undo()
        editor.viewport().repaint()
        self.assertEqual(controls.last.blockNumber() - controls.first.blockNumber(), 1)
        self.assertEqual(controls.scroll.maximum(), 0)

    def test_python_inline_edit_lexes_only_local_window_and_multiline_still_propagates(self):
        editor = self.editor
        lines = [f"def f_{i}(x): return x + {i}" for i in range(120)]
        source = "```python\n" + "\n".join(lines) + "\n```\n"
        editor.set_markdown(source)
        self.app.processEvents()
        mid = editor.document().findBlockByNumber(60)
        editor.setTextCursor(QTextCursor(mid))
        with patch.object(editing_module, "_lex_lines", wraps=editing_module._lex_lines) as lex, \
                patch.object(editor.code_highlighter, "highlightBlock", wraps=editor.code_highlighter.highlightBlock) as hl:
            editor.insertPlainText("  # note")
            self.app.processEvents()
            self.assertEqual(lex.call_count, 1)
            self.assertLessEqual(len(lex.call_args.args[1]), 3)
            self.assertEqual(hl.call_count, 1)

        def block_colors(block):
            return [r.format.foreground().color().name() for r in block.layout().formats()]

        nxt = editor.document().findBlockByNumber(61)
        before_colors = block_colors(nxt)
        editor.setTextCursor(QTextCursor(mid))
        editor.insertPlainText('"""')
        self.app.processEvents()
        self.assertNotEqual(block_colors(nxt), before_colors)
        editor.undo()
        self.app.processEvents()
        self.assertEqual(block_colors(nxt), before_colors)

    def test_table_grid_paint_skips_offscreen_tables_and_export_restores_collapsed_borders(self):
        editor = self.editor
        many = "\n\n".join(
            "| A | B |\n|---|---|\n" + "| 1 | 2 |\n" * 8
            for _ in range(40)
        )
        editor.set_markdown(many)
        editor.viewport().repaint()
        tables = [f for f in editor.document().rootFrame().childFrames() if isinstance(f, QTextTable)]
        self.assertEqual(len(tables), 40)
        self.assertFalse(tables[0].format().borderCollapse())
        clone, _nodes = editor_module._clone_with_tokens(editor.document())
        try:
            cloned_tables = [f for f in clone.rootFrame().childFrames() if isinstance(f, QTextTable)]
            self.assertTrue(cloned_tables[0].format().borderCollapse())
            self.assertEqual(cloned_tables[0].cellAt(0, 0).format().toTableCellFormat().leftBorder(), 1.0)
        finally:
            clone.deleteLater()
