"""Real engine and Qt SVG probes; no browser or placeholder diagram fixtures."""

import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from mdplus_native.rendering import MAX_SOURCE_BYTES, Renderer, _qt_svg


class NativeRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])
        if os.name == "nt":
            cls.font_id = QFontDatabase.addApplicationFont("C:/Windows/Fonts/msyh.ttc")
            if cls.font_id < 0:
                raise RuntimeError("The Chinese label probe requires Microsoft YaHei.")

    @staticmethod
    def paint(result):
        if result.error:
            raise AssertionError(result.error)
        svg = QSvgRenderer(result.svg.encode("utf-8"))
        if not svg.isValid():
            raise AssertionError("Qt rejected real engine SVG.")
        image = QImage(svg.defaultSize() * 2, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.white)
        painter = QPainter(image)
        svg.render(painter)
        painter.end()
        return image

    @staticmethod
    def dark_pixels(image, left, top, right, bottom):
        return sum(
            image.pixelColor(x, y).lightness() < 128
            for x in range(left, min(right, image.width()))
            for y in range(top, min(bottom, image.height()))
        )

    def test_real_formula_paths_and_fraction_are_painted(self):
        with Renderer() as renderer:
            result = renderer.render("math", r"\frac{1}{2}+\sqrt{x^2+1}")
        self.assertIsNone(result.error)
        self.assertIn("<path", result.svg)
        self.assertNotIn("currentColor", result.svg)
        self.assertGreater(result.width, 100)
        self.assertGreater(result.height, 35)
        image = self.paint(result)
        self.assertGreater(self.dark_pixels(image, 0, 0, image.width(), image.height()), 300)

    def test_formula_error_does_not_poison_neighbor_and_macros_do_not_leak(self):
        with Renderer() as renderer:
            result = renderer.render_many(
                [
                    ("math", r"\newcommand{\privateMacro}{z}\privateMacro", True),
                    ("math", r"\privateMacro", True),
                    ("math", r"\frac{a}{b}", True),
                    ("math", r"\href{https://example.com}{x}", False),
                ]
            )
        self.assertIsNone(result[0].error)
        self.assertIn("Undefined control sequence", result[1].error)
        self.assertIsNone(result[2].error)
        # Production KaTeX trust:false paints the command name in red.
        self.assertIsNone(result[3].error)
        self.assertNotIn("href=", result[3].svg)
        self.assertIn("#cc0000", result[3].svg)

    def test_math_batch_and_cache_do_not_leave_repeated_worker_launches(self):
        with Renderer() as renderer:
            requests = [("math", "x^2", False), ("math", "a+b", True), ("math", "x^2", False)]
            first = renderer.render_many(requests)
            self.assertIs(first[0], first[2])
            self.assertEqual(renderer.diagnostics()["math_worker_launches"], 1)
            second = renderer.render_many(requests)
            self.assertIs(first[0], second[0])
            self.assertEqual(renderer.diagnostics()["math_worker_launches"], 1)
            self.assertEqual(renderer.diagnostics()["cache_entries"], 2)

    def test_chinese_flowchart_labels_are_visible_inside_unfilled_nodes(self):
        source = "flowchart LR\n A[原生编辑] --> B[保留原码] --> C[独立导出]"
        with Renderer() as renderer:
            result = renderer.render("mermaid", source)
            self.assertEqual(renderer.diagnostics()["math_worker_launches"], 0)
        self.assertIsNone(result.error)
        self.assertNotIn("foreignObject", result.svg)
        root = ET.fromstring(result.svg)
        self.assertIn("原生编辑", "".join(root.itertext()))
        image = self.paint(result)
        # The unadapted Qt output had black node fills and labels above the boxes.
        # Check labels in the middle of each node, away from borders and arrows.
        for left, right in ((80, 260), (464, 644), (848, 1028)):
            dark = self.dark_pixels(image, left, 40, right, 80)
            self.assertGreater(dark, 80)
            self.assertLess(dark, (right - left) * 40 // 3)

    def test_multiline_and_sequence_text_survive_svg_adaptation(self):
        with Renderer() as renderer:
            results = renderer.render_many(
                [
                    ("mermaid", 'flowchart TD\n A["第一行<br/>第二行"] -->|发送| B[Done]', True),
                    (
                        "mermaid",
                        "sequenceDiagram\n participant A as 中文用户\n participant B as 编辑器\n"
                        " A->>B: 你好，世界\n B-->>A: 已保存",
                        True,
                    ),
                ]
            )
        for result in results:
            self.assertIsNone(result.error)
            image = self.paint(result)
            self.assertGreater(self.dark_pixels(image, 0, 0, image.width(), image.height()), 200)
        root = ET.fromstring(results[0].svg)
        rows = [
            element
            for element in root.iter()
            if element.tag.endswith("}text") and "第一行" in "".join(element.itertext())
        ]
        self.assertEqual(len(rows), 1)
        self.assertGreater(float(rows[0].get("y")), 0)
        self.assertIn("已保存", results[1].svg)

    def test_bad_diagram_is_explicit_error_and_next_diagram_still_renders(self):
        with Renderer() as renderer:
            invalid = renderer.render("mermaid", "not-a-diagram\n ???")
            valid = renderer.render("mermaid", "flowchart LR\n A --> B")
        self.assertTrue(invalid.error)
        self.assertFalse(invalid.svg)
        self.assertIsNone(valid.error)

    def test_unsupported_html_svg_is_rejected_instead_of_missing_labels(self):
        with self.assertRaisesRegex(ValueError, "foreignObject"):
            _qt_svg(
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 20">'
                '<foreignObject x="0" y="0" width="100" height="20">标签</foreignObject></svg>'
            )

    def test_preview_admission_errors_are_local_and_cache_has_fixed_bounds(self):
        with Renderer(cache_entries=2, cache_bytes=16384) as renderer:
            oversized_source = "中" * (MAX_SOURCE_BYTES // 3 + 1)
            oversized, valid = renderer.render_many(
                [("mermaid", oversized_source, True), ("math", "x", False)]
            )
            self.assertIn("preview limit", oversized.error)
            self.assertIsNone(valid.error)
            for source in ("y", "z", "a"):
                self.assertIsNone(renderer.render("math", source, False).error)
            stats = renderer.diagnostics()
            self.assertLessEqual(stats["cache_entries"], 2)
            self.assertLessEqual(stats["cache_bytes"], 16384)

    def test_timed_out_node_worker_is_terminated_and_reaped(self):
        children = []
        real_popen = subprocess.Popen

        def launch(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child

        with patch("mdplus_native.rendering.subprocess.Popen", side_effect=launch):
            with Renderer(timeout_seconds=0.001) as renderer:
                result = renderer.render("math", r"\frac{1}{2}")
        self.assertIn("exceeded", result.error)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())

    def test_close_releases_cache_and_rejects_new_work(self):
        renderer = Renderer()
        result = renderer.render("mermaid", "flowchart LR\n A --> B")
        self.assertIsNone(result.error)
        renderer.close()
        self.assertEqual(renderer.diagnostics()["cache_bytes"], 0)
        self.assertTrue(renderer.diagnostics()["closed"])
        with self.assertRaisesRegex(RuntimeError, "closed"):
            renderer.render("math", "x")
        renderer.close()

    def test_math_batch_isolates_invalid_item_and_skips_caching_transient_timeouts(self):
        import json as _json
        import subprocess as _sub

        good_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10" width="20" height="10"><rect width="20" height="10"/></svg>'
        fake_stdout = _json.dumps([
            {"svg": good_svg, "width": 20, "height": 10},
            {"svg": "<svg>broken-unclosed", "width": 20, "height": 10},
        ]).encode("utf-8")
        completed = _sub.CompletedProcess(["node"], 0, stdout=fake_stdout, stderr=b"")
        with Renderer() as renderer:
            with patch("mdplus_native.rendering.subprocess.run", return_value=completed):
                results = renderer.render_many([("math", "a+b", False), ("math", "bad+svg", False)])
            self.assertIsNone(results[0].error)
            self.assertIsNotNone(results[1].error)

            # Transient timeout errors must NOT be permanently cached.
            calls = []
            def flaky(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    raise _sub.TimeoutExpired(cmd="node", timeout=1)
                return _sub.CompletedProcess(
                    ["node"], 0,
                    stdout=_json.dumps([{"svg": good_svg, "width": 20, "height": 10}]).encode("utf-8"),
                    stderr=b"",
                )
            with patch("mdplus_native.rendering.subprocess.run", side_effect=flaky):
                first = renderer.render("math", "transient_test", False)
                second = renderer.render("math", "transient_test", False)
            self.assertIsNotNone(first.error)
            self.assertIsNone(second.error)
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
