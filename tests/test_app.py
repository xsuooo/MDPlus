"""Behavioral integration of mode switching, copy saves and window ownership."""

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QMimeData, QPoint
from PySide6.QtGui import QImage, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from mdplus_native.app import DocumentPage, MainWindow, configure_fonts
from mdplus_native.application import NativeMainWindow
from mdplus_native.dialogs import SaveChangesDialog, SaveDecision


class TestRenderer:
    def render(self, kind, source, display=True):
        return {
            "svg": '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="30"><rect width="80" height="30" fill="#337755"/></svg>',
            "width": 80,
            "height": 30,
            "error": None,
        }


ORIGINAL = "# 中文标题\n\n正文 **格式** 与 $x^2$。\n\n```mermaid\nflowchart LR\n A --> B\n```\n"


class AppIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        configure_fonts(cls.app)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.base = Path(self.directory.name)
        self.window = MainWindow(TestRenderer())
        self.page = self.window.add_document(ORIGINAL, self.base, "测试.md", self.base / "original.md")

    def tearDown(self):
        self.window._test_exit = True
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.directory.cleanup()

    def append(self, editor, text):
        cursor = editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        editor.setTextCursor(cursor)

    def test_unchanged_mode_switch_preserves_source_and_rich_undo(self):
        for _ in range(3):
            self.page.set_source_mode(True)
            self.assertEqual(self.page.markdown(), ORIGINAL)
            self.page.set_source_mode(False)
        self.assertFalse(self.page.is_dirty())
        self.assertFalse(self.page.rich.document().isUndoAvailable())
        self.append(self.page.rich, "末尾输入")
        self.page.set_source_mode(True)
        self.page.set_source_mode(False)
        self.page.rich.undo()
        self.assertEqual(self.page.markdown(), ORIGINAL)

    def test_each_read_inside_a_single_edit_block_includes_the_latest_text(self):
        for source_mode in (False, True):
            with self.subTest(source_mode=source_mode):
                self.page.set_source_mode(source_mode)
                editor = self.page.active_editor
                cursor = editor.textCursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                cursor.beginEditBlock()
                try:
                    cursor.insertText("甲")
                    self.assertIn("甲", self.page.markdown())
                    cursor.insertText("乙")
                    self.assertIn("甲乙", self.page.markdown())
                finally:
                    cursor.endEditBlock()
                self.assertIn("甲乙", self.page.markdown())
                editor.undo()
                self.assertEqual(self.page.markdown(), ORIGINAL)

    def test_crlf_mode_roundtrip_and_source_undo_retain_original_bytes(self):
        original = "# Windows 文稿\r\n\r\n中文正文\r\n"
        page = self.window.add_document(original, self.base, "CRLF.md")
        for _ in range(3):
            page.set_source_mode(True)
            self.assertEqual(page.markdown(), original)
            self.assertFalse(page.is_dirty())
            page.set_source_mode(False)
            self.assertEqual(page.markdown(), original)
        self.assertFalse(page.rich.document().isUndoAvailable())
        self.assertFalse(page.source.document().isUndoAvailable())
        page.set_source_mode(True)
        self.append(page.source, "新增")
        page.source.undo()
        self.assertEqual(page.markdown(), original)
        page.set_source_mode(False)
        self.assertFalse(page.is_dirty())
        self.assertFalse(page.rich.document().isUndoAvailable())

    def test_source_edits_paste_and_history_keep_mixed_line_breaks_and_unicode(self):
        original = "🙂\r\nA\u00a0B\nC\rD\u2028E\u2029F"
        editor = self.page.source
        editor.set_markdown(original, reset_history=True)
        self.append(editor, "X")
        self.assertEqual(editor.markdown(), original + "X")
        find = editor.document().find("C")
        editor.setTextCursor(find)
        incoming = QMimeData()
        incoming.setText("替换\n两行\r\n尾")
        editor.insertFromMimeData(incoming)
        expected = original.replace("C", incoming.text()) + "X"
        self.assertEqual(editor.markdown(), expected)
        editor.selectAll()
        self.assertEqual(editor.createMimeDataFromSelection().text(), expected)
        editor.undo()
        self.assertEqual(editor.markdown(), original + "X")
        editor.undo()
        self.assertEqual(editor.markdown(), original)
        editor.redo()
        editor.redo()
        self.assertEqual(editor.markdown(), expected)

    def test_wrapped_source_reading_position_survives_mode_switch_and_session_restore(self):
        source = "\n\n".join(
            f"第{i:03d}段：中文与English wrapped text keep their reading position. " * 5
            for i in range(100)
        ) + "\n"
        page = self.window.add_document(source, self.base, "reading.md")
        self.window.resize(1080, 650)
        self.window.show()
        page.set_source_mode(True)
        self.app.processEvents()
        editor = page.source
        cursor = QTextCursor(editor.document())
        cursor.setPosition(25)
        cursor.setPosition(16, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        editor.verticalScrollBar().setValue(editor.verticalScrollBar().maximum() // 2)
        self.app.processEvents()
        top = editor.cursorForPosition(QPoint(2, 2))
        y_before = editor.cursorRect(top).top()
        place = page.capture_place()
        page.set_source_mode(False)
        self.app.processEvents()
        page.set_source_mode(True)
        self.app.processEvents()
        self.assertLessEqual(abs(editor.cursorRect(top).top() - y_before), 2)
        self.assertEqual((editor.textCursor().anchor(), editor.textCursor().position()), (25, 16))
        self.assertEqual(page.markdown(), source)

        restored = self.window.add_document(source, self.base, "reopened.md")
        self.app.processEvents()
        restored.restore_place(place)
        self.app.processEvents()
        restored_top = QTextCursor(restored.source.document())
        restored_top.setPosition(top.position())
        self.assertTrue(restored.is_source)
        self.assertLessEqual(abs(restored.source.cursorRect(restored_top).top() - y_before), 2)
        self.assertEqual((restored.source.textCursor().anchor(), restored.source.textCursor().position()), (25, 16))
        self.assertEqual(restored.markdown(), source)

    def test_last_source_edit_is_immediately_saved_and_rich_roundtrip_is_undoable(self):
        self.page.set_source_mode(True)
        self.append(self.page.source, "\n最后一次中文输入😀")
        latest = self.page.markdown()
        self.window.write_copy(self.page, self.base / "copy.md")
        self.assertEqual((self.base / "copy.md").read_text(encoding="utf-8"), latest)
        self.page.set_source_mode(False)
        self.assertEqual(self.page.markdown(), latest)
        self.page.rich.undo()
        self.assertEqual(self.page.markdown(), ORIGINAL)
        self.page.rich.redo()
        self.assertEqual(self.page.markdown(), latest)
        self.page.set_source_mode(True)
        self.page.source.undo()
        self.assertEqual(self.page.markdown(), ORIGINAL)

    def test_source_history_keeps_exact_imports_beyond_previous_cache_limit(self):
        sources = [f"# 文稿 {index}\r\n\r\n中文🙂  \r\n\r\n" for index in range(45)]
        page = self.window.add_document(sources[0], self.base, "源码历史.md")
        page.set_source_mode(True)
        for source in sources[1:]:
            page.replace_markdown(source)
        for source in reversed(sources[:-1]):
            page.source.undo()
            self.assertEqual(page.markdown(), source)
        self.assertFalse(page.source.document().isUndoAvailable())
        for source in sources[1:]:
            page.source.redo()
            self.assertEqual(page.markdown(), source)

    def test_source_export_is_frozen_without_changing_live_rich_history(self):
        self.page.set_source_mode(True)
        self.append(self.page.source, "\n导出时的新内容")
        latest = self.page.markdown()
        self.window.export_to(self.page, "html", self.base / "copy.html")
        exported = (self.base / "copy.html").read_text(encoding="utf-8")
        self.assertIn("导出时的新内容", exported)
        self.assertEqual(exported.count('role="img"'), 2)
        self.assertEqual(self.page.markdown(), latest)
        self.assertEqual(self.page.rich.markdown(), ORIGINAL)
        self.assertFalse(self.page.rich.document().isUndoAvailable())

    def test_source_link_activation_after_emoji_uses_the_visible_caret(self):
        source = "🙂" * 12 + "  [下一篇](next.md)  后文"
        page = self.window.add_document(source, self.base, "含表情.md")
        page.set_source_mode(True)
        opened = []
        page.source.link_activated.connect(opened.append)
        cursor = page.source.textCursor()
        cursor.setPosition(len(source[:source.index("next.md")].encode("utf-16-le")) // 2)
        page.source.setTextCursor(cursor)
        self.assertTrue(page.source.activate_link())
        cursor.setPosition(16)  # Inside the emoji prefix, before the link.
        page.source.setTextCursor(cursor)
        self.assertFalse(page.source.activate_link())
        self.assertEqual(opened, ["next.md"])

    def test_copy_save_to_other_directory_embeds_local_image(self):
        image = QImage(12, 8, QImage.Format.Format_RGB32)
        image.fill(0x22AA88)
        image.save(str(self.base / "picture.png"), "PNG")
        source = "正文 ![图片](picture.png)\n\n$x$\n"
        page = self.window.add_document(source, self.base, "图片.md")
        target = self.base / "other"
        target.mkdir()
        self.window.write_copy(page, target / "copy.md")
        text = (target / "copy.md").read_text(encoding="utf-8")
        self.assertIn("data:image/png;base64", text)
        self.assertIn("$x$", text)
        self.assertEqual(page.markdown(), source)
        self.assertFalse(page.rich.document().isUndoAvailable())

    def test_failed_save_keeps_dirty_buffer_and_original_is_never_overwritten(self):
        self.append(self.page.rich, "未保存")
        before = self.page.markdown()
        original = self.base / "original.md"
        original.write_text("磁盘原文", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "副本"):
            self.window.write_copy(self.page, original)
        self.assertEqual(original.read_text(encoding="utf-8"), "磁盘原文")
        with self.assertRaises(OSError):
            self.window.write_copy(self.page, self.base / "missing" / "copy.md")
        self.assertTrue(self.page.is_dirty())
        self.assertEqual(self.page.markdown(), before)

    def test_cancel_close_retains_tab_and_separate_document_history(self):
        second = self.window.add_document("# 第二篇\n", self.base, "第二篇")
        self.append(self.page.rich, "只属于第一篇")
        with patch.object(SaveChangesDialog, "ask", return_value=SaveDecision.CANCEL):
            self.window.close_tab(0)
        self.assertEqual(self.window.tabs.count(), 2)
        self.assertIs(self.window.tabs.widget(0), self.page)
        self.assertNotIn("只属于第一篇", second.markdown())
        self.page.rich.undo()
        self.assertEqual(self.page.markdown(), ORIGINAL)

    def test_outline_ignores_fenced_source_code_and_uses_utf16_positions(self):
        self.page.set_source_mode(True)
        self.page.source.setPlainText("😀\n# 真标题\n\n```python\n# 非标题\n```\n\n## 尾部\n")
        deadline = time.monotonic() + 3
        while self.page.source_outline.loading and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertFalse(self.page.source_outline.loading)
        headings = self.page.headings()
        self.assertEqual([entry[0] for entry in headings], ["真标题", "尾部"])
        cursor = QTextCursor(self.page.source.document())
        cursor.setPosition(headings[0][2])
        self.assertEqual(cursor.block().text(), "# 真标题")

    def test_outline_refresh_reuses_unchanged_blocks_and_keeps_selection_and_scroll_after_edits(self):
        page = self.window.add_document("\n\n".join(f"# 标题 {index}" for index in range(100)), self.base, "目录.md")
        self.window.show()
        self.app.processEvents()
        tree = self.window.outline
        current = tree.topLevelItem(45)
        tree.setCurrentItem(current)
        tree.verticalScrollBar().setValue(39)
        before = tree.verticalScrollBar().value()
        self.assertGreater(before, 0)
        original_position = page.headings()[45][2]
        document = page.rich.document()
        with patch.object(document, "begin", wraps=document.begin) as begin:
            self.window.refresh_outline(page)
            begin.assert_not_called()
            self.assertIs(tree.currentItem(), current)
            page.rich.insertPlainText("新增😀")
            self.window.refresh_outline(page)
            begin.assert_not_called()
        self.app.processEvents()
        self.assertEqual(tree.currentItem().text(0), "标题 45")
        self.assertEqual(tree.verticalScrollBar().value(), before)
        self.window.navigate_heading(tree.currentItem())
        self.assertEqual(page.rich.textCursor().position(), original_position + 4)
        page.rich.undo()
        self.window.refresh_outline(page)
        self.window.navigate_heading(tree.currentItem())
        self.assertEqual(page.rich.textCursor().position(), original_position)

    def test_heading_click_before_debounced_refresh_uses_the_new_position(self):
        page = self.window.add_document("开头\n\n## 章节\n\n正文", self.base, "快速跳转.md")
        item = self.window.outline.topLevelItem(0)
        document = page.rich.document()
        page.rich.insertPlainText("添加内容😀")
        with patch.object(document, "begin", wraps=document.begin) as begin:
            self.window.navigate_heading(item)
            self.assertEqual(page.rich.textCursor().block().text(), "章节")
            self.assertTrue(page.rich.textCursor().atBlockStart())
            self.window.refresh_outline(page)
            begin.assert_not_called()
            self.assertIs(self.window.outline.topLevelItem(0), item)
        tree = self.window.outline
        tree.setCurrentItem(tree.topLevelItem(0))
        page.rich.insertPlainText("新")
        self.window.refresh_outline(page)
        self.assertEqual(tree.currentItem().text(0).strip(), "新章节")

    def test_pending_source_anchor_respects_new_focus_and_selection(self):
        window = NativeMainWindow(TestRenderer(), None)
        window._test_exit = True
        try:
            page = window.add_document("开头\n\n## 章节\n\n正文", self.base, "链接.md")
            window.show()
            self.app.processEvents()
            page.set_source_mode(True)
            page.source.moveCursor(QTextCursor.MoveOperation.Start)
            window.open_link(page, "#章节")
            window.find()
            self.wait_outline(page)
            self.assertIs(self.app.focusWidget(), window.search_panel.query)
            self.assertEqual(page.source.textCursor().position(), 0)
            window.search_panel.dismiss()
            page.source.insertPlainText("再")
            window.open_link(page, "#章节")
            page.source.moveCursor(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            self.wait_outline(page)
            self.assertTrue(page.source.textCursor().hasSelection())
            self.assertTrue(page.source.textCursor().atEnd())
        finally:
            window.close()
            window.deleteLater()

    def test_hidden_sidebar_links_follow_current_page_and_cancel_stale_source_navigation(self):
        window = NativeMainWindow(TestRenderer(), None)
        window._test_exit = True
        try:
            window.add_document("# 目标 章节", self.base, "旧文稿.md")
            window.toggle_sidebar()
            window.toggle_sidebar()
            page = window.add_document("带表情🙂开头\n\n## 目标 章节\n\n正文", self.base, "新文稿.md")
            self.assertTrue(window.sidebar.isHidden())
            window.open_link(page, "#目标-章节")
            self.assertEqual(page.rich.textCursor().block().text(), "目标 章节")
            page.set_source_mode(True)
            page.source.moveCursor(QTextCursor.MoveOperation.Start)
            window.open_link(page, "#目标-章节")
            page.source.insertPlainText("改")
            self.wait_outline(page)
            self.assertEqual(page.source.textCursor().position(), 1)
            self.append(page.source, "!")
            window.open_link(page, "#目标-章节")
            self.wait_outline(page)
            self.assertEqual(page.source.textCursor().block().text(), "## 目标 章节")
            self.assertTrue(window.sidebar.isHidden())
        finally:
            window.close()
            window.deleteLater()

    def wait_outline(self, page):
        deadline = time.monotonic() + 3
        while page.source_outline.loading and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertFalse(page.source_outline.loading)


if __name__ == "__main__":
    unittest.main()
