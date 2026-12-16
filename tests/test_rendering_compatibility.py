"""Compatibility regressions inspect the pixels Qt actually paints."""

import base64
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from mdplus_native.rendering import Renderer, _qt_svg


class RenderingCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        if os.name == "nt":
            QFontDatabase.addApplicationFont("C:/Windows/Fonts/msyh.ttc")
        cls.corpus = json.loads(
            (Path(__file__).resolve().parents[1] / "fixtures/rendering-corpus.json").read_text(encoding="utf-8")
        )
        cls.diagrams = {case["id"]: case["source"] for case in cls.corpus["diagrams"]}

    @staticmethod
    def paint(svg, background="white", maximum=1600):
        renderer = QSvgRenderer(svg.encode("utf-8"))
        if not renderer.isValid():
            raise AssertionError("Qt rejected the generated SVG.")
        size = renderer.defaultSize() * 2
        if max(size.width(), size.height()) > maximum:
            size.scale(maximum, maximum, Qt.AspectRatioMode.KeepAspectRatio)
        image = QImage(size, QImage.Format.Format_ARGB32)
        image.fill(QColor(background))
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        return image

    @staticmethod
    def count(image, predicate, left=0, right=None):
        return sum(
            predicate(image.pixelColor(x, y))
            for x in range(left, image.width() if right is None else right)
            for y in range(image.height())
        )

    def test_all_representative_families_and_formulae_paint_visible_content(self):
        with Renderer() as renderer:
            for group, kind in (("diagrams", "mermaid"), ("formulae", "math")):
                for case in self.corpus[group]:
                    with self.subTest(kind=kind, case=case["id"]):
                        result = renderer.render(kind, case["source"], case.get("display", True))
                        self.assertIsNone(result.error)
                        image = self.paint(result.svg, maximum=400)
                        self.assertGreater(self.count(image, lambda color: color.lightness() < 235), 10)

    def test_equation_tags_and_multiline_tags_paint_with_their_equations(self):
        with Renderer() as renderer:
            for source in (
                r"E=mc^2\tag{1}",
                r"\begin{align}a&=b+c\tag{A}\\d&=e\tag{B}\end{align}",
                r"x=y\tag*{custom}",
            ):
                with self.subTest(source=source):
                    result = renderer.render("math", source)
                    self.assertIsNone(result.error)
                    image = self.paint(result.svg)
                    dark = lambda color: color.lightness() < 128
                    self.assertGreater(self.count(image, dark, image.width() // 3, 2 * image.width() // 3), 100)
                    self.assertGreater(self.count(image, dark, 9 * image.width() // 10), 80)
                    root = ET.fromstring(result.svg)
                    self.assertIn("viewBox", root.attrib)
                    self.assertFalse(any(element.tag.endswith("}svg") for element in list(root.iter())[1:]))
                    if r"\tag{A}" in source:
                        glyphs = {element.get("data-c") for element in root.iter()}
                        self.assertTrue({"41", "42"}.issubset(glyphs), "The two explicit tags must retain A and B.")

    def test_raisebox_keeps_text_and_the_requested_baseline_shift(self):
        with Renderer() as renderer:
            flat, raised = renderer.render_many([
                ("math", r"x+\raisebox{0em}{hello}", False),
                ("math", r"x+\raisebox{0.7em}{hello}", False),
            ])
        for result in (flat, raised):
            self.assertIsNone(result.error)
            self.assertGreater(self.count(self.paint(result.svg), lambda color: color.lightness() < 128), 100)
        self.assertAlmostEqual(flat.width, raised.width, delta=0.1)
        self.assertGreater(raised.height, flat.height + 5)

    def test_katex_global_and_local_macro_scope_and_untrusted_commands_match_production(self):
        requests = [
            (r"{\gdef\RR{\mathbb{R}}}\RR", True),
            (r"\RR", False),
            (r"\def\local{a}{\def\local{b}\local}\local", True),
            (r"\local", False),
            (r"\href{javascript:alert(1)}{unsafe}", True),
            (r"\htmlClass{untrusted}{x}", True),
            (r"\mdplusNativeTagTree", False),
        ]
        with Renderer() as renderer:
            results = renderer.render_many([("math", source, False) for source, _valid in requests])
            reference = renderer.render("math", "ba", False)
        for (source, valid), result in zip(requests, results):
            with self.subTest(source=source):
                if valid:
                    self.assertIsNone(result.error)
                    self.assertNotIn("javascript:", result.svg)
                    self.assertNotIn("href=", result.svg)
                    self.assertGreater(self.count(self.paint(result.svg), lambda color: color.lightness() < 128), 30)
                else:
                    self.assertIn("Undefined control sequence", result.error)
        self.assertAlmostEqual(results[2].width, reference.width, delta=0.1)
        for result in results[4:6]:
            self.assertIn("#cc0000", result.svg)

    def test_smash_lap_and_empty_math_remain_visible_or_valid(self):
        with Renderer() as renderer:
            for source in (r"\smash{\frac{a}{b}}", r"\mathllap{a+b+c}", r"\raisebox{-0.7em}{hello}"):
                with self.subTest(source=source):
                    result = renderer.render("math", source)
                    self.assertIsNone(result.error)
                    self.assertGreater(result.width, 8)
                    self.assertGreater(result.height, 8)
                    self.assertGreater(self.count(self.paint(result.svg), lambda color: color.lightness() < 128), 80)
            for source in ("", r"\gdef\local{a}"):
                self.assertIsNone(renderer.render("math", source).error)

    def test_html_labels_keep_multiline_bold_and_italic_text(self):
        with Renderer() as renderer:
            result = renderer.render("mermaid", self.diagrams["flowchart-html"])
        self.assertIsNone(result.error)
        root = ET.fromstring(result.svg)
        labels = [element for element in root.iter() if element.tag.endswith("}text")]
        self.assertTrue(any("加粗" in "".join(element.itertext()) and element.get("font-weight") == "700" for element in labels))
        self.assertTrue(any("斜体" in "".join(element.itertext()) and element.get("font-style") == "italic" for element in labels))
        self.assertNotIn("&lt;b&gt;", result.svg)
        rows = [element for element in labels if (element.text or "") in {"第一行", "第二行"}]
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0].get("y"), rows[1].get("y"))
        self.assertGreater(self.count(self.paint(result.svg), lambda color: color.lightness() < 128), 200)

    def test_static_html_mark_links_tables_and_lists_keep_visible_content(self):
        labels = {
            "mark": "<mark>Highlighted</mark>",
            "link": "<a href='https://example.com'>Linked label</a>",
            "table": "<table><tr><td>One</td><td>Two</td></tr><tr><td>Three</td><td>Four</td></tr></table>",
            "list": "<ul><li>First</li><li>Second</li></ul>",
        }
        with Renderer() as renderer:
            results = {
                name: renderer.render("mermaid", f'flowchart LR\n A["{label}"]')
                for name, label in labels.items()
            }
        for name, result in results.items():
            with self.subTest(label=name):
                self.assertIsNone(result.error)
                self.assertNotIn("foreignObject", result.svg)
                self.assertGreater(self.count(self.paint(result.svg), lambda color: color.lightness() < 128), 100)
        highlighted = self.paint(results["mark"].svg)
        self.assertGreater(self.count(highlighted, lambda color: color.red() > 230 and color.green() > 230 and color.blue() < 30), 200)
        link = self.paint(results["link"].svg)
        self.assertGreater(self.count(link, lambda color: color.blue() > 180 and color.red() < 40 and color.green() < 40), 100)
        link_root = ET.fromstring(results["link"].svg)
        self.assertFalse(any(element.get("href") for element in link_root.iter()))
        self.assertTrue(any(element.tag.endswith("}polyline") for element in link_root.iter()), "The link underline must be drawn.")
        table_text = {
            element.text: (float(element.get("x")), float(element.get("y")))
            for element in ET.fromstring(results["table"].svg).iter()
            if element.tag.endswith("}text") and element.text in {"One", "Two", "Three", "Four"}
        }
        self.assertEqual(len(table_text), 4)
        self.assertLess(table_text["One"][0], table_text["Two"][0])
        self.assertLess(table_text["One"][1], table_text["Three"][1])
        list_rows = {
            element.text: float(element.get("y"))
            for element in ET.fromstring(results["list"].svg).iter()
            if element.tag.endswith("}text") and element.text in {"First", "Second"}
        }
        self.assertLess(list_rows["First"], list_rows["Second"])

    @staticmethod
    def data_image(color="red", width=40, height=20, content=None):
        body = content if content is not None else f'<rect width="{width}" height="{height}" fill="{color}"/>'
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">{body}</svg>'
        return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")

    def test_html_and_image_nodes_paint_embedded_pixels_and_keep_natural_aspect_ratio(self):
        red, blue = self.data_image("red"), self.data_image("blue", 20, 40)
        html_source = f'flowchart LR\n A["<img src=\'{red}\' width=\'40\' height=\'20\'/>"]'
        node_source = (
            f'flowchart LR\n A@{{ img: "{red}", label: "Red", h: 20, constraint: "on" }}\n'
            f' B@{{ img: "{blue}", label: "Blue", h: 40, constraint: "on" }}\n A --> B'
        )
        with patch("mdplus_native.remote_images.RemoteImages._download", side_effect=AssertionError("Embedded images must not access the network")):
            with Renderer() as renderer:
                html_result, node_result = renderer.render_many([
                    ("mermaid", html_source, True), ("mermaid", node_source, True),
                ])
                self.assertIs(renderer.render("mermaid", node_source), node_result)
        red_pixel = lambda color: color.red() > 230 and color.green() < 30 and color.blue() < 30
        blue_pixel = lambda color: color.blue() > 230 and color.green() < 30 and color.red() < 30
        for result in (html_result, node_result):
            self.assertIsNone(result.error)
            self.assertGreater(self.count(self.paint(result.svg), red_pixel), 400)
            self.assertNotIn("mdplus-native-embedded", result.svg)
            for element in ET.fromstring(result.svg).iter():
                if element.tag.endswith("}image"):
                    self.assertTrue(element.get("{http://www.w3.org/1999/xlink}href", "").startswith("data:image/png;base64,"))
        painted = self.paint(node_result.svg)
        self.assertGreater(self.count(painted, red_pixel, 0, painted.width() // 2), 400)
        self.assertGreater(self.count(painted, blue_pixel, painted.width() // 2), 400)
        groups = {
            element.get("data-id"): element for element in ET.fromstring(node_result.svg).iter()
            if element.get("data-et") == "node"
        }
        for identifier, dimensions in (("A", (40, 20)), ("B", (20, 40))):
            image = next(element for element in groups[identifier].iter() if element.tag.endswith("}image"))
            self.assertEqual((float(image.get("width")), float(image.get("height"))), dimensions)
        self.assertIn(red, node_source)
        self.assertIn(blue, node_source)

    def test_invalid_or_external_embedded_images_are_local_failures(self):
        invalid = (
            "data:image/png;base64,YnJva2Vu",
            self.data_image(content='<script>run()</script>'),
            self.data_image(content='<image href="https://example.com/picture.png" width="40" height="20"/>'),
            self.data_image(width=100000, height=100000),
            "https://example.com/picture.png",
        )
        with patch("mdplus_native.remote_images.RemoteImages._download", side_effect=AssertionError("No external diagram fetch")):
            with Renderer() as renderer:
                for url in invalid:
                    with self.subTest(url=url[:80]):
                        result = renderer.render("mermaid", f'flowchart LR\n A["<img src=\'{url}\'/>"]')
                        self.assertTrue(result.error)
                        self.assertFalse(result.svg)
                good = renderer.render("mermaid", f'flowchart LR\n A@{{ img: "{self.data_image()}", h: 20, constraint: "on" }}')
        self.assertIsNone(good.error)
        self.assertGreater(self.count(self.paint(good.svg), lambda color: color.red() > 230 and color.green() < 30), 400)

    def test_embedded_images_share_a_bounded_decode_budget(self):
        red, blue = self.data_image("red", 16, 16), self.data_image("blue", 16, 16)
        with patch("mdplus_native.rendering.MAX_CACHE_BYTES", 1400):
            with Renderer() as renderer:
                oversized = renderer.render(
                    "mermaid",
                    f'flowchart LR\n A@{{ img: "{red}" }}\n B@{{ img: "{blue}" }}',
                )
                valid = renderer.render("mermaid", f'flowchart LR\n A@{{ img: "{red}" }}')
        self.assertTrue(oversized.error)
        self.assertIsNone(valid.error)

    def test_animated_edges_keep_dash_pixels_and_css_keyframes(self):
        source = (
            '<svg xmlns="http://www.w3.org/2000/svg" id="diagram" viewBox="0 0 200 30">'
            '<style>#diagram .edge-animation-fast{stroke-dasharray:9,5!important;stroke-dashoffset:900;animation:dash 20s linear infinite;}'
            '#diagram .edge-pattern-solid{stroke-dasharray:0;}'
            '@keyframes dash{to{stroke-dashoffset:0;}}</style>'
            '<path class="edge-animation-fast edge-pattern-solid" d="M10 15L190 15" fill="none" stroke="black" stroke-width="2"/></svg>'
        )
        adapted, _width, _height = _qt_svg(source)
        self.assertIn("@keyframes dash", adapted)
        image = self.paint(adapted)
        line = [image.pixelColor(x, 30).lightness() < 128 for x in range(25, 375)]
        self.assertGreater(sum(line), 150)
        self.assertGreater(len(line) - sum(line), 70)
        self.assertGreater(sum(left != right for left, right in zip(line, line[1:])), 10)
        with Renderer() as renderer:
            for speed in ("fast", "slow"):
                result = renderer.render("mermaid", f"flowchart LR\n A edge@--> B\n edge@{{ animation: {speed} }}")
                self.assertIsNone(result.error)
                root = ET.fromstring(result.svg)
                self.assertTrue(any(f"edge-animation-{speed}" in element.get("class", "").split() for element in root.iter()))
                self.assertIn("@keyframes dash", result.svg)

    def test_embedded_formula_paths_do_not_gain_black_strokes(self):
        # A large triangle inside a native formula label exposes Qt's SVG ->
        # QSvgGenerator round-trip bug: no-stroke paths used to become black blobs.
        source = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
            '<style>.node path {stroke:black;stroke-width:3;}</style><g class="node">'
            '<foreignObject width="100" height="100">'
            '<div xmlns="http://www.w3.org/1999/xhtml" style="text-align:center;">'
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1" width="100" height="100">'
            '<path d="M.25 .25L.75 .25L.75 .75Z" fill="#333333" stroke="none" style="fill:#333333;stroke:none;stroke-width:1"/>'
            '</svg></div></foreignObject></g></svg>'
        )
        adapted, _width, _height = _qt_svg(source)
        image = self.paint(adapted)
        self.assertEqual(image.pixelColor(20, 20).name(), "#ffffff")
        self.assertEqual(image.pixelColor(120, 80).name(), "#333333")
        self.assertLess(self.count(image, lambda color: color.lightness() < 128), image.width() * image.height() // 5)
        self.assertNotIn("<image", adapted)
        with Renderer() as renderer:
            result = renderer.render("mermaid", self.diagrams["formula-label"])
        self.assertIsNone(result.error)
        self.assertNotIn("$$", result.svg)
        self.assertNotIn("foreignObject", result.svg)
        self.assertGreater(result.svg.count("<path"), 5)

    def test_journey_and_kanban_keep_their_visible_labels(self):
        with Renderer() as renderer:
            for name, labels in (("journey", ("打开文稿", "写作", "导出")), ("kanban", ("待办", "编辑器", "完成", "Rust 核心"))):
                result = renderer.render("mermaid", self.diagrams[name])
                self.assertIsNone(result.error)
                visible_text = "".join(
                    element.text or ""
                    for element in ET.fromstring(result.svg).iter()
                    if element.tag.endswith(("}text", "}tspan"))
                ).replace("\xa0", " ")
                for label in labels:
                    self.assertIn(label, visible_text)
                self.assertNotIn("foreignObject", result.svg)
                self.assertNotIn("<switch", result.svg)
                self.assertGreater(self.count(self.paint(result.svg), lambda color: color.lightness() < 128), 200)

    def test_architecture_icons_are_painted_inside_nested_viewports(self):
        with Renderer() as renderer:
            result = renderer.render("mermaid", self.diagrams["architecture"])
        self.assertIsNone(result.error)
        image = self.paint(result.svg)
        self.assertGreater(
            self.count(image, lambda color: color.blue() > 150 and color.red() < 40 and 80 < color.green() < 180),
            1000,
        )

    def test_hsl_float_rgb_and_opacity_keep_actual_fill_colors(self):
        source = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 90 30">'
            '<style>.green{fill:hsl(120,100%,50%)!important;}</style>'
            '<rect class="green" width="30" height="30"/>'
            '<rect x="30" width="30" height="30" style="fill:rgb(10.4,20.4,30.4)!important"/>'
            '<rect x="60" width="30" height="30" fill="rgba(255,0,0,0.5)"/></svg>'
        )
        adapted, _width, _height = _qt_svg(source)
        image = self.paint(adapted)
        self.assertEqual(image.pixelColor(20, 20).name(), "#00ff00")
        self.assertEqual(image.pixelColor(80, 20).name(), "#0a141e")
        pink = image.pixelColor(140, 20)
        self.assertEqual(pink.red(), 255)
        self.assertAlmostEqual(pink.green(), 128, delta=1)
        self.assertAlmostEqual(pink.blue(), 128, delta=1)

    def test_theme_and_font_choose_correct_cached_geometry_and_formula_ink(self):
        with Renderer() as renderer:
            light = renderer.render("mermaid", self.diagrams["flowchart"])
            light_math = renderer.render("math", "x+y")
            self.assertFalse(renderer.set_theme("light"))
            self.assertTrue(renderer.set_theme("dark"))
            self.assertEqual(renderer.diagnostics()["cache_entries"], 2)
            dark = renderer.render("mermaid", self.diagrams["flowchart"])
            dark_math = renderer.render("math", "x+y")
            self.assertNotEqual(light.svg, dark.svg)
            self.assertNotEqual(light_math.svg, dark_math.svg)
            self.assertEqual(renderer.diagnostics()["math_worker_launches"], 1)
            self.assertGreater(self.count(self.paint(dark_math.svg, "black"), lambda color: color.lightness() > 128), 80)
            self.assertTrue(renderer.set_font_family("SimSun"))
            changed = renderer.render("mermaid", self.diagrams["flowchart"])
            self.assertIsNone(changed.error)
            self.assertIn("SimSun", changed.svg)
            self.assertIsNot(changed, dark)
            self.assertFalse(renderer.set_font_family("SimSun"))
            renderer.set_font_family("Microsoft YaHei")
            self.assertIs(renderer.render("mermaid", self.diagrams["flowchart"]), dark)
            renderer.set_theme("light")
            self.assertIs(renderer.render("mermaid", self.diagrams["flowchart"]), light)
            self.assertEqual(renderer.diagnostics()["native_diagram_renders"], 3)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            renderer.set_theme("light")

    def test_unsupported_active_html_remains_an_explicit_local_failure(self):
        for payload in (
            '<div xmlns="http://www.w3.org/1999/xhtml" onclick="run()">label</div>',
            '<div xmlns="http://www.w3.org/1999/xhtml"><iframe src="https://example.com"/></div>',
            '<div xmlns="http://www.w3.org/1999/xhtml" style="background:url(https://example.com)">label</div>',
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    _qt_svg(
                        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 20">'
                        f'<foreignObject width="100" height="20">{payload}</foreignObject></svg>'
                    )


if __name__ == "__main__":
    unittest.main()
