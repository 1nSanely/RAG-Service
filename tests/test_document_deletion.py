import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from test_service import word_bytes


class DocumentDeletionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.settings = Settings(data_dir=self.root / "data")
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def upload(self, content, **fields):
        response = self.client.post("/v1/documents", files={"file": ("manual.docx", content)}, data=fields)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def wait(self, task):
        for _ in range(300):
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                self.assertEqual(status["status"], "indexed", status)
                return status
            time.sleep(.02)
        self.fail("任务超时")

    def remove(self, document_id, kb="default", confirm=None):
        return self.client.delete(f"/v1/documents/{document_id}", params={"knowledge_base_id": kb, "confirm": confirm or document_id})

    def test_delete_all_versions_files_images_and_vectors_preserves_other_documents(self):
        original = word_bytes(image=True)
        first = self.wait(self.upload(original))
        second = self.wait(self.upload(word_bytes("新版冷却要求。", image=True), document_id=first["document_id"]))
        other = self.wait(self.upload(word_bytes("其他设备冷却要求。")))
        assets = []
        for status in (first, second):
            elements = self.client.get(status["outputs"]["json"]).json()
            assets.extend([status["source_uri"], *status["outputs"].values()])
            assets.extend(item["payload"]["image_uri"] for item in elements if item["type"] == "image")
        response = self.remove(first["document_id"])
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["deleted_versions"], 2)
        self.assertEqual(result["deleted_parse_runs"], 2)
        self.assertGreater(result["deleted_chunks"], 0)
        self.assertFalse(result["cleanup_pending"])
        for uri in assets:
            self.assertEqual(self.client.get(uri).status_code, 404, uri)
        self.assertEqual(self.client.get(first["status_url"]).status_code, 404)
        self.assertFalse((self.root / "data" / "originals" / first["document_id"]).exists())
        for status in (first, second):
            self.assertFalse((self.root / "data" / "derived" / status["parse_run_id"]).exists())
        metadata = self.client.get("/v1/knowledge-bases/default").json()
        self.assertEqual(metadata["document_count"], 1)
        self.assertEqual(metadata["indexed_count"], 1)
        self.assertEqual(self.client.get(other["source_uri"]).status_code, 200)
        search = self.client.post("/v1/search", json={"query": "冷却", "filters": {"document_ids": [first["document_id"]]}})
        self.assertEqual(search.json()["total"], 0)
        with self.client.app.state.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cleanup_jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM versions WHERE document_id=?", (first["document_id"],)).fetchone()[0], 0)
        # Identical content can be uploaded again with a fresh document ID.
        replacement = self.wait(self.upload(original))
        self.assertNotEqual(replacement["document_id"], first["document_id"])
        self.assertEqual(replacement["document_version"], 1)

    def test_confirmation_scope_authentication_and_missing_document(self):
        self.assertEqual(self.client.post("/v1/knowledge-bases", json={"id": "other", "name": "其他库"}).status_code, 201)
        status = self.wait(self.upload(word_bytes()))
        self.assertEqual(self.remove(status["document_id"], "other").status_code, 404)
        self.assertEqual(self.remove(status["document_id"], confirm="wrong").status_code, 422)
        self.assertEqual(self.client.delete(f"/v1/documents/{status['document_id']}").status_code, 422)
        self.assertEqual(self.client.get(status["source_uri"]).status_code, 200)
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(replace(self.settings, api_key="test-secret")))
        self.client.__enter__()
        parameters = {"knowledge_base_id": "default", "confirm": status["document_id"]}
        self.assertEqual(self.client.delete(f"/v1/documents/{status['document_id']}", params=parameters).status_code, 401)
        headers = {"X-API-Key": "test-secret"}
        self.assertEqual(self.client.delete(f"/v1/documents/{status['document_id']}", params=parameters, headers=headers).status_code, 200)
        self.assertEqual(self.client.delete(f"/v1/documents/{status['document_id']}", params=parameters, headers=headers).status_code, 404)

    def test_older_processing_run_is_protected_when_latest_update_has_failed(self):
        service = self.client.app.state.service
        original_process = service._process
        entered = threading.Event()
        release = threading.Event()
        def block(run):
            entered.set()
            release.wait(5)
            original_process(run)
        with patch.object(service, "_process", side_effect=block):
            first = self.upload(word_bytes())
            try:
                self.assertTrue(entered.wait(3))
                newer = self.upload(word_bytes("更新版。"), document_id=first["document_id"])
                self.assertEqual(self.remove(first["document_id"]).status_code, 409)
                service.store.fail(newer["parse_run_id"], "Controlled test failure")
                self.assertEqual(self.client.get(newer["status_url"]).json()["status"], "failed")
                self.assertEqual(self.remove(first["document_id"]).status_code, 409)
            finally:
                release.set()
            self.wait(first)
        self.assertEqual(self.remove(first["document_id"]).status_code, 200)

    def test_cleanup_failure_is_persisted_and_retried_on_restart(self):
        status = self.wait(self.upload(word_bytes(image=True)))
        with patch("rag_service.storage.shutil.rmtree", side_effect=PermissionError("File in use")):
            with self.assertLogs("rag_service.storage", level="ERROR"):
                response = self.remove(status["document_id"])
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["cleanup_pending"])
        self.assertEqual(self.client.get(status["source_uri"]).status_code, 404)
        self.assertEqual(self.client.get("/v1/knowledge-bases/default").json()["document_count"], 0)
        self.assertTrue((self.root / "data" / "originals" / status["document_id"]).exists())
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        self.assertFalse((self.root / "data" / "originals" / status["document_id"]).exists())
        self.assertFalse((self.root / "data" / "derived" / status["parse_run_id"]).exists())
        with self.client.app.state.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cleanup_jobs").fetchone()[0], 0)

    def test_unrelated_knowledge_base_and_same_content_are_preserved(self):
        self.client.post("/v1/knowledge-bases", json={"id": "other", "name": "其他库"})
        content = word_bytes(image=True)
        first = self.wait(self.upload(content))
        other = self.wait(self.upload(content, knowledge_base_id="other"))
        self.assertEqual(self.remove(first["document_id"]).status_code, 200)
        self.assertEqual(self.client.get(other["source_uri"]).content, content)
        self.assertEqual(self.client.get("/v1/knowledge-bases/other").json()["document_count"], 1)
        result = self.client.post("/v1/search", json={"query": "冷却", "knowledge_base_id": "other"})
        self.assertGreater(result.json()["total"], 0)
        self.assertTrue(all(hit["document_id"] == other["document_id"] for hit in result.json()["results"]))
