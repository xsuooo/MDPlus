"""Standalone HTML keeps complete fonts and atomic output while writing in parts."""

import base64
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QSaveFile
from PySide6.QtWidgets import QApplication

from mdplus_native import exporting
from mdplus_native.editor import RichEditor


class HtmlStreamingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.cache = self.directory / "fonts"
        self.cache.mkdir()
        self.fonts = {}
        for index, stem in enumerate(("MiSans-Regular", "MiSans-Semibold", "CascadiaCode")):
            # These are encoding fixtures; font registration still uses the real
            # application fonts. Include every remainder modulo three.
            data = b"\x00\x01\x00\x00" + bytes(range(256)) * 600 + bytes(index)
            self.fonts[stem] = data
            (self.cache / f"{stem}.ttf").write_bytes(data)
        self.settings = {"body_font": "misans", "code_font": "cascadia-misans"}
        self.editor = RichEditor()
        self.source = "# 完整中文 📝\n\n输出 `代码` 与表格。\n\n| 键 | 值 |\n| --- | --- |\n| 保留 | 全部 |\n"
        self.editor.set_markdown(self.source)

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.application.processEvents()
        self.temporary.cleanup()

    def export(self, output, title="标题 📝"):
        return exporting.export_html(self.editor, output, title, fonts=self.cache, settings=self.settings)

    def test_streamed_html_matches_string_api_and_font_bytes_across_chunk_boundaries(self):
        output = self.directory / "portable.html"
        expected = exporting.render_html(
            self.editor, "标题 📝", fonts=self.cache, settings=self.settings,
        ).encode("utf-8")
        result = self.export(output)
        actual = output.read_bytes()
        self.assertEqual(actual, expected)
        self.assertEqual(result["bytes"], len(expected))
        encoded_faces = re.findall(rb'data:font/ttf;base64,([A-Za-z0-9+/=]+)', actual)
        self.assertEqual(
            [base64.b64decode(value, validate=True) for value in encoded_faces],
            list(self.fonts.values()),
        )
        self.assertIn(b"MiSans-License.pdf", actual)
        self.assertIn(b"CascadiaCode-OFL.txt", actual)
        self.assertEqual(self.editor.markdown(), self.source)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_partial_write_failure_leaves_existing_output_and_no_temporary_file(self):
        output = self.directory / "preserved.html"
        output.write_bytes(b"previous export")
        writes = []

        class FailingDevice:
            def __init__(self, path):
                self.device = QSaveFile(path)

            def __getattr__(self, name):
                return getattr(self.device, name)

            def write(self, data):
                writes.append(len(data))
                if len(writes) == 6:
                    return -1
                return self.device.write(data)

            def errorString(self):
                return "injected disk write failure"

        before = sorted(path.name for path in self.directory.iterdir())
        with patch("mdplus_native.exporting.QSaveFile", FailingDevice):
            with self.assertRaisesRegex(OSError, "injected disk write failure"):
                self.export(output)
        self.assertEqual(len(writes), 6)
        self.assertEqual(output.read_bytes(), b"previous export")
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), before)
        self.assertEqual(self.editor.markdown(), self.source)

    def test_later_invalid_font_after_written_faces_keeps_previous_file(self):
        output = self.directory / "preserved.html"
        output.write_bytes(b"previous export")
        (self.cache / "CascadiaCode.ttf").write_bytes(b"broken later font")
        with self.assertRaisesRegex(ValueError, "CascadiaCode.ttf"):
            self.export(output)
        self.assertEqual(output.read_bytes(), b"previous export")
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ["fonts", "preserved.html"])
        self.assertEqual(self.editor.markdown(), self.source)

    def test_complete_utf8_size_limit_accepts_exact_boundary_and_preserves_previous_on_overflow(self):
        output = self.directory / "bounded.html"
        content = exporting.render_html(
            self.editor, "标题 📝", fonts=self.cache, settings=self.settings,
        )
        limit = len(content.encode("utf-8"))
        self.assertGreater(limit, len(content))
        with patch("mdplus_native.exporting.MAX_HTML_BYTES", limit):
            self.assertEqual(self.export(output)["bytes"], limit)
        output.write_bytes(b"previous export")
        with patch("mdplus_native.exporting.MAX_HTML_BYTES", limit - 1):
            with self.assertRaisesRegex(ValueError, "上限"):
                self.export(output)
            with self.assertRaisesRegex(ValueError, "上限"):
                exporting.render_html(
                    self.editor, "标题 📝", fonts=self.cache, settings=self.settings,
                )
        self.assertEqual(output.read_bytes(), b"previous export")
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ["bounded.html", "fonts"])


if __name__ == "__main__":
    unittest.main()
