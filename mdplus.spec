# -*- mode: python ; coding: utf-8 -*-
"""Self-contained Qt Widgets desktop package; no WebView2/QtWebEngine dependency."""
from pathlib import Path
import os
import shutil
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

repository = Path(SPECPATH)
build = repository / ".build"
core = repository / "native-core/target/release/mdplus-native-core.exe"
node = Path(shutil.which("node") or "")
source_tools = build / "source-tools.cjs"
fonts = build / "fonts"
for required in (core, node, source_tools, fonts / "manifest.json", repository / "node_modules/mathjax-full/package.json"):
    if not required.is_file():
        raise SystemExit(f"Missing build input: {required}")

# PyInstaller also searches PATH for transitive DLLs. Keep unrelated tools'
# private copies of Windows runtime libraries out of the application package.
windows = Path(os.environ["SystemRoot"])
os.environ["PATH"] = os.pathsep.join(
    str(directory) for directory in (
        Path(sys.executable).parent, Path(sys.base_prefix), node.parent,
        windows / "System32", windows,
    )
)

merman_data, merman_binaries, merman_hidden = collect_all("merman")
data = merman_data + copy_metadata("merman") + [
    (str(repository / "math-render.cjs"), "."),
    (str(repository / "fixtures"), "fixtures"),
    (str(repository / "node_modules"), "node_modules"),
    (str(source_tools), "."),
    (str(fonts), "fonts"),
    (str(repository / "assets/fonts/CascadiaCode.ttf"), "assets/fonts"),
    (str(repository / "assets/font-licenses"), "assets/font-licenses"),
    (str(repository / "config/application.json"), "config"),
    (str(repository / "assets/icons/icon.png"), "."),
]
analysis = Analysis(
    [str(repository / "app.py")],
    pathex=[str(repository)],
    binaries=merman_binaries + [(str(core), "."), (str(node), ".")],
    datas=data,
    hiddenimports=merman_hidden + collect_submodules("pygments.lexers"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
              "tkinter", "pypdfium2", "pytest", "fontTools", "brotli", "zopfli"],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, [], exclude_binaries=True,
    name="MDPlus", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False,
    icon=str(repository / "assets/icons/icon.ico"),
    disable_windowed_traceback=False,
)
collect = COLLECT(exe, analysis.binaries, analysis.datas, strip=False, upx=False, name="MDPlus")
