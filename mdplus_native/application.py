"""Complete native workspace shell connected to the shared Rust core."""

from __future__ import annotations

from concurrent.futures import Future
import base64
import json
from pathlib import Path
import re
import time
import uuid

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, QTimer, Qt, QUrl
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QImage, QKeySequence, QLinearGradient, QPainter, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton,
    QSizePolicy, QSplitter, QStackedWidget, QTabWidget, QToolBar, QToolButton, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from .app import MainWindow, DocumentPage, demo_document
from .dialogs import SaveChangesDialog, SaveDecision
from .editor import PreparedBody, RichEditor
from .frame_clock import WheelScroll
from .host import (
    FileDropFilter, WindowBounds, capture_window, enable_window_resize,
    match_heading_position, open_external, open_local_file,
    resolve_link_target, restore_window, reveal_path, window_edge_hit,
)
from .images import ImageLibrary
from .media import decode_image_resources
from .paths import AUDIT_ROOT, local_path, path_key
from .positions import capture_editor, compute_stats, restore_editor, update_stats
from .preferences import APPEARANCES, PreferenceCombo, PreferencesDialog, ShortcutManager, apply_window_appearance, apply_preferences, apply_editor_preferences, palette_for, sanitize_preferences
from .studio import DocumentTabs, PathLabel, StudioButton, TitleRow, appearance_swatch, icon, tool_button
from .search import SearchPanel
from .source_editor import SourceEditor
from .workspace_ui import WorkspacePanel, QuickOpenDialog, WelcomePanel
from .workflows import DocumentController, TaskQueue, await_operation
from . import semantic


def completed(value=None):
    future = Future()
    future.set_result(value)
    return future


