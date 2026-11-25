import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.asset_storage import AssetStorageUnavailable
from rag_service.config import Settings
from rag_service.service import RAGService
from rag_service.vector_index import VectorIndexUnavailable
from test_service import word_bytes


class StorageBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)

    def test_overlapping_minio_transfers_deduplicate_at_commit(self):
        service = RAGService(Settings(data_dir=self.root / "data"))
        store = service.store
        paths = [self.root / "one.docx", self.root / "two.docx"]
        content = word_bytes("concurrent transfer")
        for path in paths:
            path.write_bytes(content)
        entered = threading.Barrier(3)
        release = threading.Event()
        objects = set()
        deleted = []

        def transfer(relative, _source, _content_type):
            objects.add(relative)
            entered.wait(10)
            if not release.wait(10):
                raise TimeoutError("test transfer was not released")

        def delete_prefix(prefix):
            deleted.append(prefix)
            objects.difference_update({key for key in objects if key.startswith(prefix + "/")})

        with (patch.object(store.files, "backend", "minio"), patch.object(store.files, "write", side_effect=transfer),
              patch.object(store.files, "delete_prefix", side_effect=delete_prefix), ThreadPoolExecutor(2) as pool):
            submissions = [pool.submit(service.submit, path, path.name, "default", None) for path in paths]
            try:
                entered.wait(10)
                store.recover()
                self.assertEqual(len(objects), 2)
                self.assertEqual(deleted, [])
            finally:
                release.set()
            results = [submission.result(10) for submission in submissions]
            self.assertEqual(results[0]["task_id"], results[1]["task_id"])
            self.assertEqual(sorted(item["deduplicated"] for item in results), [False, True])
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_originals").fetchone()[0], 0)
                self.assertEqual(objects, {db.execute("SELECT path FROM assets").fetchone()[0]})
                db.execute("UPDATE runs SET status='failed'")
            document_id = results[0]["document_id"]
            self.assertFalse(store.delete_document(document_id, "default", document_id)["cleanup_pending"])
            self.assertFalse(objects)

    def test_failed_minio_upload_leaves_only_a_recoverable_cleanup(self):
        service = RAGService(Settings(data_dir=self.root / "data"))
        store = service.store
        path = self.root / "source.docx"
        path.write_bytes(word_bytes("retryable upload"))
        with patch.object(store.files, "backend", "minio"), patch.object(store.files, "delete_prefix") as remove:
            remove.side_effect = AssetStorageUnavailable("offline")
            with (patch.object(store.files, "write", side_effect=AssetStorageUnavailable("offline")),
                  self.assertRaises(AssetStorageUnavailable), self.assertLogs("rag_service.storage", "ERROR")):
                service.submit(path, path.name, "default", None)
            with store.connect() as db:
                pending = db.execute("SELECT id FROM pending_originals").fetchone()[0]
                self.assertEqual(db.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 0)
            remove.side_effect = None
            store.recover()
            remove.assert_called_with(f"originals/{pending}")
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_originals").fetchone()[0], 0)

    def upload(self, client, text, **fields):
        response = client.post("/v1/documents", files={"file": ("manual.docx", word_bytes(text))}, data=fields)
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                return status
            time.sleep(0.02)
        self.fail("导入任务未完成")

    def test_failed_object_migration_keeps_local_asset_and_reference(self):
        app = create_app(Settings(data_dir=self.root))
        with TestClient(app) as client:
            status = self.upload(client, "migration document")
            self.assertEqual(status["status"], "indexed")
            original = client.get(status["source_uri"]).content
            store = app.state.service.store
            with (patch.object(store.files, "backend", "minio"), patch.object(store.files, "prepare"),
                  patch.object(store.files, "migrate", side_effect=OSError("checksum mismatch"))):
                report = store.migrate_local_assets()
            self.assertEqual(report["copied"], 0)
            source_id = status["source_uri"].rsplit("/", 1)[1]
            self.assertIn(source_id, {error["asset_id"] for error in report["errors"]})
            self.assertEqual(store.asset(source_id)["backend"], "local")
            self.assertEqual(client.get(status["source_uri"]).content, original)

    def test_milvus_failures_and_stale_hits_preserve_active_version(self):
        app = create_app(Settings(data_dir=self.root, vector_backend="milvus", milvus_url="http://milvus:19530"))
        store = app.state.service.store
        index = store.vectors

        def collection(_run_id, fingerprint, entries):
            return index.collection(fingerprint, len(entries[0][2]))

        with patch.object(index, "collections", return_value=set()), patch.object(index, "upsert", side_effect=collection):
            with TestClient(app) as client:
                first = self.upload(client, "overlap first")
                self.assertEqual(first["status"], "indexed")
                with patch.object(index, "upsert", side_effect=VectorIndexUnavailable("unavailable")), self.assertLogs("rag_service.service", "ERROR"):
                    failed = self.upload(client, "overlap second", document_id=first["document_id"])
                self.assertEqual(failed["status"], "failed")
                with patch.object(index, "search", side_effect=VectorIndexUnavailable("unavailable")):
                    result = client.post("/v1/search", json={"query": "overlap"}).json()
                self.assertEqual(result["retrieval_method"], "bm25")
                self.assertEqual(result["results"][0]["source_uri"], first["source_uri"])

                updated = self.upload(client, "overlap third", document_id=first["document_id"])
                self.assertEqual(updated["status"], "indexed")
                with store.connect() as db:
                    ids_by_run = dict(db.execute("""
                        SELECT parse_run_id,id FROM chunks WHERE json_extract(payload,'$.search_text') LIKE '%overlap%'
                    """))
                with patch.object(index, "search", return_value=[
                    (1.0, ids_by_run[first["parse_run_id"]]), (0.75, ids_by_run[updated["parse_run_id"]]),
                ]):
                    result = client.post("/v1/search", json={"query": "overlap", "retrieval_method": "vector"}).json()
                self.assertEqual([item["source_uri"] for item in result["results"]], [updated["source_uri"]])
