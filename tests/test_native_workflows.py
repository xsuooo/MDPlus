"""Safety regressions across the native window, real Rust core and live Qt input."""

import base64
from concurrent.futures import Future
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote_from_bytes

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QInputMethodEvent, QTextCursor, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QListWidget, QPushButton

from mdplus_native import images as native_images
from mdplus_native.app import demo_document, document_render_status
from mdplus_native.application import NativeMainWindow
from mdplus_native.backend import NativeBackend, NativeBackendError
from mdplus_native.dialogs import SaveChangesDialog, SaveDecision
from mdplus_native.editor import PreparedBody, document_markdown
from mdplus_native.images import ImageLibrary, image_urls
from mdplus_native.media import EncodedImage, png_bytes
from mdplus_native.positions import compute_stats, resolve_anchor, text_anchor, units
from mdplus_native.workflows import SettingsStore, await_operation, path_key


class Renderer:
    def render(self, kind, source, display=True):
        return {"svg": '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20"/></svg>',
                "width": 20, "height": 20, "error": None}

    def render_many(self, requests):
        return [self.render(*request) for request in requests]


class NativeWorkflowTests(unittest.TestCase):
    def test_restore_active_tab_first_and_open_sibling_tables_with_large_images_on_demand(self):
        image = QImage(1320, 1627, QImage.Format.Format_RGB32)
        image.fill(QColor("#226699"))
        image.setPixelColor(1319, 1626, QColor("red"))
        url = "data:image/png;base64," + base64.b64encode(png_bytes(image)).decode("ascii")
        table = f"| 左 | 右 |\r\n| --- | --- |\r\n| ![左]({url}) | ![右]({url}) |\r\n"
        source = "前文\r\n\r\n" + table + "\r\n## 第二组\r\n\r\n" + table + "\r\n末尾"
        paths = [self.base / name for name in ("未访问.md", "活动.md", "图表.md")]
        for path, content in zip(paths, ("first", "active", source)):
            path.write_bytes(content.encode("utf-8"))
        self.controller.settings.update({"document-session": {
            "version": 1, "activePath": str(paths[1]),
            "documents": [{"path": str(path)} for path in paths],
        }})
        ready = Future()
        self.window.ready.connect(lambda: ready.set_result(True))
        self.window.show()
        # Calling Qt's frameAt during intrinsicSize can hang the test process
        # inside Qt. Detect that regression without entering the native lookup.
        with patch.object(QTextDocument, "frameAt", return_value=None) as hit_test:
            self.window.startup()
            await_operation(ready)
            first, active, pictures = self.window.pages()
            self.assertEqual([p.title for p in self.window.pages()], [p.name for p in paths])
            self.assertIs(self.window.page(), active)
            self.assertIsNotNone(first.deferred_body)
            self.assertIsNotNone(pictures.deferred_body)
            self.assertFalse(pictures.capture_place()["sourceMode"])
            self.assertEqual(pictures.markdown(), source)
            stored = next(iter(pictures.rich._known_image_resources.values()))
            self.assertIsInstance(stored, EncodedImage)
            self.assertTrue(stored.preview.isNull())
            # An export before visiting the tab can still read the original.
            snapshot = pictures.export_snapshot()
            original = snapshot._image_resource(snapshot.image_nodes()[0]["url"])
            self.assertEqual(original.size(), image.size())
            self.assertEqual(original.pixelColor(1319, 1626), QColor("red"))
            snapshot.deleteLater()
            self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(first)))
            self.window.tabs.setCurrentWidget(pictures)
            self.assertIs(await_operation(pictures._opening_future), pictures)
            self.app.processEvents()
            rich = pictures.rich
            self.assertFalse(pictures.is_source)
            nodes = rich.image_nodes()
            self.assertEqual(len(nodes), 4)
            for left, right in (nodes[:2], nodes[2:]):
                self.assertLess(rich.image_rect(left["position"]).right(), rich.image_rect(right["position"]).left())
            rich.viewport().repaint()
            self.assertFalse(stored.preview.isNull())
            self.assertLess(stored.preview.width(), image.width())
            rich.moveCursor(QTextCursor.MoveOperation.End)
            rich.insertPlainText("新")
            self.assertTrue(pictures.is_dirty())
            rich.undo()
            self.assertEqual(pictures.markdown(), source)
            self.assertEqual(paths[2].read_bytes(), source.encode("utf-8"))
            self.window.tabs.setCurrentWidget(active)
            self.assertTrue(stored.preview.isNull())
            hit_test.assert_not_called()

    def opening_file(self):
        path = self.base / "长文.md"
        (self.base / "assets").mkdir()
        self.image("assets/示例.png", "green")
        content = ("## 标题\r\n\r\n" + "| 名称 | 中文 |\r\n| --- | --- |\r\n| A | B |\r\n\r\n" * 70
                   + "![图][p]\r\n\r\n[p]: ./assets/示例.png\r\n\r\n末尾🙂\r\n")
        path.write_bytes(content.encode())
        return path, content

    def test_edit_save_export_and_undo_during_body_preparation(self):
        path, source = self.opening_file()
        gate = threading.Event()
        build = PreparedBody.build
        def delayed(*args):
            self.assertTrue(gate.wait(10))
            return build(*args)
        with patch.object(PreparedBody, "build", side_effect=delayed):
            operation = self.window.open_document(path)
            self.controller.tasks.flush()
            page = self.window.page()
            try:
                self.assertTrue(page.is_source)
                self.assertFalse(operation.done())
                self.assertEqual(page.markdown(), source)
                snapshot = page.export_snapshot()
                self.assertEqual(snapshot.markdown(), source)
                self.assertEqual(len(snapshot.image_resources()), 1)
                snapshot.deleteLater()
                self.append(page, "已编辑")
                expected = page.markdown()
                self.assertTrue(self.save(page))
                self.assertEqual(path.read_bytes().decode(), expected)
            finally:
                gate.set()
            self.assertIs(await_operation(operation), page)
        self.assertTrue(page.is_source)
        self.assertEqual(page.markdown(), expected)
        page.source.undo()
        self.assertEqual(page.markdown(), source)
        page.set_source_mode(False)
        self.assertEqual(page.markdown(), source)
        self.assertEqual(len(page.rich.image_resources()), 1)
        self.assertFalse(page.rich.document().isUndoAvailable())

    def test_close_and_reopen_during_layout_ignores_stale_result_and_keeps_ime(self):
        path, source = self.opening_file()
        gate = threading.Event()
        build = PreparedBody.build
        def delayed(*args):
            self.assertTrue(gate.wait(10))
            return build(*args)
        with patch.object(PreparedBody, "build", side_effect=delayed):
            old = self.window.open_document(path)
            self.controller.tasks.flush()
            try:
                self.assertTrue(self.window.close_tab(self.window.tabs.currentIndex()))
                current = self.window.open_document(path)
                self.controller.tasks.flush()
                page = self.window.page()
                QApplication.sendEvent(page.source, QInputMethodEvent("zhong", []))
                self.assertTrue(page.source.property("mdplus_composing"))
                background = self.window.new_document()
            finally:
                gate.set()
            self.assertIsNone(await_operation(old))
            self.assertIs(await_operation(current), page)
            self.assertIs(self.window.page(), background)
            self.assertTrue(page.is_source)
            self.assertEqual(page.markdown(), source)

    def test_typing_defers_snapshot_and_undo_to_saved_bytes_skips_automatic_write(self):
        page = self.open("a\r\n\r\n文稿\r\n")
        self.controller.autosave_enabled = True
        with patch.object(page, "markdown", wraps=page.markdown) as snapshot:
            page.rich.insertPlainText("x")
            snapshot.assert_not_called()
        self.assertTrue(self.controller.needs_protection(page))
        first = page.markdown()
        with patch.object(page.rich, "markdown", wraps=page.rich.markdown) as read:
            self.assertEqual(page.markdown(), first)
            read.assert_not_called()
        page.rich.undo()
        self.assertFalse(await_operation(self.controller.save(page, manual=False)))
        self.assertIsNone(self.controller.protect(page))
        self.assertEqual(self.controller.runtime(page).recovery_state, "idle")
        self.assertEqual(page.path.read_bytes(), "a\r\n\r\n文稿\r\n".encode())

    def test_edit_save_as_and_undo_keep_live_markdown_stats_and_image_urls(self):
        self.image("photo.png", "red")
        paragraphs = "\r\n\r\n".join(f"第{number}段 **中文** content" for number in range(160))
        source = (paragraphs + "\r\n\r\n![示例](photo.png)\r\n\r\n"
                  "| 图片 | 值 |\r\n| --- | ---: |\r\n| ![相同](photo.png) | 文字 |\r\n\r\n## 末尾\r\n")
        page = self.open(source)
        editor = page.rich
        document = editor.document()
        self.assertEqual(page.markdown(), source)
        self.assertEqual(page.headings()[0][0], "末尾")

        def check_snapshot():
            expected = document_markdown(document)
            self.window.refresh()
            self.assertEqual(page.markdown(), expected)
            self.assertEqual(self.window._tab_summary(page)[1], compute_stats(expected))
            self.assertEqual(page.headings(), [("末尾", 2, document.lastBlock().position())])
            return expected

        cursor = QTextCursor(document.findBlockByNumber(70))
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        editor.setTextCursor(cursor)
        editor.insertPlainText("新增😀")
        editor.insertPlainText("二")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        editor.insertPlainText("新行")
        self.assertIn("新增😀二\n\n新行", check_snapshot())
        target = self.base / "子目录" / "新文稿.md"
        target.parent.mkdir()
        self.assertTrue(self.save(page, save_as=True, target=str(target)))
        saved = check_snapshot()
        self.assertEqual(saved.count("./assets/photo.png"), 2)
        self.assertEqual(target.read_bytes(), saved.encode("utf-8"))
        self.assertFalse(page.is_dirty())
        editor.undo()
        self.assertNotIn("新行", check_snapshot())
        self.assertTrue(page.is_dirty())
        editor.redo()
        self.assertEqual(check_snapshot(), saved)
        self.assertFalse(page.is_dirty())
        self.assertEqual((self.base / "文稿.md").read_bytes(), source.encode("utf-8"))

    def test_ime_commit_and_save_preserve_existing_bold_or_its_explicit_removal(self):
        original = "本次输入：\n\n## 验收文稿\n\n保留 **粗体**、`code` 和数字 42。\n\n- 尾项\n"

        def assert_bold(editor, expected):
            word = editor.document().find("粗体")
            self.assertEqual(word.selectedText(), "粗体")
            for pos in range(word.selectionStart() + 1, word.selectionEnd() + 1):
                word.setPosition(pos)
                self.assertEqual(word.charFormat().fontWeight() >= QFont.Weight.Bold, expected)

        for remove_bold in (False, True):
            with self.subTest(remove_bold=remove_bold):
                page = self.open(original, "取消粗体.md" if remove_bold else "保留粗体.md")
                path = page.path
                assert_bold(page.rich, True)
                if remove_bold:
                    page.rich.setTextCursor(page.rich.document().find("粗体"))
                    page.rich.toggle_mark("bold")
                    edited = original.replace("**粗体**", "粗体")
                else:
                    self.append(page, "7")
                    edited = original.replace("尾项", "尾项7")
                self.assertTrue(page.is_dirty())
                caret = page.rich.document().find("本次输入：")
                caret.clearSelection()
                page.rich.setTextCursor(caret)
                QApplication.sendEvent(page.rich, QInputMethodEvent("ni'hao", []))
                assert_bold(page.rich, not remove_bold)
                self.assertEqual(page.markdown(), edited)
                self.assertEqual(path.read_bytes(), original.encode())

                commit = QInputMethodEvent()
                commit.setCommitString("你好")
                QApplication.sendEvent(page.rich, commit)
                expected = edited.replace("本次输入：", "本次输入：你好")
                assert_bold(page.rich, not remove_bold)
                self.assertEqual(page.markdown(), expected)
                self.assertTrue(self.save(page))
                self.assertEqual(path.read_bytes(), expected.encode())
                self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(page)))
                reopened = await_operation(self.window.open_document(path))
                assert_bold(reopened.rich, not remove_bold)
                self.assertEqual(reopened.markdown(), expected)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.backend = NativeBackend(self.base / "profile")
        self.window = NativeMainWindow(Renderer(), self.backend)
        self.controller = self.window.controller
        self.controller.external_timer.stop()
        self.controller.autosave_enabled = False
        self.window.confirm = lambda *_: True
        self.controller.confirm = lambda *_: True
        self.notices = []
        self.controller.notice.connect(lambda title, message: self.notices.append((title, message)))

    def tearDown(self):
        self.window._test_exit = True
        self.window.close()
        self.window.deleteLater()
        self.backend.close()
        self.app.processEvents()
        self.temp.cleanup()

    def open(self, text="原文\n", name="文稿.md"):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        page = await_operation(self.window.open_document(path))
        self.assertIsNotNone(page)
        self.controller.tasks.flush()
        return page

    def append(self, page, text):
        cursor = page.active_editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        page.active_editor.setTextCursor(cursor)

    def save(self, page, **args):
        result = await_operation(self.controller.save(page, **args))
        self.controller.tasks.flush()
        return result

    def image(self, name, color):
        image = QImage(18, 14, QImage.Format.Format_ARGB32)
        image.fill(QColor(color))
        path = self.base / name
        self.assertTrue(image.save(str(path)))
        return path

    def recovery(self, identity="recovery-1", source="未保存的中文🙂", image=False):
        library = ImageLibrary(self.backend, identity)
        try:
            if image:
                data = self.image("recovery.png", "red").read_bytes()
                asset = library.ingest({
                    "mime": "image/png", "dataBase64": base64.b64encode(data).decode("ascii"),
                })
                source += f"\n\n![恢复图片]({asset.token})\n"
            self.assertTrue(library.protect(source, None, "恢复文稿.md"))
        finally:
            library.close()
        return source

    def test_demo_initial_load_keeps_unsaved_identity_and_exports_relative_image(self):
        with patch("mdplus_native.app.AUDIT_ROOT", self.base):
            source, origin = demo_document()
        await_operation(self.window.load_initial(
            source, origin.parent, "原生编辑演示", None, resource_origin=origin,
        ))
        page = self.window.page()
        self.assertIsNone(page.path)
        self.assertEqual(page.resource_path, origin)
        self.assertTrue(self.controller.needs_protection(page))
        self.assertEqual(page.markdown(), source)
        status = document_render_status(page)
        self.assertEqual(status["render_errors"], [])
        self.assertEqual(status["image_nodes"], 1)
        self.assertEqual(status["loaded_image_nodes"], 1)
        for source_mode in (True, False):
            page.set_source_mode(source_mode)
            await_operation(self.controller.prepare_images(page))
            self.assertEqual(page.markdown(), source)
            for kind in ("html", "pdf"):
                output = self.base / f"demo-{source_mode}.{kind}"
                self.window.export_to(page, kind, output)
                self.assertGreater(output.stat().st_size, 1000)
                if kind == "html":
                    self.assertIn("data:image/png;base64,", output.read_text(encoding="utf-8"))
        self.assertIsNone(page.path)
        self.assertEqual(origin.read_bytes(), source.encode("utf-8"))

    def test_new_example_first_save_migrates_images_without_overwriting_template(self):
        with patch("mdplus_native.app.AUDIT_ROOT", self.base):
            page = self.window.new_example()
        self.controller.tasks.flush()
        origin, original = page.resource_origin, page.markdown()
        expected = (origin.parent / "native-note.png").read_bytes()
        self.assertIsNone(page.path)
        self.assertTrue(page.is_dirty())
        self.assertEqual(document_render_status(page)["loaded_image_nodes"], 1)
        page.set_source_mode(True)
        self.append(page, "\n保存前继续输入")
        target = self.base / "saved" / "中文示例.md"
        target.parent.mkdir()
        self.assertTrue(self.save(page, target=str(target)))
        self.assertEqual(path_key(page.path), path_key(target))
        self.assertEqual(path_key(page.resource_path), path_key(target))
        self.assertIsNone(page.resource_origin)
        self.assertFalse(page.is_dirty())
        saved = target.read_text(encoding="utf-8")
        self.assertIn("保存前继续输入", saved)
        self.assertEqual((target.parent / image_urls(saved)[0]).read_bytes(), expected)
        self.assertEqual(origin.read_bytes(), original.encode("utf-8"))
        page.set_source_mode(False)
        await_operation(self.controller.prepare_images(page))
        self.assertEqual(document_render_status(page)["loaded_image_nodes"], 1)
        self.assertEqual(document_render_status(page)["render_errors"], [])

    def test_delayed_image_loading_reflows_without_editing_content_or_undo(self):
        source = "| 标题 | 内容 |\n| --- | --- |\n| 保留 | 表格 |\n\n## 本地图片\n\n![图片](later.png)\n\n图片后的正文\n"
        origin = self.base / "layout.md"
        origin.write_text(source, encoding="utf-8")
        image = QImage(600, 118, QImage.Format.Format_RGB32)
        image.fill(QColor("green"))
        self.assertTrue(image.save(str(self.base / "later.png")))
        page = self.window.add_document(source, self.base, origin.name, origin)
        self.window.show()
        self.app.processEvents()
        document = page.rich.document()
        layout = document.documentLayout()
        block = document.findBlock(page.rich.image_nodes()[0]["position"])
        before = layout.blockBoundingRect(block).height()
        version = self.controller.runtime(page).content_version
        await_operation(self.controller.prepare_images(page))
        rect = layout.blockBoundingRect(block)
        self.assertGreater(rect.height(), before)
        self.assertGreaterEqual(rect.height(), image.height())
        self.assertGreaterEqual(rect.top(), layout.blockBoundingRect(block.previous()).bottom())
        self.assertGreaterEqual(layout.blockBoundingRect(block.next()).top(), rect.bottom())
        self.assertEqual(self.controller.runtime(page).content_version, version)
        self.assertEqual(page.markdown(), source)
        self.assertFalse(page.is_dirty())
        self.assertFalse(document.isUndoAvailable())

    def test_unsaved_example_recovery_is_self_contained_after_origin_is_removed(self):
        with patch("mdplus_native.app.AUDIT_ROOT", self.base):
            page = self.window.new_example()
        self.controller.tasks.flush()
        origin, identity = page.resource_origin, page.identity
        expected = (origin.parent / "native-note.png").read_bytes()
        self.assertTrue(await_operation(self.controller.protect(page)))
        restored = self.backend.call("read_recovery_snapshot", id=identity)
        self.assertIsNone(restored["snapshot"]["originalPath"])
        self.assertEqual(len(restored["images"]), 1)
        self.assertEqual(base64.b64decode(restored["images"][0]["dataBase64"]), expected)
        self.controller.detach(page, discard_recovery=False)
        self.window.tabs.removeTab(self.window.tabs.indexOf(page))
        page.deleteLater()
        self.controller.tasks.flush()
        origin.unlink()
        (origin.parent / "native-note.png").unlink()
        recovered = await_operation(self.window.restore_recovery(identity))
        self.assertIsNone(recovered.path)
        self.assertIsNone(recovered.resource_origin)
        self.assertEqual(document_render_status(recovered)["render_errors"], [])
        self.assertEqual(document_render_status(recovered)["loaded_image_nodes"], 1)
        target = self.base / "恢复的示例.md"
        self.assertTrue(self.save(recovered, target=str(target)))
        url = image_urls(target.read_text(encoding="utf-8"))[0]
        self.assertEqual((target.parent / url).read_bytes(), expected)

    def test_readiness_reports_missing_image_without_relaxing_document_safety(self):
        self.image("present.png", "red")
        source = "![尚未加载](present.png)\n\n$$x^2$$\n"
        page = self.window.add_document(source, self.base, "不存在的来源.md")
        await_operation(self.controller.prepare_images(page))
        status = document_render_status(page)
        self.assertEqual(status["image_nodes"], 1)
        self.assertEqual(status["loaded_image_nodes"], 0)
        self.assertEqual([error["kind"] for error in status["render_errors"]], ["image"])
        self.assertEqual(page.markdown(), source)
        self.assertTrue(any("existing regular document" in message for _, message in self.notices))
        output = self.base / "kept.html"
        output.write_text("保留旧导出", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "图片不可用"):
            self.window.export_to(page, "html", output)
        self.assertEqual(output.read_text(encoding="utf-8"), "保留旧导出")

    def test_recovery_requests_share_work_and_never_overwrite_later_input(self):
        source = self.recovery()
        original = self.backend.call
        reads = []
        def call(command, **params):
            if command == "read_recovery_snapshot":
                reads.append(params["id"])
            return original(command, **params)
        with patch.object(self.backend, "call", side_effect=call):
            first = self.window.restore_recovery("recovery-1")
            second = self.window.restore_recovery("recovery-1")
            self.assertIs(first, second)
            page = await_operation(first)
            self.assertEqual(page.markdown(), source)
            self.assertEqual(self.window.tabs.count(), 1)
            self.append(page, "恢复后继续输入")
            self.assertIs(await_operation(self.window.restore_recovery("recovery-1")), page)
        self.assertEqual(reads, ["recovery-1"])
        self.assertIn("恢复后继续输入", page.markdown())
        self.assertTrue(self.controller.needs_protection(page))

    def test_recovery_dialog_can_close_and_reopen_without_duplicate_tab(self):
        source = self.recovery()
        dialogs = []
        def interact(dialog):
            dialogs.append(dialog)
            listing = dialog.findChild(QListWidget)
            if listing.count():
                listing.setCurrentRow(0)
                restore = next(button for button in dialog.findChildren(QPushButton) if button.text() == "恢复为新文稿")
                restore.click()
                restore.click()
                self.assertFalse(restore.isEnabled())
            dialog.reject()
            return QDialog.DialogCode.Rejected
        with patch("mdplus_native.application.QDialog.exec", new=interact):
            self.window.show_recovery()
            self.window.show_recovery()
        self.controller.tasks.flush()
        self.assertEqual(len(dialogs), 2)
        self.assertEqual(self.window.tabs.count(), 1)
        self.assertEqual(self.window.page().markdown(), source)

    def test_failed_recovery_is_retained_and_can_be_retried(self):
        source = self.recovery()
        original = self.backend.call
        def call(command, **params):
            if command == "read_recovery_snapshot":
                raise OSError("模拟读取暂时失败")
            return original(command, **params)
        with patch.object(self.backend, "call", side_effect=call):
            self.assertIsNone(await_operation(self.window.restore_recovery("recovery-1")))
        self.assertEqual(self.window.tabs.count(), 0)
        self.assertEqual(self.window.pending_recoveries, {})
        self.assertEqual(self.backend.call("read_recovery_snapshot", id="recovery-1")["snapshot"]["markdown"], source)
        page = await_operation(self.window.restore_recovery("recovery-1"))
        self.assertEqual(page.markdown(), source)

    def test_restored_image_stays_tokenized_and_persists_to_new_document(self):
        self.recovery(image=True)
        expected = (self.base / "recovery.png").read_bytes()
        (self.base / "recovery.png").unlink()
        page = await_operation(self.window.restore_recovery("recovery-1"))
        self.assertEqual(page.rich.image_resources()[0]["image"].pixelColor(0, 0), QColor("red"))
        token = page.rich.image_nodes()[0]["url"]
        self.assertTrue(token.startswith("mdplus-image:"))
        target = self.base / "恢复后保存.md"
        self.assertTrue(self.save(page, target=str(target)))
        self.assertEqual(page.rich.image_nodes()[0]["url"], token)
        url = image_urls(target.read_text(encoding="utf-8"))[0]
        self.assertFalse(url.startswith(("data:", "mdplus-image:")))
        self.assertEqual((self.base / url).read_bytes(), expected)

    def test_startup_merges_early_preferences_and_recent_choices_with_loaded_values(self):
        opened = self.base / "新打开.md"
        opened.write_text("启动文稿", encoding="utf-8")
        kept, removed = str(self.base / "保留.md"), str(self.base / "移除.md")
        self.backend.call("save_settings", expectedRevision=None, values={
            "native-preferences": {"theme": "dark", "zoom": 110, "autosave": False},
            "recent-files": [{"path": removed}, {"path": kept}],
            "session-restore-enabled": False,
        })
        entered, release = threading.Event(), threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "load_settings":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("early preference action was not processed")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        def choose():
            if entered.is_set():
                timer.stop()
                self.window.set_zoom(140)
                self.window.remove_recent(removed)
                release.set()
        timer.timeout.connect(choose)
        timer.start()
        try:
            with patch.object(self.backend, "call", side_effect=call):
                self.window.startup([str(opened)])
                self.controller.tasks.flush()
        finally:
            timer.stop()
            release.set()
        self.assertTrue(self.window._startup_complete)
        self.assertEqual(self.window.preferences["theme"], "dark")
        self.assertEqual(self.window.preferences["zoom"], 140)
        self.assertFalse(self.controller.autosave_enabled)
        self.assertEqual([path_key(item["path"]) for item in self.window.recent_files], [path_key(opened), path_key(kept)])
        values = self.backend.call("load_settings")["values"]
        self.assertEqual(values["native-preferences"]["theme"], "dark")
        self.assertEqual(values["native-preferences"]["zoom"], 140)
        self.assertFalse(values["native-preferences"]["autosave"])
        self.assertEqual([path_key(item["path"]) for item in values["recent-files"]], [path_key(opened), path_key(kept)])

    def test_startup_font_failure_still_restores_session_and_reports_notice(self):
        source = "# 恢复正文\n\n保留中文与 **原格式**。\n"
        path = self.base / "字体损坏时仍恢复.md"
        path.write_bytes(source.encode("utf-8"))
        self.backend.call("save_settings", expectedRevision=None, values={
            "native-preferences": {"body_font": "wenkai", "autosave": False},
            "session-restore-enabled": True,
            "document-session": {
                "version": 1,
                "documents": [{"path": str(path), "title": path.name}],
                "activePath": str(path),
            },
        })
        ready = []
        self.window.ready.connect(lambda: ready.append(True))
        self.window.show()
        with patch("mdplus_native.preferences.ensure_selected_fonts", side_effect=RuntimeError("模拟字体文件损坏")):
            self.window.startup()
            self.controller.tasks.flush()
        self.app.processEvents()
        self.assertTrue(self.window._startup_complete)
        self.assertEqual(ready, [True])
        self.assertEqual(self.window.tabs.count(), 1)
        page = self.window.page()
        self.assertEqual(path_key(page.path), path_key(path))
        self.assertEqual(page.markdown(), source)
        self.assertFalse(page.is_dirty())
        self.assertEqual(path.read_bytes(), source.encode("utf-8"))
        self.assertTrue(self.window.notice_label.isVisible())
        self.assertIn("字体未载入", self.window.notice_label.text())
        self.assertIn("模拟字体文件损坏", self.window.notice_label.text())
        self.assertEqual(self.window.preferences["body_font"], "wenkai")

    def test_preference_font_failure_preserves_settings_text_and_undo(self):
        page = self.open("# 文稿\n\n尚未保存的编辑")
        original = page.markdown()
        self.append(page, "，继续输入")
        edited = page.markdown()
        previous = json.loads(json.dumps(self.window.preferences))
        previous_font = page.rich.font()
        previous_overrides = dict(self.window._preference_overrides)
        self.window.show()

        def choose(dialog):
            dialog.fields["body_font"].setCurrentIndex(dialog.fields["body_font"].findData("wenkai"))
            dialog.fields["code_font"].setCurrentIndex(dialog.fields["code_font"].findData("fira-wenkai"))
            dialog.zoom.setValue(140)
            return QDialog.DialogCode.Accepted

        with patch("mdplus_native.application.PreferencesDialog.exec", new=choose), \
             patch("mdplus_native.preferences.ensure_selected_fonts", side_effect=RuntimeError("模拟首次字体注册失败")), \
             patch.object(self.window, "persist_settings") as persist:
            self.window.show_preferences()
            persist.assert_not_called()
        self.app.processEvents()
        self.assertEqual(self.window.preferences, previous)
        self.assertEqual(self.window._preference_overrides, previous_overrides)
        self.assertEqual(page.rich.font(), previous_font)
        self.assertEqual(page.markdown(), edited)
        self.assertTrue(page.is_dirty())
        self.assertTrue(self.window.notice_label.isVisible())
        self.assertIn("设置未应用", self.window.notice_label.text())
        self.assertIn("模拟首次字体注册失败", self.window.notice_label.text())
        page.rich.undo()
        self.assertEqual(page.markdown(), original)
        self.assertEqual(page.path.read_text(encoding="utf-8"), original)

    def test_open_font_failure_keeps_document_saveable_and_next_open_working(self):
        self.window.show()
        with patch("mdplus_native.preferences.ensure_selected_fonts", side_effect=RuntimeError("模拟字体不可用")):
            page = self.open("第一篇原文\n", "首篇.md")
        self.app.processEvents()
        self.assertIn(id(page), self.controller.runtimes)
        self.assertTrue(self.window.notice_label.isVisible())
        self.assertIn("模拟字体不可用", self.window.notice_label.text())
        self.assertEqual(page.markdown(), "第一篇原文\n")
        page.set_source_mode(True)
        self.append(page, "字体失败后仍能编辑保存")
        edited = page.markdown()
        self.assertTrue(self.save(page))
        self.assertEqual(page.path.read_text(encoding="utf-8"), edited)
        second = self.open("第二篇正常文稿\n", "次篇.md")
        self.assertIsNot(second, page)
        self.assertEqual(self.window.tabs.count(), 2)
        self.assertEqual(second.markdown(), "第二篇正常文稿\n")
        self.assertEqual(page.markdown(), edited)
        self.assertFalse(page.is_dirty())
        self.assertFalse(second.is_dirty())

    def test_percent_svg_opens_as_image_and_survives_save_and_export(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="18" height="14"><rect width="18" height="14" fill="red"/></svg>'
        source = "![SVG](data:image/svg+xml;charset=utf-8," + quote_from_bytes(svg) + ")\n"
        page = self.open(source)
        self.assertEqual(page.markdown(), source)
        self.assertEqual(len(page.rich.image_nodes()), 1)
        self.assertEqual(page.rich.image_resources()[0]["image"].pixelColor(0, 0), QColor("red"))
        self.assertTrue(self.save(page))
        url = image_urls(page.path.read_text(encoding="utf-8"))[0]
        self.assertEqual((page.path.parent / url).read_bytes(), svg)
        from mdplus_native.exporting import export_html
        snapshot = page.export_snapshot()
        try:
            output = self.base / "image.html"
            export_html(snapshot, output)
            self.assertIn("data:image/png;base64", output.read_text(encoding="utf-8"))
        finally:
            snapshot.deleteLater()

    def early_workspace_choices(self, *, close):
        stored, chosen = self.base / "stored", self.base / "selected"
        stored.mkdir()
        chosen.mkdir()
        self.backend.call("save_settings", expectedRevision=None, values={
            "workspace-folder": str(stored), "outline-open": close,
        })
        scanned = []
        self.window.workspace_panel.scanner = lambda root: scanned.append(root) or []
        entered, release = threading.Event(), threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "load_settings":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("early workspace action was not processed")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        started = []
        def choose():
            if not entered.is_set():
                return
            if not started:
                started.append(True)
                self.window.toggle_sidebar()
                if close:
                    self.window.toggle_sidebar()
                    self.window.workspace_panel.close_folder()
                else:
                    self.window.workspace_panel.open_folder(str(chosen))
            if close or self.window.workspace_panel.root == str(chosen):
                timer.stop()
                release.set()
        timer.timeout.connect(choose)
        timer.start()
        try:
            with patch.object(self.backend, "call", side_effect=call):
                self.window.startup([])
                self.controller.tasks.flush()
        finally:
            timer.stop()
            release.set()
        expected = None if close else str(chosen)
        self.assertEqual(self.window.workspace_panel.root, expected)
        self.assertEqual(scanned, [] if close else [str(chosen)])
        self.assertEqual(self.window.sidebar.isHidden(), close)
        values = self.backend.call("load_settings")["values"]
        self.assertEqual(values["workspace-folder"], expected)
        self.assertEqual(values["outline-open"], not close)

    def test_startup_keeps_early_folder_and_sidebar_choices(self):
        self.early_workspace_choices(close=False)

    def test_startup_does_not_restore_a_folder_closed_during_settings_load(self):
        self.early_workspace_choices(close=True)

    def test_immediate_source_input_save_and_save_as_retain_baseline(self):
        page = self.open()
        page.set_source_mode(True)
        self.append(page, "最后的输入🙂")
        expected = page.markdown()
        self.assertTrue(self.save(page))
        self.assertEqual(page.path.read_text(encoding="utf-8"), expected)
        self.assertFalse(page.is_dirty())
        target = self.base / "其他目录" / "另存.md"
        target.parent.mkdir()
        self.assertTrue(self.save(page, save_as=True, target=str(target)))
        self.assertEqual(path_key(page.path), path_key(target))
        self.assertEqual(target.read_text(encoding="utf-8"), expected)
        page.set_source_mode(False)
        self.assertEqual(page.markdown(), expected)
        self.assertFalse(page.is_dirty())

    def test_distinct_windows_filenames_open_and_save_independently(self):
        first = self.open("第一篇", "Straße.md")
        second = self.open("第二篇", "Strasse.md")
        self.assertIsNot(first, second)
        self.assertIs(await_operation(self.window.open_document(self.base / "STRASSE.md")), second)
        self.append(second, "更新")
        self.assertTrue(self.save(second))
        self.assertEqual(first.path.read_text(encoding="utf-8"), "第一篇")
        self.assertEqual(second.path.read_text(encoding="utf-8"), second.markdown())
        self.assertEqual(len(self.window.capture_session()["documents"]), 2)

    def test_cancel_save_as_keeps_original_autosave(self):
        page = self.open("原稿")
        target = self.base / "另一个文件.md"
        target.write_text("目标内容", encoding="utf-8")
        self.controller.autosave_enabled = True
        self.controller.confirm = lambda *_: False
        def cancel_picker(document):
            self.assertFalse(self.window.close_tab(self.window.tabs.indexOf(document)))
            self.assertFalse(self.window.close())
            return None
        self.controller.choose_path = cancel_picker
        runtime = self.controller.runtime(page)
        runtime.save_timer.setInterval(30_000)
        self.append(page, "新内容")
        self.assertFalse(self.save(page, save_as=True))
        self.assertTrue(runtime.save_timer.isActive())
        with patch.object(self.controller, "choose_path", side_effect=OSError("对话框不可用")):
            self.assertFalse(self.save(page, save_as=True))
        self.assertFalse(runtime.saving)
        self.assertIn(("无法确认保存目标", "对话框不可用"), self.notices)
        self.assertFalse(self.save(page, save_as=True, target=str(target)))
        self.assertFalse(runtime.auto_paused)
        self.assertTrue(runtime.save_timer.isActive())
        self.assertTrue(self.save(page, manual=False))
        self.assertEqual(page.path.read_text(encoding="utf-8"), page.markdown())
        self.assertEqual(target.read_text(encoding="utf-8"), "目标内容")

    def test_queued_autosave_skips_a_version_already_saved_manually(self):
        page = self.open("起始")
        self.append(page, "这次修改")
        self.controller.autosave_enabled = True
        with patch.object(self.backend, "call", wraps=self.backend.call) as calls:
            manual = self.controller.save(page)
            automatic = self.controller.save(page, manual=False)
            self.assertTrue(await_operation(manual))
            self.assertFalse(await_operation(automatic))
            self.controller.tasks.flush()
        self.assertEqual(sum(call.args[0] == "write_document" for call in calls.call_args_list), 1)
        self.assertEqual(page.path.read_text(encoding="utf-8"), page.markdown())

    def test_edit_during_autosave_preparation_retries_after_discarding_unused_assets(self):
        self.image("picture.png", "blue")
        page = self.open("![图](picture.png)")
        self.controller.autosave_enabled = True
        runtime = self.controller.runtime(page)
        runtime.save_timer.setInterval(30_000)
        self.append(page, "第一处")
        entered, release = threading.Event(), threading.Event()
        migrate = runtime.images.migrate
        def delayed(*args):
            migration = migrate(*args)
            entered.set()
            self.assertTrue(release.wait(5))
            return migration
        timer = QTimer()
        def edit():
            if entered.is_set():
                timer.stop()
                self.append(page, "第二处")
                release.set()
        timer.timeout.connect(edit)
        timer.start(1)
        try:
            with patch.object(runtime.images, "migrate", side_effect=delayed):
                self.assertFalse(self.save(page, manual=False))
        finally:
            release.set()
            timer.stop()
        self.assertFalse(runtime.auto_paused)
        self.assertTrue(runtime.save_timer.isActive())
        self.assertEqual(page.path.read_text(encoding="utf-8"), "![图](picture.png)")
        self.assertEqual(list((self.base / "assets").glob("*.png")), [])
        runtime.save_timer.timeout.emit()
        self.controller.tasks.flush()
        self.assertIn("第二处", page.path.read_text(encoding="utf-8"))
        self.assertFalse(page.is_dirty())
        self.assertEqual(len(list((self.base / "assets").glob("*.png"))), 1)

    def test_edit_during_native_write_retains_new_buffer_as_dirty(self):
        page = self.open()
        self.append(page, "本次保存")
        saved = page.markdown()
        entered, release = threading.Event(), threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "write_document":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("test failed to dispatch continuing Qt input")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        def edit():
            if entered.is_set():
                timer.stop()
                self.append(page, "保存期间继续输入")
                release.set()
        timer.timeout.connect(edit)
        timer.start()
        with patch.object(self.backend, "call", side_effect=call):
            self.assertTrue(self.save(page))
        self.assertEqual(page.path.read_text(encoding="utf-8"), saved)
        self.assertIn("保存期间继续输入", page.markdown())
        self.assertTrue(page.is_dirty())
        self.assertTrue(self.controller.needs_protection(page))
        restored = self.backend.call("read_recovery_snapshot", id=self.controller.runtime(page).identity)
        self.assertIn("保存期间继续输入", restored["snapshot"]["markdown"])

    def test_background_save_and_close_leave_foreground_preedit_alone(self):
        background = self.open("后台", "后台.md")
        active = self.open("当前", "当前.md")
        active.set_source_mode(True)
        self.controller.autosave_enabled = True
        self.append(background, "已输入")
        QApplication.sendEvent(active.source, QInputMethodEvent("zhong", []))
        input_method = QApplication.inputMethod()
        with patch.object(input_method, "commit", wraps=input_method.commit) as commit:
            self.assertTrue(self.save(background, manual=False))
            self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(background)))
            commit.assert_not_called()
        self.assertTrue(active.source.property("mdplus_composing"))
        self.assertEqual(active.source.markdown(), "当前")
        event = QInputMethodEvent()
        event.setCommitString("中")
        QApplication.sendEvent(active.source, event)
        self.assertTrue(self.save(active))
        self.assertIn("中", active.path.read_text(encoding="utf-8"))

    def test_same_mtime_external_change_then_cancel_close_protects_clean_local(self):
        page = self.open()
        before = page.path.stat()
        page.path.write_text("外部修改", encoding="utf-8")
        os.utime(page.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.window.confirm = lambda *_: False
        self.controller.check_external(page)
        self.controller.tasks.flush()
        runtime = self.controller.runtime(page)
        self.assertFalse(page.is_dirty())
        self.assertTrue(runtime.preserve_local)
        self.assertTrue(runtime.auto_paused)
        with patch.object(SaveChangesDialog, "ask", return_value=SaveDecision.CANCEL):
            self.assertFalse(self.window.close_tab(0))
        self.assertEqual(self.window.tabs.count(), 1)
        self.assertEqual(page.markdown(), "原文\n")
        self.assertEqual(page.path.read_text(encoding="utf-8"), "外部修改")

    def test_disk_changes_again_during_confirmation_cannot_be_overwritten(self):
        page = self.open()
        self.append(page, "本地修改")
        page.path.write_text("发现的外改", encoding="utf-8")
        def confirm(*_):
            page.path.write_text("确认期间再次外改", encoding="utf-8")
            return True
        self.controller.confirm = confirm
        self.assertFalse(self.save(page))
        self.assertEqual(page.path.read_text(encoding="utf-8"), "确认期间再次外改")
        self.assertIn("本地修改", page.markdown())

    def test_reload_revalidates_offered_revision_and_keeps_local_on_failure(self):
        page = self.open()
        page.path.write_text("外改1", encoding="utf-8")
        offered = self.backend.call("document_revision", path=str(page.path))["revision"]
        page.path.write_text("外改2", encoding="utf-8")
        self.assertFalse(await_operation(self.controller.reload(page, offered)))
        self.assertEqual(page.markdown(), "原文\n")

    def test_new_input_during_external_reload_confirmation_stays_protected(self):
        page = self.open("本地原稿")
        page.path.write_text("外部修改", encoding="utf-8")
        def confirm(*_):
            self.append(page, "确认期间的输入")
            return True
        self.window.confirm = confirm
        self.controller.check_external(page)
        self.controller.tasks.flush()
        self.assertIn("确认期间的输入", page.markdown())
        self.assertTrue(self.controller.runtime(page).auto_paused)
        self.assertTrue(await_operation(self.controller.protect(page)))
        self.assertEqual(self.backend.call("read_recovery_snapshot", id=page.identity)["snapshot"]["markdown"], page.markdown())

    def test_reload_of_original_path_cannot_replace_a_completed_save_as(self):
        page = self.open("本地内容")
        old_path = page.path
        old_path.write_text("外部版本", encoding="utf-8")
        offered = self.backend.call("document_revision", path=str(old_path))["revision"]
        target = self.base / "新位置.md"
        # Submit reload from the save's actual write, before the GUI adopts its receipt.
        release = threading.Event()
        entered = threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "write_document":
                entered.set()
                self.assertTrue(release.wait(5))
            return original(command, **params)
        reloads = []
        timer = QTimer()
        def reload_original():
            if entered.is_set():
                timer.stop()
                reloads.append(self.controller.reload(page, offered))
                release.set()
        timer.timeout.connect(reload_original)
        timer.start(1)
        try:
            with patch.object(self.backend, "call", side_effect=call):
                self.assertTrue(self.save(page, save_as=True, target=str(target)))
        finally:
            release.set()
            timer.stop()
        self.assertFalse(await_operation(reloads[0]))
        self.assertEqual(path_key(page.path), path_key(target))
        self.assertEqual(page.markdown(), target.read_text(encoding="utf-8"))
        self.assertEqual(old_path.read_text(encoding="utf-8"), "外部版本")

    def test_reload_advances_content_version_and_cancels_stale_preparation(self):
        page = self.open()
        runtime = self.controller.runtime(page)
        version = runtime.content_version
        page.path.write_text("已核验的外部内容", encoding="utf-8")
        offered = self.backend.call("document_revision", path=str(page.path))["revision"]
        self.assertTrue(await_operation(self.controller.reload(page, offered)))
        self.assertGreater(runtime.content_version, version)
        self.assertEqual(runtime.detected_revision, offered)
        self.assertEqual(page.markdown(), "已核验的外部内容")
        self.assertFalse(page.is_dirty())

    def test_reload_cancels_source_image_import_using_previous_image_library(self):
        page = self.open("原始正文")
        page.set_source_mode(True)
        self.controller.tasks.flush()
        library = self.controller.runtime(page).images
        lease = page.source.capture_position()
        image = self.image("insert.png", "red")
        page.path.write_text("新的磁盘正文", encoding="utf-8")
        offered = self.backend.call("document_revision", path=str(page.path))["revision"]
        entered, release = threading.Event(), threading.Event()
        original = library.ingest
        def ingest(*args, **kwargs):
            asset = original(*args, **kwargs)
            entered.set()
            if not release.wait(5):
                raise AssertionError("reload callback was not delivered")
            return asset
        try:
            with patch.object(library, "ingest", side_effect=ingest):
                reloading = self.controller.reload(page, offered)
                inserting = self.window.insert_images([image], page, lease)
                self.assertTrue(entered.wait(3))
                self.assertTrue(await_operation(reloading))
                self.assertIsNone(lease.read())
                release.set()
                self.assertFalse(await_operation(inserting))
        finally:
            release.set()
        self.controller.tasks.flush()
        self.assertEqual(page.markdown(), "新的磁盘正文")
        self.assertTrue(self.save(page))
        self.assertEqual(page.path.read_text(encoding="utf-8"), "新的磁盘正文")

    def test_first_save_during_input_adopts_directory_without_losing_new_source(self):
        page = self.window.new_document()
        page.set_source_mode(True)
        picture = self.image("source.png", "blue")
        self.assertTrue(await_operation(self.window.insert_images([picture], page)))
        self.append(page, "本次落盘")
        saved = page.markdown()
        token, = image_urls(saved)
        target = self.base / "new-folder" / "new.md"
        target.parent.mkdir()
        entered, release = threading.Event(), threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "write_document":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("continuing input was not processed")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        def edit():
            if entered.is_set():
                timer.stop()
                page.source.moveCursor(QTextCursor.MoveOperation.Start)
                page.source.insertPlainText("🙂继续输入")
                release.set()
        timer.timeout.connect(edit)
        timer.start()
        with patch.object(self.backend, "call", side_effect=call):
            self.assertTrue(self.save(page, target=str(target)))
        self.assertEqual(path_key(page.base_dir), path_key(target.parent))
        self.assertEqual(path_key(page.rich.base_dir), path_key(target.parent))
        written = target.read_text(encoding="utf-8")
        disk_url, = image_urls(written)
        self.assertNotEqual(disk_url, token)
        self.assertEqual(written, saved.replace(token, disk_url))
        self.assertEqual((target.parent / disk_url).read_bytes(), picture.read_bytes())
        self.assertEqual(page.markdown(), "🙂继续输入" + saved)
        self.assertTrue(page.is_dirty())
        recovery = self.backend.call("read_recovery_snapshot", id=page.identity)
        self.assertIn("🙂继续输入", recovery["snapshot"]["markdown"])
        self.assertEqual(len(recovery["images"]), 1)
        self.assertTrue(self.save(page))
        self.assertEqual(page.markdown(), "🙂继续输入" + written)
        self.assertEqual(target.read_text(encoding="utf-8"), page.markdown())
        self.assertFalse(page.is_dirty())

    def test_open_missing_image_retains_text_and_recent(self):
        page = self.open("# 标题\n\n![缺图](assets/missing.png)\n\n保留正文", "缺图.md")
        self.assertIn("保留正文", page.markdown())
        self.assertTrue(any(item["path"] == str(page.path) for item in self.window.recent_files))
        self.assertIn("部分图片", self.window.notice_label.text())
        self.assertEqual(self.controller.runtime(page).recovery_state, "idle")

    def test_preview_failure_preserves_verified_recovery_status(self):
        page = self.open("原文")
        self.append(page, "已保护")
        self.assertTrue(await_operation(self.controller.protect(page)))
        runtime = self.controller.runtime(page)
        with patch.object(runtime.images, "display_resources", side_effect=ValueError("预览失败")):
            await_operation(self.controller.prepare_images(page))
        self.assertIn(("图片准备失败", "预览失败"), self.notices)
        self.assertEqual(runtime.recovery_state, "protected")
        self.assertEqual(self.backend.call("read_recovery_snapshot", id=runtime.identity)["snapshot"]["markdown"], page.markdown())

    def test_batch_images_save_switch_save_as_undo_keep_bytes(self):
        page = self.open("保留文字\n")
        two = self.image("image2.png", "red")
        ten = self.image("image10.png", "blue")
        cursor = page.rich.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        page.rich.setTextCursor(cursor)
        lease = page.rich.capture_position()
        future = self.window.insert_images([ten, self.base / "missing.png", two], page, lease)
        self.assertTrue(await_operation(future))
        self.controller.tasks.flush()
        tokens = image_urls(page.markdown())
        self.assertEqual(len(tokens), 2)
        self.assertTrue(all(url.startswith("mdplus-image:") for url in tokens))
        self.assertEqual(page.rich.image_resources()[0]["image"].pixelColor(0, 0), QColor("red"))
        self.assertTrue(self.save(page))
        source = page.markdown()
        self.assertFalse(page.is_dirty())
        old_urls = image_urls(source)
        self.assertTrue(all((page.path.parent / url).is_file() for url in old_urls))
        page.set_source_mode(True)
        self.append(page, "\n源码修改")
        target = self.base / "另一个目录" / "two.md"
        target.parent.mkdir()
        self.assertTrue(self.save(page, save_as=True, target=str(target)))
        self.assertFalse(page.is_dirty())
        self.assertTrue(all((target.parent / url).is_file() for url in image_urls(page.markdown())))
        page.source.undo()
        page.set_source_mode(False)
        self.assertIn("保留文字", page.markdown())
        self.assertEqual(len(page.rich.image_resources()), 2)
        self.assertTrue(self.save(page))
        self.assertEqual(len(image_urls(target.read_text(encoding="utf-8"))), 2)

    def test_saving_images_preserves_native_tokens_and_does_not_add_undo_step(self):
        page = self.open("正文\n")
        self.assertTrue(await_operation(self.window.insert_images([self.image("one.png", "red")], page)))
        self.controller.tasks.flush()
        token = page.rich.image_nodes()[0]["url"]
        self.assertTrue(token.startswith("mdplus-image:"))
        self.assertTrue(self.save(page))
        self.assertEqual(page.rich.image_nodes()[0]["url"], token)
        self.assertNotIn("mdplus-image:", page.path.read_text(encoding="utf-8"))
        self.assertFalse(page.is_dirty())
        page.rich.undo()
        self.assertEqual(page.rich.image_nodes(), [])
        self.assertNotIn("![", page.markdown())
        page.rich.redo()
        self.assertEqual(page.rich.image_nodes()[0]["url"], token)
        self.assertFalse(page.is_dirty())

    def test_source_save_rewrite_keeps_inflight_image_at_original_position(self):
        page = self.open("AB\n")
        page.rich.moveCursor(QTextCursor.MoveOperation.End)
        self.assertTrue(await_operation(self.window.insert_images([self.image("one.png", "red")], page)))
        self.controller.tasks.flush()
        page.set_source_mode(True)
        self.controller.tasks.flush()
        cursor = page.source.textCursor()
        cursor.setPosition(1)
        page.source.setTextCursor(cursor)
        second = self.image("two.png", "blue")
        entered, release = threading.Event(), threading.Event()
        pending = []
        original = self.backend.call
        def call(command, **params):
            if command == "write_document":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("pending insert was not dispatched")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        def insert():
            if entered.is_set():
                timer.stop()
                pending.append(self.window.insert_images([second], page))
                release.set()
        timer.timeout.connect(insert)
        timer.start()
        try:
            with patch.object(self.backend, "call", side_effect=call):
                self.assertTrue(await_operation(self.controller.save(page)))
                self.assertTrue(await_operation(pending[0]))
        finally:
            timer.stop()
            release.set()
        self.controller.tasks.flush()
        self.assertTrue(page.markdown().startswith("A![图片]("), page.markdown())
        self.assertEqual(len(image_urls(page.markdown())), 2)
        page.source.undo()
        self.assertEqual(page.markdown(), page.path.read_text(encoding="utf-8"))
        self.assertFalse(page.is_dirty())

    def test_source_path_rewrite_preserves_crlf_offsets_leases_and_undo(self):
        self.image("one.png", "red")
        source = "😀前言\r\n\r\n![图](one.png)\r\n\r\nA|B\r\n"
        page = self.open(source)
        page.set_source_mode(True)
        displayed = page.source.toPlainText()
        offset = units(displayed[:displayed.index("|")])
        lease = page.source.capture_position(offset)
        before = page.source.textCursor()
        before.setPosition(offset)
        page.source.setTextCursor(before)
        gui_rewrites = []
        parse = native_images.source_tools
        def observe(markdown, replacements=None, positions=None):
            if replacements and threading.current_thread() is threading.main_thread():
                gui_rewrites.append(markdown)
            return parse(markdown, replacements, positions)
        with patch.object(native_images, "source_tools", side_effect=observe):
            self.assertTrue(self.save(page))
        self.assertEqual(gui_rewrites, [])
        after = page.source.toPlainText()
        expected = units(after[:after.index("|")])
        self.assertEqual(lease.read(), expected)
        self.assertEqual(page.source.textCursor().position(), expected)
        self.assertEqual(page.markdown().count("\r\n"), source.count("\r\n"))
        self.assertEqual(page.path.read_bytes(), page.markdown().encode("utf-8"))
        page.source.undo()
        self.assertEqual(page.markdown(), source)
        self.assertEqual(lease.read(), offset)
        lease.release()

    def test_remote_images_keep_source_url_and_frozen_pixels_across_save_and_export(self):
        url = "https://images.example.test/picture.png"
        image = QImage(12, 9, QImage.Format.Format_ARGB32)
        image.fill(QColor("green"))
        data = {"mime": "image/png", "dataBase64": base64.b64encode(png_bytes(image)).decode("ascii")}
        with patch("mdplus_native.remote_images.resource", return_value=data) as remote:
            page = self.open(f"![远程图片]({url})\n")
            self.controller.remote_tasks.flush()
            snapshot = page.export_snapshot()
            self.assertEqual(snapshot.image_resources()[0]["image"].pixelColor(0, 0), QColor("green"))
            snapshot.deleteLater()
            self.append(page, "修改正文")
            self.assertTrue(self.save(page))
            self.assertIn(url, page.path.read_text(encoding="utf-8"))
            self.assertFalse((page.path.parent / "assets").exists())
            remote.assert_called_once()
            self.assertEqual(remote.call_args.args, (url,))

    def test_remote_failure_keeps_available_local_image_and_text_save(self):
        self.image("local.png", "red")
        url = "https://images.example.test/unavailable.png"
        source = f"![远程图片]({url})\n\n![本地图片](local.png)\n\n保留正文\n"
        with patch("mdplus_native.remote_images.resource", side_effect=ValueError("图片请求超时")):
            page = self.open(source)
            self.controller.remote_tasks.flush()
            self.assertEqual(page.markdown(), source)
            self.assertEqual(len(page.rich.image_resources()), 1)
            self.assertIn("图片请求超时", self.window.notice_label.text())
            self.append(page, "后续输入")
            self.assertTrue(self.save(page))
            self.assertIn(url, page.path.read_text(encoding="utf-8"))

    def test_pending_remote_image_allows_unrelated_save_recovery_and_close(self):
        first = self.open("First\n", "first.md")
        self.append(first, "X")
        entered, release = threading.Event(), threading.Event()
        def delayed(url, *, cancelled):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Preview blocked the document queue")
            self.assertTrue(cancelled.is_set())
            raise ValueError("晚到的错误")
        with patch("mdplus_native.remote_images.resource", side_effect=delayed):
            try:
                other = self.open("![remote](https://example.invalid/photo.png)\n", "other.md")
                self.assertTrue(entered.wait(2))
                self.assertTrue(await_operation(self.controller.protect(first)))
                self.assertTrue(self.save(first))
                self.assertIn("X", first.path.read_text(encoding="utf-8"))
                self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(first)))
                self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(other)))
            finally:
                release.set()
            self.controller.remote_tasks.flush()
        self.assertFalse(any("晚到的错误" in message for _, message in self.notices))

    def test_disk_backed_image_follows_adopted_save_as_and_retains_verified_recovery(self):
        self.image("photo.png", "red")
        target = self.base / "next" / "copy.md"
        target.parent.mkdir()
        original_call = self.backend.call
        def full(command, **params):
            if command == "stash_image":
                raise NativeBackendError({"code": "STASH_FULL", "message": "full", "writeState": "unchanged"})
            return original_call(command, **params)
        with patch.object(self.backend, "call", side_effect=full):
            page = self.open("First\n\n![p](photo.png)\n")
            self.assertTrue(self.save(page, save_as=True, target=str(target)))
            copied, = (target.parent / "assets").glob("*.png")
            self.assertEqual(copied.read_bytes(), (self.base / "photo.png").read_bytes())
            self.image("photo.png", "blue")
            self.append(page, "second")
            self.assertTrue(self.save(page))
            self.append(page, "protected")
            self.assertTrue(await_operation(self.controller.protect(page)))
            self.image(copied, "green")
            self.append(page, "newer")
            self.assertFalse(self.save(page))
            recovered = self.backend.call("read_recovery_snapshot", id=page.identity)
            self.assertIn("protected", recovered["snapshot"]["markdown"])
            self.assertNotIn("newer", recovered["snapshot"]["markdown"])

    def check_final_visual_wait(self, queue):
        page = self.open("before")
        self.window.show()
        page.rich.setFocus()
        release = threading.Event()
        queue.submit(lambda: release.wait(5))
        timer = QTimer()
        observed = []
        def attempt():
            if self.window._finalizing_close:
                timer.stop()
                QTest.keyClicks(page.rich, "LATE")
                observed.append((page.rich.isReadOnly(), page.source.isReadOnly(), page.markdown()))
                release.set()
        timer.timeout.connect(attempt)
        timer.start(1)
        try:
            self.assertTrue(self.window.close())
        finally:
            timer.stop()
            release.set()
        self.assertEqual(observed, [(True, True, "before")])
        self.assertEqual(page.path.read_bytes(), b"before")

    def test_final_body_wait_freezes_both_views(self):
        self.check_final_visual_wait(self.window.body_tasks)

    def test_final_preview_wait_freezes_both_views(self):
        self.check_final_visual_wait(self.window.preview_tasks)

    def test_batch_insert_maps_original_position_and_mode_switch_cancels(self):
        page = self.open("AB")
        page.set_source_mode(True)
        cursor = page.source.textCursor()
        cursor.setPosition(1)
        page.source.setTextCursor(cursor)
        lease = page.source.capture_position()
        future = self.window.insert_images([self.image("one.png", "green")], page, lease)
        cursor.setPosition(0)
        cursor.insertText("前")
        self.assertTrue(await_operation(future))
        self.assertTrue(page.markdown().startswith("前A![图片]"))
        page.source.undo()
        self.assertEqual(page.markdown(), "前AB")
        future = self.window.insert_images([self.base / "one.png"], page)
        page.set_source_mode(False)
        self.assertFalse(await_operation(future))
        self.assertEqual(page.markdown(), "前AB")

    def test_image_recovery_failure_prevents_publication(self):
        page = self.open("原文")
        original = self.backend.call
        def call(command, **params):
            if command == "cache_recovery_image":
                raise ValueError("模拟附件写入失败")
            return original(command, **params)
        with patch.object(self.backend, "call", side_effect=call):
            self.assertFalse(await_operation(self.window.insert_images([self.image("one.png", "red")], page)))
        self.assertEqual(page.markdown(), "原文")
        self.assertIn("模拟附件写入失败", self.window.notice_label.text())

    def test_close_deletes_recovery_after_pending_write_and_preserves_inflight_save(self):
        page = self.open()
        self.append(page, "保护内容")
        self.assertTrue(await_operation(self.controller.protect(page)))
        identity = self.controller.runtime(page).identity
        self.assertTrue(self.backend.call("read_recovery_snapshot", id=identity))
        self.controller.protect(page)
        with patch.object(SaveChangesDialog, "ask", return_value=SaveDecision.DISCARD):
            self.assertTrue(self.window.close_tab(0))
        self.controller.tasks.flush()
        self.assertEqual(self.backend.call("list_recovery_snapshots", activeIds=[]), [])

    def test_undo_to_saved_bytes_retires_snapshot_and_redo_protects_again(self):
        page = self.open("已保存")
        self.append(page, "可撤销的编辑")
        self.assertTrue(await_operation(self.controller.protect(page)))
        runtime = self.controller.runtime(page)
        self.assertEqual(self.backend.call("read_recovery_snapshot", id=runtime.identity)["snapshot"]["markdown"], page.markdown())
        page.rich.undo()
        self.controller.protect(page)
        self.controller.tasks.flush()
        self.assertEqual(self.backend.call("list_recovery_snapshots", activeIds=[]), [])
        self.assertEqual(runtime.recovery_state, "idle")
        page.rich.redo()
        self.assertTrue(await_operation(self.controller.protect(page)))
        self.assertIn("可撤销的编辑", self.backend.call("read_recovery_snapshot", id=runtime.identity)["snapshot"]["markdown"])

    def test_snapshot_cleanup_keeps_previous_copy_on_failure_or_new_edit(self):
        page = self.open("磁盘内容")
        self.append(page, "已保护的内容")
        self.assertTrue(await_operation(self.controller.protect(page)))
        runtime = self.controller.runtime(page)
        prior = page.markdown()
        page.rich.undo()
        with patch.object(self.backend, "call", side_effect=PermissionError("恢复目录暂时锁定")):
            self.assertFalse(await_operation(self.controller.protect(page)))
        self.assertEqual(runtime.recovery_state, "error")
        gate = threading.Event()
        self.controller.tasks.submit(lambda: gate.wait(5))
        try:
            cleanup = self.controller.protect(page)
            self.append(page, "后来的输入")
        finally:
            gate.set()
        self.assertFalse(await_operation(cleanup))
        self.assertEqual(self.backend.call("read_recovery_snapshot", id=runtime.identity)["snapshot"]["markdown"], prior)
        self.assertTrue(await_operation(self.controller.protect(page)))
        self.assertEqual(self.backend.call("read_recovery_snapshot", id=runtime.identity)["snapshot"]["markdown"], page.markdown())

    def test_cancel_close_does_not_cancel_inflight_save(self):
        page = self.open()
        self.append(page, "保存内容")
        future = self.controller.save(page)
        original_flush = self.controller.tasks.flush
        def flush():
            original_flush()
            self.append(page, "保存后新内容")
        with patch.object(self.controller.tasks, "flush", side_effect=flush):
            with patch.object(SaveChangesDialog, "ask", return_value=SaveDecision.CANCEL):
                self.assertFalse(self.window.close_tab(0))
        self.assertTrue(future.result())
        self.assertEqual(self.window.tabs.count(), 1)
        self.assertIn("保存内容", page.path.read_text(encoding="utf-8"))
        self.assertIn("保存后新内容", page.markdown())
        self.assertTrue(page.is_dirty())

    def test_tab_reorder_during_pending_save_closes_the_confirmed_document(self):
        page = self.open("第一篇", "first.md")
        other = self.open("第二篇", "second.md")
        self.append(page, "本次保存")
        entered, release = threading.Event(), threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "write_document":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("tab reorder was not processed")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        def reorder():
            if entered.is_set():
                timer.stop()
                self.assertFalse(self.window.close_tab(self.window.tabs.indexOf(page)))
                self.window.tabs.tabBar().moveTab(0, 1)
                release.set()
        timer.timeout.connect(reorder)
        timer.start()
        try:
            with patch.object(self.backend, "call", side_effect=call):
                saving = self.controller.save(page)
                self.assertTrue(self.window.close_tab(0))
                self.assertTrue(saving.result())
        finally:
            timer.stop()
            release.set()
        self.assertEqual(self.window.pages(), [other])
        self.assertEqual([runtime.page for runtime in self.controller.runtimes.values()], [other])
        self.assertIn("本次保存", (self.base / "first.md").read_text(encoding="utf-8"))

    def test_final_window_cleanup_cannot_accept_unprotected_input_or_new_documents(self):
        page = self.open("已保存内容")
        self.window.show()
        page.rich.setFocus()
        self.app.processEvents()
        entered, release = threading.Event(), threading.Event()
        original = self.backend.call
        def call(command, **params):
            if command == "delete_recovery_snapshot":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("cleanup reentry was not processed")
            return original(command, **params)
        timer = QTimer()
        timer.setInterval(1)
        checked = []
        def input_during_cleanup():
            if entered.is_set():
                timer.stop()
                QTest.keyClicks(page.rich, "LATE")
                checked.append((page.rich.isReadOnly(), self.window.new_document(),
                                self.window.open_document(page.path).result(),
                                self.window.restore_recovery("late").result()))
                release.set()
        timer.timeout.connect(input_during_cleanup)
        timer.start()
        try:
            with patch.object(self.backend, "call", side_effect=call):
                self.assertTrue(self.window.close())
        finally:
            timer.stop()
            release.set()
        self.assertEqual(checked, [(True, None, None, None)])
        self.assertEqual(page.markdown(), "已保存内容")
        self.assertEqual(page.path.read_text(encoding="utf-8"), "已保存内容")

    def test_open_batch_persists_final_tabs_but_navigation_still_coalesces(self):
        self.window.startup([])
        self.controller.tasks.flush()
        paths = [self.base / name for name in ("first.md", "second.md")]
        for path in paths:
            path.write_text("0123456789", encoding="utf-8")
        sessions = []
        update = self.controller.settings.update

        def observe(updates):
            if "document-session" in updates:
                sessions.append(updates["document-session"])
            return update(updates)

        with patch.object(self.controller.settings, "update", side_effect=observe):
            first, second = [await_operation(op) for op in self.window.open_paths(paths)]
            self.controller.tasks.flush()
            self.assertEqual(sessions, [self.window.capture_session()])
            stored = self.backend.call("load_settings")["values"]["document-session"]
            self.assertEqual(stored, sessions[0])
            self.assertEqual(stored["activePath"], str(second.path))
            self.assertEqual([path_key(doc["path"]) for doc in stored["documents"]], [path_key(p) for p in paths])
            self.window.refresh()
            timer = self.window.session_timer
            self.assertFalse(timer.isActive())
            self.window.tabs.setCurrentWidget(first)
            for offset in (3, 5, 7):
                cursor = first.rich.textCursor()
                cursor.setPosition(offset)
                first.rich.setTextCursor(cursor)
            self.assertEqual(timer.interval(), 500)
            self.assertTrue(timer.isActive())
            self.assertEqual(len(sessions), 1)
            QTest.qWait(timer.remainingTime() + 100)
            self.controller.tasks.flush()
            self.assertEqual(sessions[1:], [self.window.capture_session()])
            self.assertEqual(self.backend.call("load_settings")["values"]["document-session"], sessions[1])

    def test_open_session_write_failure_keeps_previous_disk_state_and_new_editor(self):
        self.window.startup([])
        self.controller.tasks.flush()
        first = self.open("first", "first.md")
        previous = self.backend.call("load_settings")["values"]["document-session"]
        self.assertEqual(previous["activePath"], str(first.path))
        update = self.controller.settings.update

        def fail_session(updates):
            if "document-session" in updates:
                raise OSError("session unavailable")
            return update(updates)

        with patch.object(self.controller.settings, "update", side_effect=fail_session):
            second = self.open("second", "second.md")
        self.assertEqual(self.backend.call("load_settings")["values"]["document-session"], previous)
        self.assertIn("session unavailable", self.window.notice_label.text())
        self.append(second, "!")
        self.assertTrue(second.is_dirty())
        self.window.persist_session()
        self.controller.tasks.flush()
        self.assertEqual(self.backend.call("load_settings")["values"]["document-session"], self.window.capture_session())

    def test_session_failure_is_retained_without_body_and_retry_succeeds(self):
        first = self.open("第一次内容", "first.md")
        second = self.base / "later.md"
        first.set_source_mode(True)
        session = self.window.capture_session()
        session["documents"].append({"path": str(second), "title": "稍后可用"})
        self.controller.settings.update({"document-session": session, "recent-files": []})
        self.window._test_exit = True
        self.window.close()
        self.window.deleteLater()
        first.path.write_text("最新磁盘内容", encoding="utf-8")
        self.window = NativeMainWindow(Renderer(), self.backend)
        self.controller = self.window.controller
        self.controller.external_timer.stop()
        self.controller.autosave_enabled = False
        self.window.startup([str(first.path)])
        self.controller.tasks.flush()
        self.assertTrue(self.window._startup_complete)
        self.assertEqual(self.window.page().markdown(), "最新磁盘内容")
        self.assertTrue(self.window.page().is_source)
        self.assertIn(path_key(second), self.window.session_failures)
        captured = self.window.capture_session()
        self.assertEqual(len(captured["documents"]), 2)
        self.assertNotIn("markdown", json.dumps(captured))
        second.write_text("重新可用", encoding="utf-8")
        self.window.retry_session()
        self.controller.tasks.flush()
        self.assertEqual(self.window.tabs.count(), 2)
        self.assertFalse(self.window.session_failures)

    def test_frozen_export_precedes_dialog_and_uses_cached_image(self):
        page = self.open("![图片](original.png)")
        # The missing image above is recoverable when an explicitly inserted
        # immutable copy is available in the live editor.
        image = QImage(10, 10, QImage.Format.Format_ARGB32)
        image.fill(QColor("red"))
        page.install_image_resources({"original.png": {"dataBase64": base64.b64encode(png_bytes(image)).decode("ascii")}})
        output = self.base / "out.pdf"
        def choose(*_):
            self.append(page, "对话框期间新内容")
            return str(output), "PDF"
        observed = []
        def exported(snapshot, *_):
            observed.append(snapshot.document.toPlainText())
        with patch("mdplus_native.application.QFileDialog.getSaveFileName", side_effect=choose):
            with patch("mdplus_native.exporting.export_pdf", side_effect=exported) as export:
                self.window.export("pdf")
                export.assert_called_once()
                self.assertNotIn("对话框期间新内容", observed[0])
        self.assertIn("对话框期间新内容", page.markdown())

    def test_insert_images_oversized_or_corrupt_image_never_leaks_edit_block(self):
        page = self.open("# 正文\n")
        lease = page.rich.capture_position()
        image = QImage(8, 8, QImage.Format.Format_ARGB32)
        image.fill(QColor("blue"))
        payload = {"mime": "image/png", "dataBase64": base64.b64encode(png_bytes(image)).decode("ascii")}
        with patch("mdplus_native.editor.MAX_DECODED_IMAGE_BYTES", 1):
            self.assertFalse(await_operation(self.window.insert_images([payload], page, lease)))
            self.controller.tasks.flush()
        self.assertIn("部分图片未插入", self.window.notice_label.text())
        self.assertIsNone(lease.read())
        self.assertFalse(page.is_dirty())
        self.assertFalse(page.rich.document().isUndoAvailable())
        self.assertEqual(page.headings(), [("正文", 1, 0)])
        self.append(page, "后续输入")
        self.assertTrue(page.is_dirty())
        self.assertEqual(page.headings(), [("正文后续输入", 1, 0)])
        page.rich.undo()
        self.assertEqual(page.markdown(), "# 正文\n")

    def test_mixed_image_batch_keeps_valid_images_in_one_undo_step(self):
        page = self.open("正文\n")
        lease = page.rich.capture_position()
        first = self.image("first.png", "red")
        last = self.image("last.png", "blue")
        corrupt = {"mime": "image/png", "dataBase64": base64.b64encode(first.read_bytes()[:16]).decode("ascii")}
        self.assertTrue(await_operation(self.window.insert_images([first, QImage(), corrupt, last], page, lease)))
        self.controller.tasks.flush()
        self.assertIsNone(lease.read())
        self.assertIn("部分图片未插入", self.window.notice_label.text())
        self.assertEqual([resource["image"].pixelColor(0, 0) for resource in page.rich.image_resources()],
                         [QColor("red"), QColor("blue")])
        self.assertTrue(page.is_dirty())
        page.rich.undo()
        self.assertEqual(page.markdown(), "正文\n")
        self.assertFalse(page.is_dirty())
        self.assertFalse(page.rich.document().isUndoAvailable())

    def test_close_event_skips_session_persistence_when_session_restore_disabled(self):
        self.window.startup([])
        self.controller.tasks.flush()
        self.controller.settings.update({"document-session": None})
        self.window.preferences["session_restore"] = False
        secret = self.open("# Private", "secret.md")
        self.assertIsNotNone(secret.path)
        self.window._test_exit = True
        self.assertTrue(self.window.close())
        stored = self.backend.call("load_settings")["values"].get("document-session")
        self.assertIsNone(stored)

    def test_image_library_concurrent_resolve_disk_url_adopt_and_close(self):
        from mdplus_native.images import ImageLibrary, ImageMigration

        library = ImageLibrary(self.backend, "concurrent-test")
        image = QImage(4, 4, QImage.Format.Format_ARGB32)
        image.fill(QColor("green"))
        payload = {"mime": "image/png", "dataBase64": base64.b64encode(png_bytes(image)).decode("ascii")}
        asset = library.ingest(payload, "pic.png")
        doc_path = str(self.base / "note.md")
        errors = []
        stop = threading.Event()

        def resolver():
            try:
                index = 0
                while not stop.is_set() and index < 200:
                    token = library.resolve_token(f"img_{index}.png", doc_path)
                    library.disk_url(token, f"img_{index}.png")
                    index += 1
            except Exception as err:
                errors.append(err)

        def adopter():
            try:
                for index in range(100):
                    migration = ImageMigration(
                        "![p](pic.png)",
                        replacements={asset.token: f"./assets/pic_{index}.png"},
                        images={asset.token: asset},
                    )
                    library.adopt(migration, str(self.base / f"dir_{index}" / "saved.md"))
            except Exception as err:
                errors.append(err)

        t1 = threading.Thread(target=resolver)
        t2 = threading.Thread(target=adopter)
        t1.start()
        t2.start()
        t2.join(timeout=5)
        library.close()
        stop.set()
        t1.join(timeout=5)
        self.assertEqual(errors, [])

    def test_display_resources_avoids_redundant_stash_read_and_keeps_tamper_check(self):
        picture = self.image("fast.png", "red")
        doc_path = self.base / "note.md"
        source = "![图](fast.png)\n"
        doc_path.write_text(source, encoding="utf-8")
        calls = []
        original_call = self.backend.call
        def spy(command, **params):
            calls.append(command)
            return original_call(command, **params)
        library = ImageLibrary(self.backend, "no-reread")
        try:
            with patch.object(self.backend, "call", side_effect=spy):
                resources, errors, remote = library.display_resources(source, str(doc_path))
            self.assertEqual(errors, [])
            self.assertEqual(remote, [])
            self.assertIn("fast.png", resources)
            self.assertEqual(calls.count("read_image_file"), 1)
            self.assertEqual(calls.count("stash_image"), 1)
            self.assertEqual(calls.count("read_stashed_image"), 0)
        finally:
            library.close()

        # STASH_FULL fallback must still verify disk SHA-256 on subsequent reads.
        library2 = ImageLibrary(self.backend, "stash-full-tamper")
        try:
            def stash_full(command, **params):
                if command == "stash_image":
                    raise NativeBackendError({"code": "STASH_FULL", "writeState": "unchanged", "message": "full"})
                return original_call(command, **params)
            with patch.object(self.backend, "call", side_effect=stash_full):
                resources, errors, _ = library2.display_resources(source, str(doc_path))
            self.assertEqual(errors, [])
            self.assertIn("fast.png", resources)
            # Tamper the disk image and confirm subsequent bytes() rejects it.
            self.image("fast.png", "blue")
            with self.assertRaisesRegex(ValueError, "已改变"):
                library2.bytes(library2.aliases[library2._alias("fast.png", str(doc_path))])
        finally:
            library2.close()

    def test_fast_image_urls_and_rich_edit_skip_redundant_node_spawns(self):
        import subprocess
        from mdplus_native import images as native_images
        # Ambiguous constructs must fall back cleanly to source-tools.cjs.
        ambiguous = [
            "`![code](a.png)`\n",
            "    ![indent](a.png)\n",
            "-     ![list-indent](a.png)\n",
            "$![math](a.png)$\n",
            "![ref][id]\n\n[id]: a.png\n",
            "[link](http://example.com/![fake](a.png))\n",
            "https://example.com/![fake](a.png)\n",
            "![nested ![inner](b.png)](a.png)\n",
        ]
        for md in ambiguous:
            self.assertIsNone(native_images._fast_simple_image_urls(md), md)
        self.assertEqual(native_images._fast_simple_image_urls("![中文](assets/a.png)\n"), ["assets/a.png"])

        # Rich edits in a document with code + already-loaded image must not spawn Node.
        self.image("pic.png", "green")
        source = "段落\n\n```python\nx = 1\n```\n\n![图](pic.png)\n"
        page = self.open(source, "rich-img-edit.md")
        with patch.object(subprocess, "run", side_effect=AssertionError("unexpected node spawn")):
            self.append(page, "新增文字")
            await_operation(self.controller.prepare_images(page))

    def test_open_document_coalesces_recent_and_session_settings_write(self):
        ready = Future()
        self.window.ready.connect(lambda: ready.set_result(True))
        self.window.startup()
        await_operation(ready)
        self.controller.tasks.flush()
        target = self.base / "coalesce.md"
        target.write_text("# 标题\n\n正文段落\n", encoding="utf-8")
        writes = []
        original_call = self.backend.call
        def spy(command, **params):
            if command == "save_settings":
                writes.append(params.get("values", {}))
            return original_call(command, **params)
        with patch.object(self.backend, "call", side_effect=spy):
            page = await_operation(self.window.open_document(target))
            self.controller.tasks.flush()
        self.assertIsNotNone(page)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["document-session"]["activePath"], str(page.path))
        self.assertTrue(any(item["path"] == str(page.path) for item in writes[0]["recent-files"]))

        # When session_restore is disabled, recent-files must still flush on open.
        self.window.preferences["session_restore"] = False
        target2 = self.base / "coalesce2.md"
        target2.write_text("第二篇\n", encoding="utf-8")
        writes.clear()
        with patch.object(self.backend, "call", side_effect=spy):
            page2 = await_operation(self.window.open_document(target2))
            self.controller.tasks.flush()
        self.assertEqual(len(writes), 1)
        self.assertTrue(any(item["path"] == str(page2.path) for item in writes[0]["recent-files"]))

    def test_highlight_hint_invalidates_immediately_when_content_is_edited(self):
        from PySide6.QtGui import QTextCursor
        page = self.open("第一段普通文字\n\n第二段普通文字\n", "plain-hint.md")
        doc = page.rich.document()
        hint = getattr(doc, "_mdplus_highlight_hint", None)
        self.assertIsNotNone(hint)
        self.assertEqual(hint[0], doc.revision())
        self.assertEqual(hint[1:4], (False, False, False))
        # Turn paragraph 1 into a heading and verify highlighter immediately formats it.
        page.rich.moveCursor(QTextCursor.MoveOperation.Start)
        page.rich.set_heading(1)
        self.assertNotEqual(doc._mdplus_highlight_hint[0], doc.revision())
        self.assertTrue(page.rich.code_highlighter.has_heading_rules)


