"""Exercise actual Qt PDF painting, including custom objects and failure safety."""

import os
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QUrl
from PySide6.QtGui import QFont, QFontDatabase, QImage, QTextDocument
from PySide6.QtWidgets import QApplication

from mdplus_native.editor import RichEditor
from mdplus_native.exporting import export_pdf

try:
    import pypdfium2 as pdfium
except ImportError:
    pdfium = None


class ColoredRenderer:
    def render(self, kind, source, display=True):
        color = "#17834a" if kind == "math" else "#d74235"
        height = 56 if kind == "math" else 230
        return {
            "svg": f'<svg xmlns="http://www.w3.org/2000/svg" width="400" height="{height}"><rect x="0" y="0" width="400" height="{height}" fill="{color}"/></svg>',
            "width": 400,
            "height": height,
            "error": None,
        }


class NativePdfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        # The offscreen Windows plugin starts without system fonts. Explicitly
        # register the same real CJK font used by the interactive prototype.
        cls.font_path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
        if cls.font_path.exists():
            QFontDatabase.addApplicationFont(str(cls.font_path))

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.output = Path(self.directory.name) / "native.pdf"
        self.editor = RichEditor(renderer=ColoredRenderer())
        self.editor.setFont(QFont("Microsoft YaHei", 11))
        self.editor.resize(900, 700)

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.application.processEvents()
        self.directory.cleanup()

    @unittest.skipIf(pdfium is None, "Install validation dependency pypdfium2==5.15.2")
    def test_pdf_contains_chinese_images_and_custom_objects_on_multiple_pages(self):
        image = QImage(120, 70, QImage.Format.Format_RGB32)
        image.fill(0x2255DD)
        image_path = Path(self.directory.name) / "image.png"
        self.assertTrue(image.save(str(image_path), "PNG"))
        source = (
            "# 原生导出验证\n\n中文正文与 English text。\n\n"
            "| 项目 | 内容 |\n| --- | --- |\n| 表格 | 保留中文 |\n\n"
            "$$\nx+y\n$$\n\n"
            "![本地图片](image.png)\n\n"
            + "\n\n".join(f"段落{i:02d}：中文排版和分页验证，普通正文仍可选取。" * 3 for i in range(22))
            + "\n\n```mermaid\nflowchart LR\n A --> B\n```\n\n末尾中文完整。\n"
        )
        self.editor.set_markdown(source, base_dir=self.directory.name)
        before = self.editor.markdown()
        result = export_pdf(self.editor, self.output)
        self.assertEqual(self.editor.markdown(), before)
        self.assertFalse(self.editor.document().isUndoAvailable())
        evidence = Path(__file__).resolve().parents[1] / ".build/pdf-proof"
        evidence.mkdir(parents=True, exist_ok=True)
        combined = []
        counts = {"red": 0, "green": 0, "blue": 0}
        with pdfium.PdfDocument(str(self.output)) as pdf:
            self.assertEqual(result["pages"], len(pdf))
            self.assertGreaterEqual(len(pdf), 2)
            for index in range(len(pdf)):
                with closing(pdf[index]) as page:
                    with closing(page.get_textpage()) as text:
                        combined.append(text.get_text_bounded())
                    bitmap = page.render(scale=1.5, rev_byteorder=True)
                    self.assertEqual(bitmap.n_channels, 3)
                    rendered = QImage(
                        bitmap.buffer,
                        bitmap.width,
                        bitmap.height,
                        bitmap.stride,
                        QImage.Format.Format_RGB888,
                    ).copy()
                    self.assertTrue(rendered.save(str(evidence / f"page-{index + 1}.png"), "PNG"))
                    for y in range(0, rendered.height(), 3):
                        for x in range(0, rendered.width(), 3):
                            color = rendered.pixelColor(x, y)
                            red, green, blue = color.red(), color.green(), color.blue()
                            if red > 170 and green < 110 and blue < 110:
                                counts["red"] += 1
                            if green > 90 and red < 80 and blue < 120:
                                counts["green"] += 1
                            if blue > 170 and red < 90 and green < 130:
                                counts["blue"] += 1
                    bitmap.close()
        text = "".join(combined)
        self.assertIn("原生导出验证", text)
        self.assertIn("保留中文", text)
        self.assertIn("末尾中文完整", text)
        for number in range(22):
            self.assertIn(f"段落{number:02d}", text)
        for color, count in counts.items():
            self.assertGreater(count, 100, f"{color} custom object/image was omitted from the PDF")
        (evidence / "native.pdf").write_bytes(self.output.read_bytes())

    def test_missing_image_is_error_and_preserves_existing_output(self):
        self.output.write_bytes(b"existing document")
        self.editor.set_markdown("![missing](absent.png)", base_dir=self.directory.name)
        with self.assertRaisesRegex(ValueError, "absent.png"):
            export_pdf(self.editor, self.output)
        self.assertEqual(self.output.read_bytes(), b"existing document")

    def test_failed_render_is_error_and_preserves_existing_output(self):
        class FailedRenderer:
            def render(self, *args, **kwargs):
                return {"svg": "", "error": "unsupported TeX", "width": 20, "height": 20}

        self.editor.object_renderer.renderer = FailedRenderer()
        self.editor.set_markdown("$$\nbad\n$$")
        self.output.write_bytes(b"existing document")
        with self.assertRaisesRegex(ValueError, "unsupported TeX"):
            export_pdf(self.editor, self.output)
        self.assertEqual(self.output.read_bytes(), b"existing document")

    def test_paint_failure_cannot_replace_existing_output(self):
        self.editor.set_markdown("正文")
        self.output.write_bytes(b"existing document")
        with patch("mdplus_native.exporting._paint_pages", side_effect=OSError("paint failed")):
            with self.assertRaisesRegex(OSError, "paint failed"):
                export_pdf(self.editor, self.output)
        self.assertEqual(self.output.read_bytes(), b"existing document")
        self.assertEqual([p.name for p in Path(self.directory.name).iterdir()], ["native.pdf"])

    @unittest.skipIf(pdfium is None, "Install validation dependency pypdfium2==5.15.2")
    def test_export_uses_frozen_text_and_image_pixels(self):
        image = QImage(10, 10, QImage.Format.Format_RGB32)
        image.fill(0x2255DD)
        image.save(str(Path(self.directory.name) / "image.png"), "PNG")
        self.editor.set_markdown("冻结正文\n\n![图片](image.png)", base_dir=self.directory.name)
        from mdplus_native import exporting

        paint = exporting._paint_pages

        def change_source_after_freeze(document, device, title):
            self.editor.setPlainText("后续新输入")
            red = QImage(10, 10, QImage.Format.Format_RGB32)
            red.fill(0xDD2222)
            self.editor.document().addResource(QTextDocument.ResourceType.ImageResource, QUrl("image.png"), red)
            frozen = document.resource(QTextDocument.ResourceType.ImageResource, QUrl("image.png"))
            self.assertEqual(frozen.pixelColor(0, 0).name(), "#2255dd")
            return paint(document, device, title)

        with patch("mdplus_native.exporting._paint_pages", side_effect=change_source_after_freeze):
            export_pdf(self.editor, self.output)
        with pdfium.PdfDocument(str(self.output)) as pdf:
            with closing(pdf[0]) as page:
                with closing(page.get_textpage()) as text:
                    extracted = text.get_text_bounded()
        self.assertIn("冻结正文", extracted)
        self.assertNotIn("后续新输入", extracted)

    def test_html_export_preserves_inline_svg_literal_src_and_data_href(self):
        class SvgRenderer:
            def render(self, *args, **kwargs):
                return {
                    "svg": (
                        '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="30">'
                        '<text x="2" y="14">src="logo.png"</text>'
                        '<image href="data:image/png;base64,AAAA" width="4" height="4"/>'
                        "</svg>"
                    ),
                    "error": "",
                    "width": 80,
                    "height": 30,
                }

        from mdplus_native.exporting import export_html

        self.editor.object_renderer.renderer = SvgRenderer()
        self.editor.set_markdown(
            '```mermaid\nsequenceDiagram\nA->>B: src="logo.png"\n```\n\n'
            "[ok](https://example.com) [local](other.md)\n"
        )
        html_output = Path(self.directory.name) / "diagram.html"
        export_html(self.editor, html_output)
        markup = html_output.read_text(encoding="utf-8")
        self.assertIn('src="logo.png"', markup)
        self.assertIn('href="data:image/png;base64,AAAA"', markup)
        self.assertIn('href="https://example.com"', markup)
        self.assertNotIn('href="other.md"', markup)

    def test_dark_mode_export_uses_light_ink_and_light_specials_without_mutating_editor_cache(self):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor, QPalette
        from mdplus_native.exporting import export_html, freeze_export
        from mdplus_native.rendering import RenderedMedia

        class ThemeAwareRenderer:
            def __init__(self):
                self.calls = []
                self.theme = "dark"

            def render(self, kind, source, display=True):
                ink = "#e6e9ed" if self.theme == "dark" else "#273440"
                return RenderedMedia(svg=f'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><text fill="{ink}">x</text></svg>', width=40, height=20)

            def render_for_theme(self, kind, source, display=True, *, theme="light"):
                self.calls.append((kind, theme))
                ink = "#e6e9ed" if theme == "dark" else "#273440"
                return RenderedMedia(svg=f'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><text fill="{ink}">x</text></svg>', width=40, height=20)

        renderer = ThemeAwareRenderer()
        self.editor.object_renderer.renderer = renderer
        self.editor.object_renderer.set_appearance(("dark", "MiSans"))
        self.editor.set_markdown("# Dark Body\n\n$x^2$\n")
        # Prime dark-mode live editor cache first.
        from mdplus_native.document import SpecialNode
        node = SpecialNode("math", "x^2", False)
        live_before = self.editor.object_renderer.media(node)
        self.assertIn("#e6e9ed", live_before.svg)

        previous_palette = QApplication.palette()
        dark_palette = QPalette(previous_palette)
        dark_palette.setColor(QPalette.ColorRole.Text, QColor("#e7e8ea"))
        dark_palette.setColor(QPalette.ColorRole.WindowText, QColor("#e7e8ea"))
        dark_palette.setColor(QPalette.ColorRole.Base, QColor("#1e211b"))
        QApplication.setPalette(dark_palette)
        try:
            html_output = Path(self.directory.name) / "dark-mode-export.html"
            export_html(self.editor, html_output)
            markup = html_output.read_text(encoding="utf-8")
            self.assertIn("#273440", markup)
            self.assertNotIn("#e6e9ed", markup)
            self.assertIn(("math", "light"), renderer.calls)
            # Live dark editor cache must remain untouched.
            self.assertIn("#e6e9ed", self.editor.object_renderer.media(node).svg)

            # Verify PDF drawing renders dark ink on white paper even under dark QApplication palette.
            with freeze_export(self.editor) as snapshot:
                image = QImage(400, 300, QImage.Format.Format_RGB32)
                image.fill(Qt.GlobalColor.white)
                from mdplus_native.exporting import _draw_pages
                _draw_pages(snapshot.document, image, 400.0, 270.0, page_numbers=lambda _t: [0])
                dark_pixels = sum(
                    1
                    for y in range(image.height())
                    for x in range(image.width())
                    if image.pixelColor(x, y).lightness() < 120
                )
                self.assertGreater(dark_pixels, 20)
        finally:
            QApplication.setPalette(previous_palette)


if __name__ == "__main__":
    unittest.main()
