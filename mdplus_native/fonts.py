"""Prepare the existing bundled fonts for Qt without downloading font assets."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from collections.abc import Iterable

from PySide6.QtGui import QFontDatabase, QGuiApplication


BODY_FONTS = {
    "misans": ("MiSans", ["MiSans"]),
    "sarasa": ("更纱黑体", ["Sarasa Gothic SC", "更纱黑体 SC"]),
    "wenkai": ("霞鹜文楷", ["LXGW WenKai", "霞鹜文楷"]),
}
CODE_FONTS = {
    "jetbrains-sarasa": ("JetBrains Mono + 更纱黑体", ["JetBrains Mono", "Sarasa Gothic SC", "更纱黑体 SC"]),
    "fira-wenkai": ("Fira Code + 霞鹜文楷", ["Fira Code", "LXGW WenKai", "霞鹜文楷"]),
    "cascadia-misans": ("Cascadia Code + MiSans", ["Cascadia Code", "MiSans"]),
}
_FONT_FILES = {
    "MiSans": ("MiSans-Regular.ttf", "MiSans-Semibold.ttf"),
    "Sarasa Gothic SC": ("SarasaGothicSC-Regular.ttf", "SarasaGothicSC-SemiBold.ttf"),
    "LXGW WenKai": ("LXGWWenKai.ttf", "LXGWWenKai-Medium.ttf"),
    "JetBrains Mono": ("JetBrainsMono.ttf",),
    "Fira Code": ("FiraCode.ttf",),
    "Cascadia Code": ("CascadiaCode.ttf",),
}
_FAMILY_ALIASES = {"更纱黑体 SC": "Sarasa Gothic SC", "霞鹜文楷": "LXGW WenKai"}


def prepare_fonts(repository_root: Path, cache_dir: Path) -> list[Path]:
    """Convert WOFF2 to SFNT once; source digests invalidate cached conversions."""
    from fontTools.ttLib import TTFont

    source_dir = repository_root / "assets" / "fonts"
    cache_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = cache_dir / "manifest.json"
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    current = {}
    outputs = []
    for source in sorted(source_dir.glob("*.woff2")):
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        destination = cache_dir / (source.stem + ".ttf")
        if not destination.is_file() or previous.get(source.name) != digest:
            # Conversion only changes the container. Recalculating every CJK
            # glyph's bounds is expensive and would modify original metrics.
            with TTFont(source, recalcBBoxes=False, recalcTimestamp=False) as font:
                font.flavor = None
                descriptor, temporary_name = tempfile.mkstemp(prefix=source.stem + "-", suffix=".tmp", dir=cache_dir)
                os.close(descriptor)
                temporary = Path(temporary_name)
                try:
                    font.save(temporary)
                    os.replace(temporary, destination)
                finally:
                    if temporary.exists():
                        temporary.unlink()
        current[source.name] = digest
        outputs.append(destination)
    manifest_path.write_text(json.dumps(current, indent=2), encoding="utf-8")
    outputs.extend(sorted(source_dir.glob("*.ttf")))
    return outputs


def register_fonts(
    repository_root: Path, cache_dir: Path, *, prepare: bool = False,
    families: Iterable[str] | None = None,
) -> dict[str, list[str]]:
    """Register selected offline faces once, keeping fonts used by frozen exports.

    All choices remain on disk. A native Windows font database can retain
    multiple copies of every registered CJK font, so loading unused choices at
    startup costs much more than the editor and its document combined.
    """
    application = QGuiApplication.instance()
    if application is None:
        raise RuntimeError("Offline fonts require a GUI application.")
    if prepare:
        prepare_fonts(repository_root, cache_dir)
    selected = set(_FONT_FILES) if families is None else {
        _FAMILY_ALIASES.get(family, family) for family in families
    }
    files = []
    for family, names in _FONT_FILES.items():
        if family not in selected:
            continue
        for name in names:
            candidates = (cache_dir / name, repository_root / "assets/fonts" / name)
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
            if path is None:
                raise RuntimeError(f"离线字体不可用，请重新准备或安装原生版本：{name}")
            files.append(path)
    registry = getattr(application, "_mdplus_registered_fonts", None)
    if registry is None:
        registry = {}
        application._mdplus_registered_fonts = registry
    loaded = {}
    for path in files:
        key = str(path.resolve())
        if key not in registry:
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id < 0:
                try:
                    font_id = QFontDatabase.addApplicationFontFromData(path.read_bytes())
                except OSError:
                    font_id = -1
            if font_id < 0:
                raise RuntimeError(f"无法载入离线字体：{path.name}")
            registry[key] = (font_id, QFontDatabase.applicationFontFamilies(font_id))
        loaded[path.name] = list(registry[key][1])
    return loaded


def ensure_selected_fonts(body: str, code: str) -> dict[str, list[str]]:
    from .paths import FONT_CACHE_ROOT, REPOSITORY_ROOT

    return register_fonts(
        REPOSITORY_ROOT, FONT_CACHE_ROOT,
        families=BODY_FONTS[body][1] + CODE_FONTS[code][1],
    )
