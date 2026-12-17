"""Persistent local bridge to the shared Rust core, without a webview host.

Each call has the production command name and camelCase arguments. The caller
should run I/O in a Qt worker; calls here serialize because image allocation and
stash identities belong to this one core process.
"""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from typing import Any


REPOSITORY_ROOT = (
    Path(sys._MEIPASS)
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
_configuration_path = REPOSITORY_ROOT / "config" / "application.json"
if not _configuration_path.is_file() and getattr(sys, "frozen", False):
    _configuration_path = Path(sys._MEIPASS) / "config" / "application.json"
_configuration = json.loads(_configuration_path.read_text(encoding="utf-8"))
MAX_MESSAGE_BYTES = 6 * _configuration["limits"]["htmlExportBytes"] + 16 * 1024 * 1024


class NativeBackendError(RuntimeError):
    """Retain the native failure receipt so callers never retry unknown writes."""

    def __init__(self, payload: dict[str, Any] | str):
        if isinstance(payload, str):
            payload = {"code": "BACKEND_FAILED", "message": payload, "writeState": "unknown"}
        self.payload = dict(payload)
        self.code = str(payload.get("code", "BACKEND_FAILED"))
        self.message = str(payload.get("message", self.code))
        self.write_state = str(payload.get("writeState", "unknown"))
        self.recovery_path = payload.get("recoveryPath")
        self.backup_path = payload.get("backupPath")
        self.actual_revision = payload.get("actualRevision")
        # CamelCase attributes keep the wire contract easy to consume as well.
        self.writeState = self.write_state
        self.recoveryPath = self.recovery_path
        self.backupPath = self.backup_path
        self.actualRevision = self.actual_revision
        super().__init__(self.message)


def find_executable() -> Path:
    configured = os.environ.get("MDPLUS_NATIVE_CORE")
    candidates = [Path(configured)] if configured else []
    suffix = ".exe" if os.name == "nt" else ""
    if getattr(sys, "frozen", False):
        candidates.extend([
            Path(sys.executable).parent / ("mdplus-native-core" + suffix),
            Path(sys._MEIPASS) / ("mdplus-native-core" + suffix),
        ])
    candidates.extend(
        REPOSITORY_ROOT / "native-core" / "target" / mode / ("mdplus-native-core" + suffix)
        for mode in ("release", "debug")
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise NativeBackendError(
        {
            "code": "BACKEND_MISSING",
            "message": "原生后端尚未构建，请执行 cargo build --manifest-path native-core/Cargo.toml --release --locked",
            "writeState": "unchanged",
        }
    )


class NativeBackend:
    def __init__(
        self,
        data_dir: Path,
        executable: Path | None = None,
        *,
        timeout: float = 60.0,
    ):
        if timeout <= 0:
            raise ValueError("native backend timeout must be positive")
        self.data_dir = Path(data_dir).absolute()
        self.executable = Path(executable).resolve() if executable else find_executable()
        self.timeout = timeout
        self._lock = threading.RLock()
        self._closed = False
        self._failed = False
        self._serial = 0
        self._requests: queue.Queue = queue.Queue()
        self._stderr: deque[bytes] = deque(maxlen=32)
        self._stderr_lock = threading.Lock()
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self._process = subprocess.Popen(
                [str(self.executable), "--data-dir", str(self.data_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
        except OSError as error:
            raise NativeBackendError(
                {"code": "BACKEND_START_FAILED", "message": str(error), "writeState": "unchanged"}
            ) from error
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True, name="MDPlus core diagnostics")
        self._worker = threading.Thread(target=self._serve, daemon=True, name="MDPlus core transport")
        self._stderr_thread.start()
        self._worker.start()

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def closed(self) -> bool:
        return self._closed

    def _read_stderr(self) -> None:
        try:
            while block := self._process.stderr.read(1024):
                with self._stderr_lock:
                    self._stderr.append(block)
        except (OSError, ValueError):
            pass

    def _serve(self) -> None:
        while True:
            request = self._requests.get()
            if request is None:
                try:
                    self._process.stdin.close()
                except (OSError, ValueError):
                    pass
                return
            frame, responses = request
            response = None
            try:
                self._process.stdin.write(frame)
                self._process.stdin.flush()
                response = self._process.stdout.readline(MAX_MESSAGE_BYTES + 1)
                if not response:
                    self._stderr_thread.join(timeout=0.2)
                    with self._stderr_lock:
                        details = b"".join(self._stderr).decode("utf-8", "replace").strip()
                    raise NativeBackendError("原生后端已退出" + (f"：{details}" if details else ""))
                if len(response) > MAX_MESSAGE_BYTES or not response.endswith(b"\n"):
                    raise NativeBackendError("原生后端响应超限或不完整")
                responses.put(json.loads(response))
            except Exception as error:
                responses.put(error)
            finally:
                # A blocked worker must not retain the last document, exported
                # HTML, or recovery attachment frame between operations.
                del frame, responses, response, request

    def call(self, command: str, **params: Any) -> Any:
        with self._lock:
            if self._closed or self._failed:
                raise NativeBackendError(
                    {
                        "code": "BACKEND_CLOSED",
                        "message": "原生后端已关闭；请保留文稿并重新启动应用",
                        "writeState": "unchanged",
                    }
                )
            self._serial += 1
            serial = self._serial
            try:
                frame = json.dumps(
                    {"id": serial, "command": command, "params": params},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8") + b"\n"
            except (TypeError, ValueError) as error:
                raise NativeBackendError(
                    {"code": "INVALID_REQUEST", "message": str(error), "writeState": "unchanged"}
                ) from error
            if len(frame) > MAX_MESSAGE_BYTES:
                raise NativeBackendError(
                    {"code": "TOO_LARGE", "message": "请求超过原生传输容量", "writeState": "unchanged"}
                )
            responses: queue.Queue = queue.Queue(maxsize=1)
            self._requests.put((frame, responses))
            try:
                response = responses.get(timeout=self.timeout)
            except queue.Empty:
                self._fail_transport()
                raise NativeBackendError(
                    {
                        "code": "BACKEND_TIMEOUT",
                        "message": "原生操作超时，写入结果尚未确认；本地文稿必须保留",
                        "writeState": "unknown",
                    }
                ) from None
            if isinstance(response, Exception):
                self._fail_transport()
                if isinstance(response, NativeBackendError):
                    raise response
                raise NativeBackendError(str(response)) from response
            if isinstance(response, dict) and response.get("id") is None and "error" in response:
                raise NativeBackendError(response["error"])
            if not isinstance(response, dict) or response.get("id") != serial:
                self._fail_transport()
                raise NativeBackendError("原生后端返回了不匹配的请求回执")
            if "error" in response:
                raise NativeBackendError(response["error"])
            if "result" not in response:
                self._fail_transport()
                raise NativeBackendError("原生后端缺少操作回执")
            return response["result"]

    invoke = call

    def _fail_transport(self) -> None:
        self._failed = True
        self._requests.put(None)
        self._terminate()

    def _terminate(self) -> None:
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=3)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._requests.put(None)
        try:
            self._process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._terminate()
        self._worker.join(timeout=1)
        self._stderr_thread.join(timeout=1)
        for stream in (self._process.stdin, self._process.stdout, self._process.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
