"""Native appearance, typography and customizable multi-binding shortcuts."""

from __future__ import annotations

import copy
import math
import re
from typing import NamedTuple

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QAbstractSpinBox, QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout, QFrame, QGridLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QToolButton,
    QTabWidget, QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .fonts import BODY_FONTS, CODE_FONTS, ensure_selected_fonts
from .host import size_dialog
from .positions import restore_reading_anchor


SHORTCUT_LABELS = {
    "new": "新建", "open": "打开", "quickOpen": "快速切换 / 打开",
    "save": "保存", "saveAs": "另存为", "exportHtml": "导出 HTML",
    "exportPdf": "打印 / 保存 PDF", "search": "查找", "toggleOutline": "切换目录",
    "toggleSource": "切换 Markdown 模式", "closeTab": "关闭标签", "nextTab": "下一个标签", "prevTab": "上一个标签",
}
DEFAULT_SHORTCUTS = {
    "new": ["ctrl+n"], "open": ["ctrl+o"], "quickOpen": ["ctrl+p"],
    "save": ["ctrl+s"], "saveAs": ["ctrl+shift+s"], "exportHtml": ["ctrl+shift+h"],
    "exportPdf": ["ctrl+shift+p"], "search": ["ctrl+f"],
    "toggleOutline": ["ctrl+shift+e", "f11"], "toggleSource": ["ctrl+shift+m", "f2"],
    "closeTab": ["ctrl+w"], "nextTab": ["ctrl+tab"], "prevTab": ["ctrl+shift+tab"],
}
DEFAULT_PREFERENCES = {
    "theme": "light", "appearance": "folio", "material": "solid", "body_font": "misans",
    "code_font": "jetbrains-sarasa", "editor_width": "centered", "zoom": 100,
    "session_restore": True, "autosave": True, "shortcuts": DEFAULT_SHORTCUTS,
}
_FUNCTIONS = {f"f{index}" for index in range(1, 13)}
_KEYS = {
    "tab", "escape", "enter", "space", "backspace", "delete", "insert", "home", "end",
    "pageup", "pagedown", "arrowup", "arrowdown", "arrowleft", "arrowright",
} | _FUNCTIONS
_SYMBOLS = set(",./-=[];'")
_QT_NAMES = {
    "escape": "Esc", "enter": "Return", "space": "Space", "arrowup": "Up",
    "arrowdown": "Down", "arrowleft": "Left", "arrowright": "Right",
    "pageup": "PgUp", "pagedown": "PgDown", "delete": "Del", "insert": "Ins",
}


def canonicalize(binding) -> str | None:
    if not isinstance(binding, str) or not binding or re.search(r"\s", binding):
        return None
    parts = binding.lower().split("+")
    key = parts[-1]
    if not (key in _KEYS or key in _SYMBOLS or len(key) == 1 and key.isascii() and key.isalnum()):
        return None
    modifiers = parts[:-1]
    if len(set(modifiers)) != len(modifiers) or any(modifier not in {"ctrl", "alt", "shift", "meta"} for modifier in modifiers):
        return None
    if not modifiers and key not in _FUNCTIONS:
        return None
    return "+".join([modifier for modifier in ("ctrl", "alt", "shift", "meta") if modifier in modifiers] + [key])


def sanitize_shortcuts(raw) -> dict[str, list[str]]:
    source = raw if isinstance(raw, dict) else {}
    result = {}
    for action, defaults in DEFAULT_SHORTCUTS.items():
        if action not in source:
            result[action] = list(defaults)
            continue
        value = source[action]
        if value is None:
            result[action] = []
        elif isinstance(value, str):
            result[action] = [canonicalize(value)] if canonicalize(value) else list(defaults)
        elif isinstance(value, list):
            normalized = list(dict.fromkeys(key for item in value if (key := canonicalize(item))))
            result[action] = normalized if normalized or not value else list(defaults)
        else:
            result[action] = list(defaults)
    for action, defaults in DEFAULT_SHORTCUTS.items():
        raw_action = source.get(action)
        explicit = ([canonicalize(raw_action)] if isinstance(raw_action, str) else
                    [canonicalize(item) for item in raw_action] if isinstance(raw_action, list) else [])
        result[action] = [
            key for key in result[action]
            if key not in _FUNCTIONS or key in explicit
            or not any(other != action and key in bindings for other, bindings in result.items())
        ]
        if isinstance(raw_action, str) and canonicalize(raw_action):
            for key in defaults:
                if key in _FUNCTIONS and not any(key in bindings for bindings in result.values()):
                    result[action].append(key)
    return result


def shortcut_index(bindings) -> dict[str, str]:
    index = {}
    for action in SHORTCUT_LABELS:
        for binding in bindings.get(action, []):
            if key := canonicalize(binding):
                index.setdefault(key, action)
    return index


def shortcut_conflicts(bindings) -> dict[str, list[str]]:
    owners = {}
    for action in SHORTCUT_LABELS:
        for binding in dict.fromkeys(bindings.get(action, [])):
            if key := canonicalize(binding):
                owners.setdefault(key, []).append(action)
    return {key: actions for key, actions in owners.items() if len(actions) > 1}


def key_sequence(binding: str) -> QKeySequence:
    parts = binding.split("+")
    key = parts[-1]
    mods = parts[:-1]
    if key == "tab" and "shift" in mods:
        qt_key = "Backtab"
    else:
        qt_key = _QT_NAMES.get(key, key.upper())
    return QKeySequence("+".join([part.capitalize() for part in mods] + [qt_key]))


def key_sequences(binding: str) -> list[QKeySequence]:
    primary = key_sequence(binding)
    parts = binding.split("+")
    if parts[-1] == "tab" and "shift" in parts[:-1]:
        fallback = QKeySequence("+".join([part.capitalize() for part in parts[:-1]] + ["Tab"]))
        return [primary, fallback]
    return [primary]


