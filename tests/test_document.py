"""Behavioral probes of the actual Qt document, no browser or IPC mocks."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QMimeData, QThread
from PySide6.QtGui import QImage, QTextCursor
from PySide6.QtWidgets import QApplication

from mdplus_native import semantic
from mdplus_native.document import extract_specials, utf16_length
from mdplus_native.editor import FRAGMENT_MIME, PreparedBody, RichEditor


class FakeRenderer:
    def render(self, kind, source, display=True):
        return {
            "svg": '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="30"><rect width="120" height="30" fill="#334455"/></svg>',
            "width": 120,
            "height": 30,
            "error": None,
        }


MIXED = r"""# 中文标题 😀

普通 **粗体** 与 *斜体*，行内公式 $x^2 + y^2$。

| 项目 | 值 |
| --- | ---: |
| 公式 | 可编辑 |

- [x] 完成
- [ ] 待办

$$
\frac{a}{b} + \sqrt{x}
$$

```mermaid
flowchart LR
  A[编辑] --> B[保存]
```

```python
print("$not_math$")
```

[引用][ref]

[ref]: https://example.com "名称"
"""


class TokenizerTests(unittest.TestCase):
    def test_code_spans_fences_and_escaped_dollars_are_not_math(self):
        transformed, nodes = extract_specials("`$skip$` and \\$price and $real$\n\n```js\n'$skip$'\n```\n")
        self.assertEqual(len(nodes), 1)
        self.assertEqual(next(iter(nodes.values())).source, "real")
        self.assertIn("`$skip$`", transformed)
        self.assertIn("'$skip$'", transformed)

    def test_long_fence_and_formula_original_source_are_retained(self):
        source = "~~~~mermaid\nflowchart TD\n A --> B\n~~~~\n\n$$a+b$$\n"
        _, nodes = extract_specials(source)
        self.assertEqual([node.kind for node in nodes.values()], ["mermaid", "math"])
        self.assertEqual([node.markdown() for node in nodes.values()], ["~~~~mermaid\nflowchart TD\n A --> B\n~~~~", "$$a+b$$"])

    def test_cursor_units(self):
        self.assertEqual(utf16_length("中文😀a"), 5)


class NativeDocumentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = RichEditor(renderer=FakeRenderer())
        self.editor.resize(900, 700)
        self.editor.set_markdown(MIXED)

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        self.application.processEvents()

    def test_untouched_source_is_byte_for_byte_identical(self):
        self.assertEqual(self.editor.markdown(), MIXED)
        self.assertEqual([n["kind"] for n in self.editor.special_nodes()], ["math", "math", "mermaid"])
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_prepared_tables_are_read_once_and_remain_live_after_install(self):
        source = ("开头🙂\r\n\r\n| 左 | 右 |\r\n|:---|---:|\r\n| `a\\|b` | |\r\n\r\n"
                  "> | h |\r\n> |---|\r\n> | 中文 |\r\n\r\n结尾\r\n")
        with patch.object(semantic, "_table_string", wraps=semantic._table_string) as render_table:
            body = PreparedBody.build(source, None, {}, lambda: False, QThread.currentThread())
        self.assertLessEqual(render_table.call_count, 2)  # at most once per committed table
        self.assertEqual(len(body.tables), 2)
        self.editor.adopt_opening_body(body)
        self.assertEqual(self.editor.markdown(), source)
        first, second = self.editor.document().rootFrame().childFrames()
        for table in (first, second):
            self.assertEqual(body.tables[table.objectIndex()], semantic._group_entry([table], lambda fmt: None))
        self.assertEqual(first.cellAt(1, 1).firstCursorPosition().block().text(), "")
        self.assertEqual(second.cellAt(1, 0).firstCursorPosition().block().text(), "中文")
        first.cellAt(1, 1).firstCursorPosition().insertText("新")
        self.assertIn("新", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_reference_links_survive_neighbor_edits_but_copy_with_resolved_targets(self):
        source = "See [**bold** `code`][Doc] and [Doc][] plus [Doc] at end.\n\n[Doc]: old.md\n"
        self.editor.set_markdown(source)
        cursor = self.editor.document().find("end")
        cursor.insertText("finish")
        self.assertEqual(self.editor.markdown(), source.replace("end.", "finish."))
        self.editor.setTextCursor(self.editor.document().find("bold"))
        self.assertIn("(old.md)", self.editor.selection_markdown())
        self.assertTrue(self.editor.apply_link("other.md"))
        self.assertIn("(other.md)", self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source.replace("end.", "finish."))

    def test_portable_markdown_without_local_images_preserves_exact_source(self):
        self.assertEqual(self.editor.portable_markdown(), MIXED)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_text_edit_and_undo_preserve_all_special_payloads(self):
        cursor = self.editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("中文追加😀")
        changed = self.editor.markdown()
        self.assertIn("中文追加😀", changed)
        self.assertIn(r"$x^2 + y^2$", changed)
        self.assertIn(r"\frac{a}{b}", changed)
        self.assertIn("```mermaid", changed)
        self.assertIn('print("$not_math$")', changed)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), MIXED)
        self.editor.redo()
        self.assertIn("中文追加😀", self.editor.markdown())

    def test_source_replacement_is_one_undoable_transaction(self):
        before = self.editor.markdown()
        after = before.replace("中文标题", "修改标题").replace(r"$x^2 + y^2$", "$z+1$")
        self.editor.set_markdown(after, reset_history=False)
        self.assertEqual(self.editor.markdown(), after)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), before)
        self.editor.redo()
        self.assertEqual(self.editor.markdown(), after)

    def test_source_only_whitespace_edits_keep_distinct_undo_snapshots(self):
        versions = ["# H\n\nbody\n", "# H\n\nbody\n\n", "# H\n\nbody\n\n\n"]
        self.editor.set_markdown(versions[0])
        for source in versions[1:]:
            self.editor.set_markdown(source, reset_history=False)
            self.assertEqual(self.editor.markdown(), source)
        for source in reversed(versions[:-1]):
            self.editor.undo()
            self.assertEqual(self.editor.markdown(), source)
        self.assertFalse(self.editor.document().isUndoAvailable())
        for source in versions[1:]:
            self.editor.redo()
            self.assertEqual(self.editor.markdown(), source)

    def test_reset_import_moves_visible_cursor_and_scroll_to_start(self):
        self.editor.resize(500, 200)
        self.editor.show()
        long_source = "\n\n".join(f"Paragraph {index} $x+{index}$" for index in range(50))
        self.editor.set_markdown(long_source)
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.ensureCursorVisible()
        self.application.processEvents()
        self.assertGreater(self.editor.verticalScrollBar().value(), 0)
        self.editor.set_markdown(long_source)
        self.application.processEvents()
        self.assertEqual(self.editor.textCursor().position(), 0)
        self.assertEqual(self.editor.verticalScrollBar().value(), 0)
        self.assertFalse(self.editor.document().isUndoAvailable())

    def test_heading_formats_whole_current_paragraph_and_undoes(self):
        self.editor.set_markdown("plain text\n\nnext paragraph")
        cursor = self.editor.textCursor()
        cursor.setPosition(2)
        self.editor.setTextCursor(cursor)
        self.editor.set_heading(1)
        block = self.editor.document().begin()
        self.assertEqual(block.blockFormat().headingLevel(), 1)
        self.assertEqual(block.begin().fragment().charFormat().fontPointSize(), 24)
        self.assertEqual(block.next().blockFormat().headingLevel(), 0)
        self.assertFalse(self.editor.textCursor().hasSelection())
        self.assertEqual(self.editor.textCursor().position(), 2)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), "plain text\n\nnext paragraph")

    def test_custom_objects_survive_native_clipboard_roundtrip(self):
        self.editor.selectAll()
        mime = self.editor.createMimeDataFromSelection()
        self.assertTrue(mime.hasFormat(FRAGMENT_MIME))
        self.assertIn("$x^2 + y^2$", mime.text())
        self.assertIn("data:image/svg+xml;base64", mime.html())
        second = RichEditor(renderer=FakeRenderer())
        try:
            second.insertFromMimeData(mime)
            self.assertEqual(
                [(n["kind"], n["source"], n["display"]) for n in second.special_nodes()],
                [(n["kind"], n["source"], n["display"]) for n in self.editor.special_nodes()],
            )
            self.assertIn("可编辑", second.markdown())
            second.undo()
            self.assertEqual(second.toPlainText(), "")
            second.redo()
            self.assertEqual(len(second.special_nodes()), 3)
        finally:
            second.close()
            second.deleteLater()

    def test_adjacent_identical_formula_nodes_survive_serialization(self):
        self.editor.set_markdown("A $x$ $x$ B")
        self.assertEqual(len(self.editor.special_nodes()), 2)
        cursor = self.editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("!")
        self.assertEqual(self.editor.markdown().count("$x$"), 2)

    def test_image_insert_undo_and_self_contained_html(self):
        image = QImage(12, 8, QImage.Format.Format_RGB32)
        image.fill(0x44AA88)
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.insert_image(image)
        self.assertIn("data:image/png;base64", self.editor.markdown())
        html = self.editor.export_html()
        self.assertIn("data:image/png;base64", html)
        self.assertEqual(html.count("data:image/svg+xml;base64"), 3)
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), MIXED)

    def test_invalid_private_clipboard_cannot_crash_or_replace_document(self):
        mime = QMimeData()
        mime.setData(FRAGMENT_MIME, b'{"version":1,"markdown":42}')
        self.editor.insertFromMimeData(mime)
        self.assertEqual(self.editor.markdown(), MIXED)

    def test_invalid_formula_export_reports_failure(self):
        class BrokenRenderer:
            def render(self, kind, source, display=True):
                return {"svg": "", "width": 50, "height": 20, "error": "unsupported"}

        self.editor.object_renderer.renderer = BrokenRenderer()
        self.editor.object_renderer.cache.clear()
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.editor.export_html()
        self.assertEqual(self.editor.markdown(), MIXED)
        self.editor.selectAll()
        mime = self.editor.createMimeDataFromSelection()
        self.assertIn("flowchart LR", mime.text())
        self.assertTrue(mime.hasFormat(FRAGMENT_MIME))

    def test_empty_renderer_result_is_an_explicit_error(self):
        class EmptyRenderer:
            def render(self, kind, source, display=True):
                return {"svg": "", "width": 50, "height": 20, "error": None}

        self.editor.object_renderer.renderer = EmptyRenderer()
        self.editor.object_renderer.cache.clear()
        self.assertEqual(len(self.editor.render_errors()), 3)
        with self.assertRaisesRegex(ValueError, "未返回图片"):
            self.editor.export_html()

    def test_copy_local_image_to_different_document_keeps_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            image = QImage(10, 10, QImage.Format.Format_RGB32)
            image.fill(0xAABBDD)
            image.save(str(Path(directory) / "sample.png"), "PNG")
            self.editor.set_markdown("![图片](sample.png)", base_dir=directory)
            self.editor.selectAll()
            mime = self.editor.createMimeDataFromSelection()
            self.assertIn("data:image/png;base64", mime.text())
            second = RichEditor(renderer=FakeRenderer())
            try:
                second.insertFromMimeData(mime)
                self.assertIn("data:image/png;base64", second.export_html())
            finally:
                second.close()
                second.deleteLater()

    def test_portable_markdown_embeds_images_without_changing_live_source(self):
        with tempfile.TemporaryDirectory() as directory:
            image = QImage(10, 10, QImage.Format.Format_RGB32)
            image.fill(0xAABBDD)
            image.save(str(Path(directory) / "sample.png"), "PNG")
            source = "# Image\n\n![图片](sample.png)\n\n$x+1$\n"
            self.editor.set_markdown(source, base_dir=directory)
            portable = self.editor.portable_markdown()
            self.assertIn("data:image/png;base64", portable)
            self.assertNotIn("sample.png", portable)
            self.assertIn("$x+1$", portable)
            self.assertEqual(self.editor.markdown(), source)
            self.assertFalse(self.editor.document().isUndoAvailable())

    def test_copy_missing_image_retains_source_and_private_mime(self):
        with tempfile.TemporaryDirectory() as directory:
            self.editor.set_markdown("before ![missing](absent.png) after $x$", base_dir=directory)
            self.editor.selectAll()
            mime = self.editor.createMimeDataFromSelection()
            self.assertIn("absent.png", mime.text())
            self.assertIn("$x$", mime.text())
            self.assertTrue(mime.hasFormat(FRAGMENT_MIME))
            self.assertIn("<pre>", mime.html())
            with self.assertRaisesRegex(ValueError, "absent.png"):
                self.editor.portable_markdown()
            with self.assertRaisesRegex(ValueError, "absent.png"):
                self.editor.export_html()

    def test_adjacent_identical_local_images_are_both_portable(self):
        with tempfile.TemporaryDirectory() as directory:
            image = QImage(10, 10, QImage.Format.Format_RGB32)
            image.fill(0xAABBDD)
            image.save(str(Path(directory) / "sample.png"), "PNG")
            self.editor.set_markdown("![same](sample.png)![same](sample.png)", base_dir=directory)
            self.editor.selectAll()
            mime = self.editor.createMimeDataFromSelection()
            self.assertEqual(mime.text().count("data:image/png;base64"), 2)
            self.assertNotIn("sample.png", mime.text())

    def test_percent_svg_data_image_is_native_image_without_enabling_data_links(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="12"><rect width="24" height="12" fill="#336699"/></svg>'
        url = "data:image/svg+xml;charset=utf-8," + quote(svg, safe="")
        source = f"![native]({url})\n\n[ordinary]({url})\n\n[unsafe](javascript:alert)\n"
        self.editor.set_markdown(source)
        nodes = self.editor.image_nodes()
        self.assertEqual(len(nodes), 1)
        image = self.editor._image_resource(nodes[0]["url"])
        self.assertIsNotNone(image)
        self.assertEqual((image.width(), image.height()), (24, 12))
        self.assertEqual(self.editor.markdown(), source)
        self.assertIn(f'src="{url}"', self.editor.export_html())
        for text in ("ordinary", "unsafe"):
            self.editor.setTextCursor(self.editor.document().find(text))
            self.assertIsNone(self.editor.link_range())

    def test_svg_reference_images_keep_ordinary_reference_links_inert(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="12"><rect width="24" height="12" fill="#336699"/></svg>'
        url = "data:image/svg+xml;charset=utf-8," + quote(svg, safe="")
        source = (
            "![native][pic]\n\n![pic][]\n\n![pic]\n\n"
            "[![nested][pic]](https://example.com)\n\n[ordinary][pic]\n\n"
            "[unsafe][bad]\n\n"
            f'[pic]: {url} "image title"\n\n[bad]: javascript:alert\n'
        )
        self.editor.set_markdown(source)
        nodes = self.editor.image_nodes()
        self.assertEqual(len(nodes), 4)
        for node in nodes:
            image = self.editor._image_resource(node["url"])
            self.assertIsNotNone(image)
            self.assertEqual((image.width(), image.height()), (24, 12))
        self.assertEqual(self.editor.markdown(), source)
        html = self.editor.export_html()
        self.assertEqual(html.count(f'src="{url}"'), 4)
        self.assertIn('href="https://example.com"', html)
        self.assertNotIn(f'href="{url}"', html)
        for text in ("ordinary", "unsafe"):
            self.editor.setTextCursor(self.editor.document().find(text))
            self.assertIsNone(self.editor.link_range())
        cursor = self.editor.textCursor()
        cursor.setPosition(nodes[-1]["position"])
        self.editor.setTextCursor(cursor)
        self.assertEqual(self.editor.link_range()["href"], "https://example.com")
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        cursor.insertText(" edited")
        self.assertIn(f'[![nested]({url} "image title")](https://example.com)', self.editor.markdown())
        self.editor.undo()
        self.assertEqual(self.editor.markdown(), source)

    def test_table_serialization_cache_evicts_duplicate_group_identities(self):
        from PySide6.QtTest import QTest
        from PySide6.QtCore import Qt
        from mdplus_native import semantic
        from mdplus_native.editor import _format_node

        source = "[ref]: https://example.com\n\npara part1 part2\n"
        self.editor.set_markdown(source)
        cursor = self.editor.document().find("part1")
        cursor.setPosition(cursor.selectionStart())
        self.editor.setTextCursor(cursor)
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        QTest.keyClick(self.editor, Qt.Key.Key_Return)
        self.editor.insert_markdown("a\n\nb\n\nc")
        block1 = self.editor.document().findBlockByNumber(1)
        cursor = self.editor.textCursor()
        cursor.setPosition(block1.position())
        self.editor.setTextCursor(cursor)
        QTest.keyClick(self.editor, Qt.Key.Key_Backspace)
        block0 = self.editor.document().findBlockByNumber(0)
        cursor = self.editor.textCursor()
        cursor.setPosition(block0.position())
        cursor.setPosition(block0.position() + block0.length(), QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        _ = self.editor.markdown()
        self.editor.undo()
        first = self.editor.markdown()
        second = self.editor.markdown()
        expected = semantic.serialize(self.editor.document(), _format_node, table_cache=None)
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        self.assertEqual(second.count("[ref]: https://example.com"), 1)

    def test_fast_table_and_inline_parser_match_standard_markdown_it(self):
        from mdplus_native.editor import LocalDocument, _format_node, _node_format
        cases = [
            "| Name | Num | Notes | Code | Link |\n| :--- | ---: | :---: | --- | --- |\n| **Bold** | 1 | a \\| b | `x` | [t](u) |\n| $x^2$ | 2 | ~~del~~ | ``a ` b`` | plain |\n",
            "| A | B | C |\n| --- | --- | --- |\n| 1 |\n| 1 | 2 | 3 | 4 |\n",
            "> | A | B |\n> | :--- | ---: |\n> | 1 | 2 |\n",
            "| A | B |\n|---|---|\n| 1 | 2 |\n# Heading\n",
            "| A | B |\n|---|---|\n| 1 | 2 |\n- item\n",
            "| A | B |\n|---|---|\n| ![pic](a.png) | text |\n",
            "| A | B |\n|---|---|\n| a &amp; b | \\*lit\\* |\n| <span>hi</span> | ` space ` |\n",
            "| A | B |\n|---|---|\n| [guide][id] | ok |\n\n[id]: https://example.com\n",
            "| A | B |\n|---|---|\n| > quoted | a | b |\n",
            "| A | B |\n|---|---|\n| `a|b` | `  ` |\n",
        ]
        for source in cases:
            with self.subTest(source=source[:40]):
                std_doc = LocalDocument()
                std_doc.setLayoutEnabled(False)
                semantic.populate(std_doc, source, _node_format, _format_node, tokens=semantic.parser().parse(source))
                fast_doc = LocalDocument()
                fast_doc.setLayoutEnabled(False)
                semantic.populate(fast_doc, source, _node_format, _format_node)
                self.assertEqual(
                    semantic.serialize(fast_doc, _format_node, preserve=False),
                    semantic.serialize(std_doc, _format_node, preserve=False),
                )
                self.assertEqual(semantic.serialize(fast_doc, _format_node, preserve=True), source)
                self.assertEqual(fast_doc.toPlainText(), std_doc.toPlainText())


if __name__ == "__main__":
    unittest.main()
