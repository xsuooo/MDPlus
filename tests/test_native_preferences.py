import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint
from PySide6.QtGui import QAction, QKeySequence, QTextCursor
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QMainWindow, QPlainTextEdit, QTextEdit, QToolButton
from mdplus_native.app import DocumentPage
from mdplus_native.preferences import (
    APPEARANCES, PreferencesDialog, ShortcutManager, apply_preferences, binding_from_sequence,
    canonicalize, key_sequence, normalize_zoom, sanitize_preferences, sanitize_shortcuts, shortcut_index,
)

APP = QApplication.instance() or QApplication([])


class PreferenceTests(unittest.TestCase):
    def test_material_selection_is_independent_and_zoom_steppers_honor_bounds(self):
        dialog = PreferencesDialog({"appearance": "prism", "theme": "dark", "material": "obsolete", "zoom": 50})
        value = dialog.preferences()
        self.assertEqual((value["material"], value["theme"], value["appearance"]), ("solid", "dark", "prism"))
        self.assertEqual(dialog.findChildren(QToolButton, "materialChoice"), [])
        steps = {b.accessibleName(): b for b in dialog.findChildren(QToolButton, "zoomStep")}
        self.assertFalse(steps["缩小"].isEnabled())
        steps["放大"].click()
        self.assertEqual(dialog.zoom.value(), 60)
        dialog.zoom.setValue(250)
        self.assertFalse(steps["放大"].isEnabled())
        box = dialog.findChild(QDialogButtonBox)
        self.assertEqual(box.button(QDialogButtonBox.StandardButton.Save).text(), "保存设置")
        self.assertEqual(box.button(QDialogButtonBox.StandardButton.Cancel).text(), "取消")
        dialog.deleteLater()

    def test_shortcut_legacy_migration_explicit_unbind_and_stable_owner(self):
        bindings = sanitize_shortcuts({"toggleSource": "ctrl+alt+m", "save": None, "new": ["ctrl+o"]})
        self.assertEqual(bindings["toggleSource"], ["ctrl+alt+m", "f2"])
        self.assertEqual(bindings["save"], [])
        self.assertEqual(shortcut_index(bindings)["ctrl+o"], "new")
        self.assertEqual(sanitize_shortcuts({"toggleSource": ["ctrl+alt+m"]})["toggleSource"], ["ctrl+alt+m"])

    def test_shortcut_validation_and_key_capture(self):
        self.assertEqual(canonicalize("Shift+Ctrl+S"), "ctrl+shift+s")
        for invalid in ("a", "delete", "ctrl+ctrl+a", "ctrl+ ", "ctrl+f13", "ctrl++"):
            self.assertIsNone(canonicalize(invalid))
        self.assertEqual(binding_from_sequence(QKeySequence("Ctrl+Shift+M")), "ctrl+shift+m")
        self.assertEqual(binding_from_sequence(QKeySequence("Ctrl+,")), "ctrl+,")
        for binding in ("alt+,", "ctrl+shift+,", "ctrl+pageup", "alt+pagedown", "ctrl+delete", "shift+insert", "ctrl+meta+a"):
            with self.subTest(binding=binding):
                self.assertEqual(binding_from_sequence(key_sequence(binding)), binding)
        self.assertIsNone(binding_from_sequence(QKeySequence("Ctrl+A, Ctrl+B")))

    def test_zoom_defaults_and_all_appearance_combinations(self):
        self.assertEqual([normalize_zoom(value) for value in (float("nan"), -5, 54, 55, 999)], [100, 50, 50, 60, 250])
        for style in APPEARANCES:
            for theme in ("light", "dark"):
                self.assertEqual(sanitize_preferences({"appearance": style, "theme": theme})["appearance"], style)
        malformed = sanitize_preferences({"theme": {}, "body_font": ["misans"], "appearance": 5})
        self.assertEqual((malformed["theme"], malformed["body_font"], malformed["appearance"]), ("light", "misans", "folio"))

    def test_preferences_apply_without_document_edits_or_selection_loss(self):
        window = QMainWindow()
        class Page:
            rich = QTextEdit()
            source = QPlainTextEdit()
        page = Page()
        page.rich.setHtml("<h1>Heading</h1><p>body</p>")
        page.source.setPlainText("# Heading\n\nbody")
        original = page.rich.toHtml()
        cursor = page.rich.textCursor()
        cursor.setPosition(2)
        page.rich.setTextCursor(cursor)
        for style in APPEARANCES:
            apply_preferences(window, [page], {"appearance": style, "theme": "dark", "zoom": 130, "body_font": "wenkai", "code_font": "fira-wenkai"})
        self.assertEqual(page.rich.textCursor().position(), 2)
        self.assertFalse(page.rich.document().isUndoAvailable())
        self.assertEqual(page.rich.toPlainText(), "Heading\nbody")
        self.assertIn("Fira Code", page.source.font().families())
        self.assertIn("LXGW WenKai", page.rich.font().families())
        page.rich.deleteLater()
        page.source.deleteLater()
        window.deleteLater()

    def test_reflow_keeps_reading_anchor_selection_and_history_in_both_editors(self):
        previous_font = APP.font()
        source = "# Reading position\n\n" + "\n\n".join(
            f"Paragraph {i:03d}: 中文阅读位置需要保持稳定。Long paragraphs wrap when the font, zoom or page width changes. " * 3
            for i in range(100)
        ) + "\n"
        for source_mode in (False, True):
            with self.subTest(source_mode=source_mode):
                page = DocumentPage(source, Path.cwd(), None, "reading.md")
                window = QMainWindow()
                window.setCentralWidget(page)
                window.resize(1260, 700)
                window.show()
                try:
                    settings = {"body_font": "misans", "code_font": "cascadia-misans"}
                    apply_preferences(window, [page], settings)
                    page.set_source_mode(source_mode)
                    APP.processEvents()
                    editor = page.active_editor
                    # Keep nonempty undo and redo histories while changing appearance.
                    cursor = editor.textCursor()
                    cursor.movePosition(QTextCursor.MoveOperation.End)
                    cursor.insertText("A")
                    cursor.beginEditBlock()
                    cursor.insertText("B")
                    cursor.endEditBlock()
                    editor.undo()
                    expected = page.markdown()
                    cursor = QTextCursor(editor.document())
                    cursor.setPosition(editor.document().characterCount() // 3)
                    cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor, 8)
                    editor.setTextCursor(cursor)
                    editor.verticalScrollBar().setValue(editor.verticalScrollBar().maximum() // 2)
                    APP.processEvents()
                    for change in (
                        {"body_font": "wenkai", "code_font": "fira-wenkai", "zoom": 130},
                        {"editor_width": "full"},
                        {"theme": "dark", "appearance": "nocturne"},
                        {"body_font": "misans", "code_font": "cascadia-misans", "zoom": 100, "editor_width": "centered"},
                    ):
                        with self.subTest(change=change):
                            selection = (editor.textCursor().anchor(), editor.textCursor().position())
                            history = (editor.document().availableUndoSteps(), editor.document().availableRedoSteps(), editor.document().isRedoAvailable())
                            self.assertGreater(history[0], 0)
                            self.assertTrue(history[2])
                            top = editor.cursorForPosition(QPoint(2, 2))
                            y_before = editor.cursorRect(top).top()
                            settings.update(change)
                            apply_preferences(window, [page], settings)
                            APP.processEvents()
                            self.assertEqual(page.markdown(), expected)
                            self.assertEqual((editor.textCursor().anchor(), editor.textCursor().position()), selection)
                            self.assertEqual((editor.document().availableUndoSteps(), editor.document().availableRedoSteps(), editor.document().isRedoAvailable()), history)
                            self.assertLessEqual(abs(editor.cursorRect(top).top() - y_before), 2)
                finally:
                    page.source_outline.close()
                    window.close()
                    window.deleteLater()
                    APP.processEvents()
        APP.setFont(previous_font)

    def test_shortcut_does_not_dispatch_during_preedit(self):
        window = QMainWindow()
        editor = QPlainTextEdit()
        window.setCentralWidget(editor)
        window.show()
        editor.setFocus()
        APP.processEvents()
        called = []
        manager = ShortcutManager(window, {"new": lambda: called.append(True)})
        editor.setProperty("mdplus_composing", True)
        manager._run("new")
        self.assertEqual(called, [])
        editor.setProperty("mdplus_composing", False)
        manager._run("new")
        self.assertEqual(called, [True])
        window.close()
        window.deleteLater()

    def test_dialog_keeps_independent_font_and_unbound_preferences(self):
        dialog = PreferencesDialog({"body_font": "sarasa", "code_font": "cascadia-misans", "shortcuts": {"new": []}})
        result = dialog.preferences()
        self.assertEqual(result["body_font"], "sarasa")
        self.assertEqual(result["code_font"], "cascadia-misans")
        self.assertEqual(result["shortcuts"]["new"], [])
        dialog.deleteLater()

    def test_user_binding_takes_priority_and_unbind_restores_fixed_action(self):
        window = QMainWindow()
        action = QAction("Link", window)
        action.setShortcut(QKeySequence("Ctrl+K"))
        window.addAction(action)
        manager = ShortcutManager(window, {"new": lambda: None}, {"new": ["ctrl+k"]})
        self.assertTrue(action.shortcut().isEmpty())
        manager.set_bindings({"new": []})
        self.assertEqual(action.shortcut(), QKeySequence("Ctrl+K"))
        manager.set_bindings({"new": ["ctrl+k"]})
        self.assertTrue(action.shortcut().isEmpty())
        self.assertTrue(action.isEnabled())
        window.deleteLater()

    def test_ui_body_font_reaches_existing_widgets_and_future_dialogs_with_independent_code_keys(self):
        previous = APP.font()
        window = QMainWindow()
        label = QLabel("界面字体", window)
        window.setCentralWidget(label)
        try:
            for body, family in (("wenkai", "LXGW WenKai"), ("sarasa", "Sarasa Gothic SC"), ("misans", "MiSans")):
                settings = {"body_font": body, "code_font": "fira-wenkai"}
                apply_preferences(window, [], settings)
                self.assertEqual(label.font().families()[0], family)
                self.assertEqual(window.menuBar().font().families()[0], family)
                dialog = PreferencesDialog(settings, window)
                self.assertEqual(dialog.fields["body_font"].font().families()[0], family)
                self.assertEqual(dialog.capture.font().families()[0], "Fira Code")
                self.assertEqual(dialog.binding_list.font().families()[0], "Fira Code")
                dialog.deleteLater()
        finally:
            APP.setFont(previous)
            window.deleteLater()

    def test_ctrl_shift_tab_backtab_roundtrip_and_shortcut_manager_dispatch(self):
        from PySide6.QtGui import QKeySequence
        from mdplus_native.preferences import ShortcutManager, key_sequences

        self.assertEqual(binding_from_sequence(QKeySequence("Ctrl+Shift+Backtab")), "ctrl+shift+tab")
        self.assertEqual(binding_from_sequence(QKeySequence("Ctrl+Shift+Tab")), "ctrl+shift+tab")
        self.assertEqual(binding_from_sequence(QKeySequence("Backtab")), "shift+tab")
        self.assertEqual(binding_from_sequence(key_sequence("ctrl+shift+tab")), "ctrl+shift+tab")
        seqs = [s.toString(QKeySequence.SequenceFormat.PortableText) for s in key_sequences("ctrl+shift+tab")]
        self.assertIn("Ctrl+Shift+Backtab", seqs)
        self.assertIn("Ctrl+Shift+Tab", seqs)

        window = QMainWindow()
        triggered = []
        manager = ShortcutManager(window, {"prevTab": lambda: triggered.append("prev")})
        manager.set_bindings({"prevTab": ["ctrl+shift+tab"]})
        self.assertEqual(len(manager.shortcuts), 1)
        registered = [s.toString(QKeySequence.SequenceFormat.PortableText) for s in manager.shortcuts[0].keys()]
        self.assertIn("Ctrl+Shift+Backtab", registered)
        self.assertIn("Ctrl+Shift+Tab", registered)
        manager.shortcuts[0].activated.emit()
        self.assertEqual(triggered, ["prev"])
        window.deleteLater()

    def test_source_editor_gutter_expands_left_margin_when_line_count_grows(self):
        from types import SimpleNamespace
        from mdplus_native.editor import RichEditor
        from mdplus_native.source_editor import SourceEditor

        window = QMainWindow()
        rich = RichEditor(window)
        editor = SourceEditor(window)
        window.setCentralWidget(editor)
        window.resize(700, 400)
        window.show()
        apply_preferences(window, [SimpleNamespace(rich=rich, source=editor)], {"editor_width": "full", "zoom": 100})
        APP.processEvents()
        initial_gutter = editor.line_number_width()
        editor.setPlainText("\n".join(f"line {i}" for i in range(1500)))
        APP.processEvents()
        grown_gutter = editor.line_number_width()
        self.assertGreater(grown_gutter, initial_gutter)
        self.assertGreaterEqual(editor.viewportMargins().left(), grown_gutter)
        window.deleteLater()

    def test_preferences_live_preview_updates_dialog_palette_and_font_fallback_applies_theme(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from PySide6.QtGui import QPalette
        from mdplus_native.editor import RichEditor
        from mdplus_native.source_editor import SourceEditor

        dialog = PreferencesDialog({"theme": "light", "appearance": "folio"})
        light_text = dialog.palette().color(QPalette.ColorRole.Text).name()
        dialog.fields["theme"].setCurrentIndex(dialog.fields["theme"].findData("dark"))
        dark_text = dialog.palette().color(QPalette.ColorRole.Text).name()
        self.assertNotEqual(light_text, dark_text)
        self.assertIn("QDialog#preferences QListWidget", dialog.styleSheet())
        dialog.deleteLater()

        window = QMainWindow()
        rich = RichEditor(window)
        source = SourceEditor(window)
        page = SimpleNamespace(rich=rich, source=source)
        with patch("mdplus_native.preferences.ensure_selected_fonts", side_effect=RuntimeError("missing font")):
            with self.assertRaisesRegex(RuntimeError, "missing font"):
                apply_preferences(window, [page], {"theme": "dark", "zoom": 130, "body_font": "wenkai"}, allow_font_fallback=True)
        # Non-font preferences (theme, zoom) must still have been applied despite font fallback error.
        self.assertEqual(rich.property("mdplus_zoom"), 130)
        self.assertTrue(rich.code_highlighter.dark or getattr(rich, "_pending_code_theme", (False,))[0])
        window.deleteLater()


if __name__ == "__main__":
    unittest.main()
