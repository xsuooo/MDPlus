"""Exercise writing commands through the real window's focus and Qt shortcuts."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QInputMethodEvent, QKeyEvent, QKeySequence, QPalette, QTextCursor, QTextTable, QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QFrame, QToolButton, QWidget

from mdplus_native.application import NativeMainWindow
from mdplus_native.backend import NativeBackend
from mdplus_native import semantic
from mdplus_native.dialogs import SaveChangesDialog, SaveDecision
from mdplus_native.document import SpecialNode
from mdplus_native.exporting import freeze_export
from mdplus_native.frame_clock import FrameClock
from mdplus_native.preferences import APPEARANCES, apply_preferences, palette_for
from mdplus_native.theme_transition import capture_theme
from mdplus_native.workflows import await_operation


class Renderer:
    def render(self, kind, source, display=True):
        return {"svg": '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>',
                "width": 20, "height": 20, "error": None}

    def render_many(self, requests):
        return [self.render(*request) for request in requests]


class NativeWritingShellTests(unittest.TestCase):
    def test_clock_binds_the_native_handle_when_a_hidden_window_is_shown(self):
        window = QWidget()
        clock = FrameClock(window)
        self.assertIsNone(window.windowHandle())
        window.show()
        self.app.processEvents()
        self.assertIs(clock.handle, window.windowHandle())
        self.assertIs(clock.screen, window.screen())
        self.assertIn(clock.screen, clock.outputs)
        self.assertFalse(clock.timer.isActive())
        window.close()
        window.deleteLater()

    def test_theme_and_material_change_keep_document_versions_and_first_input(self):
        first = self.page("[link](https://example.org)\n")
        second = self.page("`code`\n")
        win = self.window
        apply_preferences(win, win.pages(), win.preferences)
        self.app.processEvents()
        versions = [win.controller.runtime(p).content_version for p in (first, second)]
        win.change_appearance("theme", "dark")
        self.assertEqual(win.preferences["theme"], "dark")
        self.assertEqual([win.controller.runtime(p).content_version for p in (first, second)], versions)
        self.assertTrue(second.rich.code_highlighter.dark)
        if win.theme_reveal:
            QTest.keyClick(second.rich, Qt.Key.Key_X)
            self.assertIsNone(win.theme_reveal)
            self.assertIn("x", second.markdown())
            second.rich.undo()
        win.tabs.setCurrentWidget(first)
        self.app.processEvents()
        self.assertTrue(first.rich.code_highlighter.dark)
        self.assertEqual(win.controller.runtime(first).content_version, versions[0])
        self.assertFalse(first.is_dirty())
        self.assertEqual(win.preferences["material"], "solid")
        self.assertEqual(win.effective_material, "solid")

    def test_theme_cycles_refresh_active_and_inactive_palette_and_can_interrupt_reveal(self):
        win = self.window
        page = self.page("主题切换不应改写正文")
        original = page.markdown()
        initial_preferences = dict(win.preferences)
        sequence = (("dark", "nocturne"), ("light", "prism"), ("dark", "graphite"), ("light", "folio"))
        for theme, appearance in sequence:
            with self.subTest(theme=theme, appearance=appearance):
                win.change_appearance("theme", theme)
                win.change_appearance("appearance", appearance)
                colors = win.preferences
                palette = QPalette(QApplication.palette())
                self.assertEqual(colors["theme"], theme)
                self.assertEqual(colors["appearance"], appearance)
                expected = QColor(palette_for(colors).background)
                self.assertEqual(palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Window), expected)
                self.assertEqual(palette.color(QPalette.ColorGroup.Inactive, QPalette.ColorRole.Window), expected)
                self.assertEqual(win.appearance_actions[appearance].isChecked(), True)
                self.assertEqual(page.markdown(), original)
                if win.theme_reveal:
                    win.theme_reveal.finish()
        win._apply_user_preferences(initial_preferences)
        if win.theme_reveal:
            win.theme_reveal.finish()
        self.assertIsNone(win.theme_reveal)

    def test_save_changes_dialog_has_localized_decisions_and_safe_default(self):
        dialog = SaveChangesDialog("未命名.md", "当前内容尚未保存。", self.window)
        self.assertEqual(dialog.windowTitle(), "保存此文稿的修改？")
        self.assertEqual(dialog.save_button.text(), "保存")
        self.assertEqual(dialog.discard_button.text(), "不保存")
        self.assertEqual(dialog.cancel_button.text(), "取消")
        self.assertTrue(dialog.cancel_button.isDefault())
        dialog.save_button.click()
        self.assertEqual(dialog.decision, SaveDecision.SAVE)
        dialog.deleteLater()

    def test_reduced_motion_skips_snapshot_and_theme_still_changes(self):
        with patch("mdplus_native.theme_transition.QApplication.styleHints") as style:
            style.return_value.accessibility.return_value.motionPreference.return_value = Qt.MotionPreference.ReducedMotion
            self.assertIsNone(capture_theme(self.window, "#ffffff"))
            self.window.change_appearance("theme", "dark")
        self.assertIsNone(self.window.theme_reveal)
        self.assertEqual(self.window.preferences["theme"], "dark")

    def test_slow_preview_completion_cannot_replace_export_or_a_closed_tab(self):
        win = self.window
        service = win.renderer
        mode = ["light"]
        def change(theme):
            previous, mode[0] = mode[0], theme
            return previous != theme
        def result(theme):
            ink = "#fff" if theme == "dark" else "#111"
            return {"svg": f'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20" fill="{ink}"/></svg>',
                    "width": 20, "height": 20}
        service.set_theme = change
        service.render = lambda *args, **kwargs: result(mode[0])
        service.cached_preview = lambda *_: None
        service.render_previews = lambda keys, appearance: [result(appearance[0]) for _ in keys]
        pending = []
        with patch.object(win.preview_tasks, "submit", side_effect=lambda job, done: pending.append((job, done))):
            page = self.page("```mermaid\nflowchart LR\n A-->B\n```")
            objects = page.rich.object_renderer
            page.rich.viewport().repaint()
            self.app.processEvents()
            self.assertEqual(len(pending), 1)
            job, done = pending.pop()
            win.change_appearance("theme", "dark")
            node = SpecialNode("mermaid", page.rich.special_nodes()[0]["source"], True)
            with freeze_export(page.rich) as snapshot:
                self.assertIn("#fff", snapshot.handler.media(node).svg)
            done(job(), None)
            self.assertIn("#fff", objects.media(node).svg)
            self.assertFalse(page.is_dirty())
            win.change_appearance("theme", "light")
            if win.theme_reveal:
                win.theme_reveal.finish()
            page.rich.viewport().repaint()
            self.app.processEvents()
            self.assertEqual(len(pending), 1)
            job, done = pending.pop()
            replacement = self.page("新标签")
            with patch.object(win, "confirm_close", return_value=True):
                self.assertTrue(win.close_tab(win.tabs.indexOf(page)))
            done(job(), None)
            self.assertEqual(replacement.markdown(), "新标签")
            self.assertFalse(replacement.rich.object_renderer.cache)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.base = Path(self.directory.name)
        self.backend = NativeBackend(self.base / "profile")
        self.window = NativeMainWindow(Renderer(), self.backend)
        self.window.controller.external_timer.stop()
        self.window.controller.autosave_enabled = False
        self.window.show()
        self.window.activateWindow()
        self.app.processEvents()

    def tearDown(self):
        self.window._test_exit = True
        self.window.close()
        self.window.deleteLater()
        self.backend.close()
        self.app.processEvents()
        self.directory.cleanup()

    def page(self, source="body"):
        page = self.window.add_document(source, self.base, "writing.md")
        page.rich.setFocus()
        self.app.processEvents()
        return page

    def press(self, widget, key, modifiers):
        widget.setFocus()
        self.app.processEvents()
        QTest.keyClick(widget, key, modifiers)
        self.app.processEvents()

    def test_all_legacy_heading_keys_change_structure_and_return_to_body(self):
        page = self.page()
        for level in range(1, 7):
            self.press(page.rich, getattr(Qt.Key, f"Key_{level}"),
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
            self.assertEqual(page.rich.textCursor().blockFormat().headingLevel(), level)
            self.assertEqual(self.window.heading.currentIndex(), level)
            self.assertTrue(self.window._heading_actions[level].isChecked())
        self.press(page.rich, Qt.Key.Key_0,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        self.assertEqual(page.rich.markdown(), "body")
        self.assertEqual(self.window.heading.currentIndex(), 0)

    def test_legacy_strike_quote_code_and_list_shortcuts(self):
        combinations = (
            (Qt.Key.Key_X, Qt.KeyboardModifier.AltModifier, "~~body~~"),
            (Qt.Key.Key_B, Qt.KeyboardModifier.ShiftModifier, "> body"),
            (Qt.Key.Key_C, Qt.KeyboardModifier.AltModifier, "```"),
            (Qt.Key.Key_8, Qt.KeyboardModifier.AltModifier, "- body"),
            (Qt.Key.Key_7, Qt.KeyboardModifier.AltModifier, "1. body"),
        )
        page = self.page()
        for key, extra, expected in combinations:
            with self.subTest(key=key):
                page.rich.set_markdown("body")
                page.rich.selectAll()
                self.press(page.rich, key, Qt.KeyboardModifier.ControlModifier | extra)
                self.assertIn(expected, page.markdown())
                page.rich.undo()
                self.assertEqual(page.markdown(), "body")

    def test_format_controls_follow_cursor_and_explicit_marks(self):
        page = self.page("# Heading\n\n**strong**\n\n*emphasis*\n\n`inline`\n")
        for text, level, active in (("Heading", 1, None), ("strong", 0, "bold"),
                                    ("emphasis", 0, "italic"), ("inline", 0, "code")):
            with self.subTest(text=text):
                cursor = page.rich.document().find(text)
                cursor.clearSelection()
                cursor.movePosition(QTextCursor.MoveOperation.PreviousCharacter)
                page.rich.setTextCursor(cursor)
                self.app.processEvents()
                self.assertEqual(self.window.heading.currentIndex(), level)
                self.assertEqual(
                    [name for name, action in self.window._mark_actions.items() if action.isChecked()],
                    [active] if active else [],
                )

    def test_docked_format_controls_keep_selection_and_dispatch_to_active_page(self):
        win = self.window
        page = self.page("paragraph\n\n```text\n    a\n\nb\n```\n")
        win.resize(800, 600)
        self.app.processEvents()
        rich = page.rich
        self.assertTrue(win.format_bar.isVisible())
        self.assertGreaterEqual(win.heading.height(), win.heading.fontMetrics().height() + 6)
        self.assertLess(win.format_bar.mapToGlobal(win.format_bar.rect().bottomLeft()).y(),
                        rich.mapToGlobal(rich.rect().topLeft()).y())
        rich.setTextCursor(rich.document().find("paragraph"))
        self.assertFalse(rich.viewport().findChildren(QFrame, "formatBar"))
        win.heading.showPopup()
        index = win.heading.model().index(2, 0)
        view = win.heading.view()
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(index).center())
        self.assertEqual(rich.textCursor().blockFormat().headingLevel(), 2)
        self.assertEqual(rich.textCursor().selectedText(), "paragraph")
        undo = win.format_bar.widgetForAction(win._format_icons["undo"])
        QTest.mouseClick(undo, Qt.MouseButton.LeftButton)
        self.assertEqual(rich.textCursor().blockFormat().headingLevel(), 0)
        rich.setTextCursor(rich.document().find("    a"))
        self.app.processEvents()
        self.assertIs(win.context_action.menu(), win.context_menus["code"])
        self.assertTrue(win.context_button.isVisible())
        win.context_action.menu().actions()[1].trigger()
        self.assertEqual(self.app.clipboard().text(), "    a\n\nb")
        page.set_source_mode(True)
        self.assertFalse(win.format_bar.isVisible())
        self.assertFalse(page.is_dirty())

    def test_fence_controls_scroll_only_their_code_and_copy_original_lines(self):
        line = "    " + "保留中文、Latin 与换行。 " * 24
        code = line + "\n\n    " + "v" * 190
        source = "```js\nfirst()\n```\n\n```text\n" + code + "\n```\n\n后文"
        page = self.page(source)
        editor = page.rich
        self.window.resize(800, 780)
        cursor = editor.document().find("保留中文")
        editor.setTextCursor(cursor)
        self.app.processEvents()
        block = cursor.block()
        # Default mode wraps long code lines cleanly inside the reading column without clipping.
        self.assertGreater(block.layout().lineCount(), 1)
        controls = next(c for c in editor.code_cards.controls if c.first == block)
        self.assertTrue(controls.header.isVisible())
        self.assertFalse(controls.scroll.isVisible())
        self.assertEqual(controls.wrap_toggle.text(), "横滚")
        # Toggling to horizontal scroll switches without dirtying or polluting undo.
        QTest.mouseClick(controls.wrap_toggle, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        for width, zoom in ((800, 100), (1240, 150)):
            self.window.resize(width, 780)
            self.window.set_zoom(zoom)
            cursor = editor.document().find("保留中文")
            editor.setTextCursor(cursor)
            self.app.processEvents()
            block = cursor.block()
            self.assertEqual(block.layout().lineCount(), 1)
            self.assertEqual(editor.horizontalScrollBar().maximum(), 0)
            controls = next(c for c in editor.code_cards.controls if c.first == block)
            self.assertTrue(controls.header.isVisible())
            self.assertTrue(controls.scroll.isVisible())
            QTest.mouseClick(controls.copy, Qt.MouseButton.LeftButton)
            self.assertEqual(self.app.clipboard().text(), code)
            controls.scroll.setValue(controls.scroll.maximum())
            self.app.processEvents()
            cursor_at_left = editor.cursorForPosition(QPoint(18, editor.cursorRect(cursor).center().y()))
            self.assertGreater(cursor_at_left.positionInBlock(), 0)
            self.assertEqual(editor.horizontalScrollBar().value(), 0)
            self.assertEqual(editor.textCursor().selectedText(), "保留中文")
            self.assertEqual(page.markdown(), source)
            self.assertFalse(editor.document().isUndoAvailable())
        page.set_source_mode(True)
        self.assertEqual(page.source.toPlainText(), source)
        self.assertFalse(controls.header.isVisible())
        page.set_source_mode(False)
        self.assertEqual(page.markdown(), source)

    def assert_fence_layout(self, editor, code, *, scrolls=False):
        self.app.processEvents()
        editor.viewport().repaint()
        self.app.processEvents()
        blocks = [block for block in semantic.blocks(editor.document())
                  if block.blockFormat().property(semantic.KIND) == "code"]
        self.assertEqual([block.text() for block in blocks], code.split("\n"))
        for index, block in enumerate(blocks):
            fmt = block.blockFormat()
            self.assertEqual(bool(fmt.property(semantic.CODE_SCROLL)), scrolls)
            self.assertEqual(fmt.nonBreakableLines(), scrolls)
            self.assertEqual(fmt.topMargin(), 68 if index == 0 else 0)
            self.assertEqual(fmt.bottomMargin(), 28 if index == len(blocks) - 1 else 0)
        self.assertTrue(editor.copy_code(blocks[0].position()))
        self.assertEqual(self.app.clipboard().text(), code)
        controls = next(control for control in editor.code_cards.controls if control.first == blocks[0])
        self.assertEqual(controls.last, blocks[-1])
        self.assertEqual(controls.scroll.isVisible(), scrolls)
        after = editor.document().find("After").block()
        self.assertFalse(after.blockFormat().nonBreakableLines())
        if scrolls:
            layout = editor.document().documentLayout()
            after_top = layout.blockBoundingRect(after).top() - editor.verticalScrollBar().value()
            self.assertLess(controls.scroll.geometry().bottom(), after_top)

    def test_enter_across_paragraph_and_fence_keeps_following_paragraph_wrapping(self):
        source = "Before paragraph\n\n```text\nfirst code line\nlast code line\n```\n\nAfter"
        page = self.page(source)
        editor = page.rich
        self.window.resize(800, 680)
        for backwards in (False, True):
            with self.subTest(backwards=backwards):
                editor.set_markdown(source)
                start = editor.document().find("Before").selectionEnd()
                end = editor.document().find("first code line").selectionEnd()
                cursor = editor.textCursor()
                cursor.setPosition(end if backwards else start)
                cursor.setPosition(start if backwards else end, QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
                self.press(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
                after_enter = "Before\n\n```text\nlast code line\n```\n\nAfter"
                self.assertEqual(page.markdown(), after_enter)
                paragraph = editor.textCursor().block()
                self.assertEqual(paragraph.text(), "")
                for block in (paragraph.previous(), paragraph):
                    fmt = block.blockFormat()
                    self.assertEqual(fmt.property(semantic.KIND), "paragraph")
                    self.assertFalse(fmt.property(semantic.CODE_ID))
                    self.assertFalse(fmt.nonBreakableLines())
                    self.assertEqual(fmt.rightMargin(), 0)
                self.assert_fence_layout(editor, "last code line", scrolls=False)
                editor.undo()
                self.assertEqual(page.markdown(), source)
                self.assertFalse(editor.document().isUndoAvailable())
                editor.redo()
                self.assertEqual(page.markdown(), after_enter)
                long_paragraph = "ordinary text that wraps within the page " * 24
                QTest.keyClicks(editor, long_paragraph)
                self.app.processEvents()
                paragraph = editor.textCursor().block()
                self.assertEqual(paragraph.text(), long_paragraph)
                self.assertFalse(paragraph.blockFormat().nonBreakableLines())
                self.assertGreater(paragraph.layout().lineCount(), 1)
                self.assertEqual(editor.horizontalScrollBar().maximum(), 0)
                expected = "Before\n\n" + long_paragraph + "\n\n```text\nlast code line\n```\n\nAfter"
                self.assertEqual(page.markdown(), expected)
                target = self.base / f"paragraph-fence-{backwards}.md"
                self.assertTrue(await_operation(self.window.controller.save(page, save_as=True, target=str(target))))
                self.window.controller.tasks.flush()
                self.assertEqual(target.read_bytes().decode("utf-8"), expected)
                editor.undo()
                self.assertEqual(page.markdown(), after_enter)
                editor.undo()
                self.assertEqual(page.markdown(), source)

    def test_fence_selection_replacements_repair_last_margin_in_one_undo(self):
        first = "    " + "long literal code " * 18
        code = first + "\nlast code line"
        source = "```text\n" + code + "\n```\n\nAfter"
        page = self.page(source)
        editor = page.rich
        self.window.resize(800, 680)
        replacements = (("type", "X"), ("cut-key", ""), ("cut-menu", ""),
                        ("paste-key", "plain"), ("paste-menu", "plain"),
                        ("enter", "\n"), ("ime", "提交"))
        for action, replacement in replacements:
            with self.subTest(action=action):
                editor.set_markdown(source)
                self.assert_fence_layout(editor, code, scrolls=False)
                cursor = editor.document().find(first)
                start = cursor.selectionEnd()
                end = editor.document().find("last code line").selectionEnd()
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
                editor.setFocus()
                if action == "type":
                    QTest.keyClicks(editor, replacement)
                elif action == "cut-key":
                    self.press(editor, Qt.Key.Key_X, Qt.KeyboardModifier.ControlModifier)
                elif action == "cut-menu":
                    self.window.edit_action("cut")
                elif action.startswith("paste"):
                    self.app.clipboard().setText(replacement)
                    if action == "paste-key":
                        self.press(editor, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
                    else:
                        self.window.edit_action("paste")
                elif action == "enter":
                    self.press(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
                else:
                    event = QInputMethodEvent()
                    event.setCommitString(replacement)
                    QApplication.sendEvent(editor, event)
                expected_code = first + replacement
                expected = "```text\n" + expected_code + "\n```\n\nAfter"
                self.assertEqual(page.markdown(), expected)
                self.assert_fence_layout(editor, expected_code, scrolls=False)
                editor.undo()
                self.assertEqual(page.markdown(), source)
                self.assertFalse(editor.document().isUndoAvailable())
                self.assert_fence_layout(editor, code, scrolls=False)
                editor.redo()
                self.assertEqual(page.markdown(), expected)
                self.assert_fence_layout(editor, expected_code, scrolls=False)

    def test_ordinary_typing_keeps_one_undo_group_with_fence_controls(self):
        source = "```text\nliteral\n```\n\nBody\n"
        page = self.page(source)
        editor = page.rich
        for needle in ("literal", "Body"):
            with self.subTest(needle=needle):
                editor.set_markdown(source)
                cursor = editor.document().find(needle)
                cursor.setPosition(cursor.selectionEnd())
                editor.setTextCursor(cursor)
                QTest.keyClicks(editor, " ordinary typing")
                self.app.processEvents()
                expected = source.replace(needle, needle + " ordinary typing")
                self.assertEqual(page.markdown(), expected)
                editor.undo()
                self.assertEqual(page.markdown(), source)
                self.assertFalse(editor.document().isUndoAvailable())
                editor.redo()
                self.assertEqual(page.markdown(), expected)

    def test_welcome_and_source_disable_inapplicable_controls(self):
        self.assertFalse(self.window.heading.isEnabled())
        self.assertTrue(all(not action.isEnabled() for action in self.window._rich_actions))
        self.assertTrue(all(not action.isEnabled() for action in self.window._document_actions))
        page = self.page("body")
        self.assertTrue(self.window.heading.isEnabled())
        page.set_source_mode(True)
        self.app.processEvents()
        self.assertTrue(self.window.source_action.isChecked())
        self.assertFalse(self.window.heading.isEnabled())
        self.assertTrue(all(not action.isEnabled() for action in self.window._rich_actions))
        self.assertTrue(all(action.isEnabled() for action in self.window._document_actions))

    def test_reading_width_and_intrinsic_table_layout_follow_live_content_and_undo(self):
        url = "https://example.org/" + "part/" * 18
        source = f"| # | 名称 | URL |\n| --- | --- | --- |\n| 1 | 示例文稿 | <{url}> |\n"
        self.window.resize(1280, 840)
        page = self.page(source)
        editor = page.rich
        table = next(f for f in editor.document().rootFrame().childFrames() if isinstance(f, QTextTable))
        def widths():
            self.app.processEvents()
            layout = editor.document().documentLayout()
            return [layout.blockBoundingRect(table.cellAt(0, i).firstCursorPosition().block()).width()
                    for i in range(table.columns())]
        narrow, name, link = widths()
        self.assertLess(narrow, name)
        self.assertGreater(link, name * 2)
        self.assertLessEqual(abs(editor.viewport().width() - 2 * editor.document().documentMargin() - 720), 2)
        self.assertEqual(editor.horizontalScrollBar().maximum(), 0)
        self.assertEqual(page.markdown(), source)
        editor.setTextCursor(table.cellAt(1, 1).firstCursorPosition())
        editor.insertPlainText("较长的资源名称" * 18)
        self.assertGreater(widths()[1], name)
        editor.undo()
        self.assertEqual(page.markdown(), source)
        self.assertEqual(widths(), [narrow, name, link])
        editor.setTextCursor(table.cellAt(1, 1).firstCursorPosition())
        self.assertTrue(editor.table_action("addRowAfter"))
        self.assertNotEqual(table.cellAt(1, 0).format().background(), table.cellAt(2, 0).format().background())
        editor.undo()
        self.assertEqual(page.markdown(), source)
        editor.moveCursor(QTextCursor.MoveOperation.End)
        editor.insert_table(2, 2)
        inserted = editor.textCursor().currentTable()
        self.assertEqual(inserted.format().columnWidthConstraints(), [])
        self.assertTrue(editor.table_action("addColAfter"))
        self.assertEqual(inserted.cellAt(1, 1).format().toTableCellFormat().leftPadding(), 14)

    def test_appearance_actions_preserve_page_history_and_docked_tab_positions(self):
        self.assertTrue(self.window.sidebar.isHidden())
        page = self.page("first")
        page.rich.insertPlainText("a")
        page.rich.insertPlainText("b")
        before = page.markdown()
        history = page.rich.document().availableUndoSteps()
        bar = self.window.tabs.bar
        self.window.toggle_sidebar()
        self.app.processEvents()
        self.assertLess(bar.mapTo(self.window, bar.rect().topLeft()).x(), self.window.sidebar.width())
        self.assertGreater(self.window.sidebar.mapTo(self.window, self.window.sidebar.rect().topLeft()).y(),
                           bar.mapTo(self.window, bar.rect().bottomLeft()).y())
        def geometry():
            return [widget.geometry() for widget in (self.window.toolbar, self.window.tabs.strip,
                                                      self.window.format_bar, self.window.statusBar())] + [bar.tabRect(0)]
        expected = geometry()
        for appearance in APPEARANCES:
            self.window.appearance_actions[appearance].trigger()
            self.app.processEvents()
            self.assertTrue(self.window.appearance_actions[appearance].isChecked())
            self.assertEqual(geometry(), expected)
            self.assertLess(bar.marker_rect().width(), bar.marker_rect().height())
            self.assertIs(self.window.page(), page)
            self.assertEqual(page.markdown(), before)
            self.assertEqual(page.rich.document().availableUndoSteps(), history)
        more = next(button for button in self.window.title_row.findChildren(QToolButton) if button.property("symbol") == "more")
        self.assertIn("打开文件夹…", [action.text() for action in more.menu().actions()])

    def test_window_buttons_and_title_double_click_restore_normal_geometry(self):
        win = self.window
        win.resize(960, 680)
        self.app.processEvents()
        normal = win.geometry()
        QTest.mouseClick(win.title_row.maximize_button, Qt.MouseButton.LeftButton)
        self.assertTrue(win.isMaximized())
        QTest.mouseDClick(win.title_row, Qt.MouseButton.LeftButton, pos=QPoint(48, 20))
        self.assertFalse(win.isMaximized())
        self.assertEqual(win.size(), normal.size())
        minimize = next(b for b in win.title_row.findChildren(QToolButton) if b.property("symbol") == "minimize")
        QTest.mouseClick(minimize, Qt.MouseButton.LeftButton)
        self.assertTrue(win.isMinimized())
        win.showNormal()
        self.assertEqual(win.size(), normal.size())

    def test_windows_sizing_frame_and_hit_targets(self):
        if self.app.platformName() != "windows":
            self.skipTest("requires a Windows HWND")
        import ctypes
        from ctypes import wintypes
        win = self.window
        hwnd = wintypes.HWND(int(win.winId()))
        api = ctypes.windll.user32
        self.assertTrue(api.GetWindowLongW(hwnd, -16) & 0x40000)  # WS_THICKFRAME
        rect = wintypes.RECT()
        self.assertTrue(api.GetWindowRect(hwnd, ctypes.byref(rect)))
        def hit(x, y):
            return api.SendMessageW(hwnd, 0x84, 0, ((y & 0xffff) << 16) | (x & 0xffff))
        xs = (rect.left + 1, (rect.left + rect.right) // 2, rect.right - 2)
        ys = (rect.top + 1, (rect.top + rect.bottom) // 2, rect.bottom - 2)
        self.assertEqual([[hit(x, y) for x in xs] for y in ys], [[13, 12, 14], [10, 1, 11], [16, 15, 17]])
        def hit_widget(widget, point):
            local = widget.mapTo(win, point) * win.devicePixelRatioF()
            physical = wintypes.POINT(local.x(), local.y())
            api.ClientToScreen(hwnd, ctypes.byref(physical))
            return hit(physical.x, physical.y)
        self.assertEqual(hit_widget(win.title_row, QPoint(45, 20)), 2)
        button = win.title_row.maximize_button
        self.assertEqual(hit_widget(button, button.rect().center()), 1)
        api.SendMessageW(hwnd, 0x112, 0xf030, 0)  # SC_MAXIMIZE
        self.app.processEvents()
        self.assertTrue(win.isMaximized())
        self.assertTrue(api.IsZoomed(hwnd))
        api.SendMessageW(hwnd, 0x112, 0xf120, 0)  # SC_RESTORE
        self.app.processEvents()
        self.assertFalse(win.isMaximized())
        restored = wintypes.RECT()
        api.GetWindowRect(hwnd, ctypes.byref(restored))
        self.assertEqual(bytes(restored), bytes(rect))

    def test_large_table_images_fit_on_open_resize_zoom_and_mode_switch(self):
        win = self.window
        image = QImage(960, 1400, QImage.Format.Format_RGB32)
        image.fill(QColor("#2288bb"))
        self.assertTrue(image.save(str(self.base / "套餐.png")))
        path = self.base / "两列.md"
        source = "| 移动 | 联通 |\n|:---:|:---:|\n| ![左][图] | ![右][图] |\n\n[图]: 套餐.png\n"
        path.write_bytes(source.encode("utf-8"))
        page = await_operation(win.open_document(path))
        editor = page.rich
        win.toggle_sidebar()
        for width, zoom in ((1200, 100), (850, 140), (1100, 80)):
            win.resize(width, 850)
            win.set_zoom(zoom)
            self.app.processEvents()
            rects = [editor.image_rect(n["position"]) for n in editor.image_nodes()]
            self.assertEqual(len(rects), 2)
            self.assertGreater(rects[0].width(), 100)
            self.assertLess(rects[0].right(), rects[1].left())
            self.assertLess(rects[1].right(), editor.viewport().width())
            self.assertAlmostEqual(rects[0].width() / rects[0].height(), 960 / 1400)
            pixels = editor.viewport().grab().toImage()
            for rect in rects:
                point = rect.center().toPoint()
                self.assertIsNotNone(editor.image_at_point(point))
                self.assertEqual(pixels.pixelColor(point * pixels.devicePixelRatio()).name(), "#2288bb")
        self.assertTrue(editor.preview_image(editor.image_nodes()[0]["position"]))
        self.assertEqual(editor._media_viewer.image.size(), image.size())
        editor._media_viewer.close()
        page.set_source_mode(True)
        self.assertEqual(page.markdown(), source)
        page.set_source_mode(False)
        self.assertEqual(page.markdown(), source)
        self.assertFalse(editor.document().isUndoAvailable())

    def test_wheel_zoom_coalesces_fractional_notches_and_reflows_only_visible_editor(self):
        win = self.window
        other = self.page("other")
        page = self.page("```text\n长行\n```\n\n" * 18)
        apply_preferences(win, win.pages(), win.preferences)
        def wheel(delta, modifiers):
            point = QPointF(80, 80)
            target = page.active_editor.viewport()
            event = QWheelEvent(point, target.mapToGlobal(point), QPoint(), QPoint(0, delta),
                                Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False)
            self.app.sendEvent(target, event)
        with patch.object(page.rich, "set_typography", wraps=page.rich.set_typography) as reflow:
            applied = QSignalSpy(win._wheel_zoom_timer.timeout)
            for _ in range(12):
                wheel(30, Qt.KeyboardModifier.ControlModifier)
            self.assertTrue(applied.count() or applied.wait(2000))
            self.assertEqual(win.preferences["zoom"], 130)
            self.assertEqual(reflow.call_count, 1)
            self.assertEqual(other.rich.property("mdplus_zoom"), 100)
            self.assertEqual(page.source.property("mdplus_zoom"), 100)
            scrolled = QSignalSpy(page.rich.verticalScrollBar().valueChanged)
            wheel(-120, Qt.KeyboardModifier.NoModifier)
            self.assertTrue(scrolled.count() or scrolled.wait(2000))
            self.assertGreater(page.rich.verticalScrollBar().value(), 0)
            self.assertEqual(reflow.call_count, 1)
        page.set_source_mode(True)
        self.assertEqual(page.source.property("mdplus_zoom"), 130)
        win.tabs.setCurrentWidget(other)
        self.assertEqual(other.rich.property("mdplus_zoom"), 130)

    def test_quick_switch_retargets_a_single_marker_without_reserializing_pages(self):
        first = self.page("first")
        second = self.page("second")
        self.window.refresh()
        bar = self.window.tabs.bar
        with patch.object(first, "markdown", wraps=first.markdown) as read_first, \
                patch.object(second, "markdown", wraps=second.markdown) as read_second:
            for index in (0, 1, 0, 1, 0):
                self.window.tabs.setCurrentIndex(index)
            self.assertIs(self.window.page(), first)
            read_first.assert_not_called()
            read_second.assert_not_called()
        QTest.qWait(bar.marker.duration() + 75)
        self.assertEqual(bar.marker.state(), QAbstractAnimation.State.Stopped)
        self.assertEqual(bar.marker.value, bar.marker_rect())
        with patch.object(bar.marker, "reduced_motion", return_value=True):
            self.window.tabs.setCurrentIndex(1)
            self.assertEqual(bar.marker.state(), QAbstractAnimation.State.Stopped)
            self.assertEqual(bar.marker.value, bar.marker_rect())

    def test_search_focus_and_source_keys_never_format_the_hidden_body(self):
        page = self.page("body")
        self.window.find()
        self.window.search_panel.query.setText("query")
        self.press(self.window.search_panel.query, Qt.Key.Key_1,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        self.assertEqual(page.markdown(), "body")
        self.assertIs(self.app.focusWidget(), self.window.search_panel.query)
        page.set_source_mode(True)
        self.press(page.source, Qt.Key.Key_1,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        self.assertEqual(page.markdown(), "body")
        self.assertEqual(page.rich.textCursor().blockFormat().headingLevel(), 0)

    def test_source_format_keys_preserve_selection_and_allow_layout_text(self):
        page = self.page("body")
        page.set_source_mode(True)
        page.source.selectAll()
        modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        for key in (Qt.Key.Key_0, Qt.Key.Key_6, Qt.Key.Key_7, Qt.Key.Key_8, Qt.Key.Key_C, Qt.Key.Key_X):
            with self.subTest(key=key):
                self.press(page.source, key, modifiers)
                self.assertEqual(page.source.textCursor().selectedText(), "body")

        # Some layouts deliver AltGr text with the same two modifier flags.
        QApplication.sendEvent(page.source, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_2, modifiers, "@"))
        self.press(page.source, Qt.Key.Key_1, Qt.KeyboardModifier.NoModifier)
        self.assertEqual(page.markdown(), "@1")

    def test_preedit_rejects_fixed_formatting_actions(self):
        page = self.page("body")
        page.rich.selectAll()
        page.rich.setProperty("mdplus_composing", True)
        self.window._mark_actions["bold"].trigger()
        self.window._heading_actions[2].trigger()
        self.assertEqual(page.markdown(), "body")
        page.rich.setProperty("mdplus_composing", False)
        self.window._mark_actions["bold"].trigger()
        self.assertIn("**body**", page.markdown())

    def test_custom_binding_keeps_priority_over_legacy_writing_key(self):
        page = self.page("body")
        action = self.window._heading_actions[1]
        self.window.shortcuts.set_bindings({"new": ["ctrl+alt+1"]})
        self.assertTrue(action.shortcut().isEmpty())
        self.press(page.rich, Qt.Key.Key_1,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        self.assertEqual(self.window.tabs.count(), 2)
        self.assertEqual(page.markdown(), "body")
        page = self.window.page()
        page.set_source_mode(True)
        self.press(page.source, Qt.Key.Key_1,
                   Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        self.assertEqual(self.window.tabs.count(), 3)
        self.assertEqual(page.markdown(), "")
        self.window.shortcuts.set_bindings({"new": []})
        self.assertEqual(action.shortcut(), QKeySequence("Ctrl+Alt+1"))

    def test_visible_source_return_button_preserves_latest_text_and_undo(self):
        original = "# Heading\n\nbody\n"
        page = self.page(original)
        page.set_source_mode(True)
        self.app.processEvents()
        self.assertFalse(page.source_banner.isVisible())
        cursor = page.source.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("edited")
        page.source.setTextCursor(cursor)
        expected = page.markdown()
        rich_button = self.window.title_row.mode_buttons[0]
        QTest.mouseClick(rich_button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertFalse(page.is_source)
        self.assertFalse(self.window.source_action.isChecked())
        self.assertTrue(self.window.rich_mode_action.isChecked())
        self.assertEqual(page.markdown(), expected)
        page.set_source_mode(True)
        page.source.undo()
        self.assertEqual(page.markdown(), original)

    def test_startup_reveal_gate_populates_tabs_and_status_bar_before_first_show(self):
        from concurrent.futures import Future
        from mdplus_native.workflows import await_operation
        docs = []
        for idx, name in enumerate(("prompt.md", "2fa.md", "烽火.md", "资源站链接清单.md", "prompt1.md")):
            path = self.base / name
            path.write_text(f"# {name}\n\n正文 {idx}\n", encoding="utf-8")
            docs.append(path)
        self.window.hide()
        self.window.controller.settings.update({
            "native-preferences": {**self.window.preferences, "theme": "dark"},
            "document-session": {
                "version": 1,
                "activePath": str(docs[2]),
                "documents": [{"path": str(p), "title": p.name} for p in docs],
            },
        })
        fresh = NativeMainWindow(self.window.renderer, self.backend)
        try:
            seen_on_show = {}
            orig_show = fresh.show
            def observe_show():
                seen_on_show["tabs"] = [fresh.tabs.widget(i).title for i in range(fresh.tabs.count())]
                seen_on_show["active"] = fresh.page().title if fresh.page() else None
                seen_on_show["theme"] = fresh.preferences["theme"]
                seen_on_show["save_label"] = fresh.save_label.text()
                seen_on_show["metrics_label"] = fresh.metrics_label.text()
                seen_on_show["restoring"] = fresh._restoring_session
                return orig_show()
            fresh.show = observe_show
            ready = Future()
            fresh.ready.connect(lambda: ready.set_result(True))
            fresh.startup([], reveal_on_ready=True)
            self.assertFalse(fresh.isVisible())
            await_operation(ready)
            self.assertTrue(fresh.isVisible())
            self.assertEqual(seen_on_show["tabs"], [p.name for p in docs])
            self.assertEqual(seen_on_show["active"], "烽火.md")
            self.assertEqual(seen_on_show["theme"], "dark")
            self.assertIn("已保存到文件", seen_on_show["save_label"])
            self.assertIn("字符", seen_on_show["metrics_label"])
            self.assertFalse(seen_on_show["restoring"])
            self.assertIs(fresh.focusWidget(), fresh.page().active_editor)
        finally:
            fresh.stop_previews()
            fresh.body_tasks.close()
            for p in fresh.pages():
                p.source_outline.close()
            fresh.controller.close()
            fresh.close()
            fresh.deleteLater()

    def test_startup_reveal_gate_still_shows_window_when_settings_load_fails(self):
        from concurrent.futures import Future
        from mdplus_native.workflows import await_operation
        fresh = NativeMainWindow(self.window.renderer, self.backend)
        try:
            ready = Future()
            fresh.ready.connect(lambda: ready.set_result(True))
            with patch.object(fresh.controller.settings, "load", side_effect=RuntimeError("settings broken")):
                fresh.startup([], reveal_on_ready=True)
                await_operation(ready)
            self.assertTrue(fresh.isVisible())
            self.assertTrue(fresh._startup_complete)
            self.assertIn("设置未读取", fresh.notice_label.text())
        finally:
            fresh.stop_previews()
            fresh.body_tasks.close()
            fresh.controller.close()
            fresh.close()
            fresh.deleteLater()

    def test_outline_navigation_past_deferred_large_table_lands_on_exact_heading(self):
        body = "\n".join(f"| Row {i} | {i} |" for i in range(300))
        source = "# Top Heading\n\n| A | B |\n|---|---|\n" + body + "\n\n## Tail Heading\n\nEnd\n"
        page = self.page(source)
        self.assertTrue(page.rich.has_lazy_tables())
        self.window.refresh_outline(page)
        self.assertEqual(self.window.outline.topLevelItemCount(), 2)
        tail_item = self.window.outline.topLevelItem(1)
        self.window.navigate_heading(tail_item)
        self.assertFalse(page.rich.has_lazy_tables())
        self.assertEqual(page.rich.textCursor().block().text(), "Tail Heading")

    def test_three_modes_rich_preview_source_preserve_content_and_toolbar_state(self):
        source = "# 标题\n\n第一段文字\n"
        page = self.page(source)
        self.assertEqual(page.mode, "rich")
        self.assertFalse(page.rich.isReadOnly())
        self.assertTrue(self.window.format_bar.isVisible())
        self.assertTrue(self.window.location_label.text().startswith("   │   正文"))

        self.window.toggle_preview(True)
        self.assertEqual(page.mode, "preview")
        self.assertTrue(page.rich.isReadOnly())
        self.assertFalse(self.window.format_bar.isVisible())
        self.assertTrue(self.window.preview_action.isChecked())
        self.assertFalse(self.window.source_action.isChecked())
        self.assertTrue(self.window.location_label.text().startswith("   │   预览"))

        self.window.toggle_source(True)
        self.assertEqual(page.mode, "source")
        self.assertFalse(page.is_preview)
        self.assertFalse(page.rich.isReadOnly())
        self.assertFalse(self.window.format_bar.isVisible())
        self.assertTrue(self.window.source_action.isChecked())
        self.assertTrue(self.window.location_label.text().startswith("   │   Markdown"))

        self.window.toggle_preview(True)
        self.assertEqual(page.mode, "preview")
        self.assertTrue(page.rich.isReadOnly())
        self.assertFalse(page.is_source)

        self.window.toggle_preview(False)
        self.assertEqual(page.mode, "rich")
        self.assertFalse(page.rich.isReadOnly())
        self.assertTrue(self.window.format_bar.isVisible())
        self.assertEqual(page.markdown(), source)

    def test_appearance_stylesheet_unifies_bars_with_paper_across_materials(self):
        from mdplus_native.preferences import PRESETS, appearance_stylesheet, palette_for
        for key in PRESETS:
            for theme in ("light", "dark"):
                colors = palette_for({"appearance": key, "theme": theme})
                solid = appearance_stylesheet("solid", colors, dark=theme == "dark")
                self.assertIn("QToolBar#studioToolbar { padding:0; spacing:0; border:0; border-bottom:1px solid palette(mid); background:palette(base); }", solid)
                self.assertIn("QFrame#tabStrip { background:palette(base);", solid)
                self.assertIn("QStatusBar { background:palette(base);", solid)
                self.assertIn("QFrame#modeSwitcher {", solid)

    def test_hyperlinks_open_in_preview_click_source_ctrl_click_table_ctrl_enter_and_reveal_files(self):
        pdf = self.base / "手册.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        target = self.base / "target.md"
        target.write_text("# 第一章\n\n前文\n\n## 目标：章节\n\n到达这里\n", encoding="utf-8")
        source = (
            f"[跨文稿](target.md#目标章节)\n\n"
            f"[文件位置]({pdf})\n\n"
            f"| 链接 |\n| --- |\n| [表内链接](target.md) |\n"
        )
        page = self.page(source)
        # 1. Plain click in Preview mode opens link without needing Ctrl.
        self.window.toggle_preview(True)
        self.app.processEvents()
        opened = []
        with patch.object(self.window, "open_link", side_effect=lambda pg, href: opened.append(href)):
            cur = page.rich.document().find("跨文稿")
            cur.setPosition(cur.selectionStart() + 1)
            rect = page.rich.cursorRect(cur)
            QTest.mouseClick(page.rich.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect.center())
            self.assertEqual(opened, ["target.md#%E7%9B%AE%E6%A0%87%E7%AB%A0%E8%8A%82"])

        # 2. Ctrl+Enter on a link inside a table cell activates the link instead of exiting table.
        self.window.toggle_preview(False)
        self.app.processEvents()
        with patch.object(self.window, "open_link", side_effect=lambda pg, href: opened.append(href)):
            cur = page.rich.document().find("表内链接")
            cur.setPosition(cur.selectionStart() + 1)
            page.rich.setTextCursor(cur)
            self.press(page.rich, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(opened[-1], "target.md")

        # 3. Source mode supports Ctrl+click on links.
        self.window.toggle_source(True)
        self.app.processEvents()
        with patch.object(self.window, "open_link", side_effect=lambda pg, href: opened.append(href)):
            cur = page.source.document().find("跨文稿")
            rect = page.source.cursorRect(cur)
            QTest.mouseClick(page.source.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, rect.center())
            self.assertEqual(opened[-1], "target.md#目标章节")

        # 4. Real open_link reveals non-MD file in Explorer and jumps cross-doc #anchor.
        with patch("mdplus_native.application.reveal_path") as reveal_mock:
            self.window.open_link(page, str(pdf))
            reveal_mock.assert_called_once_with(str(pdf.resolve()))
        from mdplus_native.paths import path_key
        self.window.open_link(page, opened[0])
        self.window.controller.tasks.flush()
        self.app.processEvents()
        self.assertEqual(path_key(self.window.page().path), path_key(target))
        self.assertEqual(self.window.page().rich.textCursor().block().text(), "目标：章节")

    def test_tab_switch_restores_editor_focus(self):
        first = self.page("First tab\n")
        second = self.page("Second tab\n")
        self.window.show()
        self.window.activateWindow()
        self.app.processEvents()
        self.window.tabs.setCurrentWidget(first)
        self.app.processEvents()
        self.window.cycle_tab(1)
        self.app.processEvents()
        self.assertIs(self.window.page(), second)
        self.assertIs(self.app.focusWidget(), second.active_editor)

    def test_preview_mode_blocks_image_delete_insert_and_deferred_split_state(self):
        page = self.page("Preview doc\n")
        image = QImage(20, 12, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.blue)
        page.rich.insert_image(image)
        self.assertEqual(len(page.rich.image_nodes()), 1)
        self.window.set_editor_mode("preview")
        self.assertTrue(page.is_preview)
        self.assertTrue(page.rich.isReadOnly())
        self.assertFalse(self.window._image_action.isEnabled())
        # Selecting and attempting to delete or insert an image must be blocked in read-only preview.
        pos = page.rich.image_nodes()[0]["position"]
        page.rich.select_images([pos])
        self.assertFalse(page.rich.delete_selected_images())
        self.assertEqual(len(page.rich.image_nodes()), 1)
        self.window.insert_images([image], page)
        self.window.controller.tasks.flush()
        self.assertEqual(len(page.rich.image_nodes()), 1)
        # Deferred opening_body in source mode must not enter split (is_source=True, is_preview=True) state.
        import threading
        self.window.set_editor_mode("source")
        page.opening_body = threading.Event()
        try:
            page.set_preview_mode(True)
            self.assertTrue(page.is_source)
            self.assertFalse(page.is_preview)
        finally:
            page.opening_body = None

    def test_ime_guards_workspace_filter_search_and_welcome_find(self):
        # Welcome screen (0 tabs): find() / Ctrl+H must not open SearchPanel.
        self.assertEqual(self.window.tabs.count(), 0)
        self.window.find(replace=True)
        self.assertTrue(self.window.search_panel.isHidden())
        self.assertFalse(self.window.search_action.isChecked())
        # WorkspacePanel.filter tracks IME preedit so global shortcuts don't fire mid-composition.
        flt = self.window.workspace_panel.filter
        QApplication.sendEvent(flt, QInputMethodEvent("zhong", []))
        self.assertTrue(flt.property("mdplus_composing"))
        QApplication.sendEvent(flt, QInputMethodEvent())
        self.assertFalse(flt.property("mdplus_composing"))
        # Opening Ctrl+H on a live tab syncs search_action checked state.
        page = self.page("hello world\n")
        self.window.find(replace=True)
        self.assertFalse(self.window.search_panel.isHidden())
        self.assertTrue(self.window.search_action.isChecked())
        self.window.search_panel.dismiss()
        self.assertFalse(self.window.search_action.isChecked())
        # RichEditor composing blocks preview_action toggle and find().
        page.rich.setFocus()
        page.rich._composing = True
        try:
            self.window.find()
            self.assertTrue(self.window.search_panel.isHidden())
            self.window.preview_action.trigger()
            self.assertFalse(page.is_preview)
        finally:
            page.rich._composing = False

    def test_external_changed_never_stacks_modal_prompts(self):
        path = Path(self.directory.name) / "ext.md"
        path.write_text("v1\n", encoding="utf-8")
        fut = self.window.open_document(path)
        self.window.controller.tasks.flush()
        page = fut.result()
        runtime = self.window.controller.runtime(page)
        runtime.preserve_local = True
        runtime.detected_revision = "rev-2"
        disk2 = {"path": str(path), "revision": "rev-2"}
        disk3 = {"path": str(path), "revision": "rev-3"}
        calls = []

        def fake_confirm(title, text):
            calls.append((title, runtime.detected_revision))
            if len(calls) == 1:
                # Simulate a second external change arriving while the first modal dialog is open.
                runtime.detected_revision = "rev-3"
                self.window.external_changed(page, disk3)
                # Must be deferred into _background_external, not re-entering confirm synchronously.
                self.assertEqual(len(calls), 1)
                self.assertIn(page, self.window._background_external)
            return False

        with patch.object(self.window, "confirm", side_effect=fake_confirm):
            self.window.external_changed(page, disk2)
            self.app.processEvents()
        self.assertEqual(calls, [("磁盘文稿已改变", "rev-2"), ("磁盘文稿已改变", "rev-3")])

    def test_rich_editor_altgr_translated_character_overrides_formatting_shortcut(self):
        page = self.page("text\n")
        # Windows AltGr+8 on German layout emits Ctrl+Alt+Key_8 with text "[".
        event = QKeyEvent(
            QEvent.Type.ShortcutOverride,
            Qt.Key.Key_8,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
            "[",
        )
        self.assertTrue(self.window.eventFilter(page.rich, event))
        self.assertTrue(event.isAccepted())
        # Regular Ctrl+Alt+8 without translated AltGr glyph must NOT be intercepted.
        plain_shortcut = QKeyEvent(
            QEvent.Type.ShortcutOverride,
            Qt.Key.Key_8,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
            "8",
        )
        self.assertFalse(self.window.eventFilter(page.rich, plain_shortcut))

    def test_startup_reveal_unblocks_refresh_and_survives_early_tab_close_or_handoff(self):
        win = self.window
        win._restoring_session = True
        win._reveal_pending = True
        win._reveal_window()
        self.assertFalse(win._restoring_session)
        # Verify handoff path recorded during _restoring_session clears restoring flag.
        target = Path(self.directory.name) / "handoff.md"
        target.write_text("# Handoff\n", encoding="utf-8")
        win._restoring_session = True
        win.open_paths([target])
        self.assertFalse(win._restoring_session)
        win.controller.tasks.flush()
        self.assertEqual(win.page().title, "handoff.md")

    def test_confirm_close_activates_target_tab_and_source_wrap_syncs_across_tabs(self):
        from PySide6.QtWidgets import QPlainTextEdit
        first = self.page("unsaved one\n")
        second = self.page("unsaved two\n")
        first.saved_source = ""
        self.window.tabs.setCurrentWidget(second)
        shown_on_prompt = []

        def fake_ask(title, detail, parent=None):
            shown_on_prompt.append(self.window.page())
            return SaveDecision.CANCEL

        with patch("mdplus_native.application.SaveChangesDialog.ask", side_effect=fake_ask):
            self.assertFalse(self.window.confirm_close(first))
        self.assertEqual(shown_on_prompt, [first])

        # Source wrap toggle state must sync when switching between tabs.
        first.set_source_mode(True)
        second.set_source_mode(True)
        self.window.tabs.setCurrentWidget(first)
        self.window.refresh()
        self.window.source_wrap_button.setChecked(False)
        self.window._toggle_source_wrap()
        self.assertEqual(first.source.lineWrapMode(), QPlainTextEdit.LineWrapMode.NoWrap)
        self.window.tabs.setCurrentWidget(second)
        self.window.refresh()
        self.assertTrue(self.window.source_wrap_button.isChecked())

    def test_blockquote_only_prepared_body_sets_has_quotes(self):
        from mdplus_native.editor import PreparedBody
        page = self.page("")
        prepared = PreparedBody.build("> Only a quote\n", None, {}, lambda: False, self.app.thread())
        page.rich.adopt_opening_body(prepared)
        self.assertTrue(page.rich.code_highlighter.has_quotes)


if __name__ == "__main__":
    unittest.main()
