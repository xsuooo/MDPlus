"""Native document workflows: versioned saves, recovery, external changes and settings.

Qt objects are touched only on the GUI thread. Native I/O is serialized on a
worker; closing has its own lifetime and never cancels an authorized save.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import copy
import json
from pathlib import Path
import threading
import time
import uuid

from PySide6.QtCore import QEventLoop, QObject, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication

from .images import ImageLibrary
from .paths import APPLICATION_CONFIG, path_key


CONFIG = json.loads(APPLICATION_CONFIG.read_text(encoding="utf-8"))


def await_operation(future: Future):
    """Wait for an explicit operation while Qt continues processing input/events."""
    if not future.done():
        loop = QEventLoop()
        future.add_done_callback(lambda _: loop.quit())
        if not future.done():
            loop.exec()
    return future.result()


class TaskQueue(QObject):
    delivered = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mdplus-io")
        # A tiny task can finish before add_done_callback returns. Always queue
        # delivery so callers can publish their in-flight identity first.
        self.delivered.connect(self._deliver, Qt.ConnectionType.QueuedConnection)
        self.pending = set()
        self.closed = False

    def submit(self, work, complete=None) -> Future:
        result = Future()
        if self.closed:
            result.set_exception(RuntimeError("文稿任务队列已关闭"))
            return result
        self.pending.add(result)
        worker = self.executor.submit(work)
        worker.add_done_callback(lambda task: self.delivered.emit((task, result, complete)))
        return result

    def _deliver(self, payload):
        worker, result, complete = payload
        try:
            value, error = (None, worker.exception()) if worker.exception() else (worker.result(), None)
            if complete:
                value = complete(value, error)
                error = None
            if error:
                result.set_exception(error)
            else:
                result.set_result(value)
        except Exception as error:
            result.set_exception(error)
        finally:
            self.pending.discard(result)

    def flush(self):
        while self.pending:
            for future in list(self.pending):
                try:
                    await_operation(future)
                except Exception:
                    # Each workflow owns its error UI/protection state.
                    pass

    def close(self):
        self.flush()
        self.closed = True
        self.executor.shutdown(wait=True, cancel_futures=False)


class SettingsStore:
    """Exact loaded revision plus one bounded merge retry for unchanged conflicts."""

    def __init__(self, backend):
        self.backend = backend
        self.values = {}
        self.revision = None
        self.ready = False
        self.lock = threading.RLock()

    def load(self) -> dict:
        with self.lock:
            result = self.backend.call("load_settings")
            self.values = copy.deepcopy(result["values"])
            self.revision = result["revision"]
            self.ready = True
            return copy.deepcopy(self.values)

    def get(self, key, default=None):
        with self.lock:
            return copy.deepcopy(self.values.get(key, default))

    def update(self, updates: dict) -> dict:
        with self.lock:
            if not self.ready:
                self.load()  # A failed load must not replace an unknown settings file.
            own = json.loads(json.dumps(updates, ensure_ascii=False))
            candidate = {**self.values, **own}
            try:
                receipt = self.backend.call("save_settings", values=candidate, expectedRevision=self.revision)
            except Exception as error:
                if getattr(error, "code", None) != "CONFLICT" or getattr(error, "write_state", None) != "unchanged":
                    raise
                disk = self.backend.call("load_settings")
                if disk["revision"] == self.revision:
                    raise
                candidate = {**disk["values"], **own}
                receipt = self.backend.call("save_settings", values=candidate, expectedRevision=disk["revision"])
            self.values = candidate
            self.revision = receipt["revision"]
            return copy.deepcopy(candidate)


@dataclass
class Runtime:
    page: object
    identity: str
    images: ImageLibrary
    disk_revision: str | None = None
    disk_mtime: int = 0
    epoch: int = 0
    content_version: int = 0
    preserve_local: bool = False
    auto_paused: bool = False
    recovery_state: str = "idle"
    recovery_generation: int = 0
    recovery_may_exist: bool = False
    detected_revision: object = field(default_factory=object)
    checking: bool = False
    saving: bool = False
    save_dialog_open: bool = False
    save_queue: deque = field(default_factory=deque)
    save_timer: QTimer | None = None
    recovery_timer: QTimer | None = None
    image_timer: QTimer | None = None
    last_poll: float = 0
    remote_urls: dict = field(default_factory=dict)


class DocumentController(QObject):
    state_changed = Signal(object)
    notice = Signal(str, str)
    external_changed = Signal(object, object)

    def __init__(self, backend, parent=None, choose_path=None, confirm=None):
        super().__init__(parent)
        self.backend = backend
        self.tasks = TaskQueue(self)
        self.remote_tasks = TaskQueue(self)
        self.remote_request = None
        self.runtimes: dict[int, Runtime] = {}
        self.choose_path = choose_path or (lambda page: None)
        self.confirm = confirm or (lambda title, text: False)
        self.settings = SettingsStore(backend)
        self.alive = True
        self.autosave_enabled = True
        self.external_timer = QTimer(self)
        self.external_timer.setInterval(CONFIG["timing"]["externalPollMs"])
        self.external_timer.timeout.connect(self.check_external)
        self.external_timer.start()
        self.active_page = lambda: None

    def runtime(self, page) -> Runtime:
        return self.runtimes[id(page)]

    def attach(self, page, snapshot=None, images=None, identity=None):
        identity = identity or uuid.uuid4().hex
        runtime = Runtime(page, identity, images or ImageLibrary(self.backend, identity))
        runtime.images.identity = identity
        if snapshot:
            runtime.disk_revision = snapshot["revision"]
            runtime.disk_mtime = snapshot.get("mtime") or 0
        for name, delay, callback in (
            ("save_timer", CONFIG["timing"]["autoSaveMs"], lambda: self.save(page, manual=False)),
            ("recovery_timer", CONFIG["timing"]["recoveryMs"], lambda: self.protect(page)),
            ("image_timer", CONFIG["timing"]["imagePreparationMs"], lambda: self.prepare_images(page)),
        ):
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(delay)
            timer.timeout.connect(callback)
            setattr(runtime, name, timer)
        self.runtimes[id(page)] = runtime
        page.changed.connect(lambda: self.changed(page))
        return runtime

    def current(self, runtime: Runtime, epoch=None):
        return self.alive and self.runtimes.get(id(runtime.page)) is runtime and (epoch is None or epoch == runtime.epoch)

    def needs_protection(self, page, *, content=None):
        runtime = self.runtime(page)
        content = page.markdown() if content is None else content
        return content != page.saved_source or runtime.preserve_local or (page.path is None and bool(content.strip()))

    def changed(self, page):
        runtime = self.runtimes.get(id(page))
        if not runtime:
            return
        runtime.content_version += 1
        self.cancel_remote(runtime)
        runtime.recovery_generation += 1
        runtime.image_timer.start()
        # Arm immediately, then compare exact Markdown at the debounce boundary.
        # Explicit close/save and manual recovery still take a live snapshot.
        runtime.recovery_state = "pending"
        runtime.recovery_timer.start()
        if page.path and not runtime.auto_paused and self.autosave_enabled:
            runtime.save_timer.start()
        self.state_changed.emit(page)

    def prepare_images(self, page):
        runtime = self.runtimes.get(id(page))
        if not runtime:
            return
        source, path = page.markdown(), str(page.resource_path)
        version, epoch = runtime.content_version, runtime.epoch
        available = frozenset(page.rich._known_image_resources)
        live_urls = None
        if "![" in source and not page.is_source and page.opening_body is None and hasattr(page.rich, "image_nodes"):
            live_urls = frozenset(node["url"] for node in page.rich.image_nodes())
        def work():
            if live_urls is not None:
                return runtime.images.display_resources(source, path, available=available, live_urls=live_urls)
            return runtime.images.display_resources(source, path, available=available)
        def done(value, error):
            if not self.current(runtime, epoch) or version != runtime.content_version:
                return
            if error:
                self.notice.emit("图片准备失败", str(error))
            elif hasattr(page, "install_image_resources"):
                resources, errors, remote = value
                page.install_image_resources(resources)
                self.preview_remote(page, remote)
                if errors:
                    self.notice.emit("部分图片待恢复", "\n".join(errors))
        return self.tasks.submit(work, done)

    def cancel_remote(self, runtime):
        runtime.remote_urls.clear()
        if self.remote_request and self.remote_request[0] is runtime:
            self.remote_request[2].set()

    def preview_remote(self, page, urls):
        runtime = self.runtime(page)
        runtime.remote_urls = dict.fromkeys(url for url in urls if url not in page.rich._known_image_resources)
        if self.remote_request and self.remote_request[0] is runtime and self.remote_request[1] not in runtime.remote_urls:
            self.remote_request[2].set()
        self._next_remote()

    def _next_remote(self):
        if self.remote_request or not self.alive:
            return
        runtime = next((item for item in self.runtimes.values() if item.remote_urls), None)
        if runtime is None:
            return
        url = next(iter(runtime.remote_urls))
        stop = threading.Event()
        self.remote_request = runtime, url, stop
        library = runtime.images
        def work():
            from .remote_images import resource
            from .media import decode_image_resources
            return decode_image_resources({url: resource(url, cancelled=stop)})
        def done(resources, error):
            self.remote_request = None
            if self.current(runtime) and runtime.images is library and not stop.is_set() and url in runtime.remote_urls:
                del runtime.remote_urls[url]
                if error:
                    self.notice.emit("部分图片待恢复", f"{url[:160]}：{error}")
                else:
                    try:
                        runtime.page.install_decoded_images(resources)
                    except Exception as failure:
                        self.notice.emit("图片准备失败", str(failure))
            self._next_remote()
        self.remote_tasks.submit(work, done)

    def protect(self, page):
        runtime = self.runtimes.get(id(page))
        if not runtime:
            return
        source = page.markdown()
        if not self.needs_protection(page, content=source):
            if runtime.recovery_may_exist:
                return self._clear_recovery(runtime)
            if runtime.recovery_state != "idle":
                runtime.recovery_state = "idle"
                self.state_changed.emit(page)
            return
        path = str(page.path) if page.path else None
        resource_path = str(page.resource_path)
        title, version, generation, epoch = page.title, runtime.content_version, runtime.recovery_generation, runtime.epoch
        # Undo can arrive after the worker starts writing but before it reports success.
        runtime.recovery_may_exist = True
        def current():
            return self.current(runtime, epoch) and runtime.recovery_generation == generation
        def work():
            if not current():
                return False
            return runtime.images.protect(source, path, title, current, resource_path=resource_path)
        def done(protected, error):
            if current() and runtime.content_version == version:
                runtime.recovery_state = "error" if error else ("protected" if protected else "pending")
                self.state_changed.emit(page)
                if error:
                    self.notice.emit("恢复副本未完成", str(error))
            return bool(protected and not error)
        return self.tasks.submit(work, done)

    def _clear_recovery(self, runtime):
        generation = runtime.recovery_generation
        runtime.recovery_may_exist = True
        def current():
            return self.current(runtime) and runtime.recovery_generation == generation
        def work():
            if not current():
                return False
            self.backend.call("delete_recovery_snapshot", id=runtime.identity)
            return True
        def done(cleared, error):
            if current():
                runtime.recovery_may_exist = not cleared
                runtime.recovery_state = "error" if error else "idle"
                self.state_changed.emit(runtime.page)
                if error:
                    self.notice.emit("旧恢复副本清理失败", str(error))
            return bool(cleared)
        return self.tasks.submit(work, done)

    def save(self, page, manual=True, save_as=False, target=None) -> Future:
        result = Future()
        runtime = self.runtimes.get(id(page))
        if not runtime:
            result.set_result(False)
            return result
        if manual and self.active_page() is page:
            QApplication.inputMethod().commit()
        runtime.save_timer.stop()
        runtime.save_queue.append((result, manual, save_as, target, runtime.epoch))
        self._next_save(runtime)
        return result

    def _ask_save(self, runtime, dialog, *args):
        runtime.save_dialog_open = True
        try:
            return dialog(*args)
        except Exception as error:
            self.notice.emit("无法确认保存目标", str(error))
            return None
        finally:
            runtime.save_dialog_open = False

    def _next_save(self, runtime):
        page = runtime.page
        while runtime.save_queue and not runtime.saving:
            result, manual, save_as, target, epoch = runtime.save_queue.popleft()
            if self.current(runtime, epoch) and (manual or (
                page.path and self.autosave_enabled and not runtime.auto_paused and self.needs_protection(page)
            )):
                break
            result.set_result(False)
        else:
            return
        runtime.saving = True
        self.state_changed.emit(page)
        if save_as or page.path is None:
            target = target or (self._ask_save(runtime, self.choose_path, page) if manual else None)
            if not target:
                self._finish_save(runtime, result, False)
                return
        else:
            target = str(page.path)
        collision = next((r.page for r in self.runtimes.values() if r is not runtime and r.page.path and path_key(r.page.path) == path_key(target)), None)
        if collision:
            self.notice.emit("保存未执行", f"「{collision.title}」已打开此目标文件，请选择其他路径。")
            self._finish_save(runtime, result, False)
            return
        self.tasks.submit(
            lambda: self.backend.call("document_revision", path=str(target)),
            lambda disk, error: self._prepare_save(runtime, result, manual, target, epoch, disk, error),
        )

    def _finish_save(self, runtime, result, success, error=None):
        runtime.saving = False
        if error and self.current(runtime):
            runtime.auto_paused = True
            runtime.preserve_local = True
            runtime.recovery_generation += 1
            self.protect(runtime.page)
            self.notice.emit("保存失败，编辑内容已保留", str(error))
        if self.current(runtime):
            self.state_changed.emit(runtime.page)
            if runtime.page.path and not runtime.auto_paused and self.autosave_enabled and runtime.page.is_dirty():
                runtime.save_timer.start()
        if not result.done():
            result.set_result(success)
        self._next_save(runtime)

    def _prepare_save(self, runtime, result, manual, target, epoch, disk, error):
        page = runtime.page
        if not self.current(runtime, epoch):
            self._finish_save(runtime, result, False)
            return
        if error:
            self._finish_save(runtime, result, False, error)
            return
        target = disk["path"]
        save_as = page.path is None or path_key(page.path) != path_key(target)
        changed = disk["revision"] != runtime.disk_revision or runtime.auto_paused
        conflict = disk["revision"] is not None if save_as else changed
        if conflict:
            if not save_as:
                runtime.auto_paused = True
                runtime.preserve_local = True
                runtime.recovery_generation += 1
                self.protect(page)
            if not manual:
                self.notice.emit("自动保存已暂停", f"「{page.title}」的磁盘版本发生变化，请保存确认或另存为。")
                self._finish_save(runtime, result, False)
                return
            if not self._ask_save(runtime, self.confirm, "确认保存目标版本", f"「{target}」已存在或已发生变化。\n是否用当前文稿替换这个磁盘版本？取消会保留编辑内容。"):
                self._finish_save(runtime, result, False)
                return
        if not self.current(runtime, epoch):
            self._finish_save(runtime, result, False)
            return
        collision = any(r is not runtime and r.page.path and path_key(r.page.path) == path_key(target) for r in self.runtimes.values())
        if collision:
            self.notice.emit("保存未执行", "目标已被另一个标签打开，请选择其他路径。")
            self._finish_save(runtime, result, False)
            return
        source, version = page.markdown(), runtime.content_version
        original_path = str(page.path) if page.path else None
        resource_path = str(page.resource_path)
        def work():
            migration = None
            write_state = "unchanged"
            cleanup_error = None
            try:
                if not self.current(runtime, epoch):
                    return None
                migration = runtime.images.migrate(source, resource_path, target)
                latest = self.backend.call("document_revision", path=target)
                if latest["revision"] != disk["revision"] or path_key(latest["path"]) != path_key(target):
                    raise ValueError("目标在确认或图片准备期间再次改变，本次保存已取消")
                if not self.current(runtime, epoch) or runtime.content_version != version:
                    return None
                write_state = "unknown"
                try:
                    receipt = self.backend.call("write_document", path=target, content=migration.markdown, expectedRevision=disk["revision"])
                    write_state = "committed"
                except Exception as cause:
                    write_state = getattr(cause, "write_state", "unknown")
                    raise
                return {"receipt": receipt, "migration": migration}
            finally:
                if migration:
                    try:
                        runtime.images.finish(migration, write_state)
                    except Exception as cleanup:
                        cleanup_error = str(cleanup)
                if cleanup_error:
                    # Cleanup may retain files, but cannot turn a verified document
                    # commit into a failed write or cause an unsafe automatic retry.
                    self.notice.emit("图片资产清理待重试", cleanup_error)
        def done(saved, failure):
            if not self.current(runtime, epoch):
                self._finish_save(runtime, result, False)
                return
            if failure:
                self._finish_save(runtime, result, False, failure)
                return
            if not saved:
                if manual:
                    self.notice.emit("本次保存未执行", "图片准备期间文稿已变化，编辑内容已保留，可重新保存。")
                self._finish_save(runtime, result, False)
                return
            receipt, migration = saved["receipt"], saved["migration"]
            content_changed = runtime.content_version != version
            if content_changed and save_as and original_path:
                runtime.auto_paused = True
                runtime.preserve_local = True
                self.notice.emit("副本已写入", "另存期间继续编辑，当前文稿仍保留原位置和新内容，请重新另存为。")
                self._finish_save(runtime, result, False)
                return
            runtime.images.adopt(migration, receipt["path"])
            runtime.disk_revision = receipt["revision"]
            runtime.disk_mtime = receipt["mtime"]
            runtime.detected_revision = receipt["revision"]
            runtime.auto_paused = False
            runtime.preserve_local = False
            page.adopt_saved_source(source, migration, Path(receipt["path"]))
            runtime.recovery_generation += 1
            runtime.recovery_timer.stop()
            if not self.needs_protection(page):
                self._clear_recovery(runtime)
            else:
                self.protect(page)
            self._finish_save(runtime, result, True)
        self.tasks.submit(work, done)

    @staticmethod
    def _completed_future(value):
        future = Future()
        future.set_result(value)
        return future

    def check_external(self, page=None):
        if page is None and QApplication.activeModalWidget() is not None:
            return
        for runtime in list(self.runtimes.values()):
            item = runtime.page
            if page is not None and item is not page:
                continue
            if not item.path or runtime.saving or runtime.checking:
                continue
            now = time.monotonic()
            if page is None and item is not self.active_page() and now - runtime.last_poll < 10:
                continue
            runtime.last_poll = now
            runtime.checking = True
            epoch, path = runtime.epoch, str(item.path)
            def done(disk, error, r=runtime, e=epoch, p=path):
                r.checking = False
                if not self.current(r, e) or str(r.page.path) != p or r.saving:
                    return
                if error:
                    if not r.auto_paused:
                        self.notice.emit("无法核验磁盘版本", str(error))
                    r.auto_paused = True
                    r.preserve_local = True
                    r.recovery_generation += 1
                    self.protect(r.page)
                elif disk["revision"] != r.disk_revision and disk["revision"] != r.detected_revision:
                    r.detected_revision = disk["revision"]
                    r.auto_paused = True
                    r.preserve_local = True
                    r.recovery_generation += 1
                    self.protect(r.page)
                    self.external_changed.emit(r.page, disk)
                else:
                    return
                self.state_changed.emit(r.page)
            self.tasks.submit(lambda p=path: self.backend.call("document_revision", path=p), done)

    def reload(self, page, offered_revision) -> Future:
        runtime = self.runtime(page)
        epoch, version, path = runtime.epoch, runtime.content_version, str(page.path)
        baseline = runtime.disk_revision
        def work():
            snapshot = self.backend.call("read_document", path=path)
            if snapshot["revision"] != offered_revision:
                raise ValueError("确认后磁盘文稿再次改变，请重新核对后重载")
            images = ImageLibrary(self.backend, runtime.identity)
            try:
                resources, image_errors, remote = images.display_resources(snapshot["content"], snapshot["path"], strict_local=True)
                latest = self.backend.call("document_revision", path=snapshot["path"])
                if latest["revision"] != offered_revision:
                    raise ValueError("图片准备期间磁盘文稿改变，本地内容仍保留")
                return snapshot, images, resources, image_errors, remote
            except Exception:
                images.close()
                raise
        def done(value, error):
            if not self.current(runtime, epoch) or str(page.path) != path or runtime.disk_revision != baseline:
                if value:
                    images = value[1]
                    self.tasks.submit(images.close)
                return False
            if error:
                runtime.preserve_local = runtime.auto_paused = True
                runtime.recovery_generation += 1
                self.protect(page)
                self.state_changed.emit(page)
                self.notice.emit("重载未执行", str(error))
                return False
            snapshot, images, resources, image_errors, remote = value
            if runtime.content_version != version:
                self.tasks.submit(images.close)
                return False
            previous_images = runtime.images
            self.cancel_remote(runtime)
            page.bind_images(images)
            page.replace_markdown(snapshot["content"], base_dir=Path(snapshot["path"]).parent, reset_history=True)
            page.saved_source = snapshot["content"]
            page.install_image_resources(resources)
            runtime.images = images
            self.preview_remote(page, remote)
            self.tasks.submit(previous_images.close)
            runtime.content_version += 1
            runtime.disk_revision = snapshot["revision"]
            runtime.disk_mtime = snapshot["mtime"]
            runtime.detected_revision = snapshot["revision"]
            runtime.preserve_local = runtime.auto_paused = False
            runtime.recovery_generation += 1
            runtime.save_timer.stop()
            runtime.image_timer.stop()
            runtime.recovery_timer.stop()
            self._clear_recovery(runtime)
            self.state_changed.emit(page)
            if image_errors:
                self.notice.emit("文稿已重载，部分远程图片待恢复", "\n".join(image_errors))
            return True
        return self.tasks.submit(work, done)

    def detach(self, page, discard_recovery=True):
        runtime = self.runtimes.pop(id(page), None)
        if not runtime:
            return
        runtime.epoch += 1
        self.cancel_remote(runtime)
        runtime.recovery_generation += 1
        for timer in (runtime.save_timer, runtime.recovery_timer, runtime.image_timer):
            timer.stop()
            timer.deleteLater()
        def work():
            try:
                if discard_recovery:
                    self.backend.call("delete_recovery_snapshot", id=runtime.identity)
            finally:
                runtime.images.close()
        self.tasks.submit(work, lambda _, error: self.notice.emit("辅助清理未完成", str(error)) if error else None)
        self._next_save(runtime)

    def close(self):
        if not self.alive:
            return
        self.external_timer.stop()
        for runtime in list(self.runtimes.values()):
            for timer in (runtime.save_timer, runtime.recovery_timer, runtime.image_timer):
                timer.stop()
        self.tasks.flush()
        self.alive = False
        if self.remote_request:
            self.remote_request[2].set()
        self.remote_tasks.close()
        self.tasks.close()
