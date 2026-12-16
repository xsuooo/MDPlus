"""Native host services: single instance, paths, drops and visible geometry."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import QEvent, QLockFile, QObject, QPoint, QRect, QSize, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from shiboken6 import isValid

from .paths import local_path


MATERIALS = {"mica": "Mica", "mica-alt": "Mica Alt", "acrylic": "Acrylic", "glass": "液态玻璃", "solid": "纯色"}
MINIMUM_WINDOW_SIZE = QSize(400, 400)


def backdrop_available():
    if os.name != "nt" or QGuiApplication.platformName() != "windows" or sys.getwindowsversion().build < 22621:
        return False
    import winreg
    hints = QGuiApplication.styleHints()
    if hints.accessibility().contrastPreference() == Qt.ContrastPreference.HighContrast:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return bool(winreg.QueryValueEx(key, "EnableTransparency")[0])
    except FileNotFoundError:
        return True
    except OSError:
        return False


def apply_window_backdrop(window, requested, dark):
    if os.name != "nt" or QGuiApplication.platformName() != "windows" or sys.getwindowsversion().build < 22621:
        return "solid"
    import ctypes
    from ctypes import wintypes
    material = requested if backdrop_available() else "solid"
    hwnd = wintypes.HWND(int(window.winId()))
    dwm = ctypes.windll.dwmapi

    def attribute(number, value):
        data = ctypes.c_int(value)
        return dwm.DwmSetWindowAttribute(hwnd, number, ctypes.byref(data), ctypes.sizeof(data)) == 0

    attribute(20, int(dark))  # DWMWA_USE_IMMERSIVE_DARK_MODE
    modes = {"mica": 2, "acrylic": 3, "glass": 3, "mica-alt": 4}
    if material in modes and attribute(38, modes[material]):  # DWMWA_SYSTEMBACKDROP_TYPE
        margins = (ctypes.c_int * 4)(-1, -1, -1, -1)
        if dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins)) == 0:
            return material
    attribute(38, 1)  # DWMSBT_NONE
    dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref((ctypes.c_int * 4)()))
    return "solid"


def backdrop_settings_message(event_type, message):
    if os.name != "nt" or event_type != b"windows_generic_MSG":
        return False
    from ctypes import wintypes
    # WM_SETTINGCHANGE, WM_THEMECHANGED, WM_DWMCOMPOSITIONCHANGED
    return wintypes.MSG.from_address(int(message)).message in (0x001a, 0x031a, 0x031e)


def enable_window_resize(window):
    if os.name != "nt" or QGuiApplication.platformName() != "windows":
        return
    import ctypes
    from ctypes import wintypes
    hwnd = wintypes.HWND(int(window.winId()))
    user32 = ctypes.windll.user32
    style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
    sizing = 0x00040000 | 0x00020000 | 0x00010000  # THICKFRAME, MINIMIZEBOX, MAXIMIZEBOX
    if style & sizing != sizing:
        user32.SetWindowLongW(hwnd, -16, style | sizing)
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x37)  # FRAMECHANGED, keep bounds, Z order and activation


def _clamp_maximized_client_rect(hwnd, lparam):
    """Inset maximized frameless WM_NCCALCSIZE rect to the monitor work area."""
    import ctypes
    from ctypes import wintypes

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32 = ctypes.windll.user32
    user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO))
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    if not monitor:
        return
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(_MONITORINFO)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return
    client_rect = wintypes.RECT.from_address(int(lparam))
    work = info.rcWork
    mon = info.rcMonitor
    client_rect.left = work.left
    client_rect.top = work.top
    client_rect.right = work.right
    # Leave 1px at the bottom when an auto-hide taskbar makes rcWork == rcMonitor.
    client_rect.bottom = (
        work.bottom - 1
        if (work.left == mon.left and work.top == mon.top and work.right == mon.right and work.bottom == mon.bottom)
        else work.bottom
    )


def window_edge_hit(window, event_type, message):
    """Let Windows resize the frameless window using physical screen coordinates."""
    if os.name != "nt" or event_type != b"windows_generic_MSG":
        return None
    import ctypes
    from ctypes import wintypes
    msg = wintypes.MSG.from_address(int(message))
    user32 = ctypes.windll.user32
    user32.IsZoomed.argtypes = (wintypes.HWND,)
    user32.IsZoomed.restype = wintypes.BOOL
    hwnd = wintypes.HWND(msg.hWnd)
    if msg.message == 0x83:  # WM_NCCALCSIZE: keep the custom title row in the client
        if msg.wParam and msg.lParam and user32.IsZoomed(hwnd):
            _clamp_maximized_client_rect(hwnd, msg.lParam)
        return 0
    if msg.message != 0x84 or window.isFullScreen():  # WM_NCHITTEST
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    x = ctypes.c_short(msg.lParam & 0xffff).value
    y = ctypes.c_short((msg.lParam >> 16) & 0xffff).value
    if not (rect.left <= x < rect.right and rect.top <= y < rect.bottom):
        return None
    dpr = window.devicePixelRatioF()
    if not window.isMaximized() and not user32.IsZoomed(hwnd):
        grip = max(1, round(6 * dpr))
        left, right = x < rect.left + grip, x >= rect.right - grip
        top, bottom = y < rect.top + grip, y >= rect.bottom - grip
        if top:
            return 13 if left else 14 if right else 12
        if bottom:
            return 16 if left else 17 if right else 15
        if left or right:
            return 10 if left else 11
    title = getattr(window, "title_row", None)
    point = wintypes.POINT(x, y)
    if title and ctypes.windll.user32.ScreenToClient(wintypes.HWND(msg.hWnd), ctypes.byref(point)):
        local = title.mapFrom(window, QPoint(round(point.x / dpr), round(point.y / dpr)))
        if title.rect().contains(local) and title.childAt(local) is None:
            return 2  # HTCAPTION: system move, snap and double click
    return None


MAX_REQUEST_BYTES = 32 * 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}
DOCUMENT_EXTENSIONS = {".md", ".markdown", ".txt"}
EXECUTABLE_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".msp", ".ps1", ".psm1",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".scr", ".pif",
    ".cpl", ".hta", ".reg", ".lnk",
}


def _valid_paths(paths) -> list[str]:
    if not isinstance(paths, list) or len(paths) > 200:
        raise ValueError("无效文稿打开请求")
    result = []
    for path in paths:
        if not isinstance(path, str) or not path or len(path.encode("utf-16-le")) // 2 > 32767 or any(ord(char) < 32 for char in path):
            raise ValueError("无效文稿路径")
        if not Path(path).is_absolute():
            raise ValueError("打开请求必须使用绝对路径")
        result.append(path)
    return result


class SingleInstance(QObject):
    open_requested = Signal(list)

    def __init__(self, app_id: str, data_dir: str | Path, parent=None):
        super().__init__(parent)
        directory = Path(data_dir).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        identity = f"{app_id}|{directory}|{os.environ.get('USERNAME', os.environ.get('USER', ''))}"
        self.name = "mdplus-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:40]
        self._lock = QLockFile(str(directory / "instance.lock"))
        self._lock.setStaleLockTime(0)
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._accept_connections)
        self.primary = False
        self._clients = {}

    def start(self, paths=()) -> bool:
        request_paths = _valid_paths([str(Path(path).absolute()) for path in paths])
        if self._lock.tryLock(0):
            # Only the process owning the per-profile lock may remove a stale
            # named socket. A slow healthy instance is never displaced.
            QLocalServer.removeServer(self.name)
            if not self.server.listen(self.name):
                self._lock.unlock()
                raise RuntimeError("无法启动单实例服务：" + self.server.errorString())
            self.primary = True
            return True
        payload = json.dumps({"version": 1, "paths": request_paths}, ensure_ascii=False).encode("utf-8") + b"\n"
        if len(payload) > MAX_REQUEST_BYTES:
            raise ValueError("打开请求过大")
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if not socket.waitForConnected(3000):
            raise RuntimeError("已有实例暂时未响应，请稍后重试。")
        socket.write(payload)
        if socket.bytesToWrite() and not socket.waitForBytesWritten(3000):
            raise RuntimeError("文稿路径未能交给已有实例。")
        if not socket.bytesAvailable() and not socket.waitForReadyRead(3000):
            raise RuntimeError("已有实例尚未确认接收文稿路径。")
        response = bytes(socket.readAll()).strip()
        socket.disconnectFromServer()
        if response != b'{"ok":true}':
            raise RuntimeError("已有实例拒绝了文稿打开请求。")
        return False

    def _accept_connections(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            self._clients[socket] = bytearray()
            socket.readyRead.connect(lambda socket=socket: self._read(socket))
            socket.disconnected.connect(lambda socket=socket: self._drop_client(socket))
            if socket.bytesAvailable():
                self._read(socket)

    def _drop_client(self, socket):
        self._clients.pop(socket, None)
        socket.deleteLater()

    def _read(self, socket):
        data = self._clients.get(socket)
        if data is None:
            return
        data.extend(bytes(socket.readAll()))
        if len(data) > MAX_REQUEST_BYTES:
            socket.abort()
            return
        if b"\n" not in data:
            return
        line, _, trailing = data.partition(b"\n")
        try:
            payload = json.loads(line)
            if trailing.strip() or not isinstance(payload, dict) or payload.get("version") != 1:
                raise ValueError("无效请求")
            paths = _valid_paths(payload.get("paths"))
        except (ValueError, TypeError, UnicodeError):
            socket.write(b'{"ok":false}\n')
            socket.disconnectFromServer()
            return
        self._clients.pop(socket, None)
        socket.write(b'{"ok":true}\n')
        socket.flush()
        socket.disconnectFromServer()
        QTimer.singleShot(0, lambda paths=paths: self.open_requested.emit(paths))

    def close(self):
        if self.primary:
            self.server.close()
            self._lock.unlock()
            self.primary = False
        for socket in tuple(self._clients):
            socket.abort()
        self._clients.clear()


def open_external(url: str) -> bool:
    parsed = QUrl(url)
    if not parsed.isValid() or parsed.scheme().casefold() not in {"http", "https"} or not parsed.host():
        raise ValueError("只允许打开有效的 HTTP 或 HTTPS 网页")
    if parsed.userName() or parsed.password():
        raise ValueError("链接不能包含登录凭据")
    return QDesktopServices.openUrl(parsed)


def reveal_path(path: str | Path) -> bool:
    target = Path(local_path(Path(path).absolute()))
    if not target.exists():
        raise FileNotFoundError(str(target))
    if os.name == "nt":
        if target.is_dir():
            return QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        subprocess.Popen(["explorer.exe", "/select,", str(target)])
        return True
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(target if target.is_dir() else target.parent)))


def open_local_file(path: str | Path) -> bool:
    target = Path(local_path(Path(path).absolute()))
    if not target.exists():
        raise FileNotFoundError(str(target))
    if target.is_dir():
        return reveal_path(target)
    if target.suffix.casefold() in EXECUTABLE_EXTENSIONS:
        raise ValueError("出于安全限制，不允许直接运行可执行程序，可在资源管理器中查看位置")
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


def _is_windows_drive_path(value: str) -> bool:
    return len(value) >= 3 and value[0].isascii() and value[0].isalpha() and value[1] == ":" and value[2] in ("\\", "/")


def resolve_link_target(reference: str, base_dir: str | Path) -> tuple[str, str, str]:
    """Return (kind, target, fragment) for external/anchor/document/directory/file links."""
    raw = str(reference or "").strip()
    if raw.startswith("<") and raw.endswith(">") and len(raw) >= 2:
        raw = raw[1:-1].strip()
    if not raw:
        raise ValueError("链接地址为空")
    if raw.startswith("#"):
        return "anchor", QUrl(raw).fragment(), QUrl(raw).fragment()

    # Handle literal Windows drive paths (e.g. D:\docs\a.md or E:/dir/file.pdf#h)
    # before QUrl mistakes the single drive letter for a URL scheme.
    # Also tolerate markdown-it's percent-encoded backslash (D:%5Cfoo%5Cbar.md).
    if len(raw) >= 2 and raw[0].isascii() and raw[0].isalpha() and raw[1] == ":":
        rest = raw[2:]
        if rest.startswith(("\\", "/", "%5C", "%5c")):
            if "?" in raw:
                raise ValueError("暂不支持带查询参数的文稿链接")
            path_part, _, frag_part = raw.partition("#")
            fragment = QUrl("#" + frag_part).fragment() if frag_part else ""
            decoded_path = QUrl.fromPercentEncoding(path_part.encode("utf-8")) if "%" in path_part else path_part
            if not _is_windows_drive_path(decoded_path):
                raise ValueError("无效的本地文件路径")
            trailing_dir = decoded_path.endswith(("\\", "/"))
            path = Path(decoded_path)
            return _classify_local_target(path, fragment, trailing_dir=trailing_dir)

    url = QUrl(raw)
    scheme = url.scheme().casefold()
    if scheme in {"http", "https"}:
        if not url.host():
            raise ValueError("无效网页地址")
        return "external", url.toString(), ""
    if scheme and scheme != "file":
        raise ValueError("不支持此链接类型")
    if url.hasQuery():
        raise ValueError("暂不支持带查询参数的文稿链接")
    if url.host():
        if scheme == "file" and len(url.host()) == 1 and url.host().isalpha() and url.path().startswith("/"):
            # Tolerate common malformed file://C:/path/to/file.md written without third slash.
            path = Path(url.host().upper() + ":" + url.path())
            trailing_dir = url.path().endswith("/")
            return _classify_local_target(path, url.fragment(), trailing_dir=trailing_dir)
        raise ValueError("不支持省略协议或网络共享的文稿链接")
    fragment = url.fragment()
    if url.isLocalFile():
        local_str = url.toLocalFile()
        trailing_dir = local_str.endswith(("/", "\\"))
        path = Path(local_str)
    else:
        # QUrl.path() has already decoded one URL layer. A second pass would
        # incorrectly turn a literal "%20" in a filename into a space.
        raw_path = url.path()
        trailing_dir = raw_path.endswith(("/", "\\"))
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path(base_dir) / path
    return _classify_local_target(path, fragment, trailing_dir=trailing_dir)


def _classify_local_target(path: Path, fragment: str, *, trailing_dir: bool = False) -> tuple[str, str, str]:
    resolved = Path(local_path(path.resolve()))
    suffix = resolved.suffix.casefold()
    if suffix in EXECUTABLE_EXTENSIONS:
        raise ValueError("出于安全限制，不允许通过文稿链接打开可执行程序")
    if suffix in DOCUMENT_EXTENSIONS:
        return "document", str(resolved), fragment
    if trailing_dir or (resolved.exists() and resolved.is_dir()):
        return "directory", str(resolved), ""
    return "file", str(resolved), ""


def resolve_document_link(reference: str, base_dir: str | Path) -> tuple[str, str]:
    """Return (kind, target); decoding uses URL semantics, not a shell."""
    kind, target, _fragment = resolve_link_target(reference, base_dir)
    return kind, target


def heading_slug(title: str) -> str:
    """GitHub/GFM-compatible heading slug preserving CJK and Unicode word chars."""
    cleaned = title.strip().casefold()
    out: list[str] = []
    for ch in cleaned:
        if ch.isalnum() or ch in ("_", "-", " "):
            out.append("-" if ch == " " else ch)
    return "".join(out)


def match_heading_position(headings: list[tuple[str, int, int]], fragment: str) -> int | None:
    """Match #fragment against document headings, including punctuation & duplicate -1/-2 suffixes."""
    target = str(fragment or "").strip()
    if not target:
        return None
    target_cf = target.casefold()
    target_dash = target_cf.replace(" ", "-")
    target_slug = heading_slug(target)

    # Pass 1: exact / space-to-hyphen match (preserves legacy behavior first)
    for title, _level, position in headings:
        norm = title.strip().casefold()
        if norm == target_cf or norm.replace(" ", "-") == target_dash:
            return position

    # Pass 2: GitHub-style slug matching with duplicate counters (#title, #title-1, #title-2)
    counts: dict[str, int] = {}
    for title, _level, position in headings:
        base = heading_slug(title)
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        candidate = base if seen == 0 else f"{base}-{seen}"
        if candidate == target_dash or candidate == target_slug:
            return position
    return None