class NativeMainWindow(MainWindow):
    def __init__(self, renderer, backend):
        self.backend = backend
        self.controller = None
        self.preferences = sanitize_preferences({})
        self.effective_material = "solid"
        self.theme_reveal = None
        self._restoring_session = False
        self._reveal_pending = False
        self._reveal_timer = None
        self._snapshot_chrome = None
        self._preference_overrides = {}
        self.recent_files = []
        self._pending_recent = []
        self._removed_recent = set()
        self._dirty_recent = False
        self.session_failures = {}
        self.pending_opens = {}
        self.pending_recoveries = {}
        self._closed_paths = set()
        self._startup_complete = False
        self._settings_ready = False
        self._closing = False
        self._closing_pages = set()
        self._finalizing_close = False
        self._early_workspace = False
        self._sidebar_override = None
        self._close_epoch = 0
        self._background_external = {}
        self._external_prompting = set()
        self._startup_handoff_paths = []
        self._middle_tab_index = None
        self._initial_session = {"version": 1, "documents": [], "activePath": None}
        super().__init__(renderer)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.setWindowTitle("MDPlus")
        self.window_bounds = WindowBounds(self)
        self.controller = DocumentController(backend, self, self.choose_save_path, self.confirm)
        self.preview_tasks = TaskQueue(self)
        self.body_tasks = TaskQueue(self)
        self._preview_busy = False
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._prepare_previews)
        self._render_appearance = None
        self.controller.autosave_enabled = False
        self.controller.active_page = self.page
        self.controller.state_changed.connect(self._document_state_changed)
        self.controller.notice.connect(self.show_notice)
        self.controller.external_changed.connect(self.external_changed)
        self.splitter = self.centralWidget().findChild(QSplitter)
        outline_panel = self.splitter.widget(0)
        outline_panel.setParent(None)
        self.sidebar = QTabWidget()
        self.sidebar.setObjectName("sidebarTabs")
        self.sidebar.setDocumentMode(True)
        self.workspace_panel = WorkspacePanel(
            lambda root: self.backend.call("list_workspace_files", root=root), self,
            current_document=lambda: self.page().path if self.page() else None,
        )
        self.workspace_panel.open_path.connect(self.open_document)
        self.workspace_panel.root_changed.connect(self.workspace_changed)
        self.workspace_panel.error_changed.connect(lambda text: self.show_notice("工作区", text) if text else None)
        self.workspace_panel.reveal_requested.connect(self.reveal)
        self.sidebar.addTab(outline_panel, "目录")
        self.sidebar.addTab(self.workspace_panel, "文件夹")
        self.sidebar.currentChanged.connect(lambda index: self.refresh_outline(self.page()) if index == 0 else None)
        self.splitter.insertWidget(0, self.sidebar)
        self.sidebar.hide()
        self.splitter.setSizes([230, 930])
        self.splitter.splitterMoved.connect(lambda *_: self.schedule_session())
        self.search_panel = SearchPanel(lambda: self.page().active_editor if self.page() else None, self)
        self.search_panel.closed.connect(lambda: self.search_action.setChecked(False))
        self.centralWidget().layout().insertWidget(0, self.search_panel)
        self.centralWidget().layout().insertWidget(0, self.mode_bar)
        self.centralWidget().layout().insertWidget(0, self.tabs.strip)
        self.notice_label = self.centralWidget().findChild(QLabel, "notice")
        self.notice_label.setText("")
        self.notice_label.setWordWrap(True)
        self.notice_label.setMaximumHeight(85)
        self.notice_bar = QFrame()
        self.notice_bar.setObjectName("noticeBar")
        notice_row = QHBoxLayout(self.notice_bar)
        notice_row.setContentsMargins(14, 6, 10, 6)
        notice_row.setSpacing(8)
        self.centralWidget().layout().removeWidget(self.notice_label)
        notice_row.addWidget(self.notice_label, 1)
        self.notice_close = tool_button("关闭提示", text="×", callback=self._dismiss_notice, name="noticeClose")
        self.notice_close.setFixedSize(24, 24)
        notice_row.addWidget(self.notice_close)
        self.centralWidget().layout().addWidget(self.notice_bar)
        self.notice_bar.hide()
        self.notice_label.hide()
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self._dismiss_notice)
        self.welcome = WelcomePanel(self.tabs)
        self.welcome.new_requested.connect(self.new_document)
        self.welcome.open_requested.connect(self.open_file)
        self.welcome.example_requested.connect(self.new_example)
        self.welcome.open_path.connect(self.open_document)
        self.welcome.remove_recent.connect(self.remove_recent)
        self.tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabs.tabBar().customContextMenuRequested.connect(self.tab_context)
        self.tabs.tabBar().installEventFilter(self)
        self.tabs.installEventFilter(self)
        self.tabs.tabBar().tabMoved.connect(lambda *_: self.schedule_session())
        self.tabs.currentChanged.connect(self.schedule_session)
        self.session_timer = QTimer(self)
        self.session_timer.setSingleShot(True)
        self.session_timer.setInterval(500)
        self.session_timer.timeout.connect(self.persist_session)
        self.window_timer = QTimer(self)
        self.window_timer.setSingleShot(True)
        self.window_timer.setInterval(500)
        self.window_timer.timeout.connect(self.persist_window)
        self._wheel_zoom_target = None
        self._wheel_remainder = 0
        self._wheel_zoom_timer = QTimer(self)
        self._wheel_zoom_timer.setSingleShot(True)
        self._wheel_zoom_timer.timeout.connect(self._apply_wheel_zoom)
        self.shortcuts = ShortcutManager(self, {
            "new": self.new_document, "open": self.open_file, "quickOpen": self.quick_open,
            "save": self.save_document, "saveAs": self.save_as, "exportHtml": lambda: self.export("html"),
            "exportPdf": self.print_document, "search": self.find, "toggleOutline": self.toggle_sidebar,
            "toggleSource": lambda: self.toggle_source(not self.page().is_source) if self.page() else None,
            "closeTab": lambda: self.close_tab(self.tabs.currentIndex()),
            "nextTab": lambda: self.cycle_tab(1), "prevTab": lambda: self.cycle_tab(-1),
        }, self.preferences["shortcuts"])
        self._drops = FileDropFilter(self.centralWidget(), self)
        self._drops.documents_dropped.connect(self.open_paths)
        self._drops.images_dropped.connect(lambda paths, point: self.insert_images(paths))
        self.apply_material(self.preferences)
        apply_window_appearance(self, self.preferences)
        self.update_chrome(self.preferences)
        self.apply_render_preferences()
        self.statusBar().clearMessage()
        self.refresh()

    def create_tabs(self):
        return DocumentTabs(self.new_document)

    def pages(self):
        return [self.tabs.widget(index) for index in range(self.tabs.count())]

    def _build_actions(self):
        self._mark_actions = {}
        self._heading_actions = {}
        self._document_actions = []
        self._format_icons = {}
        file_menu = self.menuBar().addMenu("文件")
        edit_menu = self.menuBar().addMenu("编辑")
        insert_menu = self.menuBar().addMenu("插入")
        view_menu = self.menuBar().addMenu("视图")
        help_menu = self.menuBar().addMenu("帮助")
        self.menuBar().hide()
        primary = {}
        primary["new"] = self.action("新建", self.new_document, None, file_menu)
        self.action("Markdown 示例", self.new_example, None, file_menu)
        primary["open"] = self.action("打开", self.open_file, None, file_menu)
        self.recent_menu = file_menu.addMenu("最近文稿")
        self.recent_menu.aboutToShow.connect(self.rebuild_recent_menu)
        folder_action = self.action("打开文件夹…", self.open_folder, None, file_menu)
        self.action("快速切换…", self.quick_open, None, file_menu)
        file_menu.addSeparator()
        more = QMenu("更多", self)
        for label, callback in (
            ("保存", self.save_document), ("另存为…", self.save_as), ("保存副本…", self.save_copy),
            ("导出 HTML…", lambda: self.export("html")), ("导出 PDF…", lambda: self.export("pdf")),
            ("打印 / 保存 PDF…", self.print_document),
        ):
            action = self.action(label, callback, None, file_menu)
            self._document_actions.append(action)
            if label == "保存":
                primary["save"] = action
            else:
                more.addAction(action)
        more.insertAction(more.actions()[1], folder_action)
        self.action("恢复未保存文稿…", self.show_recovery, None, file_menu)
        self.action("重试上次未打开文稿", self.retry_session, None, file_menu)
        self._document_actions.append(self.action("关闭文稿", lambda: self.close_tab(self.tabs.currentIndex()), None, file_menu))
        self.action("退出", self.close, "Alt+F4", file_menu)
        for label, method, shortcut in (
            ("撤销", "undo", "Ctrl+Z"), ("重做", "redo", "Ctrl+Y"),
            ("剪切", "cut", "Ctrl+X"), ("复制", "copy", "Ctrl+C"),
            ("粘贴", "paste", "Ctrl+V"), ("全选", "selectAll", "Ctrl+A"),
        ):
            # Native text widgets own these keys; menu routing follows focus.
            action = self.action(label, lambda checked=False, m=method: self.edit_action(m), None, edit_menu)
            if method in ("undo", "redo"):
                self._format_icons[method] = action
        self.action("复制为 Markdown", self.copy_markdown, None, edit_menu)
        more.addAction(self.action("复制为富文本", self.copy_rich_text, None, edit_menu))
        self.search_action = primary["search"] = self.action("查找", self.toggle_search, None, edit_menu)
        self.search_action.setCheckable(True)
        self._document_actions.append(primary["search"])
        self.replace_action = self.action("替换", lambda: self.find(replace=True), "Ctrl+H", edit_menu)
        self._document_actions.append(self.replace_action)
        self.heading = PreferenceCombo(self)
        self.heading.setAccessibleName("段落样式")
        self.heading.addItems(["正文"] + [f"标题 {level}" for level in range(1, 7)])
        self.heading.activated.connect(self.format_heading)
        self.heading.setObjectName("paragraphChoice")
        self.heading.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        for label, mark, shortcuts in (("粗体", "bold", ["Ctrl+B"]), ("斜体", "italic", ["Ctrl+I"]),
                                      ("删除线", "strike", ["Ctrl+Alt+X", "Ctrl+Shift+X"]), ("代码", "code", ["Ctrl+E"])):
            action = self.action(label, lambda checked=False, m=mark: self.format_mark(m), None, edit_menu)
            action.setShortcuts([QKeySequence(binding) for binding in shortcuts])
            action.setCheckable(True)
            self._mark_actions[mark] = action
            self._format_icons["inline" if mark == "code" else mark] = action
            self._rich_actions.append(action)
        heading_menu = insert_menu.addMenu("段落样式")
        for level in range(7):
            action = self.action("正文" if level == 0 else f"标题 {level}",
                                 lambda checked=False, level=level: self.format_heading(level),
                                 f"Ctrl+Alt+{level}", heading_menu)
            action.setCheckable(True)
            self._heading_actions[level] = action
            self._rich_actions.append(action)
        for symbol, label, method, args, shortcut in (
            ("link", "链接…", "edit_link", (), "Ctrl+K"),
            ("quote", "引用", "set_quote", (True,), "Ctrl+Shift+B"),
            ("bullet", "无序列表", "set_list", ("bullet",), "Ctrl+Alt+8"),
            ("ordered", "有序列表", "set_list", ("ordered",), "Ctrl+Alt+7"),
            ("task", "任务列表", "set_list", ("task",), None),
            ("code", "代码块", "insert_code_block", (), "Ctrl+Alt+C"),
            (None, "水平线", "execute_slash", ("hr",), None),
            ("table", "表格", "insert_table", (), None),
        ):
            action = self.action(label, lambda checked=False, m=method, a=args: self.rich_action(m, *a), shortcut, insert_menu)
            self._rich_actions.append(action)
            if symbol:
                self._format_icons[symbol] = action
        table_menu = insert_menu.addMenu("表格操作")
        self._table_commands = {}
        for label, command in (("上方插行", "addRowBefore"), ("下方插行", "addRowAfter"),
                               ("左侧插列", "addColBefore"), ("右侧插列", "addColAfter"),
                               ("删除行", "deleteRow"), ("删除列", "deleteCol"),
                               ("左对齐", "alignLeft"), ("居中", "alignCenter"), ("右对齐", "alignRight"),
                               ("删除表格", "deleteTable")):
            self._table_commands[command] = self.action(label, lambda checked=False, c=command: self.rich_action("table_action", c), None, table_menu)
        self._image_action = primary["image"] = self.action("插入图片", self.insert_image, None, insert_menu)
        self._document_actions.append(primary["image"])
        self._rich_actions.append(self.action("公式…", lambda: self.insert_special("math"), None, insert_menu))
        self._rich_actions.append(self.action("Mermaid…", lambda: self.insert_special("mermaid"), None, insert_menu))
        self.rich_mode_action = primary["pencil"] = self.action("正文编辑", lambda checked=False: self.set_editor_mode("rich"), None, view_menu)
        self.rich_mode_action.setCheckable(True)
        self._document_actions.append(self.rich_mode_action)
        self.source_action = primary["code"] = self.action("Markdown", lambda checked=False: self.set_editor_mode("source" if not (self.page() and self.page().is_source) else "rich"), None, view_menu)
        self.source_action.setCheckable(True)
        self._document_actions.append(self.source_action)
        self.preview_action = primary["eye"] = self.action(
            "阅读预览",
            lambda checked=False: None if self._is_composing_focus() else self.set_editor_mode("preview" if not (self.page() and getattr(self.page(), "is_preview", False)) else "rich"),
            "Ctrl+Shift+R",
            view_menu,
        )
        self.preview_action.setCheckable(True)
        self._document_actions.append(self.preview_action)
        self.outline_action = primary["outline"] = self.action("切换目录", self.toggle_sidebar, None, view_menu)
        self.outline_action.setCheckable(True)
        self._document_actions.append(self.outline_action)
        self.action("放大", lambda: self.zoom(1), "Ctrl++", view_menu)
        self.action("缩小", lambda: self.zoom(-1), "Ctrl+-", view_menu)
        self.action("恢复 100%", lambda: self.set_zoom(100), "Ctrl+0", view_menu)
        self.action("设置…", self.show_preferences, None, view_menu)
        primary["keys"] = self.action("快捷键…", lambda: self.show_preferences(shortcuts=True), None, help_menu)
        self.action("关于 MDPlus", self.about, None, help_menu)
        more.addSeparator()
        for menu in (file_menu, edit_menu, insert_menu, view_menu, help_menu):
            more.addMenu(menu)
        self.toolbar = QToolBar("写作工具", self)
        self.toolbar.setObjectName("studioToolbar")
        self.toolbar.setFixedHeight(64)
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.toolbar.toggleViewAction().setEnabled(False)
        self.title_row = TitleRow(self, primary, more, self.recent_menu)
        self.toolbar.addWidget(self.title_row)
        self.addToolBar(self.toolbar)
        self._build_format_bar(insert_menu, table_menu, primary["image"])
        self._build_status()
        for action in self._rich_actions:
            # Formatting shortcuts belong to the rich text work surface.
            # Search fields, source text and dialogs keep their own keys.
            action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)

    def _build_format_bar(self, insert_menu, table_menu, image):
        self.format_bar = bar = QToolBar("正文编辑", self)
        bar.setObjectName("writingToolbar")
        bar.setAccessibleName("正文编辑工具栏")
        bar.setMovable(False)
        bar.setFloatable(False)
        bar.setFixedHeight(40)
        bar.setContentsMargins(10, 0, 10, 0)
        bar.setIconSize(QSize(16, 16))
        self._format_icons["image"] = image
        for group in (("undo", "redo"), ("paragraph", "bold", "italic", "strike", "inline"),
                      ("quote", "bullet", "ordered", "task"), ("link", "table", "image", "code")):
            if bar.actions():
                bar.addSeparator()
            for key in group:
                if key == "paragraph":
                    bar.addWidget(self.heading)
                    continue
                action = self._format_icons[key]
                bar.addAction(action)
                button = bar.widgetForAction(action)
                button.setAccessibleName(action.text())
                button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.insert_button = tool_button("更多插入选项", symbol="insert", text="插入", menu=insert_menu)
        bar.addWidget(self.insert_button)
        self.context_menus = {"table": table_menu}
        for key, label, items in (
            ("code", "代码块", (("更改语言…", self.choose_code_language), ("复制代码", lambda: self.rich_action("copy_code")))),
            ("link", "链接", (("打开链接", lambda: self.rich_action("activate_link")),
                            ("编辑链接…", lambda: self.rich_action("edit_link")), ("取消链接", lambda: self.rich_action("remove_link")))),
            ("object", "公式或图表", (("编辑原码…", lambda: self.rich_action("edit_special", self.page().rich.textCursor().position())),
                                   ("放大预览", lambda: self.rich_action("preview_special")))),
        ):
            menu = QMenu(label, bar)
            for title, callback in items:
                menu.addAction(title, callback)
            self.context_menus[key] = menu
        bar_spacer = QWidget(bar)
        bar_spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(bar_spacer)
        self.context_action = bar.addAction("上下文操作")
        self.context_action.setVisible(False)
        self.context_button = bar.widgetForAction(self.context_action)
        self.context_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.context_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.context_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)

        # Page 1: Markdown source mode context bar (same 40px height -> 0px vertical jump)
        self.source_bar = QFrame(self)
        self.source_bar.setObjectName("modeContextBar")
        self.source_bar.setFixedHeight(40)
        src_row = QHBoxLayout(self.source_bar)
        src_row.setContentsMargins(14, 0, 14, 0)
        src_row.setSpacing(6)
        src_img = tool_button("插入本地图片", symbol="image", text="插入图片", callback=self.insert_image)
        src_find = tool_button("查找与替换", symbol="search", text="查找 / 替换", callback=lambda: self.find(replace=True))
        self.source_wrap_button = tool_button("切换源码自动折行", text="自动折行", callback=self._toggle_source_wrap)
        self.source_wrap_button.setCheckable(True)
        self.source_wrap_button.setChecked(True)
        self.source_meta_label = QLabel("Markdown · UTF-8")
        self.source_meta_label.setObjectName("modeBarHint")
        for w in (src_img, src_find, self.source_wrap_button):
            src_row.addWidget(w)
        src_row.addStretch(1)
        src_row.addWidget(self.source_meta_label)

        # Page 2: Preview mode context bar (same 40px height -> 0px vertical jump)
        self.preview_bar = QFrame(self)
        self.preview_bar.setObjectName("modeContextBar")
        self.preview_bar.setFixedHeight(40)
        pre_row = QHBoxLayout(self.preview_bar)
        pre_row.setContentsMargins(14, 0, 14, 0)
        pre_row.setSpacing(6)
        pre_outline = tool_button("切换目录侧栏", symbol="outline", text="目录", callback=self.toggle_sidebar)
        pre_zoom_out = tool_button("缩小阅读视图", text="−", callback=lambda: self.zoom(-1))
        pre_zoom_out.setFixedWidth(28)
        self.preview_zoom_label = tool_button("恢复 100% 缩放", text="100%", callback=lambda: self.set_zoom(100))
        pre_zoom_in = tool_button("放大阅读视图", text="+", callback=lambda: self.zoom(1))
        pre_zoom_in.setFixedWidth(28)
        pre_html = tool_button("导出独立 HTML", text="导出 HTML", callback=lambda: self.export("html"))
        pre_pdf = tool_button("导出 PDF", text="导出 PDF", callback=lambda: self.export("pdf"))
        pre_print = tool_button("打印文稿", text="打印", callback=self.print_document)
        pre_hint = QLabel("只读阅读预览 · 单击链接直接打开")
        pre_hint.setObjectName("modeBarHint")
        for w in (pre_outline, pre_zoom_out, self.preview_zoom_label, pre_zoom_in, pre_html, pre_pdf, pre_print):
            pre_row.addWidget(w)
        pre_row.addStretch(1)
        pre_row.addWidget(pre_hint)

        self.mode_bar = QStackedWidget(self)
        self.mode_bar.setObjectName("modeBarStack")
        self.mode_bar.setFixedHeight(40)
        self.mode_bar.addWidget(self.format_bar)
        self.mode_bar.addWidget(self.source_bar)
        self.mode_bar.addWidget(self.preview_bar)

    def _toggle_source_wrap(self):
        from PySide6.QtWidgets import QPlainTextEdit
        page = self.page()
        if not page:
            return
        wrapped = self.source_wrap_button.isChecked()
        page.source.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth if wrapped else QPlainTextEdit.LineWrapMode.NoWrap
        )

    def choose_code_language(self):
        self.rich_action("choose_code_language")

    def _build_status(self):
        status = self.statusBar()
        status.setFixedHeight(38)
        status.setSizeGripEnabled(False)
        status.setContentsMargins(18, 0, 16, 0)
        self.save_label = QLabel()
        self.save_label.setObjectName("saveState")
        self.save_label.setMinimumWidth(116)
        self.location_label = PathLabel()
        self.metrics_label = PathLabel(shrinkable=True)
        status.addWidget(self.save_label)
        status.addWidget(self.location_label, 1)
        status.addPermanentWidget(self.metrics_label)
        self.recovery_button = tool_button("恢复草稿", symbol="clock", text="恢复", callback=self.show_recovery)
        status.addPermanentWidget(self.recovery_button)
        appearance = QMenu(self)
        appearance.setObjectName("appearanceMenu")
        group = QActionGroup(appearance)
        self.appearance_actions = {}
        for key, label in APPEARANCES.items():
            action = appearance.addAction(label)
            action.setCheckable(True)
            group.addAction(action)
            action.triggered.connect(lambda checked=False, value=key: self.change_appearance("appearance", value))
            self.appearance_actions[key] = action
        appearance.addSeparator()
        appearance.addAction("外观与排版设置…", self.show_preferences)
        self.appearance_button = tool_button("外观与排版", symbol="chevron", text="Aa  外观", menu=appearance)
        self.appearance_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.appearance_button.setIconSize(QSize(12, 12))
        status.addPermanentWidget(self.appearance_button)
        self.zoom_button = tool_button("重置缩放为 100%", text="100%", callback=lambda: self.set_zoom(100))
        status.addPermanentWidget(self.zoom_button)
        self.theme_button = tool_button("切换浅色 / 深色", symbol="sun", text="浅色",
                                       callback=lambda: self.change_appearance("theme", "light" if self.preferences["theme"] == "dark" else "dark"))
        status.addPermanentWidget(self.theme_button)

    def update_chrome(self, p):
        colors = palette_for(p)
        appearance, dark = p["appearance"], p["theme"] == "dark"
        self.tabs.bar.ink = QColor(colors.success if appearance == "folio" else colors.accent)
        self.tabs.bar.marker_color.move_to(self.tabs.bar.ink)
        self.tabs.bar.move_marker()
        self.title_row.wordmark.setText(f'<span style="font-size:17px;font-weight:600">MD</span><span style="font-size:17px;color:{colors.accent}">Plus</span>')
        self.theme_button.setText("深色" if dark else "浅色")
        self.theme_button.setProperty("symbol", "moon" if dark else "sun")
        for key, action in self.appearance_actions.items():
            action.setChecked(key == appearance)
            swatch = palette_for({"appearance": key, "theme": p["theme"]})
            action.setIcon(appearance_swatch(swatch.paper, swatch.accent, key == appearance))
        self.appearance_button.setText("外观 · " + APPEARANCES[appearance].split(" · ")[0])
        for symbol, action in self._format_icons.items():
            action.setIcon(icon(symbol, colors.text))
        buttons = (
            self.title_row.findChildren(QToolButton) + self.tabs.strip.findChildren(QToolButton)
            + [self.insert_button] + self.source_bar.findChildren(QToolButton)
            + self.preview_bar.findChildren(QToolButton) + self.statusBar().findChildren(QToolButton)
        )
        mode_set = set(self.title_row.mode_buttons)
        for button in buttons:
            if isinstance(button, StudioButton):
                button.tint = QColor(colors.accent)
            if symbol := button.property("symbol"):
                if button.objectName() == "windowClose" and isinstance(button, StudioButton):
                    button.set_hover_icon(icon(symbol, colors.text), icon(symbol, "#ffffff"))
                    continue
                if button in mode_set:
                    tint = colors.accent if button.isChecked() else colors.muted
                else:
                    tint = colors.accent if symbol == "new" else colors.text
                glyph = icon(symbol, tint)
                if button.defaultAction():
                    button.defaultAction().setIcon(glyph)
                else:
                    button.setIcon(glyph)
        self.welcome.set_appearance(p, colors)

    def apply_material(self, p):
        self.effective_material = "solid"
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.update()

    def _apply_user_preferences(self, next_preferences):
        self.preferences = apply_preferences(self, self.pages(), next_preferences, previous=self.preferences)
        self.apply_render_preferences()
        self.zoom_button.setText(f"{self.preferences['zoom']}%")
        if hasattr(self, "preview_zoom_label"):
            self.preview_zoom_label.setText(f"{self.preferences['zoom']}%")

    def change_appearance(self, key, value):
        if self.preferences[key] == value:
            return
        try:
            self._apply_user_preferences({**self.preferences, key: value})
        except RuntimeError as error:
            self.show_error("设置未应用", error)
            return
        self._preference_overrides[key] = value
        if self._settings_ready:
            self.persist_settings({"native-preferences": self.preferences})

    def _configure_editors(self, page):
        objects = page.rich.object_renderer
        objects.appearance = self._render_appearance
        if hasattr(self.renderer, "render_previews"):
            objects.schedule_previews = self._schedule_previews
            objects.async_previews = True
        try:
            apply_editor_preferences(page, self.preferences, allow_font_fallback=True)
        except RuntimeError as error:
            self.show_notice("字体未载入，暂用当前字体", str(error))

    def add_document(self, source, base_dir, title, path=None, *, snapshot=None, images=None, identity=None, resource_origin=None, defer_body=False, activate=True):
        captured = self._begin_surface_crossfade() if activate and self.tabs.count() == 0 else None
        identity = identity or uuid.uuid4().hex
        images = images or ImageLibrary(self.backend, identity)
        page = super().add_document(source, base_dir, title, path, image_library=images, resource_origin=resource_origin,
                                    configure_editors=self._configure_editors, defer_body=defer_body, activate=activate)
        for action in self._rich_actions:
            page.rich.addAction(action)
        page.rich.cursorPositionChanged.connect(self._refresh_writing_state)
        page.rich.currentCharFormatChanged.connect(self._refresh_writing_state)
        page.rich.cursorPositionChanged.connect(self._sync_active_outline)
        page.rich.verticalScrollBar().valueChanged.connect(self._sync_active_outline)
        page.source.cursorPositionChanged.connect(self._source_cursor_moved)
        page.source.verticalScrollBar().valueChanged.connect(self._sync_active_outline)
        for editor in (page.rich, page.source):
            editor.undoAvailable.connect(self._refresh_writing_state)
            editor.redoAvailable.connect(self._refresh_writing_state)
        if self.controller:
            runtime = self.controller.attach(page, snapshot, images, identity)
            page.identity = runtime.identity
            for editor in (page.rich, page.source):
                editor.cursorPositionChanged.connect(self.schedule_session)
                editor.verticalScrollBar().valueChanged.connect(self.schedule_session)
                editor.horizontalScrollBar().valueChanged.connect(self.schedule_session)
                editor.selectionChanged.connect(self.schedule_session)
                editor.wheel_scroll = WheelScroll(editor)
                editor.installEventFilter(self)
                editor.viewport().installEventFilter(self)
            page.mode_changed.connect(self.schedule_session)
            page.mode_changed.connect(lambda page=page: self.controller.prepare_images(page))
            if hasattr(page.rich, "linkActivated"):
                page.rich.linkActivated.connect(lambda link, page=page: self.open_link(page, link))
            if hasattr(page.rich, "linkContextRequested"):
                page.rich.linkContextRequested.connect(lambda action, link, page=page: self._link_context_action(page, action, link))
            if hasattr(page.rich, "filesDropped"):
                page.rich.filesDropped.connect(lambda paths, lease, page=page: self.drop_files(paths, page, lease))
            page.rich.image_importer = lambda values, lease, page=page: self.insert_images(values, page, lease)
            page.rich.fragment_importer = lambda source, lease, page=page: self.insert_fragment(source, page, lease)
            page.source.image_importer = lambda values, lease, page=page: self.insert_images(values, page, lease)
            page.source.fragment_importer = lambda source, lease, page=page: self.insert_fragment(source, page, lease)
            page.source.files_dropped.connect(lambda paths, lease, page=page: self.drop_files(paths, page, lease))
            page.source.link_activated.connect(lambda link, page=page: self.open_link(page, link))
            if hasattr(page.source, "link_context_requested"):
                page.source.link_context_requested.connect(lambda action, link, page=page: self._link_context_action(page, action, link))
            if hasattr(page.rich, "imageInsertRequested"):
                page.rich.imageInsertRequested.connect(lambda lease, page=page: self.insert_image(page=page, lease=lease))
            if hasattr(page.rich, "errorOccurred"):
                page.rich.errorOccurred.connect(lambda text: self.show_notice("编辑操作", text))
            self.schedule_session()
            self.refresh()
        if captured:
            self._finish_surface_crossfade(captured)
        return page

    def _document_state_changed(self, page):
        self._refresh_timer.start()
        runtime = self.controller.runtime(page)
        if page.path and getattr(runtime, "recent_path", None) != str(page.path) and not runtime.saving and runtime.recovery_state != "pending" and not page.is_dirty():
            runtime.recent_path = str(page.path)
            self.push_recent(str(page.path), page.title)
        self.schedule_session()

    def refresh(self, *args):
        if self._restoring_session:
            return
        if hasattr(self, "_refresh_timer"):
            self._refresh_timer.stop()
        page = self.page()
        if page and page.deferred_body is not None and not self._finalizing_close:
            self._prepare_opening_body(page, page.deferred_body)
        self._refresh_writing_state()
        if hasattr(self, "welcome"):
            self.welcome.setGeometry(self.tabs.rect())
            self.welcome.setVisible(self.tabs.count() == 0)
            if not self.tabs.count():
                self.welcome.set_recent(self.recent_files)
        if hasattr(self, "sidebar"):
            self.outline_action.setChecked(not self.sidebar.isHidden())
            if not self.sidebar.isHidden() and self.sidebar.currentIndex() == 0:
                self.refresh_outline(page)
        self.zoom_button.setVisible(page is not None)
        if hasattr(self, "search_panel"):
            self.search_panel.refresh_editor()
        if page and self.controller and id(page) in self.controller.runtimes:
            runtime = self.controller.runtime(page)
            self.refresh_status(page)
            self.setWindowTitle(f"{page.title}{' *' if self._tab_summary(page)[0] else ''} — MDPlus")
            for index, candidate in enumerate(self.pages()):
                if id(candidate) in self.controller.runtimes:
                    self.tabs.setTabText(index, candidate.title + (" •" if self._tab_summary(candidate)[0] or not candidate.path else ""))
                    self.tabs.setTabToolTip(index, str(candidate.path or "尚未保存"))
            if page in self._background_external:
                disk = self._background_external.pop(page)
                QTimer.singleShot(0, lambda: self.external_changed(page, disk))
        elif not page:
            self.setWindowTitle("MDPlus")
            for label in (self.save_label, self.metrics_label, self.location_label):
                label.clear()

    def _tab_summary(self, page):
        # Only presentation is cached. Save and close always read the live page.
        runtime = self.controller.runtime(page)
        key = (runtime.content_version, page.mode_epoch, page.saved_source, page.path, runtime.preserve_local)
        if getattr(runtime, "display_key", None) != key:
            source = page.markdown()
            previous = getattr(runtime, "display_source", None)
            stats = compute_stats(source) if previous is None else update_stats(source, previous, runtime.display_summary[1])
            runtime.display_summary = self.controller.needs_protection(page, content=source), stats
            runtime.display_source = source
            runtime.display_key = key
        return runtime.display_summary

    def _source_cursor_moved(self):
        page = self.page()
        if page and page.is_source and id(page) in self.controller.runtimes:
            self.refresh_status(page)
            self._sync_active_outline()

    def _sync_active_outline(self, *_args):
        if not hasattr(self, "sidebar") or self.sidebar.isHidden() or self.sidebar.currentIndex() != 0:
            return
        page = self.page()
        if not page or not getattr(self, "_outline_headings", None):
            return
        if self._outline_page is None or self._outline_page() is not page:
            return
        editor = page.active_editor
        pos = editor.textCursor().position()
        active_idx = -1
        for idx, (_title, _level, position) in enumerate(self._outline_headings):
            if position <= pos:
                active_idx = idx
            else:
                break
        if active_idx < 0 and self._outline_headings:
            active_idx = 0
        if 0 <= active_idx < self.outline.topLevelItemCount():
            item = self.outline.topLevelItem(active_idx)
            if self.outline.currentItem() is not item:
                from PySide6.QtCore import QSignalBlocker
                with QSignalBlocker(self.outline):
                    self.outline.setCurrentItem(item)

    def refresh_status(self, page):
        runtime = self.controller.runtime(page)
        protected, stats = self._tab_summary(page)
        state = ("保存中…" if runtime.saving else "自动保存已暂停" if runtime.auto_paused else "未保存"
                 if not page.path or protected else "已保存到文件")
        recovery = {"pending": "正在保护草稿", "protected": "恢复副本已保护", "error": "恢复副本失败", "idle": ""}[runtime.recovery_state]
        self.save_label.setText("●  " + state + (f" · {recovery}" if recovery and state != "已保存到文件" else ""))
        self.save_label.setToolTip(self.save_label.text())
        minutes = max(1, (max(stats["words"], stats["chars"] // 2) + 299) // 300) if stats["chars"] > 0 else 0
        read_hint = f" · 约 {minutes} 分钟" if minutes else ""
        if page.is_source:
            cur = page.source.textCursor()
            line_no = cur.blockNumber() + 1
            col_no = cur.positionInBlock() + 1
            self.metrics_label.setText(f"第 {line_no} 行, 第 {col_no} 列 · {stats['chars']} 字符 · {stats['lines']} 行   │")
            if hasattr(self, "source_meta_label"):
                self.source_meta_label.setText(f"Markdown · {stats['lines']} 行 · UTF-8")
        else:
            self.metrics_label.setText(f"{stats['words']} 词 · {stats['chars']} 字符{read_hint}   │")
        path = local_path(page.path or "")
        mode_label = "Markdown" if page.is_source else "预览" if getattr(page, "is_preview", False) else "正文"
        self.location_label.setText("   │   " + mode_label + (" · " + path if path else ""))
        self.location_label.setToolTip(path or page.title)
        self.zoom_button.setText(f"{self.preferences['zoom']}%")
        if hasattr(self, "preview_zoom_label"):
            self.preview_zoom_label.setText(f"{self.preferences['zoom']}%")

    def _refresh_writing_state(self, *_args):
        page = self.page()
        preview = bool(page and getattr(page, "is_preview", False))
        enabled = bool(page and not page.is_source and not preview)
        if hasattr(self, "mode_bar"):
            self.mode_bar.setVisible(page is not None)
            if page is not None:
                self.mode_bar.setCurrentIndex(1 if page.is_source else 2 if preview else 0)
        else:
            self.format_bar.setVisible(enabled)
        self.heading.setEnabled(enabled)
        for action in self._rich_actions:
            action.setEnabled(enabled)
        for action in self._document_actions:
            action.setEnabled(page is not None)
        if hasattr(self, "_image_action"):
            self._image_action.setEnabled(bool(page) and not preview)
        if hasattr(self, "replace_action"):
            self.replace_action.setEnabled(bool(page) and not preview)
        if hasattr(self, "rich_mode_action"):
            self.rich_mode_action.setChecked(enabled)
        if hasattr(self, "preview_action"):
            self.preview_action.setChecked(preview)
        if hasattr(self, "source_wrap_button") and page is not None:
            from PySide6.QtWidgets import QPlainTextEdit
            self.source_wrap_button.setChecked(
                page.source.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap
            )
        self.source_action.setChecked(bool(page and page.is_source))
        if hasattr(self, "title_row"):
            colors = palette_for(self.preferences)
            for button in self.title_row.mode_buttons:
                if symbol := button.property("symbol"):
                    tint = colors.accent if button.isChecked() else colors.muted
                    glyph = icon(symbol, tint)
                    if button.defaultAction():
                        button.defaultAction().setIcon(glyph)
                    else:
                        button.setIcon(glyph)
        for symbol in ("undo", "redo"):
            doc = page.active_editor.document() if page else None
            available = doc and (doc.isUndoAvailable() if symbol == "undo" else doc.isRedoAvailable())
            self._format_icons[symbol].setEnabled(bool(available))
        table = page.rich.table_context() if enabled else None
        for command, action in self._table_commands.items():
            allowed = table and not (command == "deleteRow" and (table["row"] == 0 or table["rows"] <= 2)
                                     or command == "deleteCol" and table["cols"] <= 1)
            action.setEnabled(bool(allowed))
        context, label = None, ""
        if enabled:
            cursor = page.rich.textCursor()
            block = cursor.blockFormat()
            level = block.headingLevel()
            fmt = page.rich.currentCharFormat()
            if block.property(semantic.KIND) == "code":
                language = str(block.property(semantic.CODE_LANGUAGE) or "纯文本")
                label = "代码 · " + self.context_button.fontMetrics().elidedText(language, Qt.TextElideMode.ElideRight, 95)
                context = "code"
            elif table:
                context, label = "table", "表格操作"
            elif found := page.rich._node_at(cursor.position()):
                context, label = "object", "公式操作" if found[1].kind == "math" else "图表操作"
            elif page.rich.link_range():
                context, label = "link", "链接操作"
            states = {
                "bold": bool(fmt.property(semantic.EXPLICIT_STRONG)) or (not level and fmt.fontWeight() >= QFont.Weight.Bold),
                "italic": fmt.fontItalic(), "strike": fmt.fontStrikeOut(),
                "code": bool(fmt.property(semantic.INLINE_CODE) or fmt.fontFixedPitch() and not block.property(semantic.CODE_ID)),
            }
        else:
            level, states = 0, {}
        self.context_action.setMenu(self.context_menus.get(context))
        self.context_action.setVisible(context is not None)
        if context:
            self.context_action.setText(label + "  ▾")
            self.context_button.setAccessibleName(label)
        self.heading.setCurrentIndex(max(0, min(level, 6)))
        for mark, action in self._mark_actions.items():
            action.setChecked(states.get(mark, False))
        for value, action in self._heading_actions.items():
            action.setChecked(enabled and value == level)

    def rich_action(self, method, *args):
        page = self.page()
        if page is None or page.is_source or page.rich.isReadOnly():
            return
        if page.rich.property("mdplus_composing") or getattr(page.rich, "_composing", False):
            return
        super().rich_action(method, *args)
        self._refresh_writing_state()

    def new_document(self):
        if self._finalizing_close:
            return None
        return self.add_document("", AUDIT_ROOT, "未命名.md")

    def new_example(self):
        if self._finalizing_close:
            return None
        source, origin = demo_document()
        page = self.add_document(source, origin.parent, "Markdown 示例.md", resource_origin=origin)
        page.saved_source = ""
        self.controller.changed(page)
        self.controller.prepare_images(page)
        return page

    def load_initial(self, source, base_dir, title, path, *, resource_origin=None):
        """Publish evidence readiness only after images and special objects load."""
        from .document import extract_specials
        identity = uuid.uuid4().hex
        library = ImageLibrary(self.backend, identity)
        self.menuBar().setEnabled(False)
        self.toolbar.setEnabled(False)
        def work():
            resources, errors, remote = library.display_resources(source, str(path or resource_origin or Path(base_dir) / title))
            _, nodes = extract_specials(source)
            self.renderer.render_many([(node.kind, node.source, node.display) for node in nodes.values()])
            snapshot = self.backend.call("read_document", path=str(path)) if path else None
            if snapshot is not None and snapshot["content"] != source:
                raise ValueError("初始化期间文稿发生变化，请重新打开。")
            return resources, errors, remote, snapshot
        def done(value, error):
            self.menuBar().setEnabled(True)
            self.toolbar.setEnabled(True)
            if error:
                self.controller.tasks.submit(library.close)
                self.show_error("文稿准备未完成", error)
                self.ready.emit()
                return
            resources, errors, remote, snapshot = value
            page = self.add_document(source, base_dir, title, path, images=library, identity=identity, snapshot=snapshot, resource_origin=resource_origin)
            page.install_image_resources(resources)
            self.controller.preview_remote(page, remote)
            if errors:
                self.show_notice("部分图片待恢复", "\n".join(errors))
            QTimer.singleShot(100, self, self.ready.emit)
        return self.controller.tasks.submit(work, done)

    def open_file(self):
        if self._finalizing_close:
            return []
        paths, _ = QFileDialog.getOpenFileNames(self, "打开文稿", "", "Markdown (*.md *.markdown *.txt);;全部文件 (*)")
        return self.open_paths(paths)

    def open_paths(self, paths):
        if self._finalizing_close:
            return []
        if self._restoring_session:
            for item in paths:
                self._startup_handoff_paths.append(path_key(item))
            self._restoring_session = False
            self.tabs.tabBar().set_restoring(False)
        if self._reveal_pending:
            self._reveal_pending = False
            if self._reveal_timer is not None:
                self._reveal_timer.stop()
        self.showNormal() if self.isMinimized() else self.show()
        self.raise_()
        self.activateWindow()
        return [self.open_document(path) for path in paths]

    def open_document(self, path, *, activate=True, place=None, silent=False, defer_inactive=False):
        if self._finalizing_close:
            return completed(None)
        requested = path_key(path)
        self._closed_paths.discard(requested)
        for page in self.pages():
            if page.path and path_key(page.path) == requested:
                if place:
                    page.restore_place(place)
                if activate:
                    self.tabs.setCurrentWidget(page)
                    self._focus_active_editor(page)
                return getattr(page, "_opening_future", None) or completed(page)
        pending = self.pending_opens.get(requested)
        if pending:
            if activate:
                pending.activate_on_open = True
            if place:
                pending.place = place
            return pending
        identity = uuid.uuid4().hex
        library = ImageLibrary(self.backend, identity)
        def work():
            snapshot = self.backend.call("read_document", path=str(path))
            resources, image_error, remote = {}, None, []
            try:
                data, image_errors, remote = library.display_resources(snapshot["content"], snapshot["path"])
                resources = decode_image_resources(data)
                image_error = "\n".join(image_errors) or None
            except Exception as failure:
                image_error = str(failure)
            latest = self.backend.call("document_revision", path=snapshot["path"])
            if latest["revision"] != snapshot["revision"]:
                raise ValueError("打开时文稿再次改变，请重试")
            source = snapshot["content"]
            body = None
            if defer_inactive or len(source) >= 96 * 1024 or source.count("\n") >= 256:
                # Resolve image identities on the file queue. The layout worker
                # only consumes this snapshot, including after a tab has closed.
                tokens, names = None, {}
                if "![" in source:
                    tokens = semantic.parser().parse(source)
                    for token in tokens:
                        for child in token.children or ():
                            if child.type == "image":
                                url = child.attrGet("src") or ""
                                if url not in names:
                                    names[url] = library.resolve_token(url, snapshot["path"])
                body = source, tokens, names
            return snapshot, resources, image_error, remote, body
        def done(value, error):
            if error:
                self.controller.tasks.submit(library.close)
                self.session_failures[requested] = {"path": str(path), "title": Path(path).name, "place": future.place, "message": str(error)}
                def missing(probe, failure):
                    if not failure and probe["revision"] is None:
                        self.remove_recent(str(path))
                self.controller.tasks.submit(lambda: self.backend.call("document_revision", path=str(path)), missing)
                self.show_notice("部分文稿未打开，可在文件菜单重试", str(error))
                return None
            snapshot, resources, image_error, remote, body = value
            canonical = path_key(snapshot["path"])
            if requested in self._closed_paths or canonical in self._closed_paths:
                self.controller.tasks.submit(library.close)
                return None
            existing = next((page for page in self.pages() if page.path and path_key(page.path) == canonical), None)
            self.session_failures.pop(requested, None)
            self.session_failures.pop(canonical, None)
            if existing:
                self.controller.tasks.submit(library.close)
                page = existing
            else:
                target = Path(snapshot["path"])
                page = self.add_document(snapshot["content"], target.parent, target.name, target,
                                         snapshot=snapshot, images=library, identity=identity, defer_body=body is not None,
                                         activate=future.activate_on_open)
                page.install_decoded_images(resources)
                self.controller.preview_remote(page, remote)
                if image_error:
                    self.show_notice("文稿已打开，部分图片待恢复", image_error)
            if future.place:
                page.restore_place(future.place)
            if future.activate_on_open:
                self.tabs.setCurrentWidget(page)
                self._focus_active_editor(page)
            self.push_recent(snapshot["path"], page.title)
            self.refresh()
            if not existing and body is not None:
                if defer_inactive and self.page() is not page:
                    page.deferred_body = body
                else:
                    return self._prepare_opening_body(page, body, future)
            if existing and getattr(existing, "_opening_future", None):
                return existing._opening_future
            return page
        future = Future()
        future.activate_on_open = activate
        future.place = place
        self.pending_opens[requested] = future
        def finish(stage):
            try:
                value = stage.result()
                if isinstance(value, Future):
                    value.add_done_callback(finish)
                    return
                future.set_result(value)
            except Exception as error:
                future.set_exception(error)
            finally:
                if future.done() and self.pending_opens.get(requested) is future:
                    self.pending_opens.pop(requested)
                    # The last open settles the tab order, mode and place.
                    # Commit the pending session on the existing writer; only
                    # subsequent navigation needs a new debounce window.
                    if not self.pending_opens and self._startup_complete and not self._closing:
                        self.session_timer.stop()
                        self.persist_session()
                        if self._dirty_recent and self._settings_ready:
                            self._dirty_recent = False
                            self.persist_settings({"recent-files": list(self.recent_files)})
        self.controller.tasks.submit(work, done).add_done_callback(finish)
        return future

    def _prepare_opening_body(self, page, body, opening_request=None):
        source, tokens, image_names = body
        page.deferred_body = None
        stop = page.opening_body
        gui_thread = self.thread()

        def install(prepared, failure):
            current = id(page) in self.controller.runtimes and not self._finalizing_close
            if not current or page.opening_body is not stop:
                if prepared:
                    prepared.document.deleteLater()
                if current:
                    page._opening_future = None
                return page if current else None
            captured = self._begin_surface_crossfade() if self.page() is page and page.is_source else None
            page.finish_opening_body(source, prepared)
            if failure:
                self.show_notice("正文排版未完成，可继续编辑 Markdown", str(failure))
            self.refresh()
            if captured:
                self._finish_surface_crossfade(captured)
            page._opening_future = None
            return page

        task = self.body_tasks.submit(lambda: PreparedBody.build(source, tokens, image_names, stop.is_set, gui_thread), install)
        page._opening_future = opening_request or task
        return task

    def choose_save_path(self, page):
        default = str(page.path or (page.base_dir / page.title))
        path, _ = QFileDialog.getSaveFileName(self, "保存 Markdown", default, "Markdown (*.md *.markdown);;文本 (*.txt)")
        return path or None

    def confirm(self, title, text):
        return QMessageBox.question(self, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Yes

    def save_document(self, page=None):
        page = page if isinstance(page, DocumentPage) else self.page()
        return self.controller.save(page) if page else completed(False)

    def save_as(self):
        return self.controller.save(self.page(), save_as=True) if self.page() else completed(False)

    def write_copy(self, page, path):
        snapshot = page.export_snapshot()
        try:
            text = snapshot.portable_markdown()
        finally:
            snapshot.deleteLater()
        self._write_copy_text(text, path)

    def _write_copy_text(self, text, path):
        if any(page.path and path_key(page.path) == path_key(path) for page in self.pages()):
            raise ValueError("此文件已在标签中打开，请选择其他副本位置。")
        disk = await_operation(self.controller.tasks.submit(lambda: self.backend.call("document_revision", path=str(path))))
        if any(page.path and path_key(page.path) == path_key(disk["path"]) for page in self.pages()):
            raise ValueError("此文件已在标签中打开，请选择其他副本位置。")
        if disk["revision"] is not None and not self.confirm("替换已有副本", f"是否替换「{disk['path']}」当前的磁盘版本？"):
            return False
        await_operation(self.controller.tasks.submit(lambda: self.backend.call(
            "write_document", path=disk["path"], content=text, expectedRevision=disk["revision"])))
        return True

    def save_copy(self, page=None):
        page = page if isinstance(page, DocumentPage) else self.page()
        if not page:
            return False
        QApplication.inputMethod().commit()
        snapshot = page.export_snapshot()
        try:
            text = snapshot.portable_markdown()
            name, _ = QFileDialog.getSaveFileName(self, "保存 Markdown 副本", str(page.base_dir / (Path(page.title).stem + ".copy.md")), "Markdown (*.md)")
            return bool(name and self._write_copy_text(text, Path(name)))
        except Exception as error:
            self.show_error("副本未保存", error)
            return False
        finally:
            snapshot.deleteLater()

    def confirm_close(self, page):
        runtime = self.controller.runtime(page)
        if runtime.save_dialog_open:
            return False
        if page is self.page():
            QApplication.inputMethod().commit()
        while runtime.saving or runtime.save_queue:
            self.controller.tasks.flush()
        while self.controller.needs_protection(page):
            if page is not self.page():
                self.tabs.setCurrentWidget(page)
            version = runtime.content_version
            choice = SaveChangesDialog.ask(
                page.title,
                "当前内容尚未保存，或磁盘版本已经发生分歧。保存会写入当前文稿；不保存将丢弃本次修改。",
                self,
            )
            if choice == SaveDecision.CANCEL:
                return False
            if choice == SaveDecision.SAVE:
                if not await_operation(self.controller.save(page)):
                    return False
                continue
            if version == runtime.content_version:
                return True
        return True

    def close_tab(self, index, *, empty_ok=True):
        if index < 0 or index >= self.tabs.count() or self._closing:
            return False
        page = self.tabs.widget(index)
        if page in self._closing_pages:
            return False
        self._closing_pages.add(page)
        try:
            if not self.confirm_close(page):
                return False
            index = self.tabs.indexOf(page)
            if index < 0 or id(page) not in self.controller.runtimes:
                return False
            if page.path:
                key = path_key(page.path)
                self._closed_paths.add(key)
                self.session_failures.pop(key, None)
            self._background_external.pop(page, None)
            if page.opening_body is not None:
                page.opening_body.set()
                page.deferred_body = None
                for key, pending in list(self.pending_opens.items()):
                    if pending is page._opening_future:
                        self.pending_opens.pop(key)
            self.controller.detach(page)
            captured = self._begin_surface_crossfade() if self.tabs.count() == 1 else None
            self.tabs.removeTab(index)
            page.source_outline.close()
            page.deleteLater()
            self.refresh()
            if captured:
                self._finish_surface_crossfade(captured)
            self.schedule_session()
            return True
        finally:
            self._closing_pages.discard(page)

    def close_many(self, pages):
        for page in list(pages):
            index = self.tabs.indexOf(page)
            if index >= 0 and not self.close_tab(index):
                break

    def closeEvent(self, event):  # noqa: N802
        if self._finalizing_close:
            event.accept()
            return
        if self._closing_pages or any(runtime.save_dialog_open for runtime in self.controller.runtimes.values()):
            event.ignore()
            return
        if self._worker is not None and self._worker.isRunning():
            event.ignore()
            self.show_notice("正在准备文稿", "首次渲染完成后即可退出。")
            return
        if self._closing:
            event.ignore()
            return
        self._closing = True
        if self._reveal_timer is not None:
            self._reveal_timer.stop()
        self._reveal_pending = False
        if self.theme_reveal is not None:
            self.theme_reveal.finish()
        if self._wheel_zoom_target is not None:
            self._apply_wheel_zoom()
        self._close_epoch += 1
        self.session_timer.stop()
        try:
            self.controller.tasks.flush()
            if not self._test_exit:
                approved = {}
            def signature(page):
                runtime = self.controller.runtime(page)
                return runtime.content_version, runtime.preserve_local, runtime.disk_revision
            while True:
                if not self._test_exit:
                    changed = [page for page in self.pages() if approved.get(id(page)) != signature(page)]
                    if changed:
                        for page in changed:
                            if not self.confirm_close(page):
                                event.ignore()
                                return
                            approved[id(page)] = signature(page)
                        continue
                try:
                    if self._startup_complete and self._settings_ready:
                        updates = {}
                        if self.preferences["session_restore"]:
                            updates["document-session"] = self.capture_session()
                        if self._dirty_recent:
                            self._dirty_recent = False
                            updates["recent-files"] = list(self.recent_files)
                        state = capture_window(self)
                        if state:
                            updates["native-window-state"] = state
                        if updates:
                            await_operation(self.controller.tasks.submit(lambda: self.controller.settings.update(updates)))
                except Exception as error:
                    self.show_notice("文稿已保护，会话保存失败", str(error))
                if self._test_exit or all(approved.get(id(page)) == signature(page) for page in self.pages()):
                    break
            self._finalizing_close = True
            for page in self.pages():
                page.rich.setReadOnly(True)
                page.source.setReadOnly(True)
                if page.opening_body is not None:
                    page.opening_body.set()
            self.setEnabled(False)
            # Both queue drains run nested Qt event loops.
            self.body_tasks.close()
            self.stop_previews()
            if not self._test_exit:
                for page in self.pages():
                    self.controller.detach(page)
            for page in self.pages():
                page.source_outline.close()
            self.controller.close()
            event.accept()
        finally:
            self._closing = False

    def _focus_active_editor(self, page=None):
        target = page or self.page()
        if not target or not isValid(target) or QApplication.activeModalWidget() is not None:
            return
        focus = QApplication.focusWidget()
        if focus is not None and isinstance(focus, QLineEdit) and focus.isVisible():
            return
        target.active_editor.setFocus()

    def _is_composing_focus(self) -> bool:
        focus = QApplication.focusWidget()
        return bool(
            focus is not None and (
                focus.property("mdplus_composing")
                or getattr(focus, "_composing", False)
                or getattr(focus, "is_composing", False)
            )
        )

    def external_changed(self, page, disk):
        runtime = self.controller.runtimes.get(id(page))
        if not runtime or self._closing:
            return
        def still_offered():
            return (self.controller.current(runtime) and runtime.preserve_local and page.path is not None
                    and path_key(page.path) == path_key(disk["path"]) and runtime.detected_revision == disk["revision"])
        if not still_offered():
            return
        if page is not self.page() or QApplication.activeModalWidget() is not None or page in self._external_prompting:
            self._background_external[page] = disk
            return
        if disk["revision"] is None:
            self.show_notice("磁盘文稿已移除", "本地内容继续保留；保存可重新创建，或另存为。")
            return
        version = runtime.content_version
        self._external_prompting.add(page)
        try:
            accepted = self.confirm("磁盘文稿已改变", f"「{page.title}」的内容已被其他程序修改。\n是否重新加载已发现的磁盘版本？取消将保留本地版本并暂停自动保存。")
        finally:
            self._external_prompting.discard(page)
        if accepted:
            if runtime.content_version == version and still_offered():
                self.controller.reload(page, disk["revision"])
        if page in self._background_external and page is self.page() and not self._closing:
            queued = self._background_external.pop(page)
            QTimer.singleShot(0, lambda p=page, d=queued: self.external_changed(p, d))

    def _dismiss_notice(self):
        if hasattr(self, "_notice_timer"):
            self._notice_timer.stop()
        if hasattr(self, "notice_bar"):
            self.notice_bar.hide()
        if hasattr(self, "notice_label"):
            self.notice_label.hide()

    def show_notice(self, title, text, *, persistent=False):
        if hasattr(self, "notice_label"):
            self.notice_label.setText(f"{title}：{text}")
            self.notice_label.setToolTip(text)
            if hasattr(self, "notice_bar"):
                self.notice_bar.show()
            self.notice_label.show()
            if hasattr(self, "_notice_timer"):
                if persistent:
                    self._notice_timer.stop()
                else:
                    self._notice_timer.start(6000)
        else:
            self.statusBar().showMessage(f"{title}：{text}")

    def show_error(self, title, error):
        self.show_notice(title, str(error), persistent=True)

    def set_editor_mode(self, mode: str):
        page = self.page()
        if not page or page.mode == mode:
            self._refresh_writing_state()
            return
        visible = self.isVisible()
        if visible:
            self.setUpdatesEnabled(False)
        try:
            page.set_mode(mode)
            self.refresh()
        finally:
            if visible:
                self.setUpdatesEnabled(True)

    def toggle_preview(self, enabled: bool):
        self.set_editor_mode("preview" if enabled else "rich")

    def toggle_source(self, enabled: bool):
        self.set_editor_mode("source" if enabled else "rich")

    def _reveal_window(self, *, animate: bool = True):
        if self._reveal_timer is not None:
            self._reveal_timer.stop()
        if not self._reveal_pending:
            return
        self._reveal_pending = False
        if self._restoring_session:
            # Fail-safe timeout fired before every session tab finished; unblock
            # live UI refreshes immediately so the visible window stays responsive.
            self._restoring_session = False
            self.tabs.tabBar().set_restoring(False)
            self.refresh()
        self.ensurePolished()
        if self.layout() is not None:
            self.layout().activate()
        maximized = bool(self.windowState() & Qt.WindowState.WindowMaximized)
        if maximized:
            self.showMaximized()
        else:
            self.show()
        self.tabs.tabBar().move_marker(immediate=True)
        if self.page():
            self.page().active_editor.setFocus()

    def _begin_surface_crossfade(self):
        return None

    def _finish_surface_crossfade(self, captured, *, duration: int = 150):
        return

    def startup(self, paths=(), *, reveal_on_ready=False):
        self._restoring_session = True
        self.tabs.tabBar().set_restoring(True)
        if reveal_on_ready and not self.isVisible():
            self._reveal_pending = True
            if self._reveal_timer is None:
                self._reveal_timer = QTimer(self)
                self._reveal_timer.setSingleShot(True)
                self._reveal_timer.timeout.connect(self._reveal_window)
            self._reveal_timer.start(450)
        requested = [self.open_document(path, silent=True) for path in paths]
        def loaded(values, error):
            if self._closing or self._finalizing_close or not isValid(self):
                return
            if error:
                self._restoring_session = False
                self.tabs.tabBar().set_restoring(False)
                self.show_notice("设置未读取，可在设置中重试", str(error))
                self._startup_complete = True
                self._reveal_window()
                self.ready.emit()
                return
            self._settings_ready = True
            stored = sanitize_preferences(values.get("native-preferences", {}))
            stored.update(self._preference_overrides)
            self.preferences = sanitize_preferences(stored)
            self.controller.autosave_enabled = self.preferences["autosave"]
            if "session_restore" not in self._preference_overrides:
                self.preferences["session_restore"] = values.get("session-restore-enabled", self.preferences["session_restore"]) is not False
            if self._preference_overrides:
                self.persist_settings({
                    "native-preferences": self.preferences,
                    "session-restore-enabled": self.preferences["session_restore"],
                })
            recent = values.get("recent-files")
            stored_recent = [
                item for item in recent if isinstance(item, dict) and isinstance(item.get("path"), str)
                and path_key(item["path"]) not in self._removed_recent
            ] if isinstance(recent, list) else []
            seen = set()
            self.recent_files = []
            for item in self._pending_recent + stored_recent:
                key = path_key(item["path"])
                if key not in seen:
                    seen.add(key)
                    self.recent_files.append(item)
            self.recent_files = self.recent_files[:10]
            if self._pending_recent or self._removed_recent:
                self.persist_settings({"recent-files": list(self.recent_files)})
            self._pending_recent.clear()
            self._removed_recent.clear()
            try:
                apply_preferences(self, self.pages(), self.preferences, allow_font_fallback=True)
            except RuntimeError as font_error:
                self.show_notice("字体未载入，暂用当前字体", str(font_error))
            self.apply_render_preferences()
            self.shortcuts.set_bindings(self.preferences["shortcuts"])
            if self.controller.autosave_enabled:
                for runtime in self.controller.runtimes.values():
                    if runtime.page.path and runtime.page.is_dirty() and not runtime.auto_paused:
                        runtime.save_timer.start()
            restore_window(self, values.get("native-window-state"))
            self.sidebar.setVisible(
                self._sidebar_override if self._sidebar_override is not None
                else values.get("outline-open") is True
            )
            if self._sidebar_override is not None:
                self.persist_settings({"outline-open": self._sidebar_override})
            sizes = values.get("native-sidebar-sizes")
            if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(size, int) and size > 0 for size in sizes):
                self.splitter.setSizes(sizes)
            folder = values.get("workspace-folder")
            if self._early_workspace:
                self.persist_settings({"workspace-folder": self.workspace_panel.root})
            elif self.workspace_panel.activity_version == 0 and isinstance(folder, str) and folder:
                self.workspace_panel.open_folder(folder)
            self._initial_session = self.sanitize_session(values.get("document-session"))
            restores = []
            if self.preferences["session_restore"]:
                documents = self._initial_session["documents"]
                active_path = self._initial_session["activePath"] or (documents[0]["path"] if documents else None)
                for entry in sorted(documents, key=lambda entry: entry["path"] != active_path):
                    if path_key(entry["path"]) not in self._closed_paths:
                        restores.append(self.open_document(entry["path"], activate=False, place=entry.get("place"), silent=True,
                                                           defer_inactive=bool(requested) or entry["path"] != active_path))
            all_pending = requested + restores
            finished = False
            def finish(_=None):
                nonlocal finished
                if finished or self._closing or self._finalizing_close or not isValid(self):
                    return
                if any(not future.done() for future in all_pending):
                    return
                finished = True
                was_visible = self.isVisible()
                captured = self._begin_surface_crossfade() if was_visible and not self._reveal_pending else None
                if was_visible:
                    self.setUpdatesEnabled(False)
                active = None
                try:
                    live_pages = [page for page in self.pages() if isValid(page)]
                    live_set = set(live_pages)
                    requested_pages = [
                        page for future in requested
                        if future.done() and not future.exception() and (page := future.result()) in live_set
                    ]
                    handoff_page = next(
                        (
                            page for key in reversed(self._startup_handoff_paths)
                            for page in live_pages
                            if page.path and path_key(page.path) == key
                        ),
                        None,
                    )
                    self._startup_handoff_paths.clear()
                    ordinal = {path_key(entry["path"]): index for index, entry in enumerate(self._initial_session["documents"])}
                    ordered = sorted(live_pages, key=lambda page: ordinal.get(path_key(page.path), 10000) if page.path else 10000)
                    for index, page in enumerate(ordered):
                        self.tabs.tabBar().moveTab(self.tabs.indexOf(page), index)
                    active = handoff_page or (requested_pages[-1] if requested_pages else next(
                        (page for page in live_pages if page.path and path_key(page.path) == path_key(self._initial_session.get("activePath") or "")), None))
                    if active and isValid(active):
                        self.tabs.setCurrentWidget(active)
                    self._restoring_session = False
                    self.tabs.tabBar().set_restoring(False)
                    self._startup_complete = True
                    self.refresh()
                finally:
                    if was_visible:
                        self.setUpdatesEnabled(True)
                self._reveal_window()
                if active and isValid(active) and active in self.pages() and self.isVisible():
                    self._focus_active_editor(active)
                if captured:
                    self._finish_surface_crossfade(captured)
                self.schedule_session()
                self.ready.emit()
                self.check_recovery_at_startup()
            for future in all_pending:
                future.add_done_callback(finish)
            finish()
        self.controller.tasks.submit(self.controller.settings.load, loaded)

    @staticmethod
    def sanitize_session(value):
        empty = {"version": 1, "documents": [], "activePath": None}
        if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("documents"), list):
            return empty
        seen = set()
        for item in value["documents"][:200]:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                continue
            path = item["path"]
            if not Path(path).is_absolute() or len(path.encode("utf-16-le")) // 2 > 32767 or any(ord(c) < 32 for c in path):
                continue
            key = path_key(path)
            if key in seen:
                continue
            seen.add(key)
            entry = {"path": path, "title": str(item.get("title", Path(path).name))[:1024]}
            place = item.get("place")
            if isinstance(place, dict) and isinstance(place.get("sourceMode"), bool):
                anchors = [place.get(name) for name in ("start", "end")]
                if all(isinstance(anchor, dict) and isinstance(anchor.get("offset"), int)
                       and isinstance(anchor.get("before"), str) and len(anchor["before"]) <= 40
                       and isinstance(anchor.get("after"), str) and len(anchor["after"]) <= 40 for anchor in anchors):
                    entry["place"] = {key: place[key] for key in ("sourceMode", "start", "end", "top", "left", "scroll", "direction") if key in place}
            empty["documents"].append(entry)
        active = value.get("activePath")
        empty["activePath"] = next((item["path"] for item in empty["documents"] if isinstance(active, str) and path_key(active) == path_key(item["path"])), None)
        return empty

    def capture_session(self):
        documents = [{"path": str(page.path), "title": page.title, "place": page.capture_place()} for page in self.pages() if page.path]
        existing = {path_key(item["path"]) for item in documents}
        old_order = {path_key(item["path"]): index for index, item in enumerate(self._initial_session["documents"])}
        for key, entry in self.session_failures.items():
            if key in existing or key in self._closed_paths:
                continue
            retained = {key: entry[key] for key in ("path", "title", "place") if entry.get(key) is not None}
            at = next((index for index, item in enumerate(documents) if old_order.get(path_key(item["path"]), float("inf")) > old_order.get(key, float("inf"))), len(documents))
            documents.insert(at, retained)
        page = self.page()
        return {"version": 1, "documents": documents, "activePath": str(page.path) if page and page.path else None}

    def schedule_session(self, *args):
        if hasattr(self, "session_timer") and self._startup_complete and not self._closing:
            self.session_timer.start()

    def persist_session(self):
        if not self._settings_ready or not self.preferences["session_restore"] or self._closing:
            return
        snapshot = self.capture_session()
        updates = {"document-session": snapshot, "native-sidebar-sizes": self.splitter.sizes()}
        if self._dirty_recent:
            self._dirty_recent = False
            updates["recent-files"] = list(self.recent_files)
        self.persist_settings(updates)

    def persist_settings(self, updates):
        def done(value, error):
            if error:
                self.show_notice("设置尚未保存，可重试", str(error))
                return False
            self._settings_ready = True
            return True
        return self.controller.tasks.submit(lambda: self.controller.settings.update(updates), done)

    def persist_window(self):
        if self._settings_ready and (state := capture_window(self)):
            self.persist_settings({"native-window-state": state})

    def retry_session(self):
        if not self._settings_ready:
            return self.startup([])
        for entry in list(self.session_failures.values()):
            self.open_document(entry["path"], activate=False, place=entry.get("place"), silent=True)

    def push_recent(self, path, title):
        if self.recent_files and path_key(self.recent_files[0]["path"]) == path_key(path):
            return
        self.recent_files = [{"path": path, "name": title, "time": int(time.time() * 1000)}] + [
            item for item in self.recent_files if path_key(item["path"]) != path_key(path)]
        self.recent_files = self.recent_files[:10]
        if self._settings_ready:
            if self.pending_opens and self._startup_complete:
                self._dirty_recent = True
            else:
                self._dirty_recent = False
                self.persist_settings({"recent-files": list(self.recent_files)})
        else:
            self._pending_recent = list(self.recent_files)
            self._removed_recent.discard(path_key(path))
        self.welcome.set_recent(self.recent_files)

    def remove_recent(self, path):
        self.recent_files = [item for item in self.recent_files if path_key(item["path"]) != path_key(path)]
        if self._settings_ready:
            self._dirty_recent = False
            self.persist_settings({"recent-files": list(self.recent_files)})
        else:
            self._pending_recent = list(self.recent_files)
            self._removed_recent.add(path_key(path))
        self.welcome.set_recent(self.recent_files)

    def rebuild_recent_menu(self):
        entries = tuple((item["path"], item.get("name")) for item in self.recent_files)
        if getattr(self, "_recent_entries", None) == entries:
            return
        self._recent_entries = entries
        if manage := getattr(self, "_recent_management", None):
            manage.deleteLater()
            self._recent_management = None
        self.recent_menu.clear()
        if not self.recent_files:
            self.recent_menu.addAction("暂无最近文稿").setEnabled(False)
            return
        self._recent_management = manage = QMenu("管理最近文稿", self.recent_menu)
        for location, name in entries:
            path = Path(location)
            title = f"{name or path.name} — {path.parent}"
            self.recent_menu.addAction(title, lambda checked=False, path=location: self.open_document(path))
            menu = manage.addMenu(title)
            menu.addAction("复制路径", lambda checked=False, path=location: QApplication.clipboard().setText(path))
            menu.addAction("从最近列表移除", lambda checked=False, path=location: self.remove_recent(path))
        self.recent_menu.addSeparator()
        self.recent_menu.addMenu(manage)

    def open_folder(self):
        directory = QFileDialog.getExistingDirectory(self, "打开工作区文件夹", self.workspace_panel.root or "")
        if directory:
            self.workspace_panel.open_folder(directory)
            if self.sidebar.isHidden():
                self.toggle_sidebar()
            self.sidebar.setCurrentWidget(self.workspace_panel)

    def workspace_changed(self, root):
        if self._settings_ready:
            self.persist_settings({"workspace-folder": root})
        else:
            self._early_workspace = True

    def quick_open(self):
        dialog = QuickOpenDialog(
            [{"id": page.identity, "title": page.title, "path": str(page.path) if page.path else None} for page in self.pages()],
            self.workspace_panel.files, self.recent_files, self,
        )
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and dialog.chosen:
                chosen = dialog.chosen
                if chosen.get("tabId"):
                    page = next((item for item in self.pages() if item.identity == chosen["tabId"]), None)
                    if page:
                        self.tabs.setCurrentWidget(page)
                        page.active_editor.setFocus()
                elif chosen.get("path"):
                    self.open_document(chosen["path"])
        finally:
            dialog.deleteLater()

    def find(self, *, replace: bool = False):
        page = self.page()
        if page is None or self._is_composing_focus():
            return
        if replace and (getattr(page, "is_preview", False) or page.active_editor.isReadOnly()):
            replace = False
        self.search_panel.open(replace=replace)
        self.search_action.setChecked(True)

    def toggle_search(self):
        if self.page() is None:
            self.search_action.setChecked(False)
            return
        if self.search_panel.isHidden():
            self.find()
        else:
            self.search_panel.dismiss()

    def toggle_sidebar(self):
        visible = self.sidebar.isHidden()
        self._sidebar_override = visible
        self.sidebar.setVisible(visible)
        self.outline_action.setChecked(visible)
        if visible and self.sidebar.currentIndex() == 0:
            self.refresh_outline(self.page())
        if self._settings_ready:
            self.persist_settings({"outline-open": visible})

    def cycle_tab(self, delta):
        if self.tabs.count():
            self.tabs.setCurrentIndex((self.tabs.currentIndex() + delta) % self.tabs.count())
            self._focus_active_editor()

    def show_preferences(self, checked=False, *, shortcuts=False):
        self._apply_wheel_zoom()
        dialog = PreferencesDialog(self.preferences, self)
        if shortcuts:
            dialog.sections.setCurrentIndex(1)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        next_preferences = dialog.preferences() if accepted else None
        dialog.deleteLater()
        if accepted:
            previous = self.preferences
            try:
                self._apply_user_preferences(next_preferences)
            except RuntimeError as error:
                self.show_error("设置未应用", error)
                return
            self._preference_overrides.update({
                key: value for key, value in self.preferences.items() if value != previous.get(key)
            })
            if self.preferences["shortcuts"] != previous["shortcuts"]:
                self.shortcuts.set_bindings(self.preferences["shortcuts"])
            self.controller.autosave_enabled = self.preferences["autosave"]
            future = self.persist_settings({
                "native-preferences": self.preferences, "session-restore-enabled": self.preferences["session_restore"],
            })
            def revert_session(done):
                if done.exception() is not None or not done.result():
                    self.preferences["session_restore"] = previous["session_restore"]
            future.add_done_callback(revert_session)

    def set_zoom(self, value):
        self._wheel_zoom_timer.stop()
        self._wheel_zoom_target = None
        value = min(250, max(50, round(value / 10) * 10))
        self.zoom_button.setText(f"{value}%")
        if hasattr(self, "preview_zoom_label"):
            self.preview_zoom_label.setText(f"{value}%")
        if self.preferences["zoom"] == value:
            return
        next_preferences = {**self.preferences, "zoom": value}
        try:
            self.preferences = apply_preferences(self, self.pages(), next_preferences, previous=self.preferences)
        except RuntimeError as error:
            self.zoom_button.setText(f"{self.preferences['zoom']}%")
            if hasattr(self, "preview_zoom_label"):
                self.preview_zoom_label.setText(f"{self.preferences['zoom']}%")
            self.show_error("设置未应用", error)
            return
        self._preference_overrides["zoom"] = self.preferences["zoom"]
        if self._settings_ready:
            self.persist_settings({"native-preferences": self.preferences})

    def _apply_wheel_zoom(self):
        if self._wheel_zoom_target is not None:
            self.set_zoom(self._wheel_zoom_target)

    def _queue_wheel_zoom(self, editor, steps):
        current = self.preferences["zoom"]
        previous = self._wheel_zoom_target or current
        target = min(250, max(50, previous + steps * 10))
        if previous == target:
            return
        self._wheel_zoom_target = target
        self.zoom_button.setText(f"{target}%")
        # Coalesce rapid wheel notches into crisp live text reflow rather than
        # stretching a blurry raster snapshot beyond the reading column.
        self._wheel_zoom_timer.start(28)

    def apply_render_preferences(self):
        from .fonts import BODY_FONTS
        appearance = self.preferences["theme"], BODY_FONTS[self.preferences["body_font"]][1][0]
        if self._render_appearance == appearance:
            return
        changed = False
        if hasattr(self.renderer, "set_theme"):
            changed |= self.renderer.set_theme(self.preferences["theme"])
        if hasattr(self.renderer, "set_font_family"):
            changed |= self.renderer.set_font_family(BODY_FONTS[self.preferences["body_font"]][1][0])
        self._render_appearance = appearance
        for page in self.pages():
            objects = page.rich.object_renderer
            if changed:
                objects.set_appearance(appearance)

    def _schedule_previews(self):
        if not self._preview_busy and not self._finalizing_close and not self.preview_tasks.closed and not self._preview_timer.isActive():
            self._preview_timer.start(0)

    def stop_previews(self):
        if self.preview_tasks.closed:
            return
        self._preview_timer.stop()
        self.preview_tasks.close()
        self._preview_timer.stop()

    def _prepare_previews(self):
        page = self.page()
        if not page or page.is_source or self._finalizing_close or self.preview_tasks.closed:
            return
        objects = page.rich.object_renderer
        if not objects.needed:
            return
        epoch, appearance = objects.preview_epoch, objects.appearance
        keys = tuple(objects.needed)[:16]
        self._preview_busy = True

        def done(values, error):
            self._preview_busy = False
            if self._finalizing_close:
                return
            if self.page() is page and not page.is_source and objects.preview_epoch == epoch:
                objects.finish_previews(keys, [{"error": str(error)}] * len(keys) if error else values)
            self._schedule_previews()

        self.preview_tasks.submit(lambda: self.renderer.render_previews(keys, appearance), done)

    def zoom(self, delta):
        self.set_zoom((self._wheel_zoom_target or self.preferences["zoom"]) + delta * 10)

    def edit_action(self, method):
        focus = QApplication.focusWidget()
        if focus is not None and callable(getattr(focus, method, None)):
            getattr(focus, method)()
        else:
            super().edit_action(method)

    def copy_markdown(self):
        page = self.page()
        if page:
            value = page.source.selected_source() if page.is_source else page.rich.selection_markdown()
            QApplication.clipboard().setText(value)

    def copy_rich_text(self):
        page = self.page()
        if not page:
            return
        from .exporting import selection_mime
        editor = page.export_snapshot()
        editor.selectAll()
        try:
            QApplication.clipboard().setMimeData(selection_mime(editor, settings=self.preferences))
        except Exception as error:
            self.show_error("复制未完成", error)
        finally:
            editor.deleteLater()

    def insert_image(self, page=None, lease=None):
        page = page if isinstance(page, DocumentPage) else self.page()
        if not page or getattr(page, "is_preview", False) or page.active_editor.isReadOnly():
            if lease is not None:
                lease.release()
            return
        if lease is None:
            lease = page.active_editor.capture_position()
        paths, _ = QFileDialog.getOpenFileNames(self, "插入本地图片", "", "PNG / JPEG (*.png *.jpg *.jpeg)")
        if paths:
            return self.insert_images(paths, page, lease)
        lease.release()

    def insert_images(self, paths, page=None, lease=None):
        page = page or self.page()
        if not page or getattr(page, "is_preview", False) or page.active_editor.isReadOnly():
            if lease is not None:
                lease.release()
            return
        editor = page.active_editor
        # QTextCursor tracks edits in the same live document while the worker
        # imports the files. A mode change or close invalidates this lease.
        lease = lease or editor.capture_position()
        mode_epoch = page.mode_epoch
        runtime = self.controller.runtime(page)
        epoch = runtime.epoch
        values = [QImage(value) if isinstance(value, QImage) else value for value in paths]
        if all(isinstance(value, (str, Path)) for value in values):
            values.sort(key=lambda value: [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", str(value))])
        from .media import png_bytes
        def work():
            imported, errors = [], []
            for value in values:
                try:
                    if isinstance(value, QImage):
                        value = {"mime": "image/png", "dataBase64": base64.b64encode(png_bytes(value)).decode("ascii")}
                    if isinstance(value, dict):
                        asset = runtime.images.ingest(value)
                    else:
                        receipt = self.backend.call("import_dropped_image", path=str(Path(value).absolute()))
                        data = self.backend.call("read_stashed_image", key=receipt["key"])
                        asset = runtime.images.ingest(data, Path(value).name, receipt["key"])
                    runtime.images.protect_assets([asset])
                    imported.append((asset, runtime.images.bytes(asset)))
                except Exception as error:
                    name = Path(value).name if isinstance(value, (str, Path)) else "剪贴板图片"
                    errors.append(f"{name}：{error}")
            return imported, errors
        def done(value, error):
            if error:
                self.show_notice("插图未完成", str(error))
                lease.release()
                return
            images, errors = value
            try:
                if not self.controller.current(runtime, epoch) or page.mode_epoch != mode_epoch:
                    return False
                cursor = lease.cursor()
                if cursor is None:
                    return False
                cursor.beginEditBlock()
                inserted = 0
                try:
                    editor.setTextCursor(cursor)
                    if page.is_source:
                        for asset, data in images:
                            cursor.insertText(f'![图片]({asset.token})\n')
                            inserted += 1
                        editor.setTextCursor(cursor)
                    else:
                        for asset, data in images:
                            try:
                                image = QImage.fromData(base64.b64decode(data["dataBase64"], validate=True))
                                # The editor handles code blocks and dimensions while
                                # retaining the already protected stable image token.
                                page.rich.insert_image(image, url=asset.token)
                                inserted += 1
                            except ValueError as err:
                                errors.append(f"{asset.filename}：{err}")
                finally:
                    cursor.endEditBlock()
                if inserted:
                    self.controller.protect(page)
                if errors:
                    self.show_notice("部分图片未插入", "\n".join(errors))
                return bool(inserted)
            finally:
                lease.release()
        return self.controller.tasks.submit(work, done)

    def drop_files(self, paths, page, lease):
        documents = [path for path in paths if Path(path).suffix.casefold() in {".md", ".markdown", ".txt"}]
        images = [path for path in paths if path not in documents]
        self.open_paths(documents) if documents else None
        if images:
            return self.insert_images(images, page, lease)
        lease.release()

    def insert_fragment(self, source, page, lease):
        from .images import source_tools
        runtime = self.controller.runtime(page)
        epoch, mode_epoch = runtime.epoch, page.mode_epoch
        resource_path = str(page.resource_path)
        def work():
            assets = runtime.images.prepare(source, resource_path)
            runtime.images.protect_assets(assets.values())
            text = source_tools(source, {url: asset.token for url, asset in assets.items()})["markdown"]
            return text, {asset.token: runtime.images.bytes(asset) for asset in assets.values()}
        def done(value, error):
            try:
                if error:
                    self.show_notice("粘贴未完成，原文已保留", str(error))
                    return False
                if not self.controller.current(runtime, epoch) or page.mode_epoch != mode_epoch:
                    return False
                text, resources = value
                page.install_image_resources(resources)
                if page.is_source:
                    cursor = lease.cursor()
                    if cursor is None:
                        return False
                    cursor.beginEditBlock()
                    page.source.insert_source(cursor, text)
                    cursor.endEditBlock()
                    page.source.setTextCursor(cursor)
                    return True
                return page.rich.insert_markdown(text, position_lease=lease)
            finally:
                lease.release()
        return self.controller.tasks.submit(work, done)

    def _jump_to_anchor(self, page, fragment: str, *, require_same_cursor: bool = True):
        editor = page.active_editor
        focused = QApplication.focusWidget()
        cursor = editor.textCursor()
        selection = cursor.anchor(), cursor.position()

        def follow_anchor():
            if self.page() is not page or page.active_editor is not editor:
                return
            if require_same_cursor:
                if QApplication.focusWidget() is not focused:
                    return
                current = editor.textCursor()
                if (current.anchor(), current.position()) != selection or editor.property("mdplus_composing"):
                    return
            position = match_heading_position(page.headings(), fragment)
            if position is not None:
                self.navigate_heading(position)
            else:
                self.show_notice("未找到目标标题", f"当前文稿中没有匹配「#{fragment}」的标题")

        if page.is_source:
            page.source_outline.request_editor(page.source)
            page.source_outline.when_ready(follow_anchor)
        else:
            follow_anchor()

    def _link_context_action(self, page, action: str, reference: str):
        try:
            kind, value, _fragment = resolve_link_target(reference, page.base_dir)
            if kind in ("document", "directory", "file"):
                if action == "reveal":
                    reveal_path(value)
                elif action == "system":
                    open_local_file(value)
                else:
                    self.open_link(page, reference)
            else:
                self.open_link(page, reference)
        except (ValueError, OSError) as error:
            self.show_error("链接操作未完成", error)

    def open_link(self, page, reference):
        try:
            kind, value, fragment = resolve_link_target(reference, page.base_dir)
            if kind == "external":
                open_external(value)
            elif kind == "document":
                future = self.open_document(value)
                if fragment:
                    def after_open(done):
                        if done.exception():
                            return
                        opened = done.result()
                        if opened is not None:
                            QTimer.singleShot(0, lambda p=opened, f=fragment: self._jump_to_anchor(p, f, require_same_cursor=False))
                    future.add_done_callback(after_open)
            elif kind in ("directory", "file"):
                reveal_path(value)
            else:
                self._jump_to_anchor(page, value, require_same_cursor=True)
        except (ValueError, OSError) as error:
            self.show_error("链接未打开", error)

    def reveal(self, path):
        try:
            reveal_path(path)
        except (ValueError, OSError) as error:
            self.show_error("无法定位文件", error)

    def tab_context(self, point):
        index = self.tabs.tabBar().tabAt(point)
        if index < 0:
            return
        page = self.tabs.widget(index)
        menu = QMenu(self)
        menu.addAction("关闭", lambda: self.close_tab(self.tabs.indexOf(page)))
        menu.addAction("关闭其他", lambda: self.close_many([item for item in self.pages() if item is not page]))
        menu.addAction("关闭右侧", lambda: self.close_many(self.pages()[self.tabs.indexOf(page) + 1:]))
        menu.addAction("关闭全部", lambda: self.close_many(self.pages()))
        if page.path:
            menu.addSeparator()
            menu.addAction("复制文件路径", lambda: QApplication.clipboard().setText(str(page.path)))
            menu.addAction("在文件管理器中显示", lambda: self.reveal(page.path))
        try:
            menu.exec(self.tabs.tabBar().mapToGlobal(point))
        finally:
            menu.deleteLater()

    def check_recovery_at_startup(self):
        def done(entries, error):
            if error:
                self.show_notice("恢复副本暂不可读取", str(error))
            elif entries:
                self.show_notice("发现未保存文稿", f"{len(entries)} 份恢复副本可从文件菜单打开。")
        self.controller.tasks.submit(lambda: self.backend.call("list_recovery_snapshots", activeIds=[r.identity for r in self.controller.runtimes.values()]), done)

    def restore_recovery(self, identity):
        if self._finalizing_close:
            return completed(None)
        existing = next((page for page in self.pages() if page.identity == identity), None)
        if existing:
            self.tabs.setCurrentWidget(existing)
            return completed(existing)
        if identity in self.pending_recoveries:
            return self.pending_recoveries[identity]
        library = ImageLibrary(self.backend, identity)
        def work():
            try:
                restored = self.backend.call("read_recovery_snapshot", id=identity)
                source = library.restore(restored)
                resources, errors, remote = library.display_resources(source, None)
                return restored["snapshot"], source, resources, errors, remote
            except Exception:
                library.close()
                raise
        def done(value, error):
            self.pending_recoveries.pop(identity, None)
            if error:
                self.show_error("恢复失败，副本已保留", error)
                return None
            snapshot, source, resources, errors, remote = value
            existing = next((page for page in self.pages() if page.identity == identity), None)
            if existing:
                self.controller.tasks.submit(library.close)
                self.tabs.setCurrentWidget(existing)
                return existing
            page = self.add_document(
                source, AUDIT_ROOT, Path(snapshot["title"]).stem + " (恢复).md",
                images=library, identity=identity,
            )
            page.install_image_resources(resources)
            page.saved_source = ""
            self.controller.runtime(page).recovery_may_exist = True
            self.controller.changed(page)
            self.controller.preview_remote(page, remote)
            if errors:
                self.show_notice("恢复副本已打开，部分图片待恢复", "\n".join(errors))
            return page
        future = self.controller.tasks.submit(work, done)
        self.pending_recoveries[identity] = future
        return future

    def show_recovery(self):
        try:
            entries = await_operation(self.controller.tasks.submit(
                lambda: self.backend.call("list_recovery_snapshots", activeIds=[r.identity for r in self.controller.runtimes.values()])))
        except Exception as error:
            self.show_error("无法读取恢复副本", error)
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("恢复未保存文稿")
        dialog.resize(600, 400)
        layout = QVBoxLayout(dialog)
        empty = QLabel("当前没有待恢复的未保存草稿。")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setVisible(not entries)
        layout.addWidget(empty)
        listing = QListWidget()
        listing.setVisible(bool(entries))
        for entry in entries:
            item = QListWidgetItem(entry["title"] + ("（附件损坏）" if entry.get("damaged") else "") + "\n" + (entry.get("originalPath") or "未命名草稿"))
            item.setData(Qt.ItemDataRole.UserRole, entry)
            listing.addItem(item)
        if listing.count():
            listing.setCurrentRow(0)
        layout.addWidget(listing, 1)
        buttons = QHBoxLayout()
        restore = QPushButton("恢复为新文稿")
        remove = QPushButton("删除所选副本")
        close = QPushButton("关闭")
        restore.setEnabled(bool(entries))
        remove.setEnabled(bool(entries))
        for button in (restore, remove, close):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        close.clicked.connect(dialog.reject)
        def restore_selected():
            item = listing.currentItem()
            if item is None:
                return
            entry = item.data(Qt.ItemDataRole.UserRole)
            restore.setEnabled(False)
            remove.setEnabled(False)
            listing.setEnabled(False)
            def restored(result):
                if not dialog.isVisible():
                    return
                if not result.exception() and result.result() is not None:
                    dialog.accept()
                else:
                    restore.setEnabled(True)
                    remove.setEnabled(True)
                    listing.setEnabled(True)
            self.restore_recovery(entry["id"]).add_done_callback(restored)
        def remove_selected():
            item = listing.currentItem()
            if item is None:
                return
            entry = item.data(Qt.ItemDataRole.UserRole)
            if entry["id"] in self.pending_recoveries:
                self.show_notice("恢复正在进行", "恢复完成后再处理此副本。")
                return
            if not self.confirm("删除恢复副本", f"删除「{entry['title']}」的恢复副本？"):
                return
            try:
                await_operation(self.controller.tasks.submit(lambda: self.backend.call("delete_recovery_snapshot", id=entry["id"])))
                listing.takeItem(listing.row(item))
            except Exception as error:
                self.show_error("删除恢复副本失败", error)
        restore.clicked.connect(restore_selected)
        remove.clicked.connect(remove_selected)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def export_to(self, page, kind, path):
        from .exporting import export_html, export_pdf, freeze_export
        editor = page.export_snapshot()
        try:
            with freeze_export(editor, title=page.title, settings=self.preferences) as snapshot:
                return (export_html if kind == "html" else export_pdf)(snapshot, path)
        finally:
            editor.deleteLater()

    def export(self, kind):
        page = self.page()
        if not page:
            return
        QApplication.inputMethod().commit()
        from .exporting import export_html, export_pdf, freeze_export
        editor = page.export_snapshot()
        try:
            with freeze_export(editor, title=page.title, settings=self.preferences) as snapshot:
                default = page.base_dir / (Path(page.title).stem + "." + kind)
                name, _ = QFileDialog.getSaveFileName(self, f"导出 {kind.upper()}", str(default), f"{kind.upper()} (*.{kind})")
                if name:
                    (export_html if kind == "html" else export_pdf)(snapshot, Path(name))
                    self.statusBar().showMessage(f"已导出：{name}", 7000)
        except Exception as error:
            self.show_error("导出未完成", error)
        finally:
            editor.deleteLater()

    def print_document(self):
        page = self.page()
        if not page:
            return
        QApplication.inputMethod().commit()
        from .exporting import print_document
        snapshot = page.export_snapshot() if page.is_source else page.rich
        try:
            print_document(snapshot, parent=self, title=page.title, settings=self.preferences)
        except Exception as error:
            self.show_error("打印未完成", error)
        finally:
            if snapshot is not page.rich:
                snapshot.deleteLater()

    def eventFilter(self, watched, event):  # noqa: N802
        if (getattr(self, "_wheel_zoom_target", None) is not None
                and event.type() in (QEvent.Type.Hide, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress, QEvent.Type.InputMethod)):
            self._apply_wheel_zoom()
        if (event.type() == QEvent.Type.ShortcutOverride and isinstance(watched, RichEditor)
                and event.modifiers() == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
                and not watched.property("mdplus_composing") and not getattr(watched, "_composing", False)):
            # On Windows international layouts AltGr synthesizes Ctrl+Alt with a
            # translated printable character distinct from the raw base key.
            text = event.text()
            if text and text.isprintable() and text.upper() != QKeySequence(event.key()).toString().upper():
                event.accept()
                return True
        if (event.type() == QEvent.Type.KeyPress and isinstance(watched, SourceEditor)
                and event.modifiers() == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
                and not watched.property("mdplus_composing")):
            # Qt can deliver the base key as text when a rich-only shortcut is inactive.
            # Layout-translated AltGr text belongs to the source editor.
            sequence = QKeySequence(event.keyCombination())
            if (event.text().upper() == QKeySequence(event.key()).toString()
                    and any(sequence in action.shortcuts() for action in self._rich_actions)):
                event.accept()
                return True
        if watched is self.tabs and event.type() == QEvent.Type.Resize and hasattr(self, "welcome"):
            self.welcome.setGeometry(self.tabs.rect())
        if watched is self.tabs.tabBar() and event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.MiddleButton:
            self._middle_tab_index = self.tabs.tabBar().tabAt(event.position().toPoint())
            return True
        if watched is self.tabs.tabBar() and event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.MiddleButton:
            pressed = self._middle_tab_index
            self._middle_tab_index = None
            released = self.tabs.tabBar().tabAt(event.position().toPoint())
            if pressed is not None and pressed >= 0 and released == pressed:
                self.close_tab(released)
            return True
        if event.type() == QEvent.Type.Wheel:
            page = self.page()
            editor = page.active_editor if page else None
            if editor and watched in (editor, editor.viewport()) and event.modifiers() == Qt.KeyboardModifier.ControlModifier:
                editor.wheel_scroll.stop()
                delta = event.angleDelta().y() or event.pixelDelta().y()
                if event.phase() == Qt.ScrollPhase.ScrollBegin:
                    self._wheel_remainder = 0
                self._wheel_remainder += delta
                steps = int(self._wheel_remainder / 120)
                self._wheel_remainder -= steps * 120
                if steps:
                    self._queue_wheel_zoom(editor, steps)
                event.accept()
                return True
            self._apply_wheel_zoom()
            self._wheel_remainder = 0
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        narrow = event.size().width() < 520
        compact = event.size().width() < 760
        if hasattr(self, "theme_button") and getattr(self, "_status_layout", None) != (narrow, compact):
            self._status_layout = narrow, compact
            styles = Qt.ToolButtonStyle
            style = styles.ToolButtonIconOnly if compact else styles.ToolButtonTextBesideIcon
            self.recovery_button.setToolButtonStyle(style)
            self.theme_button.setToolButtonStyle(style)
            self.zoom_button.setToolButtonStyle(styles.ToolButtonTextOnly if compact else style)
            self.appearance_button.setToolButtonStyle(styles.ToolButtonTextOnly if compact and not narrow else style)
            self.zoom_button.setMaximumWidth(52 if compact else 16777215)
            self.metrics_label.setVisible(not compact)
            self.save_label.setMinimumWidth(0 if compact else 116)
            self.statusBar().setContentsMargins(2 if narrow else 18, 0, 2 if narrow else 16, 0)
        if hasattr(self, "window_timer"):
            self.window_timer.start()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self.window_bounds.bind()
        enable_window_resize(self)

    def nativeEvent(self, event_type, message):  # noqa: N802
        hit = window_edge_hit(self, event_type, message)
        if hit is not None:
            return True, hit
        return super().nativeEvent(event_type, message)

    def changeEvent(self, event):  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "title_row"):
            button = self.title_row.maximize_button
            symbol = "restore" if self.isMaximized() else "maximize"
            button.setProperty("symbol", symbol)
            button.setIcon(icon(symbol, palette_for(self.preferences).text))

    def moveEvent(self, event):  # noqa: N802
        super().moveEvent(event)
        if hasattr(self, "window_timer"):
            self.window_timer.start()

    def about(self):
        QMessageBox.information(self, "关于 MDPlus", "MDPlus 原生版\n\nQt Widgets 编辑界面 · Rust 文稿保护核心\n公式：MathJax · 图表：Merman\n\n所见即所得、源码、工作区、保存、恢复及独立导出。")