class SettingsSafetyTests(unittest.TestCase):
    class Backend:
        def __init__(self, state="unchanged", repeated=False):
            self.calls = []
            self.state = state
            self.repeated = repeated
        def call(self, command, **args):
            self.calls.append((command, args))
            loads = sum(c == "load_settings" for c, _ in self.calls)
            writes = sum(c == "save_settings" for c, _ in self.calls)
            if command == "load_settings":
                return {"revision": str(loads), "values": {"other": loads}}
            if writes == 1 or self.repeated:
                raise NativeBackendError({"code": "CONFLICT", "writeState": self.state, "message": "conflict"})
            return {"revision": "written"}

    def test_only_unchanged_conflict_merges_once(self):
        backend = self.Backend()
        store = SettingsStore(backend)
        store.load()
        self.assertEqual(store.update({"own": 3}), {"other": 2, "own": 3})
        self.assertEqual([command for command, _ in backend.calls], ["load_settings", "save_settings", "load_settings", "save_settings"])
        backend = self.Backend(state="unknown")
        store = SettingsStore(backend)
        store.load()
        with self.assertRaises(NativeBackendError):
            store.update({"own": 3})
        self.assertEqual(len(backend.calls), 2)
        backend = self.Backend(repeated=True)
        store = SettingsStore(backend)
        with self.assertRaises(NativeBackendError):
            store.update({"own": 3})
        self.assertEqual(len(backend.calls), 4)

    def test_utf16_anchor_follows_insertions_and_never_splits_surrogate_pair(self):
        original = "前言🙂\n" + "中文😀" * 30 + "当前位置后文"
        offset = units(original[:original.index("当前位置")])
        anchor = text_anchor(original, offset)
        self.assertLessEqual(units(anchor["before"]), 40)
        self.assertLessEqual(units(anchor["after"]), 40)
        self.assertEqual(resolve_anchor("新插入\n" + original, anchor), offset + units("新插入\n"))
        self.assertEqual(text_anchor("🙂", 1)["offset"], 0)
        self.assertEqual(resolve_anchor("🙂", {"offset": 1}), 0)
        self.assertEqual(resolve_anchor("正文", {"offset": [], "line": {}, "column": "坏值"}), 0)
        self.assertEqual(resolve_anchor("正文", None), 0)

    def test_anchor_finds_nearest_context_deep_in_repeated_text(self):
        paragraph = "相同的段落🙂\n"
        source = paragraph * 6000
        offset = units(paragraph) * 5500
        anchor = text_anchor(source, offset)
        self.assertEqual(resolve_anchor("序" + source, anchor), offset + 1)


if __name__ == "__main__":
    unittest.main()
