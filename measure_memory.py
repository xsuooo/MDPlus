"""Measure the native prototype's process tree using Windows counters.

This is a sampled probe, not an allocator or kernel trace. Very short-lived
children and peaks between samples can be missed. Private commit, total working
set (which includes shared pages), and private working set are reported separately.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any


BROWSER_EXECUTABLES = frozenset(
    {
        "msedgewebview2.exe",
        "msedge.exe",
        "chrome.exe",
        "chromium.exe",
        "firefox.exe",
        "qtwebengineprocess.exe",
        "electron.exe",
    }
)
METRIC_KEYS = (
    "private_commit_bytes",
    "working_set_including_shared_bytes",
    "private_working_set_bytes",
)
MINIMUM_DEMO_SPECIAL_NODES = 3
MINIMUM_DEMO_IMAGE_NODES = 1


@dataclass(frozen=True)
class ProcessEntry:
    pid: int
    parent_pid: int
    name: str


def descendants(
    entries: dict[int, ProcessEntry], live_members: set[int]
) -> set[int]:
    """Select only the supplied roots and their current transitive children."""
    selected = set(live_members)
    while True:
        children = {
            entry.pid
            for entry in entries.values()
            if entry.parent_pid in selected and entry.pid not in selected
        }
        if not children:
            return selected
        selected.update(children)


def total_metrics(
    processes: list[dict[str, Any]], *, complete: bool
) -> dict[str, int | None]:
    """Never convert an unavailable or partial measurement into a zero."""
    return {
        key: (
            sum(process[key] for process in processes)
            if complete and processes and all(process.get(key) is not None for process in processes)
            else None
        )
        for key in METRIC_KEYS
    }


def summarize_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {"sample_count": len(samples)}
    for key in METRIC_KEYS:
        values = [sample["totals"][key] for sample in samples if sample["totals"][key] is not None]
        result[key] = {
            "valid_sample_count": len(values),
            "observed_peak": max(values) if values else None,
            "median": statistics.median(values) if values else None,
            "last": values[-1] if values else None,
        }
    return result


def validate_ready_payload(payload: Any) -> None:
    """Accept only a successfully rendered, unchanged default mixed document."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid ready.json: the payload must be a JSON object.")
    if payload.get("source_unchanged") is not True:
        raise ValueError("Invalid ready.json: source_unchanged must be true.")
    errors = payload.get("render_errors")
    if not isinstance(errors, list):
        raise ValueError("Invalid ready.json: render_errors must be an empty list.")
    if errors:
        raise ValueError(f"The mixed document did not render successfully: {errors!r}")
    count = payload.get("special_nodes")
    # bool is an int subclass in Python, but is not a valid node count.
    if type(count) is not int or count < MINIMUM_DEMO_SPECIAL_NODES:
        raise ValueError(
            "Invalid ready.json: the default mixed document requires at least "
            f"{MINIMUM_DEMO_SPECIAL_NODES} special nodes; received {count!r}."
        )
    image_count = payload.get("image_nodes")
    if type(image_count) is not int or image_count < MINIMUM_DEMO_IMAGE_NODES:
        raise ValueError(
            "Invalid ready.json: the default mixed document requires at least "
            f"{MINIMUM_DEMO_IMAGE_NODES} image nodes; received {image_count!r}."
        )
    loaded_count = payload.get("loaded_image_nodes")
    if type(loaded_count) is not int or loaded_count != image_count:
        raise ValueError(
            "Invalid ready.json: loaded_image_nodes must equal image_nodes; "
            f"received {loaded_count!r} of {image_count!r}."
        )


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_BASE_MEMORY_FIELDS = [
    ("cb", wintypes.DWORD),
    ("PageFaultCount", wintypes.DWORD),
    ("PeakWorkingSetSize", ctypes.c_size_t),
    ("WorkingSetSize", ctypes.c_size_t),
    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
    ("QuotaPagedPoolUsage", ctypes.c_size_t),
    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
    ("PagefileUsage", ctypes.c_size_t),
    ("PeakPagefileUsage", ctypes.c_size_t),
    ("PrivateUsage", ctypes.c_size_t),
]


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = _BASE_MEMORY_FIELDS


