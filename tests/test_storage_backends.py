import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.asset_storage import AssetStorageUnavailable
from rag_service.config import Settings
from rag_service.service import RAGService
from rag_service.storage import Store
from rag_service.vector_index import MilvusIndex, VectorIndexUnavailable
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
                with patch.object(index, "asearch", side_effect=VectorIndexUnavailable("unavailable")):
                    result = client.post("/v1/search", json={"query": "overlap"}).json()
                self.assertEqual(result["retrieval_method"], "bm25")
                self.assertEqual(result["results"][0]["source_uri"], first["source_uri"])

                updated = self.upload(client, "overlap third", document_id=first["document_id"])
                self.assertEqual(updated["status"], "indexed")
                with store.connect() as db:
                    ids_by_run = dict(db.execute("""
                        SELECT parse_run_id,id FROM chunks WHERE json_extract(payload,'$.search_text') LIKE '%overlap%'
                    """))
                with patch.object(index, "asearch", return_value=[
                    (1.0, ids_by_run[first["parse_run_id"]]), (0.75, ids_by_run[updated["parse_run_id"]]),
                ]):
                    result = client.post("/v1/search", json={"query": "overlap", "retrieval_method": "vector"}).json()
                self.assertEqual([item["source_uri"] for item in result["results"]], [updated["source_uri"]])

    def test_hnsw_creation_and_search_parameters_and_flat_compatibility(self):
        settings = Settings(data_dir=self.root, vector_backend="milvus", milvus_url="http://milvus:19530")
        flat = MilvusIndex("rag_fixture", settings)
        hnsw = MilvusIndex("rag_fixture", replace(settings, milvus_index_type="HNSW", milvus_hnsw_m=24,
                                                  milvus_hnsw_ef=96))
        for index in (flat, hnsw):
            self.addCleanup(index.client.close)
        legacy = flat.collection("fixture", 2)
        target = hnsw.collection("fixture", 2)
        self.assertTrue(hnsw.matches_collection(legacy, "fixture", 2))
        self.assertTrue(flat.matches_collection(target, "fixture", 2))
        self.assertFalse(flat.matches_collection(target, "fixture", 3))
        self.assertNotEqual(legacy, target)

        with patch.object(hnsw, "collections", return_value=set()), patch.object(hnsw, "_post") as post:
            hnsw._ensure_collection(target, 2)
        params = post.call_args_list[0].args[1]["indexParams"][0]
        self.assertEqual(params["indexType"], "HNSW")
        self.assertEqual(params["params"], {"M": 24, "efConstruction": 200})

        body = next(hnsw._search_batches(target, ["run"], ["image"], [1., 0.], 40, {"run": ["pending"]}))
        self.assertEqual(body["consistencyLevel"], "Bounded")
        self.assertEqual(body["searchParams"]["params"], {"ef": 160})
        self.assertIn('element_type in ["image"]', body["filter"])
        self.assertIn('id not in ["pending"]', body["filter"])
        self.assertEqual(next(hnsw._search_batches(legacy, ["run"], [], [1., 0.], 40, None))["searchParams"]["params"], {})

    def test_rebuild_from_sqlite_preserves_busy_or_unconfirmed_runs_and_queries_both_collections(self):
        settings = Settings(data_dir=self.root, vector_backend="milvus", milvus_url="http://milvus:19530")
        app = create_app(settings)
        index = app.state.service.store.vectors
        fingerprint = app.state.service.embedder.fingerprint
        legacy = index.collection(fingerprint, settings.embedding_dimensions)
        with patch.object(index, "collections", return_value=set()), patch.object(index, "upsert", return_value=legacy):
            client = self.enterContext(TestClient(app))
            first = self.upload(client, "REBUILDALPHA shared keyword")
            second = self.upload(client, "REBUILDBETA shared keyword")
        migrated = Store(self.root, replace(settings, milvus_index_type="HNSW"))
        self.addCleanup(migrated.vectors.client.close)
        target = migrated.vectors.collection(fingerprint, settings.embedding_dimensions)
        run_ids = [first["parse_run_id"], second["parse_run_id"]]
        with migrated.connect() as db:
            sizes = dict(db.execute("SELECT parse_run_id,COUNT(*) FROM chunks GROUP BY parse_run_id"))
            hits = dict(db.execute("SELECT parse_run_id,id FROM chunks WHERE payload LIKE '%REBUILD%'"))

        def mapping():
            with migrated.connect() as db:
                return dict(db.execute("SELECT parse_run_id,collection FROM vector_sync"))

        with (patch.object(migrated.vectors, "collections", return_value={legacy, target}),
              patch.object(migrated.vectors, "upsert", return_value=target) as upsert,
              patch.object(migrated.vectors, "count_run", side_effect=lambda _index, run: sizes[run]) as visible):
            with migrated._run_processing_lock(run_ids[0]).held(), self.assertLogs("rag_service.storage", "WARNING"):
                self.assertEqual(migrated.sync_vectors()["busy_runs"], 1)
            self.assertEqual(mapping(), {run_ids[0]: legacy, run_ids[1]: target})
            self.assertEqual(upsert.call_args.args[:2], (run_ids[1], fingerprint))
            self.assertEqual(len(upsert.call_args.args[2]), sizes[run_ids[1]])
            with patch.object(index, "asearch", side_effect=lambda name, runs, *_args, **_kwargs: [(1., hits[runs[0]])]) as recall:
                response = client.post("/v1/search", json={"query": "shared keyword", "retrieval_method": "vector"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["total"], 2)
            self.assertEqual({call.args[0] for call in recall.await_args_list}, {legacy, target})
            with patch.object(index, "asearch", side_effect=AssertionError("Narrow document filters use exact scoring")):
                narrowed = client.post("/v1/search", json={"query": "shared keyword", "retrieval_method": "vector",
                                       "filters": {"document_ids": [second["document_id"]]}}).json()
            self.assertEqual(narrowed["retrieval"]["vector_strategy"], "sqlite_exact_filtered")
            self.assertEqual({hit["document_id"] for hit in narrowed["results"]}, {second["document_id"]})

            visible.side_effect = None
            visible.return_value = 0
            with self.assertRaises(VectorIndexUnavailable):
                migrated.sync_vectors()
            self.assertEqual(mapping()[run_ids[0]], legacy)
            visible.return_value = sizes[run_ids[0]]
            self.assertEqual(migrated.sync_vectors()["rebuilt_runs"], 1)
            self.assertEqual(set(mapping().values()), {target})
