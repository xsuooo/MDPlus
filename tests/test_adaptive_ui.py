import os
from pathlib import Path
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QPushButton, QToolButton

from mdplus_native.application import NativeMainWindow
from mdplus_native.host import capture_window, clamp_to_displays, restore_window
from mdplus_native.preferences import PreferencesDialog
from mdplus_native.workspace_ui import QuickOpenDialog


APP = QApplication.instance() or QApplication([])


class AdaptiveWindowTests(unittest.TestCase):
    def window(self):
        window = NativeMainWindow(None, None)
        window._test_exit = True
        window.show()
        APP.processEvents()
        self.addCleanup(APP.processEvents)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        return window

    def test_restore_fits_the_selected_work_area_after_dpi_or_monitor_changes(self):
        primary = {"name": "main", "x": 0, "y": 32, "width": 1024, "height": 544}
        secondary = {"name": "other", "x": -1440, "y": 0, "width": 1440, "height": 900}
        state = {"x": 121, "y": 82, "width": 1200, "height": 800, "screen": "other", "dpr": 1.5}
        moved = clamp_to_displays(state, [primary, secondary])
        self.assertEqual(moved, {**state, "x": -1200})
        unplugged = clamp_to_displays(state, [primary])
        self.assertEqual(unplugged, {**state, "x": 0, "y": 32, "width": 1024, "height": 544})
        self.assertEqual(clamp_to_displays(unplugged, [primary]), unplugged)

    def test_default_saved_and_resized_windows_stay_in_the_work_area(self):
        window = self.window()
        available = window.screen().availableGeometry()
        self.assertEqual(available.size().expandedTo(window.size()), available.size())
        self.assertTrue(restore_window(window, {"x": 100, "y": 100, "width": 2400, "height": 1800}))
        self.assertTrue(available.contains(window.geometry()))
        small = QRect(0, 20, 400, 400)
        window.window_bounds._fit(small)
        APP.processEvents()
        self.assertTrue(small.contains(window.geometry()))
        state = capture_window(window)
        self.assertTrue(restore_window(window, state))
        self.assertEqual(window.geometry().size(), small.size())

    def test_title_commands_and_toolbar_overflow_are_clickable_at_compact_widths(self):
        window = self.window()
        page = window.add_document("正文", Path.cwd(), "短文.md")
        page.set_source_mode(True)
        title = window.title_row
        for width in (1200, 930, 800, 640, 520, 400, 640):
            with self.subTest(width=width):
                window.resize(width, 440)
                APP.processEvents()
                commands = [button for button in title.findChildren(QToolButton) if button.isVisible()]
                self.assertIn("more", [button.property("symbol") for button in commands])
                self.assertIn("close", [button.property("symbol") for button in commands])
                taken = []
                for button in commands:
                    rect = QRect(button.mapTo(title, QPoint()), button.size())
                    self.assertTrue(title.rect().contains(rect))
                    self.assertGreaterEqual(rect.width(), 30)
                    self.assertFalse(any(rect.intersects(other) for other in taken))
                    taken.append(rect)
        QTest.mouseClick(title.mode_button, Qt.MouseButton.LeftButton)
        APP.processEvents()
        self.assertFalse(page.is_source)
        extension = window.format_bar.findChild(QToolButton, "qt_toolbar_ext_button")
        self.assertTrue(extension.isVisible())
        self.assertTrue(window.format_bar.rect().contains(extension.geometry()))
        self.assertEqual(page.markdown(), "正文")

    def test_recent_files_remain_distinct_and_clickable_after_shrinking(self):
        window = self.window()
        panel = window.welcome
        files = [{"path": rf"C:\a-directory-with-a-long-name\another-directory\project-{index}\note.md"}
                 for index in range(5)]
        window.recent_files = files
        window.refresh()
        opened = []
        panel.open_path.disconnect(window.open_document)
        panel.open_path.connect(opened.append)
        for width, height in ((1200, 800), (800, 600), (640, 400), (400, 400), (1024, 540)):
            with self.subTest(width=width, height=height):
                window.resize(width, height)
                APP.processEvents()
                self.assertGreaterEqual(panel.heading.height(), panel.heading.sizeHint().height())
                recent = panel.recents
                for index, entry in enumerate(files):
                    item = recent.item(index)
                    recent.scrollToItem(item)
                    APP.processEvents()
                    rect = recent.visualItemRect(item)
                    self.assertTrue(recent.viewport().rect().contains(rect))
                    self.assertLessEqual(rect.width(), recent.gridSize().width())
                    QTest.mouseClick(recent.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
                    self.assertEqual(opened[-1], entry["path"])

    def test_preferences_and_quick_open_fit_the_parent_screen(self):
        window = self.window()
        available = window.screen().availableSize()
        for dialog in (PreferencesDialog({}, window), QuickOpenDialog([], parent=window)):
            with self.subTest(dialog=dialog.windowTitle()):
                dialog.show()
                APP.processEvents()
                self.assertLessEqual(dialog.width(), available.width())
                self.assertLessEqual(dialog.height(), available.height())
                if isinstance(dialog, PreferencesDialog):
                    controls = dialog.findChild(QDialogButtonBox)
                    self.assertTrue(dialog.rect().contains(controls.geometry()))
                dialog.close()
                dialog.deleteLater()

    def test_open_sidebar_leaves_room_for_both_welcome_actions(self):
        window = self.window()
        window.recent_files = [{"path": rf"C:\notes\{index}.md"} for index in range(5)]
        window.refresh()
        window.resize(400, 400)
        window.toggle_sidebar()
        APP.processEvents()
        panel = window.welcome
        for button, _ in panel.action_buttons:
            self.assertTrue(button.isVisible())
            self.assertTrue(panel.rect().contains(button.geometry()))
            self.assertGreaterEqual(button.width(), button.minimumSizeHint().width())
        recent = panel.recents
        self.assertTrue(recent.viewport().rect().contains(recent.visualItemRect(recent.item(0))))

    def test_compact_workspace_keeps_controls_usable_inside_scroll_area(self):
        window = self.window()
        window.add_document("正文", Path.cwd(), "短文.md")
        window.toggle_sidebar()
        window.sidebar.setCurrentIndex(1)
        window.search_panel.open(replace=True)
        window.resize(400, 400)
        APP.processEvents()
        panel = window.workspace_panel
        self.assertTrue(window.search_panel.replacement.isVisible())
        self.assertGreater(panel.verticalScrollBar().maximum(), 0)
        for button in panel.findChildren(QPushButton):
            panel.ensureWidgetVisible(button, 0, 0)
            rect = QRect(button.mapTo(panel.viewport(), QPoint()), button.size())
            self.assertTrue(panel.viewport().rect().contains(rect))
            self.assertGreaterEqual(button.height(), button.minimumSizeHint().height())
        QTest.mouseClick(panel.current_folder_button, Qt.MouseButton.LeftButton)
        self.assertIn("请先保存", panel.notice.text())
        window.resize(1100, 800)
        APP.processEvents()
        self.assertEqual(panel.verticalScrollBar().maximum(), 0)

    def test_compact_status_preserves_protection_message_in_tooltip(self):
        window = self.window()
        page = window.add_document("正文", Path.cwd(), "短文.md")
        runtime = window.controller.runtime(page)
        runtime.auto_paused = True
        runtime.recovery_state = "error"
        window.refresh()
        self.assertIn("自动保存已暂停", window.save_label.text())
        self.assertIn("恢复副本失败", window.save_label.toolTip())
        for width in (400, 520, 640, 720, 1100):
            with self.subTest(width=width):
                window.resize(width, 400)
                APP.processEvents()
                self.assertGreaterEqual(window.save_label.width(), window.save_label.minimumSizeHint().width())
                self.assertTrue(window.statusBar().rect().contains(window.theme_button.geometry()))
