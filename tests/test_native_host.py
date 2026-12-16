import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow
from unittest.mock import patch
from mdplus_native.editor import RichEditor
from mdplus_native.host import SingleInstance, capture_window, clamp_to_displays, local_drop_paths, resolve_document_link, reveal_path, sanitize_window_state
from mdplus_native.paths import local_path

APP = QApplication.instance() or QApplication([])


class HostTests(unittest.TestCase):
    def test_invalid_and_minimized_geometry_never_persist(self):
        self.assertIsNone(sanitize_window_state({"x": -32000, "y": -32000, "width": 1200, "height": 800}))
        self.assertIsNone(sanitize_window_state({"x": 0, "y": 0, "width": float("nan"), "height": 800}))
        state = {"x": -1800, "y": 50, "width": 1200, "height": 800, "maximized": False}
        display = {"x": -1920, "y": 0, "width": 1920, "height": 1080}
        self.assertEqual(clamp_to_displays(state, [display]), state)
        clamped = clamp_to_displays({**state, "x": 6000, "y": -500}, [display])
        self.assertLessEqual(clamped["x"] + clamped["width"], 0)
        self.assertEqual(clamped["y"], 0)
        window = QMainWindow()
        window.showMinimized()
        self.assertIsNone(capture_window(window))
        window.close()
        window.deleteLater()

    def test_document_links_decode_relative_paths_and_reject_active_schemes(self):
        base = Path.cwd()
        kind, target = resolve_document_link("notes/%E4%B8%AD%E6%96%87.md#heading", base)
        self.assertEqual(kind, "document")
        self.assertEqual(Path(target), base / "notes/中文.md")
        self.assertEqual(Path(resolve_document_link("notes/a%2520b.md", base)[1]), base / "notes/a%20b.md")
        self.assertEqual(Path(resolve_document_link("notes/a%23b.md", base)[1]), base / "notes/a#b.md")
        self.assertEqual(resolve_document_link("#Heading", base), ("anchor", "Heading"))
        self.assertEqual(resolve_document_link("https://example.com/a", base)[0], "external")
        for value in ("javascript:alert(1)", "file:///C:/program.exe", "https://", "//server/notes.md", "notes.md?view=source"):
            with self.assertRaises(ValueError):
                resolve_document_link(value, base)

    def test_resolve_link_target_supports_windows_paths_file_urls_folders_non_md_and_cross_doc_anchors(self):
        from mdplus_native.host import match_heading_position, resolve_link_target
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            sub = root / "docs"
            sub.mkdir()
            pdf = sub / "report.pdf"
            pdf.write_bytes(b"%PDF-1.4")
            note = sub / "guide.md"
            note.write_text("# 标题\n", encoding="utf-8")

            # Literal Windows drive paths, file:///, and file://C:/ variants
            self.assertEqual(resolve_link_target(str(note) + "#目标-章节", root), ("document", str(note), "目标-章节"))
            self.assertEqual(resolve_link_target(str(note).replace("\\", "/"), root), ("document", str(note), ""))
            self.assertEqual(resolve_link_target(QUrl.fromLocalFile(str(note)).toString() + "#sec", root), ("document", str(note), "sec"))
            drive = str(note)[0]
            rest = str(note)[2:].replace("\\", "/")
            self.assertEqual(resolve_link_target(f"file://{drive}:{rest}", root), ("document", str(note), ""))

            # Folder and non-Markdown local file resolve to directory / file (for Explorer reveal)
            self.assertEqual(resolve_link_target(str(sub), root), ("directory", str(sub), ""))
            self.assertEqual(resolve_link_target("./docs/", root), ("directory", str(sub), ""))
            self.assertEqual(resolve_link_target("./docs/report.pdf", root), ("file", str(pdf), ""))

            # Executables remain strictly blocked even via drive paths or relative paths
            for bad in (r"C:\Windows\notepad.exe", "./run.bat", "script.ps1", "file://server/share/a.md"):
                with self.assertRaises(ValueError):
                    resolve_link_target(bad, root)

            # GitHub-style slug matching handles CJK, punctuation, spaces, and duplicate -1/-2 suffixes
            headings = [("1. 概述：开始", 1, 0), ("小结", 2, 40), ("小结", 2, 90)]
            self.assertEqual(match_heading_position(headings, "1-概述开始"), 0)
            self.assertEqual(match_heading_position(headings, "小结"), 40)
            self.assertEqual(match_heading_position(headings, "小结-1"), 90)
            self.assertIsNone(match_heading_position(headings, "不存在"))

    def test_local_drop_separates_images_and_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            note, image, unknown = [Path(directory) / name for name in ("a.md", "b.PNG", "c.exe")]
            for path in (note, image, unknown):
                path.write_bytes(b"fixture")
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(path)) for path in (note, image, unknown)] + [QUrl("https://example.com/a.md")])
            self.assertEqual(local_drop_paths(mime), ([str(note)], [str(image)]))

    def test_second_process_transfers_paths_and_primary_retains_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            note = Path(directory) / "中文.md"
            note.write_text("# note", encoding="utf-8")
            primary = SingleInstance("mdplus-unittest", directory)
            self.assertTrue(primary.start([]))
            received = []
            primary.open_requested.connect(received.append)
            program = """import sys
from PySide6.QtWidgets import QApplication
from mdplus_native.host import SingleInstance
app = QApplication([])
instance = SingleInstance('mdplus-unittest', sys.argv[1])
print(instance.start([sys.argv[2]]), flush=True)
"""
            child = subprocess.Popen(
                [sys.executable, "-c", program, directory, str(note)],
                cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                deadline = time.monotonic() + 8
                while child.poll() is None and time.monotonic() < deadline:
                    APP.processEvents()
                    QTest.qWait(5)
                stdout, stderr = child.communicate(timeout=2)
                APP.processEvents()
                self.assertEqual(child.returncode, 0, stderr.decode("utf-8", errors="replace"))
                self.assertEqual(stdout.strip(), b"False")
                self.assertEqual(received, [[str(note)]])
                self.assertTrue(primary.primary)
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=3)
                primary.close()

    def test_verbatim_windows_paths_normalize_for_local_images_and_reveal(self):
        self.assertEqual(local_path(r"\\?\D:\My Project\doc.md"), r"D:\My Project\doc.md")
        self.assertEqual(local_path(r"\\?\UNC\server\share\doc.md"), r"\\server\share\doc.md")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            picture = root / "a.png"
            image = QImage(8, 6, QImage.Format.Format_RGB32)
            image.fill(QColor("#224466"))
            self.assertTrue(image.save(str(picture), "PNG"))
            note = root / "doc.md"
            note.write_text("![pic](a.png)\n", encoding="utf-8")
            verbatim_dir = "\\\\?\\" + str(root)
            verbatim_note = "\\\\?\\" + str(note)
            editor = RichEditor()
            try:
                editor.set_markdown("![pic](a.png)\n", base_dir=verbatim_dir)
                self.assertNotIn("%3F", editor.document().baseUrl().toString())
                loaded = editor.document().loadResource(
                    int(editor.document().ResourceType.ImageResource), QUrl("a.png")
                )
                self.assertIsInstance(loaded, QImage)
                self.assertFalse(loaded.isNull())
                self.assertEqual((loaded.width(), loaded.height()), (8, 6))
            finally:
                editor.deleteLater()
            if os.name == "nt":
                with patch("mdplus_native.host.subprocess.Popen") as popen:
                    self.assertTrue(reveal_path(verbatim_note))
                    popen.assert_called_once_with(["explorer.exe", "/select,", str(note)])

    @unittest.skipUnless(os.name == "nt", "Windows WM_NCCALCSIZE handling")
    def test_maximized_wm_nccalcsize_clamps_to_work_area_and_suppresses_native_border(self):
        import ctypes
        from ctypes import wintypes
        from mdplus_native.host import window_edge_hit

        class FakeWindow:
            def isMaximized(self):
                return True

            def isFullScreen(self):
                return False

            def devicePixelRatioF(self):
                return 1.0

        rect = wintypes.RECT(-8, -8, 1928, 1048)
        msg = wintypes.MSG()
        msg.hWnd = 0x1234
        msg.message = 0x83  # WM_NCCALCSIZE
        msg.wParam = 1
        msg.lParam = ctypes.addressof(rect)

        def fake_clamp(_hwnd, lparam):
            target = wintypes.RECT.from_address(int(lparam))
            target.left, target.top, target.right, target.bottom = 0, 0, 1920, 1040

        with patch("ctypes.windll.user32.IsZoomed", return_value=1), \
             patch("mdplus_native.host._clamp_maximized_client_rect", side_effect=fake_clamp) as clamp:
            result = window_edge_hit(FakeWindow(), b"windows_generic_MSG", ctypes.addressof(msg))
        self.assertEqual(result, 0)
        clamp.assert_called_once()
        self.assertEqual((rect.left, rect.top, rect.right, rect.bottom), (0, 0, 1920, 1040))


if __name__ == "__main__":
    unittest.main()