class PROCESS_MEMORY_COUNTERS_EX2(ctypes.Structure):
    _fields_ = _BASE_MEMORY_FIELDS + [
        ("PrivateWorkingSetSize", ctypes.c_size_t),
        ("SharedCommitUsage", ctypes.c_uint64),
    ]


@dataclass
class ObservedProcess:
    entry: ProcessEntry
    handle: int
    created_filetime: int
    first_observed_s: float
    last_observed_s: float


class WindowsProcesses:
    """Hold identity-specific handles; never terminate a process by name."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError("This memory probe requires Windows.")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self.kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        self.kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self.kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        self.kernel.Process32FirstW.restype = wintypes.BOOL
        self.kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        self.kernel.Process32NextW.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        self.kernel.GetProcessTimes.restype = wintypes.BOOL
        self.kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.GetExitCodeProcess.restype = wintypes.BOOL
        self.kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.TerminateProcess.restype = wintypes.BOOL
        self.psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        self.psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        self.members: dict[int, ObservedProcess] = {}
        self.discovery_errors: list[dict[str, Any]] = []
        self.root_identity: tuple[int, int] | None = None

    def snapshot(self) -> dict[int, ProcessEntry]:
        snapshot = self.kernel.CreateToolhelp32Snapshot(0x00000002, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        entries: dict[int, ProcessEntry] = {}
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            found = self.kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            if not found:
                error = ctypes.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(error)
            while found:
                entries[entry.th32ProcessID] = ProcessEntry(
                    int(entry.th32ProcessID),
                    int(entry.th32ParentProcessID),
                    str(entry.szExeFile),
                )
                found = self.kernel.Process32NextW(snapshot, ctypes.byref(entry))
            return entries
        finally:
            self.kernel.CloseHandle(snapshot)

    def alive(self, process: ObservedProcess) -> bool:
        code = wintypes.DWORD()
        return bool(
            self.kernel.GetExitCodeProcess(process.handle, ctypes.byref(code))
            and code.value == 259  # STILL_ACTIVE
        )

    def _creation_time(self, handle: int) -> int:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not self.kernel.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)

    def attach(
        self,
        entry: ProcessEntry,
        elapsed_s: float,
        parent: ObservedProcess | None = None,
        expected_creation: int | None = None,
    ) -> bool:
        # QUERY_LIMITED_INFORMATION only. Termination access is acquired separately
        # and checked against creation time if cleanup becomes necessary.
        handle = self.kernel.OpenProcess(0x1000, False, entry.pid)
        if not handle:
            error = ctypes.get_last_error()
            if error not in (87, 1168):  # exited between enumeration and opening
                self.discovery_errors.append(
                    {"elapsed_s": elapsed_s, "pid": entry.pid, "name": entry.name, "winerror": error}
                )
            return False
        try:
            created = self._creation_time(handle)
            if expected_creation is not None and created != expected_creation:
                return False
            if parent is not None and created < parent.created_filetime:
                # A parent PID was reused. Do not adopt an unrelated process.
                return False
            self.members[entry.pid] = ObservedProcess(
                entry, handle, created, elapsed_s, elapsed_s
            )
            handle = None
            return True
        finally:
            if handle:
                self.kernel.CloseHandle(handle)

    def bind_root(self, launch: subprocess.Popen[bytes]) -> None:
        # Popen retains the Windows CreateProcess handle. Reading its creation
        # time avoids adopting a reused PID if the app fails immediately.
        self.root_identity = (launch.pid, self._creation_time(int(launch._handle)))

    def discover(self, root_pid: int, elapsed_s: float) -> None:
        entries = self.snapshot()
        if not self.members and root_pid in entries and self.root_identity is not None:
            expected_pid, expected_creation = self.root_identity
            if root_pid == expected_pid:
                self.attach(entries[root_pid], elapsed_s, expected_creation=expected_creation)
        live = {pid for pid, process in self.members.items() if self.alive(process)}
        selected = descendants(entries, live)
        pending = selected.difference(self.members)
        # Attach parents before children. Newly discovered descendants then become
        # legitimate roots even if their parent exits later.
        while pending:
            progressed = False
            for pid in sorted(pending):
                entry = entries[pid]
                parent = self.members.get(entry.parent_pid)
                if parent is None:
                    continue
                self.attach(entry, elapsed_s, parent)
                pending.remove(pid)
                progressed = True
            if not progressed:
                break

    def memory(self, process: ObservedProcess) -> dict[str, Any]:
        sentinel = ctypes.c_size_t(-1).value
        counters = PROCESS_MEMORY_COUNTERS_EX2()
        counters.cb = ctypes.sizeof(counters)
        counters.PrivateWorkingSetSize = sentinel
        counters.SharedCommitUsage = ctypes.c_uint64(-1).value
        extended = self.psapi.GetProcessMemoryInfo(
            process.handle, ctypes.byref(counters), ctypes.sizeof(counters)
        )
        if not extended:
            counters = PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(counters)
            if not self.psapi.GetProcessMemoryInfo(
                process.handle, ctypes.byref(counters), ctypes.sizeof(counters)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        private_working_set = (
            int(counters.PrivateWorkingSetSize)
            if extended
            and counters.PrivateWorkingSetSize != sentinel
            and counters.PrivateWorkingSetSize <= counters.WorkingSetSize
            else None
        )
        return {
            "pid": process.entry.pid,
            "parent_pid": process.entry.parent_pid,
            "name": process.entry.name,
            "created_filetime": process.created_filetime,
            "private_commit_bytes": int(counters.PrivateUsage),
            "working_set_including_shared_bytes": int(counters.WorkingSetSize),
            "private_working_set_bytes": private_working_set,
            "counter_api": "PROCESS_MEMORY_COUNTERS_EX2" if private_working_set is not None else "PROCESS_MEMORY_COUNTERS_EX",
        }

    def sample(self, elapsed_s: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        processes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for process in self.members.values():
            if not self.alive(process):
                continue
            process.last_observed_s = elapsed_s
            try:
                processes.append(self.memory(process))
            except OSError as error:
                if self.alive(process):
                    errors.append(
                        {"pid": process.entry.pid, "name": process.entry.name, "error": str(error)}
                    )
        return processes, errors

    def cleanup(self) -> list[dict[str, Any]]:
        results = []
        # Terminate only processes adopted from this child's tree and verified
        # again by creation time. No process-name kill or shared job is used.
        for process in reversed(list(self.members.values())):
            if not self.alive(process):
                continue
            handle = self.kernel.OpenProcess(0x1000 | 0x0001, False, process.entry.pid)
            if not handle:
                results.append(
                    {"pid": process.entry.pid, "terminated": False, "winerror": ctypes.get_last_error()}
                )
                continue
            try:
                if self._creation_time(handle) != process.created_filetime:
                    results.append({"pid": process.entry.pid, "terminated": False, "reason": "identity changed"})
                    continue
                terminated = bool(self.kernel.TerminateProcess(handle, 124))
                results.append(
                    {"pid": process.entry.pid, "terminated": terminated, "winerror": 0 if terminated else ctypes.get_last_error()}
                )
            finally:
                self.kernel.CloseHandle(handle)
        return results

    def close(self) -> None:
        for process in self.members.values():
            self.kernel.CloseHandle(process.handle)


def run_probe(args: argparse.Namespace) -> int:
    if os.name != "nt":
        raise RuntimeError("The prototype process-tree memory probe requires Windows.")
    output = args.output.resolve()
    # Fresh evidence prevents a stale ready.json from turning a failed launch
    # into an apparent successful run.
    output.mkdir(parents=True, exist_ok=False)
    app_output = output / "app"
    app_output.mkdir()
    prototype = Path(__file__).resolve().parent
    if args.executable:
        executable = args.executable.resolve()
        if not executable.is_file():
            raise FileNotFoundError(f"Missing application: {executable}")
        command = [str(executable)]
    else:
        interpreter = args.python.resolve()
        app = prototype / "app.py"
        if not interpreter.is_file() or not app.is_file():
            raise FileNotFoundError(f"Missing interpreter or app: {interpreter}; {app}")
        command = [str(interpreter), str(app)]
    command += [
        "--probe-dir",
        str(app_output),
        "--exit-after",
        str(args.duration),
    ]
    environment = os.environ.copy()
    if args.executable:
        for key in list(environment):
            if key.upper() in {"MDPLUS_NODE", "MDPLUS_NATIVE_CORE"} or key.upper().startswith("PYTHON"):
                environment.pop(key)
    environment["QT_QPA_PLATFORM"] = "offscreen" if args.offscreen else "windows"
    environment["MDPLUS_NATIVE_RUNTIME_DIR"] = str(output / "runtime")
    environment["PYTHONUNBUFFERED"] = "1"
    platform_plugin = environment["QT_QPA_PLATFORM"]
    reader = WindowsProcesses()
    started_at = datetime.now(timezone.utc).isoformat()
    samples: list[dict[str, Any]] = []
    ready_payload: Any = None
    ready_at: float | None = None
    failure: str | None = None
    cleanup_results: list[dict[str, Any]] = []
    launch: subprocess.Popen[bytes] | None = None
    start = time.perf_counter()
    try:
        with (output / "application.log").open("wb") as log:
            launch = subprocess.Popen(
                command,
                cwd=prototype,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            reader.bind_root(launch)
            deadline = start + args.duration + args.startup_timeout
            while True:
                now = time.perf_counter()
                elapsed = now - start
                discovery_count = len(reader.discovery_errors)
                reader.discover(launch.pid, elapsed)
                process_rows, errors = reader.sample(elapsed)
                errors.extend(reader.discovery_errors[discovery_count:])
                ready_path = app_output / "ready.json"
                if ready_at is None and ready_path.is_file():
                    try:
                        ready_text = ready_path.read_text(encoding="utf-8-sig")
                    except OSError:
                        # Retry transient read failures while the app publishes.
                        pass
                    else:
                        try:
                            ready_payload = json.loads(ready_text)
                        except ValueError as error:
                            raise ValueError(f"Malformed ready.json: {error}") from error
                        validate_ready_payload(ready_payload)
                        ready_at = elapsed
                if process_rows or errors:
                    samples.append(
                        {
                            "elapsed_s": round(elapsed, 4),
                            "phase": (
                                "startup"
                                if ready_at is None
                                else "settling"
                                if elapsed < ready_at + args.settle_seconds
                                else "post_ready"
                            ),
                            "processes": process_rows,
                            "errors": errors,
                            "totals": total_metrics(process_rows, complete=not errors),
                        }
                    )
                exit_code = launch.poll()
                living = [process for process in reader.members.values() if reader.alive(process)]
                if exit_code is not None and not living:
                    break
                if now >= deadline:
                    failure = "Timed out waiting for the application and its observed descendants to exit."
                    cleanup_results = reader.cleanup()
                    # The root Popen owns an identity-specific handle even if
                    # initial process discovery failed.
                    if launch.poll() is None:
                        launch.kill()
                    break
                if ready_at is None and elapsed >= args.startup_timeout:
                    failure = "The app did not publish ready.json before the startup timeout."
                    cleanup_results = reader.cleanup()
                    if launch.poll() is None:
                        launch.kill()
                    break
                time.sleep(max(0.01, args.interval - (time.perf_counter() - now)))
            try:
                launch.wait(timeout=5)
            except subprocess.TimeoutExpired:
                failure = failure or "The owned root process did not exit after cleanup."
    except (KeyboardInterrupt, Exception) as error:
        failure = f"{type(error).__name__}: {error}"
        cleanup_results = reader.cleanup()
        if launch is not None and launch.poll() is None:
            launch.kill()
            try:
                launch.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        observed = [
            {
                "pid": process.entry.pid,
                "parent_pid": process.entry.parent_pid,
                "name": process.entry.name,
                "created_filetime": process.created_filetime,
                "first_observed_s": round(process.first_observed_s, 4),
                "last_observed_s": round(process.last_observed_s, 4),
                "alive_at_end": reader.alive(process),
            }
            for process in reader.members.values()
        ]
        reader.close()
    browser_rows = [
        process for process in observed if process["name"].casefold() in BROWSER_EXECUTABLES
    ]
    browser_pids = {process["pid"] for process in browser_rows}
    for error in reader.discovery_errors:
        if error["name"].casefold() in BROWSER_EXECUTABLES and error["pid"] not in browser_pids:
            browser_rows.append({**error, "memory_unavailable": True})
            browser_pids.add(error["pid"])
    post_ready = [sample for sample in samples if sample["phase"] == "post_ready"]
    post_ready_summary = summarize_samples(post_ready)
    exit_code = launch.returncode if launch is not None else None
    if failure is None:
        if exit_code != 0:
            failure = f"Application exit code was {exit_code}."
        elif ready_at is None:
            failure = "Application exited without publishing ready.json."
        elif post_ready_summary["private_commit_bytes"]["valid_sample_count"] < 3:
            failure = "Fewer than three complete post-ready memory samples; no stable-state result."
        elif browser_rows:
            failure = "Browser runtime processes were observed in the application tree."
    evidence = {
        "schema_version": 1,
        "started_at_utc": started_at,
        "command": command,
        "application_kind": "standalone_package" if args.executable else "python_checkout",
        "platform": sys.platform,
        "python": sys.version,
        "qt_platform_plugin": platform_plugin,
        "measurement_mode": "offscreen" if platform_plugin in ("offscreen", "minimal") else "native_window",
        "requested_duration_s": args.duration,
        "sample_interval_s": args.interval,
        "settle_seconds_after_ready": args.settle_seconds,
        "elapsed_s": round(time.perf_counter() - start, 4),
        "ready_observed_at_s": round(ready_at, 4) if ready_at is not None else None,
        "app_ready": ready_payload,
        "application_exit_code": exit_code,
        "failure": failure,
        "observed_processes": observed,
        "browser_processes_observed": browser_rows,
        "discovery_errors": reader.discovery_errors,
        "cleanup": cleanup_results,
        "summary_all_samples": summarize_samples(samples),
        "summary_post_ready": post_ready_summary,
        "metric_definitions": {
            "private_commit_bytes": "PROCESS_MEMORY_COUNTERS_EX.PrivateUsage: private committed virtual memory, not resident RAM.",
            "working_set_including_shared_bytes": "Sum of current WorkingSetSize, including shared pages that may be counted in more than one process. Not exclusive physical memory.",
            "private_working_set_bytes": "Sum of PROCESS_MEMORY_COUNTERS_EX2.PrivateWorkingSetSize when available for every measured process; otherwise null.",
        },
        "limitations": [
            "Process-tree polling can miss children and memory peaks between samples; observed peaks are lower bounds.",
            "A render/ready signal and a settling interval do not prove that every workload or all background tasks have completed.",
            "The probe measures the indicated Qt/Rust candidate process tree; it does not establish full feature parity.",
            "No WebView2 baseline is launched or inferred by this script.",
            "No browser observed is an observation over sampled process names, not proof that no browser could ever be launched.",
        ],
        "references": [
            "https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex2",
            "https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-getprocessmemoryinfo",
            "https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/ns-tlhelp32-processentry32w",
        ],
        "samples": samples,
    }
    result = output / "memory.json"
    result.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"evidence": str(result), "failure": failure, "post_ready": evidence["summary_post_ready"]}, ensure_ascii=False, indent=2))
    return 1 if failure else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    project = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="A new evidence directory.")
    parser.add_argument("--python", type=Path, default=project / ".build/venv/Scripts/python.exe")
    parser.add_argument("--executable", type=Path, help="Measure the standalone MDPlus.exe instead of the checkout.")
    parser.add_argument("--duration", type=float, default=15.0, help="Application --exit-after duration.")
    parser.add_argument("--interval", type=float, default=0.25)
    parser.add_argument("--startup-timeout", type=float, default=60.0)
    parser.add_argument("--settle-seconds", type=float, default=1.0)
    parser.add_argument("--offscreen", action="store_true", help="Use Qt offscreen; result is labeled accordingly.")
    args = parser.parse_args(argv)
    if not 3 <= args.duration <= 300:
        parser.error("--duration must be between 3 and 300 seconds")
    if not 0.05 <= args.interval <= 5:
        parser.error("--interval must be between 0.05 and 5 seconds")
    if not 1 <= args.startup_timeout <= 300:
        parser.error("--startup-timeout must be between 1 and 300 seconds")
    if not 0 <= args.settle_seconds <= args.duration - 1:
        parser.error("--settle-seconds must leave at least one second of measurement")
    return args


if __name__ == "__main__":
    try:
        raise SystemExit(run_probe(parse_args()))
    except (OSError, RuntimeError) as error:
        print(f"Memory probe failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
