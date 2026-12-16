"""Windows path identity and resource locations for development and packaged runs."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path
import shutil
import sys


FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_ROOT = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = RESOURCE_ROOT
PROTOTYPE_ROOT = RESOURCE_ROOT
AUDIT_ROOT = (
    Path(os.environ.get("MDPLUS_NATIVE_RUNTIME_DIR", str(
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local/share"))) / "MDPlusNative" / "Runtime"
    )))
    if FROZEN else REPOSITORY_ROOT / ".build"
)
FONT_CACHE_ROOT = RESOURCE_ROOT / "fonts" if FROZEN else AUDIT_ROOT / "fonts"
SOURCE_TOOLS_PATH = RESOURCE_ROOT / "source-tools.cjs" if FROZEN else AUDIT_ROOT / "source-tools.cjs"
APPLICATION_CONFIG = RESOURCE_ROOT / "config/application.json"


def local_path(path: str | Path) -> str:
    """Strip Windows verbatim prefixes before passing paths to Qt URLs or Explorer."""
    value = str(path)
    if value[:8].lower() == "\\\\?\\unc\\":
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def path_key(path: str | Path) -> str:
    """Compare user paths and the extended absolute paths returned by the core."""
    value = local_path(str(path).replace("/", "\\"))
    return ntpath.normcase(ntpath.abspath(value))


def node_executable() -> str | None:
    configured = os.environ.get("MDPLUS_NODE")
    if configured:
        return configured
    bundled = PROTOTYPE_ROOT / ("node.exe" if os.name == "nt" else "node")
    if bundled.is_file():
        return str(bundled)
    return shutil.which("node")
