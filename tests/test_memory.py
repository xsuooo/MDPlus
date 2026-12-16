"""Checks that the probe does not hide unavailable counters or include peers."""

import importlib.util
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

_PATH = Path(__file__).resolve().parents[1] / "measure_memory.py"
_SPEC = importlib.util.spec_from_file_location("native_memory_probe", _PATH)
probe = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = probe
_SPEC.loader.exec_module(probe)


class ProcessTreeTests(unittest.TestCase):
    def test_selects_nested_children_but_not_unrelated_apps(self):
        entries = {
            1: probe.ProcessEntry(1, 0, "parent-shell.exe"),
            2: probe.ProcessEntry(2, 1, "python.exe"),
            3: probe.ProcessEntry(3, 2, "node.exe"),
            4: probe.ProcessEntry(4, 3, "helper.exe"),
            5: probe.ProcessEntry(5, 1, "msedgewebview2.exe"),
            6: probe.ProcessEntry(6, 0, "chrome.exe"),
        }
        self.assertEqual(probe.descendants(entries, {2}), {2, 3, 4})

    def test_already_observed_orphan_remains_a_measurement_root(self):
        entries = {
            3: probe.ProcessEntry(3, 2, "node.exe"),
            4: probe.ProcessEntry(4, 3, "helper.exe"),
        }
        self.assertEqual(probe.descendants(entries, {3}), {3, 4})

    def test_empty_live_set_does_not_adopt_new_processes(self):
        entries = {3: probe.ProcessEntry(3, 2, "node.exe")}
        self.assertEqual(probe.descendants(entries, set()), set())


class CounterTests(unittest.TestCase):
    def test_partial_private_working_set_is_not_reported_as_complete(self):
        rows = [
            {"private_commit_bytes": 100, "working_set_including_shared_bytes": 200, "private_working_set_bytes": 75},
            {"private_commit_bytes": 50, "working_set_including_shared_bytes": 80, "private_working_set_bytes": None},
        ]
        self.assertEqual(
            probe.total_metrics(rows, complete=True),
            {"private_commit_bytes": 150, "working_set_including_shared_bytes": 280, "private_working_set_bytes": None},
        )

    def test_unreadable_process_invalidates_aggregate_instead_of_lowering_it(self):
        rows = [{"private_commit_bytes": 100, "working_set_including_shared_bytes": 200, "private_working_set_bytes": 75}]
        self.assertEqual(probe.total_metrics(rows, complete=False), {key: None for key in probe.METRIC_KEYS})
        self.assertEqual(probe.total_metrics([], complete=True), {key: None for key in probe.METRIC_KEYS})

    def test_summary_counts_known_values_and_preserves_unknown(self):
        samples = [
            {"totals": {"private_commit_bytes": 100, "working_set_including_shared_bytes": 200, "private_working_set_bytes": None}},
            {"totals": {"private_commit_bytes": None, "working_set_including_shared_bytes": None, "private_working_set_bytes": None}},
            {"totals": {"private_commit_bytes": 120, "working_set_including_shared_bytes": 180, "private_working_set_bytes": None}},
        ]
        summary = probe.summarize_samples(samples)
        self.assertEqual(summary["private_commit_bytes"]["observed_peak"], 120)
        self.assertEqual(summary["private_commit_bytes"]["median"], 110)
        self.assertEqual(summary["private_commit_bytes"]["valid_sample_count"], 2)
        self.assertEqual(summary["private_working_set_bytes"]["observed_peak"], None)
        self.assertEqual(summary["private_working_set_bytes"]["valid_sample_count"], 0)


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.ready = {
            "source_unchanged": True,
            "render_errors": [],
            "special_nodes": 3,
            "image_nodes": 1,
            "loaded_image_nodes": 1,
        }

    def test_successful_mixed_document_is_accepted(self):
        probe.validate_ready_payload(self.ready)
        probe.validate_ready_payload({**self.ready, "special_nodes": 4})
        probe.validate_ready_payload({**self.ready, "image_nodes": 2, "loaded_image_nodes": 2})

    def test_modified_missing_or_non_boolean_source_status_is_rejected(self):
        for value in (False, None, 1, "true"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "source_unchanged"):
                probe.validate_ready_payload({**self.ready, "source_unchanged": value})
        del self.ready["source_unchanged"]
        with self.assertRaisesRegex(ValueError, "source_unchanged"):
            probe.validate_ready_payload(self.ready)

    def test_renderer_errors_and_malformed_error_lists_are_rejected(self):
        for value in (["Node executable unavailable"], None, "", {}, False):
            with self.subTest(value=value), self.assertRaises(ValueError):
                probe.validate_ready_payload({**self.ready, "render_errors": value})
        del self.ready["render_errors"]
        with self.assertRaisesRegex(ValueError, "render_errors"):
            probe.validate_ready_payload(self.ready)

    def test_incomplete_or_non_integer_node_counts_are_rejected(self):
        for value in (0, 1, 2, -1, None, True, 3.0, "3", []):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "special nodes"):
                probe.validate_ready_payload({**self.ready, "special_nodes": value})
        del self.ready["special_nodes"]
        with self.assertRaisesRegex(ValueError, "special nodes"):
            probe.validate_ready_payload(self.ready)

    def test_non_object_readiness_payloads_are_rejected(self):
        for value in (None, [], "ready", 1, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "JSON object"):
                probe.validate_ready_payload(value)

    def test_missing_images_and_non_integer_image_counts_are_rejected(self):
        for value in (0, -1, None, True, 1.0, "1", []):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "image nodes"):
                probe.validate_ready_payload({**self.ready, "image_nodes": value})
        del self.ready["image_nodes"]
        with self.assertRaisesRegex(ValueError, "image nodes"):
            probe.validate_ready_payload(self.ready)

    def test_missing_unloaded_and_falsified_loaded_image_counts_are_rejected(self):
        for value in (0, -1, 2, None, True, 1.0, "1", []):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "loaded_image_nodes"):
                probe.validate_ready_payload({**self.ready, "loaded_image_nodes": value})
        del self.ready["loaded_image_nodes"]
        with self.assertRaisesRegex(ValueError, "loaded_image_nodes"):
            probe.validate_ready_payload(self.ready)


