"""Real portable HTML/MIME and QPrinter output, including modal snapshot races."""

import base64
from contextlib import closing
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fontTools.ttLib import TTFont
from PySide6.QtCore import QMarginsF, QUrl
from PySide6.QtGui import QFontDatabase, QImage, QPageLayout, QPageSize, QTextCursor, QTextDocument
from PySide6.QtPrintSupport import QPrinter
from PySide6.QtWidgets import QApplication, QDialog
import pypdfium2 as pdfium

from mdplus_native.editor import FRAGMENT_MIME, RichEditor
from mdplus_native.exporting import export_html, export_pdf, freeze_export, print_document, render_html, selection_mime


class _Media:
    def render(self, kind, source, display=True):
        color = "#17834a" if kind == "math" else "#d74235"
        return {
            "svg": f'<svg xmlns="http://www.w3.org/2000/svg" width="140" height="48"><rect width="140" height="48" fill="{color}"/></svg>',
            "width": 140, "height": 48, "error": None,
        }


class _Images(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.svg_count = 0
        self.feed(source)

    @property
    def sources(self):
        return [tag["src"] for tag in self.tags]

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.tags.append(dict(attrs))
        elif tag == "svg":
            self.svg_count += 1


class NativeDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
        if font.is_file():
            QFontDatabase.addApplicationFont(str(font))

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.editor = RichEditor(renderer=_Media())
        self.editor.resize(900, 700)
        self.image = QImage(40, 30, QImage.Format.Format_RGB32)
        self.image.fill(0x2255DD)
        self.image_path = self.directory / "pixel.png"
        self.assertTrue(self.image.save(str(self.image_path), "PNG"))

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.application.processEvents()
        self.temporary.cleanup()

    def printer(self, name="printed.pdf", resolution=96):
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setOutputFileName(str(self.directory / name))
        printer.setResolution(resolution)
        printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        printer.setPageMargins(QMarginsF(18, 18, 18, 18), QPageLayout.Unit.Millimeter)
        return printer

    @staticmethod
    def texts(path):
        result = []
        with pdfium.PdfDocument(str(path)) as pdf:
            for index in range(len(pdf)):
                with closing(pdf[index]) as page, closing(page.get_textpage()) as text:
                    result.append(text.get_text_bounded())
        return result

    def mixed(self):
        self.editor.set_markdown(
            "# 冻结标题\n\n导出正文和 `代码`。\n\n"
            "![图片](pixel.png)\n\n$$\nx+y\n$$\n\n"
            "```mermaid\nflowchart LR\n A --> B\n```\n\n"
            "| 表格 | 内容 |\n| --- | --- |\n| 中文 | 保留 |\n",
            base_dir=self.directory,
        )

    def test_export_loads_selected_faces_before_snapshot_and_missing_font_keeps_output(self):
        from mdplus_native.fonts import ensure_selected_fonts

        self.mixed()
        before = self.editor.markdown()
        with patch("mdplus_native.exporting.ensure_selected_fonts", wraps=ensure_selected_fonts) as load:
            with freeze_export(self.editor, settings={"body_font": "wenkai", "code_font": "fira-wenkai"}):
                load.assert_called_once_with("wenkai", "fira-wenkai")
        output = self.directory / "existing.pdf"
        output.write_bytes(b"previous export")
        with patch("mdplus_native.exporting.ensure_selected_fonts", side_effect=RuntimeError("offline font missing")), \
             patch("mdplus_native.exporting._snapshot") as snapshot:
            with self.assertRaisesRegex(RuntimeError, "offline font missing"):
                export_pdf(self.editor, output)
            snapshot.assert_not_called()
        self.assertEqual(output.read_bytes(), b"previous export")
        self.assertEqual(self.editor.markdown(), before)

    def test_standalone_html_embeds_actual_selected_fonts_images_and_licenses(self):
        self.mixed()
        output = self.directory / "portable.html"
        before = self.editor.markdown()
        # This exercises real bundled/cache fonts, not dummy font bytes.
        result = export_html(
            self.editor, output, '完整 <标题>',
            settings={"body_font": "sarasa", "code_font": "jetbrains-sarasa"},
        )
        self.assertEqual(result["bytes"], output.stat().st_size)
        content = output.read_text(encoding="utf-8")
        self.assertTrue("<title>完整 &lt;标题&gt;</title>" in content)
        self.assertTrue("font-src data:" in content)
        self.assertTrue("Sarasa-OFL.txt" in content)
        self.assertTrue("JetBrainsMono-OFL.txt" in content)
        self.assertFalse('src="file:' in content)
        self.assertFalse('src="pixel.png"' in content)
        self.assertTrue(all(url.startswith("data:image/") for url in _Images(content).sources))
        self.assertEqual(len(_Images(content).sources), 1)
        self.assertEqual(_Images(content).svg_count, 2)
        faces = re.findall(r'data:font/(?:ttf|woff2);base64,([A-Za-z0-9+/=]+)', content)
        self.assertEqual(len(faces), 3)
        families = []
        for encoded in faces:
            with TTFont(io.BytesIO(base64.b64decode(encoded)), lazy=True) as font:
                families.append(font["name"].getBestFamilyName())
        self.assertTrue(any("Sarasa" in family or "更纱" in family for family in families))
        self.assertTrue(any("JetBrains" in family for family in families))
        self.assertEqual(before, self.editor.markdown())
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_inline_diagrams_share_export_fonts_without_colliding_ids_or_css(self):
        class TextMedia:
            def render(self, *_args, **_kwargs):
                return {
                    "svg": '<svg xmlns="http://www.w3.org/2000/svg" id="diagram" width="160" height="40">'
                    '<style>#diagram text,.label{font-family:"Sarasa Gothic SC";fill:#1255aa}</style>'
                    '<defs><clipPath id="bounds"><rect width="160" height="40"/></clipPath></defs>'
                    '<text class="label" x="4" y="24" clip-path="url(#bounds)">离线中文</text></svg>',
                    "width": 160, "height": 40, "error": None,
                }

        self.editor.object_renderer.renderer = TextMedia()
        self.editor.set_markdown("```mermaid\nflowchart LR\n A-->B\n```\n\n```mermaid\nflowchart LR\n C-->D\n```")
        content = render_html(self.editor, settings={"body_font": "sarasa", "code_font": "jetbrains-sarasa"})
        self.assertEqual(_Images(content).svg_count, 2)
        self.assertEqual(_Images(content).sources, [])
        self.assertIn('@font-face{font-family:"Sarasa Gothic SC"', content)
        objects = re.findall(r'<span id="(mdplus-export-media-\d+)" class="mdplus-media">(<svg.*?</svg>)</span>', content, re.S)
        self.assertEqual(len(objects), 2)
        all_ids = set()
        for scope, source in objects:
            root = ET.fromstring(source)
            self.assertIn("离线中文", "".join(root.itertext()))
            identifiers = {element.get("id") for element in root.iter() if element.get("id")}
            self.assertTrue(all_ids.isdisjoint(identifiers))
            all_ids.update(identifiers)
            for element in root.iter():
                if element.tag.endswith("}style"):
                    self.assertIn(f"#{scope} #", element.text)
                    self.assertIn(f"#{scope} .label", element.text)
                for target in re.findall(r"url\(#([^)]+)\)", " ".join(element.attrib.values())):
                    self.assertIn(target, identifiers)

    def test_html_failure_and_limit_keep_existing_file(self):
        output = self.directory / "kept.html"
        output.write_bytes(b"old export")
        self.editor.set_markdown("![missing](absent.png)", base_dir=self.directory)
        with self.assertRaisesRegex(ValueError, "absent.png"):
            export_html(self.editor, output)
        self.assertEqual(output.read_bytes(), b"old export")
        self.editor.set_markdown("合法正文")
        with patch("mdplus_native.exporting.MAX_HTML_BYTES", 12):
            with self.assertRaisesRegex(ValueError, "上限"):
                export_html(self.editor, output)
        self.assertEqual(output.read_bytes(), b"old export")
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()), ["kept.html", "pixel.png"])

    def test_real_embedded_diagram_images_survive_html_and_pdf_export(self):
        from mdplus_native.rendering import Renderer

        red = "data:image/svg+xml;base64," + base64.b64encode(
            b'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20">'
            b'<rect width="40" height="20" fill="red"/></svg>'
        ).decode("ascii")
        blue = "data:image/png;base64," + base64.b64encode(self.image_path.read_bytes()).decode("ascii")
        source = (
            f'```mermaid\nflowchart LR\n A["<img src=\'{red}\' width=\'40\' height=\'20\'/>"]\n'
            f' B@{{ img: "{blue}", h: 30, constraint: "on" }}\n A --> B\n```\n'
        )
        with Renderer() as renderer:
            self.editor.object_renderer.renderer = renderer
            self.editor.set_markdown(source)
            with freeze_export(self.editor) as snapshot:
                with patch("mdplus_native.exporting._embed_fonts", return_value=("", "")):
                    content = render_html(snapshot)
                export_pdf(snapshot, self.directory / "embedded.pdf")
        exported = re.search(r'(<svg.*?</svg>)</span>', content, re.S)
        self.assertIsNotNone(exported)
        images = [
            node for node in ET.fromstring(exported[1]).iter()
            if node.tag.endswith("}image")
        ]
        self.assertEqual(len(images), 2)
        colors = set()
        for node in images:
            url = node.get("{http://www.w3.org/1999/xlink}href", node.get("href", ""))
            self.assertTrue(url.startswith("data:image/png;base64,"))
            pixels = QImage.fromData(base64.b64decode(url.split(",", 1)[1]))
            self.assertFalse(pixels.isNull())
            colors.add(pixels.pixelColor(0, 0).name())
        self.assertEqual(colors, {"#ff0000", "#2255dd"})
        counts = {"red": 0, "blue": 0}
        with pdfium.PdfDocument(str(self.directory / "embedded.pdf")) as pdf:
            for index in range(len(pdf)):
                with closing(pdf[index]) as page, closing(page.render(scale=1.5, rev_byteorder=True)) as bitmap:
                    image = QImage(bitmap.buffer, bitmap.width, bitmap.height, bitmap.stride, QImage.Format.Format_RGB888)
                    for y in range(0, image.height(), 2):
                        for x in range(0, image.width(), 2):
                            color = image.pixelColor(x, y)
                            counts["red"] += color.red() > 230 and color.green() < 40 and color.blue() < 40
                            counts["blue"] += color.blue() > 180 and color.red() < 60 and color.green() < 120
        self.assertGreater(counts["red"], 100)
        self.assertGreater(counts["blue"], 100)
        self.assertEqual(self.editor.markdown(), source)

    def test_broken_cached_font_is_not_silently_replaced_by_another_font(self):
        output = self.directory / "kept.html"
        output.write_bytes(b"old export")
        cache = self.directory / "fonts"
        cache.mkdir()
        (cache / "MiSans-Regular.ttf").write_bytes(b"broken conversion")
        self.editor.set_markdown("字体故障保全")
        with self.assertRaisesRegex(ValueError, "字体文件损坏"):
            export_html(self.editor, output, fonts=cache)
        self.assertEqual(output.read_bytes(), b"old export")

    def test_one_snapshot_keeps_text_images_and_media_for_html_pdf_and_printer(self):
        self.mixed()
        with freeze_export(self.editor, title="冻结") as snapshot:
            self.editor.setPlainText("冻结之后输入")
            self.image.fill(0xDD2222)
            self.image.save(str(self.image_path), "PNG")
            self.editor.object_renderer.cache.clear()
            self.editor.object_renderer.renderer = None
            with patch("mdplus_native.exporting._embed_fonts", return_value=("", "")):
                content = render_html(snapshot)
            self.assertTrue("冻结之后输入" not in content)
            embedded = _Images(content).sources
            picture = next(url for url in embedded if url.startswith("data:image/png"))
            pixels = QImage.fromData(base64.b64decode(picture.split(",", 1)[1]))
            self.assertEqual(pixels.pixelColor(0, 0).name(), "#2255dd")
            export_pdf(snapshot, self.directory / "snapshot.pdf")
            print_document(snapshot, printer=self.printer(), show_dialog=False)
        for name in ("snapshot.pdf", "printed.pdf"):
            text = "".join(self.texts(self.directory / name))
            self.assertIn("冻结标题", text)
            self.assertIn("保留", text)
            self.assertNotIn("冻结之后输入", text)
        with self.assertRaisesRegex(ValueError, "已释放"):
            render_html(snapshot)

    def test_print_dialog_freezes_before_nested_event_loop_and_retains_colored_objects(self):
        self.mixed()
        editor = self.editor

        class AcceptedDialog:
            def __init__(self, *_args):
                pass

            def setWindowTitle(self, *_args):
                pass

            def setOption(self, *_args):
                pass

            def exec(self):
                editor.setPlainText("对话框期间输入")
                return QDialog.DialogCode.Accepted

        with patch("mdplus_native.exporting.QPrintDialog", AcceptedDialog):
            result = print_document(self.editor, printer=self.printer(resolution=300))
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["pages"], 1)
        output = self.directory / "printed.pdf"
        text = "".join(self.texts(output))
        self.assertIn("冻结标题", text)
        self.assertNotIn("对话框期间输入", text)
        counts = {"red": 0, "green": 0, "blue": 0}
        with pdfium.PdfDocument(str(output)) as pdf, closing(pdf[0]) as page:
            bitmap = page.render(scale=1.5, rev_byteorder=True)
            image = QImage(bitmap.buffer, bitmap.width, bitmap.height, bitmap.stride, QImage.Format.Format_RGB888).copy()
            bitmap.close()
        for y in range(0, image.height(), 3):
            for x in range(0, image.width(), 3):
                color = image.pixelColor(x, y)
                red, green, blue = color.red(), color.green(), color.blue()
                counts["red"] += red > 170 and green < 110 and blue < 110
                counts["green"] += green > 90 and red < 80 and blue < 120
                counts["blue"] += blue > 170 and red < 90 and green < 130
        for color, count in counts.items():
            self.assertGreater(count, 100, f"{color} image/object was lost on the printer path")

    def test_print_resolution_does_not_change_page_count_and_page_range_is_applied(self):
        self.editor.set_markdown("\n\n".join(f"第{number:03d}段：分页验证。" * 4 for number in range(100)))
        with freeze_export(self.editor) as snapshot:
            low = print_document(snapshot, printer=self.printer("low.pdf", 96), show_dialog=False)
            high = print_document(snapshot, printer=self.printer("high.pdf", 600), show_dialog=False)
            selected = self.printer("range.pdf", 300)
            selected.setFromTo(2, 2)
            selected.setPrintRange(QPrinter.PrintRange.PageRange)
            page = print_document(snapshot, printer=selected, show_dialog=False)
        self.assertGreater(low["pages"], 2)
        self.assertEqual(low["total_pages"], high["total_pages"])
        self.assertEqual(page["pages"], 1)
        selected_text = self.texts(self.directory / "range.pdf")
        self.assertEqual(len(selected_text), 1)
        self.assertNotIn("第000段", selected_text[0])
        self.assertEqual(
            re.findall(r"第(\d{3})段", selected_text[0]),
            re.findall(r"第(\d{3})段", self.texts(self.directory / "low.pdf")[1]),
        )

    def test_cancel_print_has_no_output_or_editor_mutation(self):
        self.mixed()
        before = self.editor.markdown()
        with patch("mdplus_native.exporting.QPrintDialog") as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            result = print_document(self.editor, printer=self.printer())
        self.assertTrue(result["cancelled"])
        self.assertFalse((self.directory / "printed.pdf").exists())
        self.assertEqual(self.editor.markdown(), before)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_selection_html_and_rich_mime_exclude_unselected_text_preserve_source_and_pixels(self):
        self.mixed()
        self.editor.textCursor().insertText("不在选区的开头\n")
        cursor = QTextCursor(self.editor.document())
        cursor.setPosition(len("不在选区的开头\n"))
        cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        before = self.editor.markdown()
        with freeze_export(self.editor, selection=True) as snapshot:
            with patch("mdplus_native.exporting._embed_fonts", return_value=("", "")):
                content = render_html(snapshot)
        self.assertTrue("不在选区的开头" not in content)
        self.assertEqual(len(_Images(content).sources), 1)
        self.assertEqual(_Images(content).svg_count, 2)
        mime = selection_mime(self.editor)
        self.assertNotIn("不在选区的开头", mime.text())
        self.assertIn("$$", mime.text())
        self.assertIn("mermaid", mime.text())
        self.assertIn("data:image/png;base64", mime.text())
        payload = json.loads(bytes(mime.data(FRAGMENT_MIME)))
        self.assertEqual(payload["markdown"], mime.text())
        self.assertEqual(len(_Images(mime.html()).sources), 3)
        self.assertEqual(self.editor.markdown(), before)

    def test_failed_media_rich_copy_still_has_plain_source_without_silent_export(self):
        class Broken:
            def render(self, *_args, **_kwargs):
                return {"error": "unsupported macro"}

        self.editor.object_renderer.renderer = Broken()
        self.editor.set_markdown("$$\nunknown\n$$")
        self.editor.selectAll()
        mime = selection_mime(self.editor)
        self.assertIn("unknown", mime.text())
        self.assertIn("<pre>", mime.html())
        with self.assertRaisesRegex(ValueError, "unsupported macro"):
            freeze_export(self.editor)

    def test_wps_clipboard_diagram_keeps_connector_at_original_display_size(self):
        from mdplus_native.rendering import Renderer

        graph = "flowchart LR\n  A[甲站] --> B[乙站]"
        source = f"$x^2+1$\n\n```mermaid\n{graph}\n```"
        with Renderer() as renderer:
            self.editor.object_renderer.renderer = renderer
            self.editor.set_markdown(source)
            self.editor.selectAll()
            for name, copy in (("Ctrl+C", self.editor.createMimeDataFromSelection),
                               ("rich copy", lambda: selection_mime(self.editor))):
                with self.subTest(copy=name):
                    mime = copy()
                    self.assertEqual(mime.text().rstrip(), source)
                    self.assertEqual(json.loads(bytes(mime.data(FRAGMENT_MIME)))["markdown"], mime.text())
                    formula, diagram = _Images(mime.html()).tags
                    self.assertTrue(formula["src"].startswith("data:image/svg+xml;base64,"))
                    self.assertEqual((diagram["alt"], diagram["width"], diagram["height"]), (graph, "360", "64"))
                    kind, data = diagram["src"].split(",", 1)
                    self.assertEqual(kind, "data:image/png;base64")
                    image = QImage.fromData(base64.b64decode(data, validate=True), "PNG")
                    self.assertFalse(image.isNull())
                    image = image.scaled(360, 64)
                    self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
                    # Between the node boxes, clear of the arrowhead at x=186..198.
                    for x in range(165, 181):
                        self.assertTrue(any(image.pixelColor(x, y).alpha() > 32 for y in range(28, 37)), x)
            with patch("mdplus_native.exporting._embed_fonts", return_value=("", "")):
                self.assertEqual(_Images(render_html(self.editor)).svg_count, 2)
            self.assertEqual(self.editor.markdown(), source)

    def test_large_clipboard_diagrams_bound_raster_without_changing_display_size(self):
        class LargeDiagram:
            def render(self, _kind, source, **_kwargs):
                width, height = map(int, source.strip().split("x"))
                return {"width": width, "height": height, "svg":
                        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1">'
                        '<rect width="1" height="1" fill="black"/></svg>'}

        self.editor.object_renderer.renderer = LargeDiagram()
        for width, height in ((32768, 64), (8192, 8192)):
            with self.subTest(size=(width, height)):
                self.editor.set_markdown(f"```mermaid\n{width}x{height}\n```")
                self.editor.selectAll()
                tag, = _Images(self.editor.createMimeDataFromSelection().html()).tags
                self.assertEqual((tag["width"], tag["height"]), (str(width), str(height)))
                image = QImage.fromData(base64.b64decode(tag["src"].split(",")[1]), "PNG")
                self.assertFalse(image.isNull())
                self.assertLessEqual(max(image.width(), image.height()), 4096)
                self.assertLessEqual(image.width() * image.height(), 2048 ** 2)
                self.assertEqual(image.width() * height, image.height() * width)


if __name__ == "__main__":
    unittest.main()
