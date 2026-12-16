"""Decoded image ownership follows Qt lifetime, independently of Python GC."""

import base64
import gc
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QCoreApplication, QEvent, QSize, QUrl
from PySide6.QtGui import QColor, QImage, QImageReader, QTextCursor, QTextDocument
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid

from mdplus_native.application import NativeMainWindow
from mdplus_native.backend import NativeBackend
from mdplus_native.document import SpecialNode
from mdplus_native.editor import RichEditor
from mdplus_native.media import EncodedImage, png_bytes
from mdplus_native.workflows import await_operation


class Renderer:
    def render(self, *_args, **_kwargs):
        raise AssertionError("The image-only fixture must not render special objects")

    def render_many(self, requests):
        return [self.render(*request) for request in requests]


class ImageLifetimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.backend = NativeBackend(self.base / "profile")
        self.window = NativeMainWindow(Renderer(), self.backend)
        self.window.controller.external_timer.stop()
        self.window.controller.autosave_enabled = False
        self.gc_was_enabled = gc.isenabled()
        gc.disable()
        image = QImage(256, 192, QImage.Format.Format_ARGB32)
        image.fill(QColor("#345678"))
        self.assertTrue(image.save(str(self.base / "owned.png")))
        self.source = "图片前的正文\n\n![图片](owned.png)\n\n图片后的正文\n"

    def tearDown(self):
        try:
            self.window._test_exit = True
            self.window.close()
            self.window.deleteLater()
            self.backend.close()
            self.flush_deletions()
            self.temp.cleanup()
        finally:
            if self.gc_was_enabled:
                gc.enable()

    def flush_deletions(self):
        # Exercise QObject's actual deferred destruction without collecting any
        # Python cycles. Real app.exec() performs this between event callbacks.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def open_page(self, name):
        path = self.base / name
        path.write_bytes(self.source.encode("utf-8"))
        page = await_operation(self.window.open_document(path))
        self.window.controller.tasks.flush()
        self.assertIsNotNone(page)
        self.assertEqual(page.markdown(), self.source)
        self.assertEqual(len(page.rich.image_resources()), 1)
        return page

    def test_closed_page_releases_images_without_collecting_python_cycles(self):
        for cycle in range(3):
            page = self.open_page(f"close-{cycle}.md")
            cache = page.rich._known_image_resources
            images = [weakref.ref(image) for image in cache.values()]
            self.assertTrue(images)
            self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(page)))
            self.window.controller.tasks.flush()
            self.flush_deletions()
            self.assertFalse(isValid(page))
            # Deliberately keep the invalid page wrapper and cache reachable:
            # image memory must follow its Qt owner, not a later cyclic GC.
            self.assertEqual(cache, {})
            self.assertTrue(all(image() is None for image in images))
        self.assertFalse(gc.isenabled())

    def test_closing_another_page_preserves_open_page_image_undo(self):
        survivor = self.open_page("survivor.md")
        node = survivor.rich.image_nodes()[0]
        image = survivor.rich._image_resource(node["url"])
        expected = image.cacheKey()
        retained = weakref.ref(image)
        del image
        cursor = survivor.rich.textCursor()
        cursor.setPosition(node["position"])
        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        del cursor
        self.assertEqual(survivor.rich.image_nodes(), [])
        self.assertTrue(survivor.rich.document().isUndoAvailable())
        closing = self.open_page("closing.md")
        cache = closing.rich._known_image_resources
        self.assertTrue(self.window.close_tab(self.window.tabs.indexOf(closing)))
        self.window.controller.tasks.flush()
        self.flush_deletions()
        self.assertEqual(cache, {})
        self.assertIsNotNone(retained())
        self.assertEqual(retained().cacheKey(), expected)
        survivor.rich.undo()
        self.assertEqual(survivor.markdown(), self.source)
        self.assertEqual(survivor.rich.image_resources()[0]["image"].cacheKey(), expected)

    def test_detached_export_editor_releases_images_on_qt_destruction(self):
        page = self.open_page("export.md")
        snapshot = page.export_snapshot()
        cache = snapshot._known_image_resources
        images = [weakref.ref(image) for image in cache.values()]
        self.assertTrue(images)
        snapshot.deleteLater()
        self.flush_deletions()
        self.assertFalse(isValid(snapshot))
        self.assertEqual(cache, {})
        self.assertTrue(all(image() is None for image in images))
        self.assertEqual(page.markdown(), self.source)
        self.assertEqual(len(page.rich.image_resources()), 1)

    def test_raster_special_cache_releases_pixels_on_parent_destruction(self):
        class RasterRenderer:
            def render(inner_self, *_args, **_kwargs):
                return {"png": (self.base / "owned.png").read_bytes(),
                        "svg": "", "width": 256, "height": 192, "error": None}

        parent = QWidget()
        editor = RichEditor(parent=parent, renderer=RasterRenderer())
        image = weakref.ref(editor.object_renderer.media(SpecialNode("math", "x", False)).image)
        cache = editor.object_renderer.cache
        self.assertIsNotNone(image())
        parent.deleteLater()
        self.flush_deletions()
        self.assertFalse(isValid(editor))
        self.assertEqual(cache, {})
        self.assertIsNone(image())

    def test_shared_body_and_table_image_reuses_preview_until_larger_paint(self):
        image = QImage(2400, 800, QImage.Format.Format_RGB32)
        image.fill(QColor("#2288bb"))
        self.assertTrue(image.save(str(self.base / "shared.png")))
        original = (self.base / "shared.png").read_bytes()
        self.source = "![正文](shared.png)\n\n| 图片 | 文字 |\n| --- | --- |\n| ![表格](shared.png) | 内容 |\n"
        page = self.open_page("shared.md")
        editor = page.rich
        nodes = editor.image_nodes()
        self.assertEqual(len(nodes), 2)
        stored = editor._known_image_resources[nodes[0]["url"]]
        self.assertIsInstance(stored, EncodedImage)
        self.assertIs(stored, editor._known_image_resources[nodes[1]["url"]])
        self.window.resize(850, 900)
        self.window.show()
        self.app.processEvents()
        rects = [editor.image_rect(node["position"]) for node in nodes]
        self.assertGreater(rects[0].width(), rects[1].width())
        for rect in rects:
            self.assertTrue(editor.viewport().rect().contains(rect.toAlignedRect()))

        reads = []
        native_read = QImageReader.read

        def read(reader, *args):
            reads.append(reader.scaledSize())
            return native_read(reader, *args)

        def paint():
            pixels = editor.viewport().grab().toImage()
            for node in nodes:
                point = editor.image_rect(node["position"]).center().toPoint()
                self.assertEqual(pixels.pixelColor(point * pixels.devicePixelRatio()).name(), "#2288bb")

        with patch.object(QImageReader, "read", read):
            editor.image_layout.release_previews()
            paint()
            self.assertTrue(reads)
            warm_size = stored.preview.size()
            warm_key = stored.preview.cacheKey()
            reads.clear()
            for _ in range(3):
                paint()
            self.assertEqual(reads, [])
            self.assertEqual(stored.preview.cacheKey(), warm_key)

            self.window.resize(1200, 900)
            self.window.set_zoom(150)
            self.app.processEvents()
            paint()
            self.assertGreater(stored.preview.width(), warm_size.width())
            self.assertTrue(reads)
            reads.clear()
            for _ in range(3):
                paint()
            self.assertEqual(reads, [])

            page.set_source_mode(True)
            self.assertTrue(stored.preview.isNull())
            self.assertEqual(bytes(stored.data), original)
            snapshot = page.export_snapshot()
            try:
                exported = snapshot.image_resources()
                self.assertEqual(len(exported), 1)
                self.assertEqual(exported[0]["image"].size(), image.size())
                self.assertEqual(QImage.fromData(exported[0]["bytes"]).size(), image.size())
                self.assertTrue(stored.preview.isNull())
            finally:
                snapshot.deleteLater()
                self.flush_deletions()
            page.set_source_mode(False)
            self.app.processEvents()
            paint()
            self.assertFalse(stored.preview.isNull())
            self.assertTrue(reads)
        self.assertEqual(page.markdown(), self.source)
        self.assertFalse(page.is_dirty())
        self.assertFalse(editor.document().isUndoAvailable())

    def test_encoded_preview_grows_for_more_pixels_and_reuses_larger_raster(self):
        image = QImage(2400, 1000, QImage.Format.Format_RGB32)
        image.fill(QColor("#345678"))
        encoded = EncodedImage.from_bytes(png_bytes(image))
        self.assertIsInstance(encoded, EncodedImage)
        reads = []
        native_read = QImageReader.read

        def read(reader, *args):
            reads.append(reader.scaledSize())
            return native_read(reader, *args)

        with patch.object(QImageReader, "read", read):
            small = encoded.for_screen(QSize(480, 200)).cacheKey()
            self.assertEqual(len(reads), 1)
            self.assertEqual(encoded.for_screen(QSize(240, 100)).cacheKey(), small)
            self.assertEqual(len(reads), 1)
            larger = encoded.for_screen(QSize(960, 400)).cacheKey()
            self.assertNotEqual(larger, small)
            self.assertEqual(len(reads), 2)
            self.assertEqual(encoded.preview.size(), QSize(960, 400))
            self.assertEqual(encoded.for_screen(QSize(480, 200)).cacheKey(), larger)
            self.assertEqual(encoded.for_screen(QSize(960, 400)).cacheKey(), larger)
            self.assertEqual(len(reads), 2)
            encoded.for_screen(QSize(4800, 2000))
            self.assertEqual(encoded.preview.size(), image.size())
            self.assertEqual(len(reads), 3)
            encoded.for_screen(QSize(7200, 3000))
            self.assertEqual(len(reads), 3)

    def test_aliases_share_decoded_pixels_and_updates_preserve_other_resources(self):
        page = self.open_page("aliases.md")
        cache = page.rich._known_image_resources
        self.assertGreaterEqual(len(cache), 3)
        self.assertEqual(len({image.cacheKey() for image in cache.values()}), 1)
        original_key = cache["owned.png"].cacheKey()
        token = page.rich.image_nodes()[0]["url"]
        original = QImage(cache[token])
        # Modifying one value wrapper must not mutate another alias or the
        # document's stored resource; QImage detaches only the edited value.
        cache["owned.png"].fill(QColor("red"))
        self.assertNotEqual(cache["owned.png"].cacheKey(), original_key)
        self.assertEqual(cache[token].cacheKey(), original_key)
        self.assertEqual(page.rich.document().resource(
            QTextDocument.ResourceType.ImageResource, QUrl("owned.png"),
        ).pixelColor(0, 0), QColor("#345678"))
        replacement = QImage(256, 192, QImage.Format.Format_ARGB32)
        replacement.fill(QColor("green"))
        page.install_image_resources({
            "owned.png": {"dataBase64": base64.b64encode(png_bytes(replacement)).decode("ascii")},
            "other.png": {"dataBase64": base64.b64encode(png_bytes(original)).decode("ascii")},
        })
        self.assertEqual(cache[token].pixelColor(0, 0), QColor("green"))
        self.assertEqual(cache["owned.png"].cacheKey(), cache[token].cacheKey())
        self.assertEqual(cache["other.png"].pixelColor(0, 0), QColor("#345678"))
        self.assertNotEqual(cache[token].cacheKey(), cache["other.png"].cacheKey())
        self.assertEqual(original.pixelColor(0, 0), QColor("#345678"))
        self.assertEqual(page.markdown(), self.source)
        self.assertFalse(page.is_dirty())
        self.assertFalse(page.rich.document().isUndoAvailable())


if __name__ == "__main__":
    unittest.main()