def local_drop_paths(mime) -> tuple[list[str], list[str]]:
    documents, images = [], []
    if mime.hasUrls():
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.is_file():
                suffix = path.suffix.casefold()
                if suffix in IMAGE_EXTENSIONS:
                    images.append(str(path))
                elif suffix in DOCUMENT_EXTENSIONS:
                    documents.append(str(path))
    return documents, images


class FileDropFilter(QObject):
    documents_dropped = Signal(list)
    images_dropped = Signal(list, object)

    def __init__(self, target, parent=None):
        super().__init__(parent or target)
        target.setAcceptDrops(True)
        target.installEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            documents, images = local_drop_paths(event.mimeData())
            if not documents and not images:
                return False
            event.acceptProposedAction()
            if event.type() == QEvent.Type.Drop:
                if documents:
                    self.documents_dropped.emit(documents)
                if images:
                    self.images_dropped.emit(images, event.position().toPoint())
            return True
        return False


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def sanitize_window_state(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    if not all(_number(value.get(key)) for key in ("x", "y", "width", "height")):
        return None
    if (value["width"] < MINIMUM_WINDOW_SIZE.width() or value["height"] < MINIMUM_WINDOW_SIZE.height()
            or value["x"] <= -30000 or value["y"] <= -30000):
        return None
    result = {key: round(value[key]) for key in ("x", "y", "width", "height")}
    result["maximized"] = value.get("maximized") is True
    result["screen"] = value.get("screen") if isinstance(value.get("screen"), str) else ""
    result["dpr"] = value.get("dpr") if _number(value.get("dpr")) and value["dpr"] > 0 else 1.0
    return result


def clamp_to_displays(state: dict, displays: list[dict]) -> dict:
    usable = [display for display in displays if all(_number(display.get(key)) for key in ("x", "y", "width", "height")) and display["width"] > 0 and display["height"] > 0]
    if not usable:
        return dict(state)

    def priority(display):
        horizontal = min(state["x"] + state["width"], display["x"] + display["width"]) - max(state["x"], display["x"])
        vertical = min(state["y"] + state["height"], display["y"] + display["height"]) - max(state["y"], display["y"])
        same_screen = bool(state.get("screen")) and state["screen"] == display.get("name")
        return same_screen, max(0, horizontal) * max(0, vertical)

    display = max(usable, key=priority)
    area = QRect(display["x"], display["y"], display["width"], display["height"])
    rect = _fitted_rect(area, state["x"], state["y"], state["width"], state["height"])
    return {**state, "x": rect.x(), "y": rect.y(), "width": rect.width(), "height": rect.height()}


def _fitted_rect(area, left, top, width, height):
    width = min(width, area.width())
    height = min(height, area.height())
    left = max(area.left(), min(left, area.right() + 1 - width))
    top = max(area.top(), min(top, area.bottom() + 1 - height))
    return QRect(left, top, width, height)


class WindowBounds(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.handle = None
        self.screen = None
        available = window.screen().availableSize()
        window.setMinimumSize(MINIMUM_WINDOW_SIZE)
        window.resize(QSize(1200, 800).boundedTo(available))

    def bind(self):
        handle = self.parent().windowHandle()
        if handle is self.handle:
            return
        if self.handle is not None and isValid(self.handle):
            self.handle.screenChanged.disconnect(self._screen_changed)
        self.handle = handle
        if handle:
            handle.screenChanged.connect(self._screen_changed)
            self._screen_changed(handle.screen())

    def _screen_changed(self, screen):
        if self.screen is not None and isValid(self.screen):
            self.screen.availableGeometryChanged.disconnect(self._fit)
        self.screen = screen
        if screen:
            screen.availableGeometryChanged.connect(self._fit)
            window = self.parent()
            if window.size().boundedTo(screen.availableSize()) != window.size():
                self._fit(screen.availableGeometry())

    def _fit(self, area):
        window = self.parent()
        if area.isEmpty() or window.isMinimized() or window.isMaximized() or window.isFullScreen():
            return
        rect = _fitted_rect(area, *window.geometry().getRect())
        if rect != window.geometry():
            window.setGeometry(rect)


def size_dialog(dialog, width, height):
    screen = dialog.parentWidget().screen() if dialog.parentWidget() else dialog.screen()
    dialog.resize(QSize(width, height).boundedTo(screen.availableSize() - QSize(32, 64)))


def capture_window(window) -> dict | None:
    if window.isMinimized():
        return None
    rect = window.normalGeometry() if window.isMaximized() else window.geometry()
    screen = window.screen() or QGuiApplication.primaryScreen()
    # Qt positions are device independent. Persist that coordinate system plus
    # the monitor name/DPR; Qt handles mixed-DPI conversion at restore time.
    return sanitize_window_state({
        "x": rect.x(), "y": rect.y(), "width": rect.width(), "height": rect.height(),
        "maximized": window.isMaximized(), "screen": screen.name() if screen else "",
        "dpr": screen.devicePixelRatio() if screen else 1.0,
    })


def restore_window(window, value) -> bool:
    state = sanitize_window_state(value)
    if state is None:
        return False
    screens = QGuiApplication.screens()
    displays = [
        {"name": screen.name(), "x": screen.availableGeometry().x(), "y": screen.availableGeometry().y(),
         "width": screen.availableGeometry().width(), "height": screen.availableGeometry().height()}
        for screen in screens
    ]
    state = clamp_to_displays(state, displays)
    window.setGeometry(QRect(state["x"], state["y"], state["width"], state["height"]))
    if state["maximized"]:
        window.setWindowState(window.windowState() | Qt.WindowState.WindowMaximized)
    return True
