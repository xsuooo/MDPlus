from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mdplus_native.backend import NativeBackend, NativeBackendError


class NativeBackendTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.backend = NativeBackend(self.root / "profile")

    def tearDown(self):
        self.backend.close()
        self.temporary.cleanup()

    def test_real_native_core_declares_browser_free_contract(self):
        capabilities = self.backend.call("capabilities")
        self.assertFalse(capabilities["browserRuntime"])
        self.assertEqual(capabilities["protocolVersion"], 1)
        self.assertIn("write_recovery_snapshot", capabilities["commands"])
        self.assertEqual(capabilities["limits"]["textFileBytes"], 32 * 1024 * 1024)
        self.assertFalse((self.root / "profile").exists())

    def test_document_conflict_retains_copies_and_same_mtime_changes_are_visible(self):
        path = self.root / "中文.md"
        first = self.backend.call("write_document", path=str(path), content="original", expectedRevision=None)
        timestamp = path.stat().st_mtime_ns
        path.write_text("external", encoding="utf-8")
        os.utime(path, ns=(timestamp, timestamp))
        observed = self.backend.call("document_revision", path=str(path))
        self.assertNotEqual(first["revision"], observed["revision"])
        with self.assertRaises(NativeBackendError) as caught:
            self.backend.call("write_document", path=str(path), content="local", expectedRevision=first["revision"])
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.assertEqual(caught.exception.write_state, "unchanged")
        self.assertEqual(Path(caught.exception.recovery_path).read_text(encoding="utf-8"), "local")
        self.assertEqual(path.read_text(encoding="utf-8"), "external")
        snapshot = self.backend.call("read_document", path=str(path))
        self.assertEqual(snapshot["revision"], observed["revision"])

    def test_supported_encodings_use_production_decoder_and_invalid_bom_is_rejected(self):
        path = self.root / "encoding.md"
        for encoding in ("utf-8-sig", "utf-16", "gbk"):
            path.write_bytes("中文测试".encode(encoding))
            self.assertEqual(self.backend.call("read_document", path=str(path))["content"], "中文测试")
        bad = b"\xff\xfe\x00"
        path.write_bytes(bad)
        with self.assertRaises(NativeBackendError) as caught:
            self.backend.call("read_document", path=str(path))
        self.assertEqual(caught.exception.code, "INVALID_ENCODING")
        self.assertEqual(path.read_bytes(), bad)

    def test_stash_allocation_and_recovery_are_owned_and_roundtrip(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
        encoded = base64.b64encode(svg).decode("ascii")
        stash = self.backend.call("stash_image", filename="image.svg", dataBase64=encoded)
        self.assertEqual(self.backend.call("read_stashed_image", key=stash["key"])["dataBase64"], encoded)
        path = self.root / "document.md"
        allocated = self.backend.call("save_image_asset", docPath=str(path), filename="image.svg", dataBase64=encoded)
        self.assertIsNotNone(allocated["allocationId"])
        self.backend.call("commit_image_assets", allocationIds=[allocated["allocationId"]])
        markdown = f"![图]({allocated['relativePath']})"
        self.backend.call("write_document", path=str(path), content=markdown, expectedRevision=None)
        self.assertEqual(
            self.backend.call("read_image_file", docPath=str(path), relativePath=allocated["relativePath"])["dataBase64"],
            encoded,
        )
        self.backend.call(
            "cache_recovery_image",
            id="tab-1",
            key="image-1.svg",
            stashKey=stash["key"],
            retainedKeys=["image-1.svg"],
        )
        snapshot = {
            "id": "tab-1",
            "title": "未保存",
            "originalPath": str(path),
            "markdown": "![图](mdplus-image:image-1)",
            "images": [{"placeholder": "mdplus-image:image-1", "filename": "image.svg", "key": "image-1.svg"}],
        }
        self.backend.call("write_recovery_snapshot", snapshot=snapshot, retainedKeys=["image-1.svg"])
        self.backend.call("discard_stashed_images", keys=[stash["key"]])
        with self.assertRaises(NativeBackendError):
            self.backend.call("read_stashed_image", key=stash["key"])
        restored = self.backend.call("read_recovery_snapshot", id="tab-1")
        self.assertEqual(restored["snapshot"]["markdown"], snapshot["markdown"])
        self.assertEqual(restored["images"][0]["dataBase64"], encoded)
        self.assertEqual(self.backend.call("list_recovery_snapshots", activeIds=[])[0]["id"], "tab-1")
        self.assertEqual(self.backend.call("list_recovery_snapshots", activeIds=["tab-1"]), [])
        self.backend.call("delete_recovery_snapshot", id="tab-1")
        self.assertEqual(self.backend.call("list_recovery_snapshots", activeIds=[]), [])
        self.assertEqual(Path(allocated["path"]).read_bytes(), svg)

    def test_recovery_rejects_missing_attachments_and_preserves_previous_snapshot(self):
        first = {"id": "tab-1", "title": "before", "originalPath": None, "markdown": "kept", "images": []}
        self.backend.call("write_recovery_snapshot", snapshot=first)
        broken = dict(first, title="after", markdown="lost", images=[
            {"placeholder": "mdplus-image:missing", "filename": "missing.png", "key": "missing.png"}
        ])
        with self.assertRaises(NativeBackendError):
            self.backend.call("write_recovery_snapshot", snapshot=broken)
        self.assertEqual(self.backend.call("read_recovery_snapshot", id="tab-1")["snapshot"]["markdown"], "kept")

    def test_settings_use_versioned_fixed_path_and_failed_load_does_not_overwrite(self):
        empty = self.backend.call("load_settings")
        self.assertEqual(empty, {"values": {}, "revision": None})
        saved = self.backend.call("save_settings", values={"theme-mode": "dark"}, expectedRevision=None)
        with self.assertRaises(NativeBackendError) as caught:
            self.backend.call("save_settings", values={"theme-mode": "light"}, expectedRevision=None)
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.assertEqual(caught.exception.write_state, "unchanged")
        self.assertEqual(self.backend.call("load_settings")["revision"], saved["revision"])
        settings = self.root / "profile/mdplus-settings.json"
        settings.write_text("{broken", encoding="utf-8")
        with self.assertRaises(NativeBackendError):
            self.backend.call("load_settings")
        self.assertEqual(settings.read_text(encoding="utf-8"), "{broken")

    def test_serialized_concurrent_calls_keep_receipts_matched(self):
        paths = [self.root / f"note-{index}.md" for index in range(8)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(
                lambda path: self.backend.call("write_document", path=str(path), content=path.stem, expectedRevision=None),
                paths,
            ))
        for path, receipt in zip(paths, receipts):
            self.assertTrue(receipt["path"].endswith(path.name))
            self.assertEqual(path.read_text(encoding="utf-8"), path.stem)
        files = self.backend.call("list_workspace_files", root=str(self.root))
        self.assertEqual(len(files), 8)

    def test_maximum_document_survives_json_expansion_through_real_transport(self):
        maximum = self.backend.call("capabilities")["limits"]["textFileBytes"]
        content = "\x01" * maximum
        snapshot = {
            "id": "transport-limit",
            "title": "控制字符容量",
            "originalPath": None,
            "markdown": content,
            "images": [],
        }
        self.backend.call("write_recovery_snapshot", snapshot=snapshot)
        restored = self.backend.call("read_recovery_snapshot", id="transport-limit")["snapshot"]["markdown"]
        self.assertEqual(len(restored), maximum)
        self.assertEqual(
            hashlib.sha256(restored.encode("utf-8")).digest(),
            hashlib.sha256(content.encode("utf-8")).digest(),
        )
        with self.assertRaises(NativeBackendError):
            self.backend.call("write_recovery_snapshot", snapshot=dict(snapshot, markdown=content + "x"))
        retained = self.backend.call("read_recovery_snapshot", id="transport-limit")["snapshot"]["markdown"]
        self.assertEqual(len(retained), maximum)

    def test_backend_crash_is_not_reported_as_an_unchanged_success_or_replayed(self):
        self.backend.call("capabilities")
        self.backend._process.terminate()
        self.backend._process.wait(timeout=3)
        path = self.root / "must-not-appear.md"
        with self.assertRaises(NativeBackendError) as caught:
            self.backend.call("write_document", path=str(path), content="keep in memory", expectedRevision=None)
        self.assertEqual(caught.exception.write_state, "unknown")
        with self.assertRaises(NativeBackendError) as subsequent:
            self.backend.call("capabilities")
        self.assertEqual(subsequent.exception.code, "BACKEND_CLOSED")
        self.assertFalse(path.exists())

    def test_invalid_nan_request_preserves_live_backend_process(self):
        with self.assertRaises(NativeBackendError) as caught:
            self.backend.call("capabilities", bad=float("nan"))
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        # Shared Rust core process must stay healthy for subsequent operations.
        caps = self.backend.call("capabilities")
        self.assertIn("commands", caps)


if __name__ == "__main__":
    unittest.main()
