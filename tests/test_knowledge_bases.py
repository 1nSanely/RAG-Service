import json
import sqlite3
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from test_service import word_bytes


class KnowledgeBaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.settings = Settings(data_dir=self.root / "data")
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def create(self, kb="manuals", name="设备资料"):
        response = self.client.post("/v1/knowledge-bases", json={"id": kb, "name": name, "description": "维护与操作说明"})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def upload(self, kb, content=None, document_id=None):
        data = {"knowledge_base_id": kb}
        if document_id:
            data["document_id"] = document_id
        response = self.client.post("/v1/documents", files={"file": ("manual.docx", content or word_bytes(image=True))}, data=data)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def wait(self, task):
        for _ in range(300):
            result = self.client.get(task["status_url"]).json()
            if result["status"] in {"indexed", "failed"}:
                self.assertEqual(result["status"], "indexed", result)
                return result
            time.sleep(.02)
        self.fail("任务超时")

    def test_create_edit_list_validation_and_unknown_knowledge_base(self):
        self.assertEqual(self.client.get("/v1/knowledge-bases").json()["items"][0]["id"], "default")
        created = self.create()
        self.assertEqual(created["document_count"], 0)
        self.assertEqual(self.client.post("/v1/knowledge-bases", json={"id": "manuals", "name": "重复"}).status_code, 409)
        for payload in ({"name": "  "}, {"id": "../outside", "name": "无效"}):
            self.assertEqual(self.client.post("/v1/knowledge-bases", json=payload).status_code, 422)
        generated = self.client.post("/v1/knowledge-bases", json={"name": "自动标识"}).json()
        self.assertTrue(generated["id"].startswith("kb_"))
        edited = self.client.patch("/v1/knowledge-bases/manuals", json={"name": "工厂手册", "description": "新说明"})
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()["name"], "工厂手册")
        self.assertEqual(edited.json()["id"], "manuals")
        self.assertEqual(self.client.patch("/v1/knowledge-bases/manuals", json={}).status_code, 422)
        self.assertEqual(self.client.get("/v1/knowledge-bases/missing").status_code, 404)
        self.assertEqual(self.client.get("/v1/documents?knowledge_base_id=missing").status_code, 404)
        self.assertEqual(self.client.post("/v1/search", json={"query": "冷却", "knowledge_base_id": "missing"}).status_code, 404)
        self.assertEqual(self.client.post("/v1/documents", files={"file": ("manual.docx", word_bytes())}, data={"knowledge_base_id": "missing"}).status_code, 404)

    def test_legacy_migration_and_rename_survive_restart(self):
        self.create("legacy")
        status = self.wait(self.upload("legacy"))
        self.client.__exit__(None, None, None)
        # Simulate the previous schema, which only recorded the ID on documents.
        with closing(sqlite3.connect(self.root / "data" / "rag.sqlite3")) as db:
            db.execute("DROP TABLE knowledge_bases")
            db.commit()
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        migrated = self.client.get("/v1/knowledge-bases/legacy").json()
        self.assertEqual(migrated["document_count"], 1)
        self.assertEqual(migrated["indexed_count"], 1)
        self.assertGreater(migrated["chunk_count"], 0)
        self.assertEqual(self.client.get(status["source_uri"]).status_code, 200)
        self.client.patch("/v1/knowledge-bases/legacy", json={"name": "保留名称"})
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        self.assertEqual(self.client.get("/v1/knowledge-bases/legacy").json()["name"], "保留名称")

    def test_delete_all_versions_assets_vectors_and_keep_other_knowledge_base(self):
        self.create()
        self.create("other", "其他资料")
        first = self.wait(self.upload("manuals"))
        second = self.wait(self.upload("manuals", word_bytes("第二版本冷却要求。", image=True), first["document_id"]))
        other = self.wait(self.upload("other"))
        self.assertEqual(self.client.delete("/v1/knowledge-bases/manuals?confirm=wrong").status_code, 422)
        self.assertEqual(self.client.get(first["source_uri"]).status_code, 200)
        response = self.client.delete("/v1/knowledge-bases/manuals?confirm=manuals")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["cleanup_pending"])
        for status in (first, second):
            self.assertEqual(self.client.get(status["source_uri"]).status_code, 404)
            self.assertEqual(self.client.get(status["outputs"]["json"]).status_code, 404)
            self.assertFalse((self.root / "data" / "derived" / status["parse_run_id"]).exists())
        self.assertFalse((self.root / "data" / "originals" / first["document_id"]).exists())
        self.assertEqual(self.client.get("/v1/knowledge-bases/manuals").status_code, 404)
        self.assertEqual(self.client.get(other["source_uri"]).status_code, 200)
        self.assertGreater(self.client.post("/v1/search", json={"query": "冷却", "knowledge_base_id": "other"}).json()["total"], 0)
        store = self.client.app.state.service.store
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cleanup_jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM versions WHERE document_id=?", (first["document_id"],)).fetchone()[0], 0)

    def test_default_and_processing_tasks_are_protected(self):
        self.assertEqual(self.client.delete("/v1/knowledge-bases/default?confirm=default").status_code, 409)
        self.create()
        service = self.client.app.state.service
        started = threading.Event()
        release = threading.Event()
        original = service._process
        def block(run):
            started.set()
            release.wait(5)
            original(run)
        with patch.object(service, "_process", side_effect=block):
            task = self.upload("manuals")
            try:
                self.assertTrue(started.wait(3))
                self.assertGreater(self.client.get("/v1/knowledge-bases/manuals").json()["processing_count"], 0)
                self.assertEqual(self.client.delete("/v1/knowledge-bases/manuals?confirm=manuals").status_code, 409)
            finally:
                release.set()
            self.wait(task)
        self.assertEqual(self.client.delete("/v1/knowledge-bases/manuals?confirm=manuals").status_code, 200)

    def test_file_cleanup_failure_is_durable_and_retried(self):
        self.create()
        status = self.wait(self.upload("manuals"))
        with patch("rag_service.storage.shutil.rmtree", side_effect=PermissionError("File in use")):
            with self.assertLogs("rag_service.storage", level="ERROR"):
                result = self.client.delete("/v1/knowledge-bases/manuals?confirm=manuals")
        self.assertTrue(result.json()["cleanup_pending"])
        self.assertEqual(self.client.get(status["source_uri"]).status_code, 404)
        self.assertTrue((self.root / "data" / "originals" / status["document_id"]).exists())
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        self.assertFalse((self.root / "data" / "originals" / status["document_id"]).exists())
        self.assertEqual(self.client.get("/v1/knowledge-bases/manuals").status_code, 404)

    def test_managed_cleanup_rejects_unsafe_paths(self):
        store = self.client.app.state.service.store
        for path in ("originals", "../outside", "originals/../../outside", "derived/default", str(self.root)):
            with self.assertRaises(ValueError):
                store._managed_directory(path)
        marker = self.root / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        with self.assertLogs("rag_service.storage", level="ERROR"):
            self.assertFalse(store._cleanup_job({"id": "unsafe", "directories": json.dumps(["../outside"])}))
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

    def test_management_endpoints_require_service_authentication(self):
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(replace(self.settings, api_key="test-secret")))
        self.client.__enter__()
        for method, path, payload in (("GET", "/v1/knowledge-bases", None), ("POST", "/v1/knowledge-bases", {"name": "private"}), ("PATCH", "/v1/knowledge-bases/default", {"name": "private"}), ("DELETE", "/v1/knowledge-bases/default?confirm=default", None)):
            self.assertEqual(self.client.request(method, path, json=payload).status_code, 401)
        self.assertEqual(self.client.get("/v1/knowledge-bases", headers={"X-API-Key": "test-secret"}).status_code, 200)
