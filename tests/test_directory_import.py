import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.import_directory import import_directory
from test_service import word_bytes


class DirectoryImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.root = folder / "imports"
        self.root.mkdir()
        app = create_app(Settings(data_dir=folder / "data", max_upload_mb=1))
        self.service = app.state.service
        self.client = self.enterContext(TestClient(app))

    def scan(self):
        return import_directory(self.service, self.root, "default")

    def indexed(self, task):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                self.assertEqual(status["status"], "indexed", status)
                return status
            time.sleep(0.02)
        self.fail("导入任务未完成")

    def test_rescan_updates_the_path_and_publishes_reverted_bytes_as_a_new_version(self):
        original = word_bytes("versionalpha")
        updated = word_bytes("versionbeta")
        path = self.root / "a.docx"
        path.write_bytes(original)
        duplicate = self.root / "nested" / "a.docx"
        duplicate.parent.mkdir()
        duplicate.write_bytes(original)

        first, other = self.scan()["documents"]
        self.indexed(first)
        self.indexed(other)
        self.assertNotEqual(first["document_id"], other["document_id"])
        repeated = self.scan()["documents"]
        self.assertTrue(all(item["deduplicated"] for item in repeated))
        self.assertEqual([item["task_id"] for item in repeated], [first["task_id"], other["task_id"]])

        path.write_bytes(updated)
        second = self.indexed(self.scan()["documents"][0])
        self.assertEqual((second["document_id"], second["document_version"]), (first["document_id"], 2))
        self.assertEqual(self.client.get(second["source_uri"]).content, updated)

        path.write_bytes(original)
        third = self.indexed(self.scan()["documents"][0])
        self.assertEqual((third["document_id"], third["document_version"]), (first["document_id"], 3))
        result = self.client.post("/v1/search", json={
            "query": "versionalpha", "retrieval_method": "bm25", "filters": {"document_ids": [first["document_id"]]},
        }).json()["results"][0]
        self.assertEqual(result["source_uri"], third["source_uri"])

    def test_missing_sources_are_recorded_only_after_a_complete_scan(self):
        path = self.root / "original.docx"
        original = word_bytes()
        path.write_bytes(original)
        task = self.indexed(self.scan()["documents"][0])
        path.unlink()
        with (self.root / "large.docx").open("wb") as too_large:
            too_large.truncate(self.service.settings.max_upload_bytes + 1)

        def inaccessible(_directory, *, onerror):
            onerror(PermissionError("目录暂不可读"))
            return iter(())

        with patch("rag_service.import_directory.os.walk", side_effect=inaccessible):
            incomplete = self.scan()
        self.assertFalse(incomplete["scan_complete"])
        self.assertFalse(incomplete["missing"])
        with self.service.store.connect() as db:
            self.assertIsNone(db.execute("SELECT missing_at FROM directory_sources").fetchone()[0])

        complete = self.scan()
        self.assertEqual(complete["missing"][0]["document_id"], task["document_id"])
        self.assertEqual(complete["errors"], [{"relative_path": "large.docx", "error": "文件超过 1 MiB"}])
        self.assertEqual(self.client.get(task["source_uri"]).content, original)

        path.write_bytes(original)
        again = self.scan()
        self.assertFalse(again["missing"])
        self.assertEqual(again["documents"][0]["task_id"], task["task_id"])