def binding_from_sequence(sequence: QKeySequence) -> str | None:
    if sequence.count() != 1 or sequence.isEmpty():
        return None
    raw = sequence.toString(QKeySequence.SequenceFormat.PortableText).lower()
    if raw.endswith("++"):
        parts = [part for part in raw[:-2].split("+") if part] + ["+"]
    else:
        parts = raw.split("+")
    reverse = {value.lower(): key for key, value in _QT_NAMES.items()}
    if parts:
        key = reverse.get(parts[-1], parts[-1])
        if key == "backtab":
            key = "tab"
            if "shift" not in parts[:-1]:
                parts = parts[:-1] + ["shift", key]
            else:
                parts[-1] = key
        else:
            parts[-1] = key
    return canonicalize("+".join(parts))


def normalize_zoom(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 100
    return min(250, max(50, math.floor(value / 10 + 0.5) * 10))


def sanitize_preferences(raw) -> dict:
    source = raw if isinstance(raw, dict) else {}
    result = copy.deepcopy(DEFAULT_PREFERENCES)
    for key, valid in (
        ("theme", {"light", "dark"}), ("appearance", APPEARANCES),
        ("body_font", BODY_FONTS), ("code_font", CODE_FONTS), ("editor_width", {"centered", "full"}),
    ):
        value = source.get(key)
        if isinstance(value, str) and value in valid:
            result[key] = value
    result["material"] = "solid"
    result["zoom"] = normalize_zoom(source.get("zoom", 100))
    for key in ("session_restore", "autosave"):
        result[key] = source.get(key) is not False
    result["shortcuts"] = sanitize_shortcuts(source.get("shortcuts"))
    return result


class StudioPalette(NamedTuple):
    background: str
    paper: str
    text: str
    accent: str
    selection: str
    border: str
    chrome: str
    strip: str
    muted: str
    success: str


class Appearance(NamedTuple):
    label: str
    cover_angle: int
    light: StudioPalette
    dark: StudioPalette


PRESETS = {
    "folio": Appearance("纸页 · Folio", -9,
        StudioPalette("#eeeee6", "#fbfaf5", "#383b32", "#a63823", "#f2e5db", "#dddfd3", "#f6f5ee", "#e0e3d8", "#686c60", "#456947"),
        StudioPalette("#1a1c17", "#1e211b", "#d8dace", "#ffb99a", "#42342b", "#363c30", "#242720", "#181a16", "#a6ad99", "#a7d4a0")),
    "nocturne": Appearance("夜航 · Nocturne", 7,
        StudioPalette("#e7eade", "#f7f9f1", "#353d2b", "#425520", "#dfe7cc", "#d6dccb", "#f0f3e8", "#e7eade", "#626e53", "#52652d"),
        StudioPalette("#10150f", "#141b12", "#d4dfc8", "#d8eba4", "#2b3920", "#303f29", "#1a2117", "#10150f", "#a5b496", "#c6dd8b")),
    "prism": Appearance("冷光 · Prism", -5,
        StudioPalette("#edf1f7", "#fafcfe", "#354257", "#2d4bb2", "#e1e8fb", "#d9e1ec", "#f5f8fc", "#e3eaf5", "#66738b", "#365bc8"),
        StudioPalette("#101824", "#142030", "#d9e6f6", "#c6ddff", "#293e5b", "#30445e", "#192638", "#101824", "#a3b8d1", "#aecfff")),
    "tide": Appearance("潮汐 · Tide", -4,
        StudioPalette("#e4efec", "#f6fbfa", "#203f40", "#086762", "#cfe8e3", "#c2d8d3", "#edf6f3", "#dbeae6", "#4e6a68", "#276253"),
        StudioPalette("#101e20", "#142427", "#dceceb", "#7adbd0", "#244643", "#304a4b", "#192e30", "#112124", "#a2bfba", "#98d8b5")),
    "umber": Appearance("陶土 · Umber", -11,
        StudioPalette("#eee5dc", "#fff8ef", "#49372f", "#944324", "#f1ddc9", "#dfcdbb", "#f6ece0", "#e9dccd", "#745f50", "#506648"),
        StudioPalette("#211a18", "#2a211e", "#efdfd1", "#f3ad7d", "#4c352a", "#4f3d33", "#302620", "#241c18", "#c0a995", "#b8c79b")),
    "iris": Appearance("鸢尾 · Iris", 5,
        StudioPalette("#ede9f3", "#fbf9fe", "#393244", "#6d458d", "#e9dcf5", "#d9cfe6", "#f4eff8", "#e6dfed", "#71617e", "#526b58"),
        StudioPalette("#1b1823", "#221e2c", "#ede7f4", "#d4b1f5", "#40314f", "#45394f", "#2b2434", "#1e1926", "#b9a9c6", "#a4cdb6")),
    "graphite": Appearance("石墨 · Graphite", 2,
        StudioPalette("#e8eaec", "#fafafb", "#26292e", "#33455d", "#dde3e9", "#cfd3d7", "#f2f3f4", "#e1e4e7", "#5e656f", "#465e50"),
        StudioPalette("#17181a", "#1e2023", "#e7e8ea", "#c4d4e8", "#343c46", "#3b3f45", "#26282c", "#1a1b1e", "#adb2bc", "#b6c9bc")),
}
APPEARANCES = {key: preset.label for key, preset in PRESETS.items()}


def palette_for(settings):
    preset = PRESETS[settings["appearance"]]
    return preset.dark if settings["theme"] == "dark" else preset.light


def appearance_stylesheet(material="solid", colors=None, *, dark: bool = False) -> str:
    background, paper, text, accent, selection, border, chrome, strip, muted, success = (
        "palette(window)", "palette(base)", "palette(text)", "palette(link)", "palette(highlight)",
        "palette(mid)", "palette(button)", "palette(alternate-base)", "palette(dark)", "palette(link-visited)",
    )
    return f"""
QMainWindow, QWidget#workspace, QWidget#workspacePanel, QWidget#nativeSearchPanel, QWidget#nativeWelcome {{
  background: {paper}; color: {text};
}}
QMenuBar, QMenu, QToolBar, QDialog {{ background: {chrome}; color: {text}; }}
QMenu#appearanceMenu {{ background:{paper}; border:1px solid {border}; padding:5px; }}
QMenu#appearanceMenu::item {{ padding:6px 15px 6px 28px; border-radius:4px; }}
QMenu#appearanceMenu::item:selected {{ background:{selection}; color:{text}; }}
QMenu#appearanceMenu::separator {{ height:1px; background:{border}; margin:4px 6px; }}
QMenu::item:selected, QToolButton:hover, QToolButton:checked {{ background: {selection}; }}
QToolBar {{ spacing: 4px; border: 0; border-bottom: 1px solid {border}; padding: 4px; }}
QToolButton {{ padding: 5px 8px; border-radius: 5px; color:{text}; border:1px solid transparent; background:transparent; }}
QToolButton:disabled {{ color:{muted}; }}
QToolButton:focus, QPushButton:focus {{ border:1px solid {accent}; }}
QToolButton::menu-indicator {{ image:none; width:0; }}
QToolBar#studioToolbar {{ padding:0; spacing:0; border:0; border-bottom:1px solid {border}; background:{paper}; }}
QWidget#titleRow {{ background:{paper}; font-size:13px; }}
QToolButton#newDocument {{ background:{selection}; color:{accent}; border:1px solid {border}; }}
QToolButton#windowClose:hover {{ background:#c63832; color:white; }}
QFrame#viewActions {{ background:transparent; border:1px solid {border}; border-radius:8px; }}
QFrame#modeSwitcher {{ background:{chrome}; border:1px solid {border}; border-radius:8px; }}
QFrame#modeSwitcher QToolButton {{ padding:0; border:0; border-radius:6px; background:transparent; color:{muted}; }}
QFrame#modeSwitcher QToolButton:hover {{ background:{strip}; color:{text}; }}
QFrame#modeSwitcher QToolButton:checked {{ background:{selection}; color:{accent}; }}
QFrame#windowSeparator, QFrame#welcomeRule {{ background:{border}; }}
QFrame#tabStrip {{ background:{paper}; border-bottom:1px solid {border}; }}
QTabBar#paperTabs::tab {{ background:transparent; color:{muted};
 height:33px; padding:0 5px 0 23px; margin-right:3px; border:1px solid transparent;
 border-bottom:0; border-top-left-radius:8px; border-top-right-radius:8px; }}
QTabBar#paperTabs::tab:hover {{ background:{chrome}; color:{text}; }}
QTabBar#paperTabs::tab:selected {{ background:{chrome}; border-color:{border}; color:{text}; }}
QToolButton#tabClose {{ padding:0; color:{muted}; }}
QTabWidget::pane {{ border: 1px solid {border}; background: {paper}; }}
QTabBar::tab {{ padding: 9px 15px; background: {background}; color: {text}; }}
QTabBar::tab:selected {{ background: {paper}; color: {accent}; }}
QTextEdit, QPlainTextEdit {{ background: {paper}; color: {text}; border: 0;
  selection-background-color: {selection}; selection-color: {text}; }}
QTreeWidget, QListWidget {{ background: {paper}; color: {text}; border: 0; }}
QTreeWidget::item, QListWidget::item {{ padding: 6px 3px; }}
QTreeWidget::item:selected, QListWidget::item:selected {{ background: {selection}; color: {text}; }}
QLabel, QCheckBox, QGroupBox {{ color: {text}; }}
QLineEdit, QComboBox, QSpinBox, QKeySequenceEdit {{ background: {paper}; color: {text};
  border: 1px solid {border}; border-radius: 4px; padding: 5px; }}
QPushButton {{ color: {text}; background: {paper}; border: 1px solid {border};
  border-radius: 4px; padding: 6px 9px; }}
QPushButton:hover {{ background: {selection}; }}
QStatusBar {{ background:{paper}; color:{muted}; border-top:1px solid {border}; padding:0 12px; }}
QStatusBar::item {{ border:0; }}
QStatusBar QLabel, QStatusBar QToolButton {{ color:{muted}; font-size:12px; }}
QStatusBar QToolButton:hover {{ color:{text}; }}
QLabel#saveState {{ color:{success}; }}
QFrame#paperEdge {{ background:{border}; }}
QWidget#nativeWelcome, QListWidget#welcomeRecents {{ background:{paper}; }}
QLabel#welcomeHint, QLabel#welcomeRecentsTitle {{ color:{muted}; }}
QPushButton#welcomePrimary {{ background:{accent}; color:{paper}; border:0; }}
QPushButton#welcomeExample {{ background:transparent; border:0; color:{text}; text-decoration:underline; }}
 QDialog#saveChangesDialog {{ background:{chrome}; }}
 QDialog#saveChangesDialog QLabel#saveTitle {{ color:{text}; font-size:15px; font-weight:600; }}
 QDialog#saveChangesDialog QLabel#saveMessage {{ color:{muted}; }}
 QDialog#saveChangesDialog QPushButton#savePrimary {{ background:{accent}; color:{paper}; border:0; font-weight:600; }}
 QDialog#saveChangesDialog QPushButton#savePrimary:hover {{ background:{success}; color:{paper}; }}
 QDialog#saveChangesDialog QPushButton#saveDiscard {{ background:{paper}; color:{text}; }}
 QDialog#saveChangesDialog QPushButton#saveCancel:focus {{ border:1px solid {accent}; }}
QScrollBar:vertical {{ background:{paper}; width:9px; margin:0; }}
QScrollBar::handle:vertical {{ background:{border}; min-height:24px; border-radius:3px; margin:2px; }}
QScrollBar::handle:vertical:hover {{ background:{muted}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background:transparent; }}
QScrollBar:horizontal {{ background:{paper}; height:9px; margin:0; }}
QScrollBar::handle:horizontal {{ background:{border}; min-width:24px; border-radius:3px; margin:2px; }}
QScrollBar::handle:horizontal:hover {{ background:{muted}; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width:0; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background:transparent; }}
QSplitter::handle {{ background: {border}; width: 1px; }}
QToolBar#writingToolbar {{ background:{paper}; border:0; border-bottom:1px solid {border}; spacing:2px; padding:4px; }}
QToolBar#writingToolbar QToolButton {{ min-width:23px; min-height:24px; padding:2px 4px; border-radius:5px; }}
QToolBar#writingToolbar QToolButton#qt_toolbar_ext_button {{ min-width:18px; padding:0; }}
QToolBar#writingToolbar QToolButton:checked {{ background:{selection}; border-color:{border}; }}
QToolBar#writingToolbar::separator {{ background:{border}; width:1px; margin:6px 5px; }}
QFrame#modeContextBar {{ background:{paper}; border:0; border-bottom:1px solid {border}; }}
QFrame#modeContextBar QToolButton {{ min-height:24px; padding:2px 8px; border-radius:5px; font-size:12px; }}
QFrame#modeContextBar QToolButton:checked {{ background:{selection}; color:{accent}; border:1px solid {border}; }}
QLabel#modeBarHint {{ color:{muted}; font-size:12px; }}
QWidget#nativeSearchPanel {{ background:{chrome}; border-bottom:1px solid {border}; }}
QFrame#noticeBar {{ background:{chrome}; border-top:1px solid {border}; }}
QLabel#notice {{ color:{text}; padding:0; }}
QToolButton#noticeClose {{ padding:0; color:{muted}; border-radius:4px; }}
QToolButton#noticeClose:hover {{ background:{selection}; color:{text}; }}
QListWidget#slashMenu {{ background:{chrome}; border:1px solid {border}; border-radius:8px; padding:4px; }}
QListWidget#slashMenu::item {{ padding:5px 10px; border-radius:5px; }}
QListWidget#slashMenu::item:selected {{ background:{selection}; color:{text}; }}
QTabWidget#sidebarTabs::pane {{ border:0; border-top:1px solid {border}; background:{paper}; }}
QTabWidget#sidebarTabs QTabBar::tab {{ background:transparent; color:{muted}; padding:7px 14px; border:0; border-bottom:2px solid transparent; }}
QTabWidget#sidebarTabs QTabBar::tab:selected {{ color:{accent}; border-bottom-color:{accent}; font-weight:600; }}
QTreeWidget#outlineTree::item {{ padding:5px 8px; border-left:3px solid transparent; border-radius:3px; }}
QTreeWidget#outlineTree::item:selected {{ background:{selection}; color:{text}; border-left:3px solid {accent}; font-weight:600; }}
QComboBox#paragraphChoice {{ background:{chrome}; min-width:44px; border-radius:5px; padding:3px 23px 3px 8px; }}
QComboBox#paragraphChoice::drop-down {{ background:transparent; border:0; width:21px; }}
QComboBox#paragraphChoice::down-arrow {{ image:none; width:0; height:0; }}
QLabel#outlineTitle {{ padding:10px 12px 4px; color:{muted}; font-size:12px; font-weight:600; }}
QFrame#codeHeader {{ background:{chrome}; border:0; border-bottom:1px solid {border}; }}
QFrame#codeHeader QToolButton {{ font-size:12px; padding:2px 7px; color:{muted}; }}
QFrame#codeHeader QToolButton#copyCode, QFrame#codeHeader QToolButton#wrapCode {{ background:{paper}; border:1px solid {border}; min-width:44px; }}
QScrollBar#codeScroll:horizontal {{ background:transparent; height:10px; }}
QScrollBar#codeScroll::handle:horizontal {{ background:{muted}; min-width:20px; margin:2px 0; border-radius:3px; }}
QScrollBar#codeScroll::add-line:horizontal, QScrollBar#codeScroll::sub-line:horizontal {{ width:0; }}
QScrollBar#codeScroll::add-page:horizontal, QScrollBar#codeScroll::sub-page:horizontal {{ background:transparent; }}
QDialog#mediaViewer {{ background:{paper}; }}
QDialog#mediaViewer QScrollArea {{ background:{chrome}; border:1px solid {border}; border-radius:6px; }}
QPlainTextEdit#specialSource {{ background:{paper}; color:{text}; border:1px solid {border}; border-radius:6px; padding:6px; }}
"""


class WindowAppearance(QObject):
    def apply(self, settings, material):
        window = self.parent()
        colors = palette_for(settings)
        palette = QPalette(QApplication.palette())
        roles = QPalette.ColorRole
        color_roles = (
            (roles.Window, colors.background), (roles.Base, colors.paper), (roles.Text, colors.text),
            (roles.WindowText, colors.text), (roles.ButtonText, colors.text), (roles.HighlightedText, colors.text),
            (roles.Link, colors.accent), (roles.Highlight, colors.selection), (roles.Mid, colors.border),
            (roles.Button, colors.chrome), (roles.AlternateBase, colors.strip), (roles.Dark, colors.muted),
            (roles.PlaceholderText, colors.muted), (roles.LinkVisited, colors.success),
        )
        for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
            for role, ink in color_roles:
                value = colors.muted if group == QPalette.ColorGroup.Disabled and role in {
                    roles.Text, roles.WindowText, roles.ButtonText, roles.HighlightedText,
                } else ink
                palette.setColor(group, role, QColor(value))
        QApplication.setPalette(palette)
        view_actions = window.findChild(QWidget, "viewActions")
        if view_actions:
            view_actions.setProperty("darkTheme", settings["theme"] == "dark")
        style_key = (material, settings["theme"], settings["appearance"], settings["body_font"])
        if getattr(self, "style_key", None) != style_key:
            self.style_key = style_key
            self.material = material
            self.body_font = settings["body_font"]
            window.setStyleSheet(appearance_stylesheet(material, colors, dark=settings["theme"] == "dark"))
            return
        # Qt caches the resolved palette in each polished stylesheet widget.
        # A never-shown widget resolves current colors during its first polish.
        for widget in [window, *window.findChildren(QWidget)]:
            if widget.isVisible():
                widget.style().polish(widget)
            elif widget.testAttribute(Qt.WidgetAttribute.WA_WState_Polished):
                widget.installEventFilter(self)
        window.update()

    def eventFilter(self, widget, event):  # noqa: N802
        if event.type() == QEvent.Type.Show:
            widget.removeEventFilter(self)
            widget.style().polish(widget)
        return False


def apply_window_appearance(window, settings):
    if not hasattr(window, "_window_appearance"):
        window._window_appearance = WindowAppearance(window)
    window._window_appearance.apply(settings, getattr(window, "effective_material", "solid"))


def _dialog_palette(settings) -> QPalette:
    background, paper, text, accent, selection, _border, chrome, _, _muted, _ = palette_for(settings)
    palette = QPalette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        palette.setColor(group, QPalette.ColorRole.Window, QColor(paper))
        palette.setColor(group, QPalette.ColorRole.WindowText, QColor(text))
        palette.setColor(group, QPalette.ColorRole.Base, QColor(chrome))
        palette.setColor(group, QPalette.ColorRole.AlternateBase, QColor(background))
        palette.setColor(group, QPalette.ColorRole.Text, QColor(text))
        palette.setColor(group, QPalette.ColorRole.Button, QColor(chrome))
        palette.setColor(group, QPalette.ColorRole.ButtonText, QColor(text))
        palette.setColor(group, QPalette.ColorRole.Highlight, QColor(selection))
        palette.setColor(group, QPalette.ColorRole.HighlightedText, QColor(text))
        palette.setColor(group, QPalette.ColorRole.Link, QColor(accent))
    return palette


def preference_stylesheet(settings):
    background, paper, text, accent, selection, border, chrome, _, muted, _ = palette_for(settings)
    return f"""
QDialog#preferences, QWidget#preferencePage, QScrollArea#preferenceScroll {{ background:{paper}; color:{text}; border:0; }}
QDialog#preferences QLabel, QDialog#preferences QCheckBox {{ color:{text}; }}
QTabWidget#preferenceTabs::pane {{ background:{paper}; border:0; border-top:1px solid {border}; }}
QTabWidget#preferenceTabs QTabBar::tab {{ background:transparent; color:{muted}; padding:8px 16px; border-bottom:2px solid transparent; }}
QTabWidget#preferenceTabs QTabBar::tab:selected {{ color:{accent}; border-bottom-color:{accent}; font-weight:600; }}
QDialog#preferences QLabel#sectionTitle {{ font-size:15px; font-weight:600; color:{text}; }}
QDialog#preferences QLabel#materialHint {{ color:{muted}; font-size:12px; }}
QDialog#preferences QComboBox, QDialog#preferences QSpinBox, QDialog#preferences QKeySequenceEdit {{
    background:{chrome}; color:{text}; border:1px solid {border}; border-radius:7px; padding:5px 10px; min-height:21px;
}}
QDialog#preferences QListWidget {{
    background:{chrome}; color:{text}; border:1px solid {border}; border-radius:7px; padding:4px;
}}
QDialog#preferences QListWidget::item:selected {{ background:{selection}; color:{text}; }}
QDialog#preferences QComboBox {{ padding-right:30px; }}
QDialog#preferences QComboBox::drop-down {{ background:transparent; border:0; width:28px; }}
QDialog#preferences QComboBox::down-arrow {{ image:none; width:0; height:0; }}
QDialog#preferences QComboBox:hover, QDialog#preferences QSpinBox:hover {{ border-color:{muted}; }}
QDialog#preferences QComboBox:focus, QDialog#preferences QSpinBox:focus, QDialog#preferences QKeySequenceEdit:focus {{ border-color:{accent}; }}
QDialog#preferences QComboBox:disabled, QDialog#preferences QToolButton:disabled {{ color:{muted}; background:{background}; }}
QDialog#preferences QComboBox QAbstractItemView {{ background:{paper}; color:{text}; border:1px solid {border};
    selection-background-color:{selection}; selection-color:{text}; padding:3px; }}
QToolButton#materialChoice {{ background:{chrome}; border:1px solid {border}; border-radius:8px; padding:5px; color:{text}; }}
QToolButton#materialChoice:hover, QToolButton#zoomStep:hover {{ background:{selection}; }}
QToolButton#materialChoice:checked, QToolButton#materialChoice:focus {{ background:{selection}; border:1px solid {accent}; color:{accent}; }}
QToolButton#zoomStep {{ background:{chrome}; color:{text}; border:1px solid {border}; border-radius:7px; padding:0; font-size:17px; }}
QToolButton#zoomStep:focus {{ border-color:{accent}; }}
QDialog#preferences QPushButton {{ background:{chrome}; color:{text}; border:1px solid {border}; min-width:58px; min-height:20px; padding:6px 12px; border-radius:7px; }}
QDialog#preferences QPushButton:hover {{ background:{selection}; }}
QDialog#preferences QPushButton#applySettings {{ background:{accent}; border-color:{accent}; color:{paper}; font-weight:600; }}
QDialog#preferences QPushButton#applySettings:focus {{ border:2px solid {text}; padding:5px 11px; }}
"""


def _capture_view(editor):
    top = editor.cursorForPosition(QPoint(2, 2))
    return editor, editor.textCursor(), top, editor.cursorRect(top).top(), editor.horizontalScrollBar().value()


def _restore_views(views):
    for editor, selection, top, gap, left in views:
        if editor.textCursor() != selection:
            editor.setTextCursor(selection)
        restore_reading_anchor(editor, top, gap)
        editor.horizontalScrollBar().setValue(left)


class _WidthAdapter(QObject):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.centered = True
        self.scale = 1.0
        self.pending = None
        self.updating = False
        self.rules = []
        if editor.objectName() == "nativeRichEditor":
            editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        if hasattr(editor, "blockCountChanged") and hasattr(editor, "line_number_width"):
            editor.blockCountChanged.connect(self.update)
        editor.installEventFilter(self)

    def update(self):
        if self.updating:
            return
        self.updating = True
        try:
            # The outer control retains full width; only its text viewport is
            # centered. Changing layout never inserts Markdown or undo records.
            width = self.editor.contentsRect().width()
            scrollbar = self.editor.verticalScrollBar().sizeHint().width()
            gutter = min(round(width * .12), round(min(56, max(20, self.editor.window().width() * .05)) * self.scale))
            inset = max(gutter, (width - scrollbar - round(720 * self.scale)) // 2) if self.centered else round(min(32, max(16, width * .02)) * self.scale)
            text_margin = round(self.editor.document().documentMargin())
            gutter_min = self.editor.line_number_width() if hasattr(self.editor, "line_number_width") else 0
            left = max(gutter_min, inset - text_margin)
            right = max(0, inset - text_margin) + (scrollbar if self.editor.verticalScrollBar().isHidden() else 0)
            margins = self.editor.viewportMargins()
            if margins.left() != left or margins.right() != right:
                self.editor.setViewportMargins(left, 0, right, 0)
            if hasattr(self.editor, "_update_line_number_geometry"):
                self.editor._update_line_number_geometry()
            for rule, x in zip(self.rules, (inset - gutter, width - scrollbar - inset + gutter - 1)):
                rule.setGeometry(x, 0, 1, self.editor.height())
                rule.setVisible(self.centered)
        finally:
            self.updating = False

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.Resize:
            self.update()
        elif event.type() == QEvent.Type.Show and self.pending is not None:
            view = _capture_view(watched)
            _apply_typography(watched, self.pending)
            _restore_views([view])
        return False


def apply_editor_preferences(page, settings: dict, *, allow_font_fallback: bool = False):
    p = sanitize_preferences(settings)
    font_error = None
    try:
        ensure_selected_fonts(p["body_font"], p["code_font"])
    except RuntimeError as error:
        if not allow_font_fallback:
            raise
        font_error = error
    for editor in (page.rich, page.source):
        view = _capture_view(editor)
        _apply_typography(editor, p)
        _restore_views([view])
    if hasattr(page.rich, "set_code_theme"):
        page.rich.set_code_theme(p["theme"] == "dark", palette_for(p).accent)
    if hasattr(page.source, "set_source_theme"):
        colors = palette_for(p)
        page.source.set_source_theme(p["theme"] == "dark", colors.accent, colors.muted, colors.success, colors.chrome)
    if font_error is not None:
        raise font_error


def _apply_typography(editor, p):
    rich = isinstance(editor, QTextEdit)
    body_families = BODY_FONTS[p["body_font"]][1]
    code_families = CODE_FONTS[p["code_font"]][1]
    scale = p["zoom"] / 100
    adapter = getattr(editor, "_native_width_adapter", None)
    if adapter is None:
        adapter = editor._native_width_adapter = _WidthAdapter(editor)
    adapter.pending = None
    adapter.centered = p["editor_width"] == "centered"
    adapter.scale = scale
    font = QFont()
    font.setFamilies(body_families if rich else code_families)
    font.setPointSizeF((12 if rich else 11) * scale)
    if not rich:
        for feature in ("liga", "calt"):
            font.setFeature(QFont.Tag(feature), 0)
    document = editor.document()
    # Qt otherwise lays out the entire table once per highlighted cell.
    batch = rich and document.isLayoutEnabled()
    if batch:
        document.setLayoutEnabled(False)
    try:
        if editor.font() != font:
            editor.setFont(font)
        if document.defaultFont() != font:
            document.setDefaultFont(font)
        if not rich:
            editor.setTabStopDistance(editor.fontMetrics().horizontalAdvance(" ") * 4)
        adapter.update()
        if rich:
            if hasattr(editor, "set_typography"):
                editor.set_typography(body_families, code_families, scale)
            else:
                document.setDefaultStyleSheet(f'code, pre {{ font-family: "{code_families[0]}"; }}')
            editor.setProperty("mdplus_body_families", body_families)
            editor.setProperty("mdplus_code_families", code_families)
        editor.setProperty("mdplus_zoom", p["zoom"])
    finally:
        if batch:
            document.setLayoutEnabled(True)


def apply_preferences(window, pages, settings: dict, *, previous=None, allow_font_fallback: bool = False):
    p = sanitize_preferences(settings)
    applied = getattr(window, "_applied_preferences", {})
    if previous is None:
        previous = applied
    changed = {key for key in p if previous.get(key) != p[key]}
    typography = bool(changed & {"body_font", "code_font", "editor_width", "zoom"})
    pages = list(pages)
    views = []
    if typography:
        for page in pages:
            for editor in (page.rich, page.source):
                adapter = getattr(editor, "_native_width_adapter", None)
                if changed == {"zoom"} and adapter and not editor.isVisible():
                    adapter.pending = p
                else:
                    views.append(_capture_view(editor))
    font_error = None
    if changed & {"body_font", "code_font"}:
        try:
            ensure_selected_fonts(p["body_font"], p["code_font"])
        except RuntimeError as error:
            if not allow_font_fallback:
                raise
            font_error = error
    if "body_font" in changed and font_error is None:
        ui_font = QFont(QApplication.font())
        ui_font.setFamilies(BODY_FONTS[p["body_font"]][1])
        if QApplication.font() != ui_font:
            QApplication.setFont(ui_font)
        window.setFont(ui_font)
    if changed & {"appearance", "theme", "material", "body_font"}:
        if changed & {"theme", "material"} and hasattr(window, "apply_material"):
            window.apply_material(p)
        apply_window_appearance(window, p)
        if hasattr(window, "update_chrome"):
            window.update_chrome(p)
    for editor, *_ in views:
        _apply_typography(editor, p)
    if changed & {"theme", "appearance"}:
        colors = palette_for(p)
        for page in pages:
            if hasattr(page.rich, "request_code_theme"):
                page.rich.request_code_theme(p["theme"] == "dark", colors.accent)
            if hasattr(page.source, "set_source_theme"):
                page.source.set_source_theme(p["theme"] == "dark", colors.accent, colors.muted, colors.success, colors.chrome)
    _restore_views(views)
    window._applied_preferences = {**applied, **{key: p[key] for key in changed if not (font_error and key in {"body_font", "code_font"})}}
    if font_error is not None:
        raise font_error
    return p


class ShortcutManager(QObject):
    """Resolve duplicate legacy bindings in stable action order, as production."""
    def __init__(self, window, callbacks: dict, bindings=None):
        super().__init__(window)
        self.window = window
        self.callbacks = callbacks
        self.shortcuts = []
        self._fixed_actions = {}
        self.set_bindings(bindings)

    def set_bindings(self, bindings):
        for shortcut in self.shortcuts:
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self.shortcuts = []
        self.bindings = sanitize_shortcuts(bindings)
        bindings_index = shortcut_index(self.bindings)
        owned = {key for key, action in bindings_index.items() if action in self.callbacks}
        # A QAction and QShortcut with the same sequence are both disabled by
        # Qt's ambiguity handling. User bindings therefore take priority over
        # fixed editing/zoom actions, whose menu commands remain available.
        for action in self.window.findChildren(QAction):
            if action not in self._fixed_actions:
                self._fixed_actions[action] = action.shortcuts()
            action.setShortcuts([
                sequence for sequence in self._fixed_actions[action]
                if binding_from_sequence(sequence) not in owned
            ])
        for binding, action in bindings_index.items():
            if action not in self.callbacks:
                continue
            shortcut = QShortcut(self.window)
            shortcut.setKeys(key_sequences(binding))
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda action=action: self._run(action))
            self.shortcuts.append(shortcut)

    def _run(self, action):
        focus = QApplication.focusWidget()
        if focus and (
            focus.property("mdplus_composing")
            or getattr(focus, "_composing", False)
            or getattr(focus, "is_composing", False)
        ):
            return
        if QApplication.activeModalWidget() is not None:
            return
        self.callbacks[action]()


class PreferenceCombo(QComboBox):
    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        x = 15 if self.layoutDirection() == Qt.LayoutDirection.RightToLeft else self.width() - 16
        y = self.height() / 2
        arrow = QPainterPath(QPointF(x - 4, y - 2))
        arrow.lineTo(x, y + 2)
        arrow.lineTo(x + 4, y - 2)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(self.palette().text().color(), 1.5, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPath(arrow)


class PreferencesDialog(QDialog):
    def __init__(self, settings=None, parent=None):
        super().__init__(parent)
        self.setObjectName("preferences")
        self.setWindowTitle("设置")
        size_dialog(self, 632, 650)
        self._settings = sanitize_preferences(settings)
        self.setStyleSheet(preference_stylesheet(self._settings))
        self._bindings = copy.deepcopy(self._settings["shortcuts"])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 12, 20, 16)
        layout.setSpacing(12)
        self.sections = tabs = QTabWidget()
        tabs.setObjectName("preferenceTabs")
        layout.addWidget(tabs, 1)
        appearance = QWidget()
        appearance.setObjectName("preferencePage")
        sections = QVBoxLayout(appearance)
        sections.setContentsMargins(8, 12, 8, 8)
        sections.setSpacing(9)

        def section(label):
            title = QLabel(label)
            title.setObjectName("sectionTitle")
            sections.addWidget(title)

        def form_layout():
            form = QFormLayout()
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            form.setHorizontalSpacing(16)
            form.setVerticalSpacing(7)
            sections.addLayout(form)
            return form

        self.fields = {}
        def choice(form, key, label, entries):
            field = PreferenceCombo()
            field.setAccessibleName(label)
            for value, text in entries.items():
                field.addItem(text, value)
            field.setCurrentIndex(field.findData(self._settings[key]))
            form.addRow(label, field)
            form.labelForField(field).setMinimumWidth(116)
            self.fields[key] = field

        section("窗口外观")
        form = form_layout()
        choice(form, "theme", "主题", {"light": "浅色", "dark": "深色"})
        choice(form, "appearance", "视觉风格", APPEARANCES)
        sections.addSpacing(5)
        section("写作与排版")
        form = form_layout()
        choice(form, "body_font", "界面与正文", {key: value[0] for key, value in BODY_FONTS.items()})
        choice(form, "code_font", "Markdown 与代码", {key: value[0] for key, value in CODE_FONTS.items()})
        choice(form, "editor_width", "编辑区域", {"centered": "居中版心", "full": "全宽"})
        self.zoom = QSpinBox()
        self.zoom.setAccessibleName("编辑区缩放")
        self.zoom.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.zoom.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom.setFixedWidth(72)
        self.zoom.setRange(50, 250)
        self.zoom.setSingleStep(10)
        self.zoom.setSuffix("%")
        self.zoom.setValue(self._settings["zoom"])
        row = QHBoxLayout()
        row.setSpacing(4)
        for name, glyph, step in (("缩小", "−", self.zoom.stepDown), ("放大", "+", self.zoom.stepUp)):
            button = QToolButton()
            button.setObjectName("zoomStep")
            button.setFixedSize(34, 33)
            button.setText(glyph)
            button.setAccessibleName(name)
            button.setToolTip(name)
            button.setAutoRepeat(True)
            button.clicked.connect(step)
            smaller = name == "缩小"
            def enable(value, b=button, down=smaller):
                b.setEnabled(value > self.zoom.minimum() if down else value < self.zoom.maximum())
            self.zoom.valueChanged.connect(enable)
            enable(self.zoom.value())
            if not smaller:
                row.addWidget(self.zoom)
            row.addWidget(button)
        row.addStretch()
        form.addRow("编辑区缩放", row)
        self.session_restore = QCheckBox("启动时恢复上次打开的文稿")
        self.session_restore.setChecked(self._settings["session_restore"])
        sections.addWidget(self.session_restore)
        self.autosave = QCheckBox("自动保存已命名文稿")
        self.autosave.setChecked(self._settings["autosave"])
        sections.addWidget(self.autosave)
        sections.addStretch()
        scroll = QScrollArea()
        scroll.setObjectName("preferenceScroll")
        scroll.setWidgetResizable(True)
        scroll.setWidget(appearance)
        tabs.addTab(scroll, "外观与写作")
        shortcuts = QWidget()
        shortcuts.setObjectName("preferencePage")
        shortcut_layout = QVBoxLayout(shortcuts)
        shortcut_layout.setContentsMargins(16, 14, 16, 14)
        self.actions = PreferenceCombo()
        self.actions.setAccessibleName("选择快捷键操作")
        for action, label in SHORTCUT_LABELS.items():
            self.actions.addItem(label, action)
        shortcut_layout.addWidget(self.actions)
        self.binding_list = QListWidget()
        shortcut_layout.addWidget(self.binding_list, 1)
        self.capture = QKeySequenceEdit()
        self.capture.setMaximumSequenceLength(1)
        code_font = QFont(self.capture.font())
        code_font.setFamilies(CODE_FONTS[self._settings["code_font"]][1])
        self.capture.setFont(code_font)
        self.binding_list.setFont(code_font)
        shortcut_layout.addWidget(self.capture)
        buttons = QGridLayout()
        columns = 2 if self.width() < 480 else 4
        actions = (("添加键位", self._add_binding), ("替换所选", self._replace_binding),
                   ("移除所选", self._remove_binding), ("恢复默认", self._reset_bindings))
        for index, (label, callback) in enumerate(actions):
            button = QPushButton(label)
            button.clicked.connect(callback)
            buttons.addWidget(button, *divmod(index, columns))
        shortcut_layout.addLayout(buttons)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        shortcut_layout.addWidget(self.warning)
        shortcut_scroll = QScrollArea()
        shortcut_scroll.setObjectName("preferenceScroll")
        shortcut_scroll.setFrameShape(QFrame.Shape.NoFrame)
        shortcut_scroll.setWidgetResizable(True)
        shortcut_scroll.setWidget(shortcuts)
        tabs.addTab(shortcut_scroll, "快捷键")
        for key in ("theme", "appearance"):
            self.fields[key].currentIndexChanged.connect(self._preview_dialog_palette)
        self.actions.currentIndexChanged.connect(self._refresh_bindings)
        self._refresh_bindings()
        self._preview_dialog_palette()
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        primary = controls.button(QDialogButtonBox.StandardButton.Save)
        primary.setText("保存设置")
        primary.setObjectName("applySettings")
        controls.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        controls.accepted.connect(self.accept)
        controls.rejected.connect(self.reject)
        layout.addWidget(controls)

    def _preview_dialog_palette(self, *_args):
        preview = {**self._settings, "theme": self.fields["theme"].currentData(), "appearance": self.fields["appearance"].currentData()}
        self.setPalette(_dialog_palette(preview))
        self.setStyleSheet(preference_stylesheet(preview))
        self.update()

    def _refresh_bindings(self, *args):
        self.binding_list.clear()
        for binding in self._bindings[self.actions.currentData()]:
            self.binding_list.addItem(binding)
        conflicts = shortcut_conflicts(self._bindings)
        self.warning.setText("\n".join(
            f"{key} 重复：{SHORTCUT_LABELS[owners[0]]} 生效，其他绑定不会执行。"
            for key, owners in conflicts.items()
        ))

    def _set_binding(self, replacing=False):
        binding = binding_from_sequence(self.capture.keySequence())
        if not binding:
            self.warning.setText("请输入带修饰键的组合键，或 F1–F12。")
            return
        action = self.actions.currentData()
        owners = [label for label, values in self._bindings.items() if label != action and binding in values]
        if owners:
            self.warning.setText("此键位已用于：" + "、".join(SHORTCUT_LABELS[owner] for owner in owners))
            return
        values = self._bindings[action]
        if binding in values:
            return
        index = self.binding_list.currentRow()
        if replacing:
            if index < 0:
                self.warning.setText("请先选择要替换的键位。")
                return
            values[index] = binding
        else:
            values.append(binding)
        self.capture.clear()
        self._refresh_bindings()

    def _add_binding(self):
        self._set_binding()

    def _replace_binding(self):
        self._set_binding(True)

    def _remove_binding(self):
        index = self.binding_list.currentRow()
        if index >= 0:
            del self._bindings[self.actions.currentData()][index]
            self._refresh_bindings()

    def _reset_bindings(self):
        self._bindings = copy.deepcopy(DEFAULT_SHORTCUTS)
        self._refresh_bindings()

    def preferences(self) -> dict:
        result = {key: field.currentData() for key, field in self.fields.items()}
        result["material"] = "solid"
        result.update(zoom=self.zoom.value(), session_restore=self.session_restore.isChecked(),
                      autosave=self.autosave.isChecked(), shortcuts=copy.deepcopy(self._bindings))
        return sanitize_preferences(result)
