import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton

from mdplus_native.workspace_ui import WelcomePanel, WorkspacePanel, QuickOpenDialog, build_quick_open_candidates, path_key, scan_workspace


APP = QApplication.instance() or QApplication([])


def until(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        APP.processEvents()
        if predicate():
            return
        QTest.qWait(5)
    raise AssertionError("Qt condition timed out")


class WorkspaceTests(unittest.TestCase):
    def test_current_document_folder_action_resolves_latest_tab_and_handles_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            current = [None]
            panel = WorkspacePanel(current_document=lambda: current[0])
            try:
                panel.current_folder_button.click()
                self.assertIsNone(panel.root)
                self.assertIn("先保存", panel.notice.text())
                root = Path(directory)
                for folder in ("first", "second"):
                    child = root / folder
                    child.mkdir()
                    document = child / "note.md"
                    document.write_text("# current", encoding="utf-8")
                    current[0] = document
                    panel.current_folder_button.click()
                    until(lambda: not panel.loading)
                    self.assertEqual(Path(panel.root), child)
                    self.assertEqual(Path(panel.files[0]["path"]), document)
            finally:
                panel.deleteLater()
                APP.processEvents()

    def test_real_scan_filters_assets_hidden_and_extensions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("a.md", "b.MARKDOWN", "c.txt", "assets/image.md", ".hidden/note.md", "sub/child.md"):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("# example", encoding="utf-8")
            self.assertEqual([item["relativePath"] for item in scan_workspace(str(root))],
                             ["a.md", "b.MARKDOWN", "sub/child.md"])

    def test_failed_refresh_and_switch_retain_folder_and_last_listing(self):
        fail = []
        root = r"C:\notes"
        files = [{"path": root + r"\a.md", "name": "a.md", "relativePath": "a.md"}]
        def scanner(path):
            if fail:
                raise OSError("网络暂不可达")
            return files
        panel = WorkspacePanel(scanner)
        try:
            panel.open_folder(root)
            until(lambda: not panel.loading)
            self.assertEqual(panel.root, root)
            fail.append(True)
            panel.refresh_folder()
            until(lambda: not panel.loading)
            self.assertEqual(panel.files, files)
            self.assertEqual(panel.root, root)
            panel.open_folder(r"Z:\offline")
            until(lambda: not panel.loading)
            self.assertEqual(panel.root, root)
            self.assertIn("网络", panel.error)
            fail.clear()
            panel.refresh_folder()
            until(lambda: not panel.loading)
            self.assertIsNone(panel.error)
        finally:
            panel.deleteLater()
            APP.processEvents()

    def test_closing_folder_cancels_pending_result(self):
        release = threading.Event()
        entered = threading.Event()
        def scanner(root):
            entered.set()
            release.wait(2)
            return [{"path": r"C:\notes\a.md", "name": "a.md", "relativePath": "a.md"}]
        panel = WorkspacePanel(scanner, root=r"C:\notes")
        panel.refresh_folder()
        until(entered.is_set)
        panel.close_folder()
        release.set()
        until(lambda: not any(thread.isRunning() for thread in __import__("mdplus_native.workspace_ui", fromlist=["_scan_workers"])._scan_workers))
        APP.processEvents()
        self.assertIsNone(panel.root)
        self.assertEqual(panel.files, [])
        panel.deleteLater()

    def test_stale_failure_does_not_replace_new_folder(self):
        release = threading.Event()
        entered = threading.Event()
        calls = []
        def scanner(root):
            calls.append(root)
            if root == r"Z:\old":
                entered.set()
                release.wait(2)
                raise OSError("old failure")
            return [{"path": root + r"\new.md", "name": "new.md", "relativePath": "new.md"}]
        panel = WorkspacePanel(scanner)
        panel.open_folder(r"Z:\old")
        until(entered.is_set)
        for index in range(30):
            panel.open_folder(r"C:\skipped" + str(index))
        panel.open_folder(r"C:\new")
        self.assertEqual(panel.activity_version, 32)
        self.assertEqual(calls, [r"Z:\old"])
        release.set()
        until(lambda: panel.root == r"C:\new")
        self.assertIsNone(panel.error)
        self.assertEqual(panel.root, r"C:\new")
        self.assertEqual(calls, [r"Z:\old", r"C:\new"])
        panel.deleteLater()

    def test_destroyed_panel_drops_late_result_and_releases_worker(self):
        entered, release = threading.Event(), threading.Event()
        def scanner(root):
            entered.set()
            release.wait(2)
            return [{"path": root + r"\new.md", "name": "new.md"}]
        panel = WorkspacePanel(scanner)
        changed = []
        panel.root_changed.connect(changed.append)
        panel.open_folder(r"C:\notes")
        until(entered.is_set)
        worker, lifetime = panel._scan_worker, panel._scan_lifetime
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertTrue(lifetime.closed.is_set())
        release.set()
        from mdplus_native.workspace_ui import _scan_workers
        until(lambda: worker not in _scan_workers)
        self.assertEqual(changed, [])

    def test_blocked_scan_exits_real_child_process_without_native_thread_abort(self):
        prototype = Path(__file__).resolve().parents[1]
        script = """
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"
import ctypes
import sys
import threading
if os.name == "nt":
    ctypes.windll.kernel32.SetErrorMode(0x0002)
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from mdplus_native.workspace_ui import WorkspacePanel
application = QApplication([])
entered = threading.Event()
def scanner(root):
    entered.set()
    threading.Event().wait(30)
    return []
panel = WorkspacePanel(scanner)
panel.open_folder(r"C:\\blocked")
timer = QTimer()
timer.setInterval(5)
def close_after_read_starts():
    if entered.is_set():
        print("read-started", flush=True)
        application.quit()
timer.timeout.connect(close_after_read_starts)
timer.start()
application.exec()
"""
        result = subprocess.run(
            [sys.executable, "-c", script, str(prototype)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertIn(b"read-started", result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_refresh_retries_failed_folder_open(self):
        attempts = []

        def flaky(root):
            attempts.append(root)
            if len(attempts) == 1:
                raise OSError("temporary offline")
            return [{"path": str(Path(root) / "ok.md"), "name": "ok.md", "relativePath": "ok.md"}]

        panel = WorkspacePanel(scanner=flaky)
        self.addCleanup(panel.close)
        self.addCleanup(panel.deleteLater)
        panel.open_folder(r"C:\missing-workspace")
        deadline = time.monotonic() + 3.0
        while panel.loading and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.01)
        self.assertIsNone(panel.root)
        self.assertIsNotNone(panel.error)
        panel.refresh_folder()
        deadline = time.monotonic() + 3.0
        while panel.loading and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(panel.root, r"C:\missing-workspace")
        self.assertEqual(len(panel.files), 1)


class QuickOpenTests(unittest.TestCase):
    def test_dedupe_precedence_and_multi_token_filter(self):
        tabs = [{"id": "one", "title": "Open", "path": r"C:\notes\a.md"}, {"id": "draft", "title": "Untitled"}]
        workspace = [{"path": "c:/NOTES/a.md", "name": "duplicate", "relativePath": "a.md"},
                     {"path": r"C:\notes\b.md", "name": "b.md", "relativePath": "chapter/b.md"}]
        recent = [{"path": r"C:\notes\b.md", "name": "dup"}, {"path": r"C:\old\c.md", "name": "c.md"}]
        items = build_quick_open_candidates(tabs, workspace, recent)
        self.assertEqual([item["badge"] for item in items], ["已打开", "已打开", "工作区", "最近"])
        self.assertEqual(build_quick_open_candidates(tabs, workspace, recent, "chapter B")[0]["path"], r"C:\notes\b.md")
        self.assertEqual(path_key(r"\\?\C:\notes\a.md"), path_key("c:/notes/a.md"))
        alias = r"\\?\unc\SERVER\share\notes\Straße.md"
        other = r"\\server\share\notes\Strasse.md"
        self.assertEqual(path_key(alias), path_key(r"\\server\share\notes\Straße.md"))
        candidates = build_quick_open_candidates(
            [{"id": "a", "path": alias}],
            [{"path": r"\\server\share\notes\Straße.md"}, {"path": other}], [],
        )
        self.assertEqual([item["path"] for item in candidates], [alias, other])

    def test_arrow_enter_selection_and_native_composition_guard(self):
        opener = QLineEdit()
        opener.show()
        opener.setFocus()
        dialog = QuickOpenDialog([], [{"path": r"C:\a.md", "name": "a.md"}, {"path": r"C:\b.md", "name": "b.md"}], parent=opener)
        dialog.show()
        APP.processEvents()
        APP.sendEvent(dialog.query, QInputMethodEvent("ni", []))
        QTest.keyClick(dialog.query, Qt.Key.Key_Escape)
        QTest.keyClick(dialog.query, Qt.Key.Key_Return)
        self.assertTrue(dialog.isVisible())
        self.assertIsNone(dialog.chosen)
        APP.sendEvent(dialog.query, QInputMethodEvent("", []))
        QTest.keyClick(dialog.query, Qt.Key.Key_Down)
        QTest.keyClick(dialog.query, Qt.Key.Key_Return)
        self.assertEqual(dialog.chosen["path"], r"C:\b.md")
        dialog.deleteLater()
        opener.deleteLater()


class WelcomeTests(unittest.TestCase):
    def test_recent_paths_disambiguate_titles_and_buttons_dispatch_native_actions(self):
        panel = WelcomePanel()
        panel.resize(700, 500)
        actions, opened = [], []
        panel.new_requested.connect(lambda: actions.append("new"))
        panel.open_requested.connect(lambda: actions.append("open"))
        panel.example_requested.connect(lambda: actions.append("example"))
        panel.open_path.connect(opened.append)
        files = [{"path": rf"C:\project-{index}\note.md", "name": "note.md"} for index in range(7)]
        panel.set_recent([None, {}, files[0], files[0]] + files[1:])
        try:
            panel.show()
            APP.processEvents()
            self.assertEqual(panel.recents.count(), 5)
            self.assertIn("project-0", panel.recents.item(0).text())
            self.assertIn("project-1", panel.recents.item(1).text())
            target = panel.recents.visualItemRect(panel.recents.item(1)).center()
            QTest.mouseClick(panel.recents.viewport(), Qt.MouseButton.LeftButton, pos=target)
            self.assertEqual(opened, [files[1]["path"]])
            for button in panel.findChildren(QPushButton):
                button.click()
            self.assertEqual(actions, ["new", "open", "example"])
            panel.set_recent([])
            self.assertTrue(panel.recents.isHidden())
            self.assertTrue(panel.recent_heading.isHidden())
        finally:
            panel.close()
            panel.deleteLater()


if __name__ == "__main__":
    unittest.main()
