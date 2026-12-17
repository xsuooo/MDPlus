"""Cancellable source headings using the editor's Markdown grammar."""

from __future__ import annotations

from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
import re
import threading
import weakref

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot
from shiboken6 import isValid

from .semantic import parser


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mdplus-outline")


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise CancelledError()


def _inline_text(tokens):
    parts = []
    for token in tokens or ():
        if token.type in {"text", "text_special", "code_inline", "math_inline", "html_inline"}:
            parts.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append(" ")
        elif token.type == "image":
            parts.append(_inline_text(token.children) if token.children else token.content)
    return "".join(parts)


def parse_source_outline(source: str, cancelled: threading.Event | None = None) -> list[tuple[str, int, int]]:
    """Return labels, levels and UTF-16 line starts in the supplied editor text.

    Callers pass ``QPlainTextEdit.toPlainText()`` so positions use the displayed
    newline spelling, independently of preserved on-disk CRLF bytes.
    """
    _check_cancelled(cancelled)
    offsets = [0]
    previous, units = 0, 0
    for match in re.finditer(r"\r\n|\r|\n", source):
        _check_cancelled(cancelled)
        units += len(source[previous:match.end()].encode("utf-16-le", errors="surrogatepass")) // 2
        offsets.append(units)
        previous = match.end()

    markdown = parser()
    markdown.disable("inline")
    if cancelled is not None:
        def block_guard(_state, _start, _end, _silent):
            _check_cancelled(cancelled)
            return False

        def inline_guard(_state, _silent):
            _check_cancelled(cancelled)
            return False

        # Check between syntax rules without changing tokenization. A running
        # fence/text rule may finish before seeing cancellation.
        markdown.block.ruler.before("table", "outline_cancel", block_guard)
        markdown.inline.ruler.before("text", "outline_cancel", inline_guard)
    env = {}
    tokens = markdown.parse(source, env)
    _check_cancelled(cancelled)
    headings = []
    for index, token in enumerate(tokens):
        _check_cancelled(cancelled)
        if token.type != "heading_open" or not token.map:
            continue
        inline = tokens[index + 1] if index + 1 < len(tokens) else None
        if inline is None or inline.type != "inline":
            continue
        children = []
        markdown.inline.parse(inline.content, markdown, env, children)
        headings.append((_inline_text(children).strip(), int(token.tag[1:]), offsets[token.map[0]]))
    return headings


class _Lifetime:
    """Independent destruction callback: does not keep a QObject alive."""

    def __init__(self):
        self.closed = False
        self.future: Future | None = None
        self.cancelled: threading.Event | None = None

    def close(self, *_ignored):
        self.closed = True
        if self.cancelled is not None:
            self.cancelled.set()
        if self.future is not None:
            self.future.cancel()


class SourceOutline(QObject):
    updated = Signal()
    _completed = Signal(int, object, object)

    def __init__(self, parent=None, *, debounce_ms=120, parse=parse_source_outline, executor=None):
        super().__init__(parent)
        self._parse = parse
        self._executor = executor or _executor
        self._lifetime = _Lifetime()
        self._generation = 0
        self._running_generation = None
        self._requested = None
        self._pending = None
        self._on_ready = None
        self._headings = ()
        self.loading = False
        self.error: str | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(max(0, debounce_ms))
        self._timer.timeout.connect(self._start)
        self._completed.connect(self._receive, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(self._lifetime.close)

    @property
    def headings(self) -> list[tuple[str, int, int]]:
        return list(self._headings)

    def request(self, source: str):
        self._request(source, source)

    def request_editor(self, editor):
        reference = weakref.ref(editor)
        self._request((reference, editor.document().revision()), reference)

    @property
    def requested(self):
        return self._requested is not None

    def when_ready(self, callback):
        if self._lifetime.closed:
            return
        if self.loading:
            self._on_ready = callback
        elif self.error is None:
            callback()

    def _request(self, key, source):
        if self._lifetime.closed:
            return
        if key == self._requested and (self.loading or self.error is None):
            return
        self._generation += 1
        self._requested = key
        self._pending = (self._generation, source)
        self._on_ready = None
        if self._lifetime.cancelled is not None:
            self._lifetime.cancelled.set()
        if self._lifetime.future is not None:
            self._lifetime.future.cancel()
        notify = not self.loading
        self._headings = ()
        self.loading = True
        self.error = None
        self._timer.start()
        if notify:
            self.updated.emit()

    @Slot()
    def _start(self):
        if self._lifetime.closed or self._pending is None or self._lifetime.future is not None:
            return
        generation, source = self._pending
        self._pending = None
        if isinstance(source, weakref.ReferenceType):
            editor = source()
            if editor is None or not isValid(editor):
                self.cancel()
                return
            source = editor.toPlainText()
        self._running_generation = generation
        cancelled = threading.Event()
        self._lifetime.cancelled = cancelled
        owner, lifetime = weakref.ref(self), self._lifetime
        try:
            future = self._executor.submit(self._parse, source, cancelled)
        except Exception as failure:
            self._running_generation = None
            self._lifetime.cancelled = None
            self.loading = False
            self.error = str(failure)
            self._on_ready = None
            self.updated.emit()
            return
        self._lifetime.future = future

        def complete(completed):
            try:
                headings, error = completed.result(), None
            except CancelledError:
                headings, error = None, None
            except Exception as failure:
                headings, error = None, str(failure)
            receiver = owner()
            if lifetime.closed or receiver is None:
                return
            try:
                receiver._completed.emit(generation, headings, error)
            except RuntimeError:
                # The Qt parent can be destroyed between the lifetime check
                # and the queued emission; no worker owns widget references.
                pass

        future.add_done_callback(complete)

    @Slot(int, object, object)
    def _receive(self, generation, headings, error):
        if self._lifetime.closed:
            return
        if generation == self._running_generation:
            self._lifetime.future = None
            self._lifetime.cancelled = None
            self._running_generation = None
        if generation == self._generation:
            self._headings = tuple(headings or ())
            self.error = error
            self.loading = False
            callback, self._on_ready = self._on_ready, None
            self.updated.emit()
            if callback and error is None and not self._lifetime.closed and generation == self._generation:
                callback()
        if self._pending is not None and not self._timer.isActive():
            self._start()

    def cancel(self):
        if self._lifetime.closed:
            return
        changed = self.loading or bool(self._headings) or self.error is not None
        self._generation += 1
        self._requested = None
        self._pending = None
        self._on_ready = None
        self._timer.stop()
        if self._lifetime.cancelled is not None:
            self._lifetime.cancelled.set()
        if self._lifetime.future is not None:
            self._lifetime.future.cancel()
        self._headings = ()
        self.loading = False
        self.error = None
        if changed:
            self.updated.emit()

    def close(self):
        if self._lifetime.closed:
            return
        self._timer.stop()
        self._pending = None
        self._requested = None
        self._on_ready = None
        self._headings = ()
        self.loading = False
        self._lifetime.close()