@unittest.skipUnless(os.name == "nt", "run_probe requires Windows")
class ReadinessEvidenceTests(unittest.TestCase):
    def run_with_ready(self, ready_text, *, executable=False, offscreen=False):
        """Exercise the evidence/result path without launching a GUI process."""
        with tempfile.TemporaryDirectory(prefix="mdplus-memory-test-", dir=_PATH.parent) as directory:
            output = Path(directory) / "evidence"
            options = [
                "--output", str(output), "--executable" if executable else "--python",
                sys.executable, "--settle-seconds", "0",
            ]
            if offscreen:
                options.append("--offscreen")
            args = probe.parse_args(options)
            launch = Mock(pid=42, returncode=0)
            launch.poll.side_effect = [None, None, None, 0]
            reader = Mock(members={}, discovery_errors=[])
            reader.sample.return_value = (
                [{"private_commit_bytes": 100, "working_set_including_shared_bytes": 200,
                  "private_working_set_bytes": 75}],
                [],
            )
            reader.cleanup.return_value = []

            def publish_ready(command, **kwargs):
                self.launched_environment = kwargs["env"]
                ready_dir = Path(command[command.index("--probe-dir") + 1])
                (ready_dir / "ready.json").write_text(ready_text, encoding="utf-8")
                return launch

            with (
                patch.object(probe, "WindowsProcesses", return_value=reader),
                patch.object(probe.subprocess, "Popen", side_effect=publish_ready),
                patch.object(probe.time, "perf_counter", side_effect=itertools.count()),
                patch.object(probe.time, "sleep"),
                redirect_stdout(io.StringIO()),
            ):
                result = probe.run_probe(args)
            evidence = json.loads((output / "memory.json").read_text(encoding="utf-8"))
            return result, evidence

    def test_success_requires_valid_readiness_and_retains_complete_samples(self):
        result, evidence = self.run_with_ready(
            '{"source_unchanged": true, "render_errors": [], "special_nodes": 3, '
            '"image_nodes": 1, "loaded_image_nodes": 1}'
        )
        self.assertEqual(result, 0)
        self.assertIsNone(evidence["failure"])
        self.assertIsNotNone(evidence["ready_observed_at_s"])
        self.assertEqual(evidence["summary_post_ready"]["sample_count"], 4)

    def test_failed_or_incomplete_render_never_becomes_successful_evidence(self):
        for payload in (
            {"source_unchanged": True, "render_errors": ["Node executable unavailable"], "special_nodes": 3},
            {"source_unchanged": False, "render_errors": [], "special_nodes": 3},
            {"source_unchanged": True, "render_errors": [], "special_nodes": 2},
            {"source_unchanged": True, "render_errors": [], "special_nodes": 3,
             "image_nodes": 1, "loaded_image_nodes": 0},
            {"source_unchanged": True, "render_errors": [], "special_nodes": 3,
             "image_nodes": 1, "loaded_image_nodes": True},
            {"source_unchanged": True, "render_errors": [], "special_nodes": 3},
            {},
            [],
        ):
            with self.subTest(payload=payload):
                result, evidence = self.run_with_ready(json.dumps(payload))
                self.assertEqual(result, 1)
                self.assertIsNotNone(evidence["failure"])
                self.assertIsNone(evidence["ready_observed_at_s"])
                self.assertEqual(evidence["app_ready"], payload)
                self.assertEqual(evidence["summary_post_ready"]["sample_count"], 0)
                self.assertIsNone(evidence["summary_post_ready"]["private_commit_bytes"]["median"])

    def test_malformed_json_is_explicit_failure_without_ready_statistics(self):
        result, evidence = self.run_with_ready('{"source_unchanged":')
        self.assertEqual(result, 1)
        self.assertIn("Malformed ready.json", evidence["failure"])
        self.assertIsNone(evidence["ready_observed_at_s"])
        self.assertEqual(evidence["summary_post_ready"]["sample_count"], 0)

    def test_standalone_probe_uses_bundled_runtime_and_native_window(self):
        inherited = {
            "MDPLUS_NODE": "external-node.exe",
            "MDPLUS_NATIVE_CORE": "external-core.exe",
            "PYTHONPATH": "external-python-modules",
            "PYTHONHOME": "external-python-home",
            "PYTHONSTARTUP": "external-startup.py",
            "QT_QPA_PLATFORM": "offscreen",
            "MDPLUS_NATIVE_RUNTIME_DIR": "external-runtime",
        }
        with patch.dict(os.environ, inherited):
            result, evidence = self.run_with_ready(
                '{"source_unchanged": true, "render_errors": [], "special_nodes": 3, '
                '"image_nodes": 1, "loaded_image_nodes": 1}', executable=True,
            )
        self.assertEqual(result, 0)
        self.assertEqual(evidence["application_kind"], "standalone_package")
        self.assertEqual(evidence["measurement_mode"], "native_window")
        self.assertEqual(evidence["qt_platform_plugin"], "windows")
        for key in inherited:
            if key.startswith("PYTHON") or key in {"MDPLUS_NODE", "MDPLUS_NATIVE_CORE"}:
                self.assertNotIn(key, self.launched_environment)
        self.assertEqual(self.launched_environment["QT_QPA_PLATFORM"], "windows")
        self.assertEqual(
            Path(self.launched_environment["MDPLUS_NATIVE_RUNTIME_DIR"]),
            Path(evidence["command"][-3]).parent / "runtime",
        )

    def test_explicit_offscreen_probe_is_preserved_and_labeled(self):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}):
            result, evidence = self.run_with_ready(
                '{"source_unchanged": true, "render_errors": [], "special_nodes": 3, '
                '"image_nodes": 1, "loaded_image_nodes": 1}', executable=True, offscreen=True,
            )
        self.assertEqual(result, 0)
        self.assertEqual(evidence["measurement_mode"], "offscreen")
        self.assertEqual(evidence["qt_platform_plugin"], "offscreen")
        self.assertEqual(self.launched_environment["QT_QPA_PLATFORM"], "offscreen")


