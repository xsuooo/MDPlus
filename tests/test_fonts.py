"""Font loading must retain every choice without preloading unused CJK faces."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtGui import QFont, QFontDatabase, QFontInfo, QRawFont
from PySide6.QtWidgets import QApplication

from mdplus_native.app import configure_fonts, configure_platform
from mdplus_native.fonts import BODY_FONTS, CODE_FONTS, ensure_selected_fonts, register_fonts


APP = QApplication.instance() or QApplication([])


class FontLoadingTests(unittest.TestCase):
    def test_windows_uses_freetype_without_changing_explicit_backend_or_other_hosts(self):
        cases = {
            "": "windows:fontengine=freetype",
            "windows": "windows:fontengine=freetype",
            "windows:darkmode=2": "windows:darkmode=2:fontengine=freetype",
            "windows:fontengine=directwrite": "windows:fontengine=directwrite",
            "windows:fontengine=freetype": "windows:fontengine=freetype",
            "offscreen": "offscreen",
            "xcb": "xcb",
        }
        with patch("mdplus_native.app.os.name", "nt"):
            for requested, expected in cases.items():
                with self.subTest(requested=requested), patch.dict(os.environ, {"QT_QPA_PLATFORM": requested}):
                    configure_platform()
                    configure_platform()
                    self.assertEqual(os.environ["QT_QPA_PLATFORM"], expected)

    def test_selected_faces_keep_bold_and_cjk_fallback_without_loading_other_choices(self):
        names = {
            "MiSans-Regular.ttf", "MiSans-Semibold.ttf", "JetBrainsMono.ttf",
            "SarasaGothicSC-Regular.ttf", "SarasaGothicSC-SemiBold.ttf",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in names | {"LXGWWenKai.ttf", "LXGWWenKai-Medium.ttf", "FiraCode.ttf"}:
                (root / name).write_bytes(b"fixture")
            with patch.object(APP, "_mdplus_registered_fonts", {}, create=True), \
                 patch.object(QFontDatabase, "addApplicationFont", return_value=7) as add, \
                 patch.object(QFontDatabase, "applicationFontFamilies", return_value=["test"]):
                requested = BODY_FONTS["misans"][1] + CODE_FONTS["jetbrains-sarasa"][1]
                loaded = register_fonts(root, root, families=requested)
                self.assertEqual(set(loaded), names)
                self.assertEqual({Path(call.args[0]).name for call in add.call_args_list}, names)
                register_fonts(root, root, families=requested)
                self.assertEqual(add.call_count, len(names))
                register_fonts(root, root, families=BODY_FONTS["wenkai"][1] + CODE_FONTS["fira-wenkai"][1])
                self.assertEqual(add.call_count, len(names) + 3)

    def test_registration_failure_can_retry_and_missing_faces_are_explicit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, "MiSans-Regular"):
                register_fonts(root, root, families=["MiSans"])
            (root / "JetBrainsMono.ttf").write_bytes(b"fixture")
            with patch.object(APP, "_mdplus_registered_fonts", {}, create=True), \
                 patch.object(QFontDatabase, "addApplicationFont", side_effect=[-1, 4]) as add, \
                 patch.object(QFontDatabase, "applicationFontFamilies", return_value=["JetBrains Mono"]):
                with self.assertRaisesRegex(RuntimeError, "JetBrainsMono"):
                    register_fonts(root, root, families=["JetBrains Mono"])
                self.assertEqual(register_fonts(root, root, families=["JetBrains Mono"]),
                                 {"JetBrainsMono.ttf": ["JetBrains Mono"]})
                self.assertEqual(add.call_count, 2)

    def test_configure_fonts_does_not_duplicate_installed_system_faces(self):
        previous = APP.font()
        try:
            with patch.object(QFontDatabase, "families", return_value=["Microsoft YaHei UI", "Cascadia Code"]), \
                 patch.object(QFontDatabase, "addApplicationFont") as add, \
                 patch("mdplus_native.fonts.register_fonts", return_value={}) as offline:
                self.assertEqual(configure_fonts(APP), {"body": "Microsoft YaHei UI", "code": "Cascadia Code"})
                add.assert_not_called()
                self.assertEqual(offline.call_args.kwargs["families"], ["Cascadia Code"])
        finally:
            APP.setFont(previous)

    def test_all_real_font_choices_and_chinese_fallbacks_remain_available(self):
        for body in BODY_FONTS:
            for code in CODE_FONTS:
                with self.subTest(body=body, code=code):
                    ensure_selected_fonts(body, code)
                    for families in (BODY_FONTS[body][1], CODE_FONTS[code][1]):
                        font = QFont()
                        font.setFamilies(families)
                        font.setPointSize(12)
                        self.assertEqual(QFontInfo(font).family(), families[0])
                    for families in (BODY_FONTS[body][1], CODE_FONTS[code][1][1:]):
                        font = QFont(families[0], 12)
                        self.assertTrue(QRawFont.fromFont(font).supportsCharacter(ord("中")))
                        font.setWeight(QFont.Weight.DemiBold)
                        self.assertTrue(QRawFont.fromFont(font).supportsCharacter(ord("文")))

    def test_unicode_path_falls_back_to_in_memory_font_bytes(self):
        source = Path(__file__).resolve().parents[1] / "assets/fonts/CascadiaCode.ttf"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "installed 中文 space"
            (root / "assets/fonts").mkdir(parents=True)
            copied = root / "assets/fonts/CascadiaCode.ttf"
            copied.write_bytes(source.read_bytes())
            with patch.object(APP, "_mdplus_registered_fonts", {}, create=True), \
                 patch.object(QFontDatabase, "addApplicationFont", return_value=-1) as by_path:
                loaded = register_fonts(root, root / "cache", families=["Cascadia Code"])
                self.assertEqual(by_path.call_count, 1)
                self.assertIn("Cascadia Code", loaded["CascadiaCode.ttf"])


if __name__ == "__main__":
    unittest.main()
