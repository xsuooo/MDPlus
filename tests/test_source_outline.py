import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from concurrent.futures import CancelledError
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from mdplus_native.source_outline import SourceOutline, parse_source_outline


APP = QApplication.instance() or QApplication([])


def until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        if predicate():
            return
        QTest.qWait(5)
    raise AssertionError("Qt outline condition timed out")


class SourceOutlineTests(unittest.TestCase):
    def test_editor_sampling_waits_for_idle_and_reads_latest_text_on_gui_thread(self):
        editor = QPlainTextEdit()
        outline = SourceOutline(editor)
        threads = []
        original = editor.toPlainText

        def read():
            threads.append(QThread.currentThread())
            return original()

        try:
            with patch.object(editor, "toPlainText", side_effect=read):
                editor.textChanged.connect(lambda: outline.request_editor(editor))
                for character in "# 标题\n\n段落🙂\n\n## 末尾":
                    editor.insertPlainText(character)
                self.assertEqual(threads, [])
                until(lambda: not outline.loading)
                self.assertEqual(threads, [APP.thread()])
                self.assertEqual(outline.headings, parse_source_outline(original()))
                outline.request_editor(editor)
                self.assertFalse(outline.loading)
                self.assertEqual(threads, [APP.thread()])
        finally:
            outline.close()
            editor.deleteLater()

    def test_pending_snapshot_and_navigation_are_dropped_on_cancel_close_or_destruction(self):
        outline = SourceOutline(debounce_ms=0)
        editor = QPlainTextEdit("# old")
        callbacks = []
        with patch.object(editor, "toPlainText", wraps=editor.toPlainText) as read:
            outline.request_editor(editor)
            outline.when_ready(lambda: callbacks.append("cancelled"))
            outline.cancel()
            APP.processEvents()
            read.assert_not_called()
            outline.request_editor(editor)
            outline.when_ready(lambda: callbacks.append("deleted"))
            editor.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            until(lambda: not outline.loading)
            read.assert_not_called()
        replacement = QPlainTextEdit("# new")
        try:
            with patch.object(replacement, "toPlainText", wraps=replacement.toPlainText) as read:
                outline.request_editor(replacement)
                outline.when_ready(lambda: callbacks.append("closed"))
                outline.close()
                APP.processEvents()
                read.assert_not_called()
            self.assertEqual(callbacks, [])
        finally:
            replacement.deleteLater()

    def test_markdown_grammar_handles_setext_containers_and_excludes_code_math_html(self):
        source = (
            "😀 前言\n\n"
            "标题 **粗体** &amp; `code`\n=======================\n\n"
            "> ## 引用 [链接](https://example.test)\n>\n> 子标题\n> ------\n\n"
            "- ### 列表标题\n\n"
            "```markdown\n# 围栏伪标题\n```\n\n"
            "    # 缩进代码伪标题\n\n"
            "$$\n# 公式伪标题\n$$\n\n"
            "<div>\n# HTML 伪标题\n</div>\n\n"
            "## 结尾 $a+b$ ![图片](a.png)\n"
        )
        headings = parse_source_outline(source)
        self.assertEqual([(label, level) for label, level, _position in headings], [
            ("标题 粗体 & code", 1), ("引用 链接", 2), ("子标题", 2),
            ("列表标题", 3), ("结尾 a+b 图片", 2),
        ])
        for heading, prefix in zip(headings, ["标题 **", "> ##", "> 子标题", "- ###", "## 结尾"]):
            expected = len(source[:source.index(prefix)].encode("utf-16-le")) // 2
            self.assertEqual(heading[2], expected)

    def test_utf16_offsets_are_real_source_editor_blocks_including_crlf_and_emoji(self):
        editor = QPlainTextEdit()
        try:
            editor.setPlainText("😀正文\r\n\r\n# 一\r\n\r\n> ## 二\r\n")
            source = editor.toPlainText()
            for label, _level, position in parse_source_outline(source):
                block = editor.document().findBlock(position)
                self.assertEqual(block.position(), position)
                self.assertIn(label, block.text())
            self.assertEqual(parse_source_outline("😀\r\n\r# 标题")[0][2], 5)
            # CommonMark does not treat an embedded U+2028 as a source line.
            self.assertEqual(parse_source_outline("正文\u2028# 不是标题\n\n## 真标题"), [("真标题", 2, 11)])
        finally:
            editor.deleteLater()

    def test_background_parse_keeps_event_loop_live_and_delivers_on_gui_thread(self):
        release, entered = threading.Event(), threading.Event()
        worker_threads, callback_threads = [], []
        def parse(source, cancelled):
            worker_threads.append(QThread.currentThread())
            entered.set()
            release.wait(3)
            return parse_source_outline(source, cancelled)
        outline = SourceOutline(debounce_ms=0, parse=parse)
        outline.updated.connect(lambda: callback_threads.append(QThread.currentThread()))
        timer_fired = []
        try:
            outline.request("# 异步")
            until(entered.is_set)
            QTimer.singleShot(0, lambda: timer_fired.append(True))
            until(lambda: bool(timer_fired))
            self.assertTrue(outline.loading)
            self.assertNotEqual(worker_threads[0], APP.thread())
            release.set()
            until(lambda: not outline.loading)
            self.assertEqual(outline.headings, [("异步", 1, 0)])
            self.assertTrue(all(thread == APP.thread() for thread in callback_threads))
        finally:
            release.set()
            outline.close()

    def test_new_request_discards_delayed_result_and_coalesces_pending_work(self):
        release, entered = threading.Event(), threading.Event()
        calls = []
        def parse(source, _cancelled):
            calls.append(source)
            if source == "# old":
                entered.set()
                release.wait(3)
            return parse_source_outline(source)
        outline = SourceOutline(debounce_ms=0, parse=parse)
        seen = []
        outline.updated.connect(lambda: seen.extend(outline.headings))
        try:
            outline.request("# old")
            until(entered.is_set)
            outline.request("# skipped")
            outline.request("😀\n\nnew\n===")
            self.assertEqual(outline.headings, [])
            release.set()
            until(lambda: not outline.loading)
            self.assertEqual(calls, ["# old", "😀\n\nnew\n==="])
            self.assertEqual(outline.headings, [("new", 1, 4)])
            self.assertNotIn(("old", 1, 0), seen)
            outline.request("😀\n\nnew\n===")
            APP.processEvents()
            self.assertEqual(len(calls), 2)
        finally:
            release.set()
            outline.close()

    def test_cancel_and_parent_destruction_cancel_work_without_late_update(self):
        entered, returned = threading.Event(), threading.Event()
        def parse(source, cancelled):
            entered.set()
            cancelled.wait(3)
            returned.set()
            return [(source, 1, 0)]
        parent = QObject()
        outline = SourceOutline(parent, debounce_ms=0, parse=parse)
        updates = []
        outline.updated.connect(lambda: updates.append(True))
        outline.cancel()
        self.assertEqual(updates, [])
        outline.request("first")
        until(entered.is_set)
        outline.cancel()
        until(returned.is_set)
        APP.processEvents()
        self.assertEqual(outline.headings, [])
        self.assertFalse(outline.loading)
        entered.clear()
        returned.clear()
        outline.request("second")
        until(entered.is_set)
        count = len(updates)
        lifetime = outline._lifetime
        parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        until(returned.is_set)
        APP.processEvents()
        self.assertTrue(lifetime.closed)
        self.assertEqual(len(updates), count)

    def test_parse_failure_is_reported_and_same_source_can_retry(self):
        calls = []
        def parse(source, cancelled):
            calls.append(source)
            if len(calls) == 1:
                raise ValueError("目录解析失败")
            return parse_source_outline(source, cancelled)
        outline = SourceOutline(debounce_ms=0, parse=parse)
        try:
            outline.request("# 重试")
            until(lambda: not outline.loading)
            self.assertEqual(outline.error, "目录解析失败")
            self.assertEqual(outline.headings, [])
            outline.request("# 重试")
            until(lambda: not outline.loading)
            self.assertIsNone(outline.error)
            self.assertEqual(outline.headings, [("重试", 1, 0)])
            cancelled = threading.Event()
            cancelled.set()
            with self.assertRaises(CancelledError):
                parse_source_outline("# 已取消", cancelled)
        finally:
            outline.close()


if __name__ == "__main__":
    unittest.main()