class FileStartupEvidenceTests(unittest.TestCase):
    def test_file_probe_runs_normal_startup_and_reports_every_document(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile"
            profile.mkdir()
            settings = {
                "native-preferences": {
                    "body_font": "wenkai", "code_font": "fira-wenkai",
                    "zoom": 130, "autosave": False, "session_restore": False,
                },
                "outline-open": False,
                "session-restore-enabled": False,
            }
            (profile / "mdplus-settings.json").write_text(json.dumps(settings), encoding="utf-8")
            documents = []
            for index in range(2):
                path = root / f"中文 文稿{index}.md"
                path.write_bytes(f"# 原文 {index}\n\n正常启动偏好与 `代码`。\n".encode("utf-8"))
                documents.append(path)
            before = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in documents}
            output = root / "probe"
            environment = dict(os.environ, QT_QPA_PLATFORM="offscreen", MDPLUS_NATIVE_RUNTIME_DIR=str(root / "runtime"))
            result = subprocess.run(
                [sys.executable, str(_PATH.parent / "app.py"), "--new-instance",
                 "--data-dir", str(profile), "--probe-dir", str(output),
                 "--exit-after", "0.1", *map(str, documents)],
                env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
            ready = json.loads((output / "ready.json").read_text(encoding="utf-8"))
            self.assertEqual(ready["startup_path"], "normal")
            self.assertTrue(ready["startup_complete"])
            self.assertFalse(ready["sidebar_visible"])
            self.assertEqual(ready["preferences"]["body_font"], "wenkai")
            self.assertEqual(ready["preferences"]["code_font"], "fira-wenkai")
            self.assertEqual(ready["preferences"]["zoom"], 130)
            self.assertFalse(ready["preferences"]["autosave"])
            self.assertEqual(ready["effective_fonts"]["body_families"][0], "LXGW WenKai")
            self.assertEqual(ready["effective_fonts"]["code_families"][0], "Fira Code")
            self.assertEqual(len(ready["pages"]), 2)
            for page in ready["pages"]:
                self.assertEqual(page["source_sha256"], before[Path(page["path"]).name])
                self.assertTrue(page["source_unchanged"])
                self.assertFalse(page["is_source"])
                self.assertEqual(page["render_errors"], [])
            self.assertEqual(before, {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in documents})


if __name__ == "__main__":
    unittest.main()
