import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.storage import Store
from tests.test_service import word_bytes


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = Settings(data_dir=Path(self.temporary.name), require_login=True, api_key="qa-service-key")
        self.app = create_app(self.settings)
        self.alice = TestClient(self.app)
        self.alice.__enter__()
        self.addCleanup(self.alice.__exit__, None, None, None)
        self.bob = TestClient(self.app)
        self.addCleanup(self.bob.close)

    def register(self, client, username):
        response = client.post("/v1/auth/register", json={"username": username, "password": "sample-test-password"})
        self.assertEqual(response.status_code, 201, response.text)
        return response

    def indexed(self, client, kb, content, document_id=None):
        data = {"knowledge_base_id": kb}
        if document_id:
            data["document_id"] = document_id
        response = client.post("/v1/documents", files={"file": ("manual.docx", content)},
                               data=data)
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                break
            time.sleep(.02)
        self.assertEqual(status["status"], "indexed", status)
        return status

    def test_cookie_login_logout_and_account_switch_guard(self):
        self.assertEqual(self.alice.get("/v1/knowledge-bases").status_code, 401)
        self.assertEqual(self.alice.get("/v1/conversations").status_code, 401)
        blocked = self.alice.post("/v1/auth/register", headers={"Origin": "https://outside.test"},
                                  json={"username": "Alice", "password": "sample-test-password"})
        self.assertEqual(blocked.status_code, 403)
        signed_in = self.register(self.alice, "Alice")
        user = signed_in.json()
        token = self.alice.cookies["rag_session"]
        self.assertIn("HttpOnly", signed_in.headers["set-cookie"])
        self.assertIn("SameSite=lax", signed_in.headers["set-cookie"])
        self.assertEqual(self.alice.get("/v1/auth/me").json()["id"], user["id"])
        with self.app.state.service.store.connect() as db:
            self.assertNotEqual(db.execute("SELECT token_hash FROM user_sessions").fetchone()[0], token)
            self.assertNotIn("sample-test-password", db.execute("SELECT password_hash FROM users").fetchone()[0])
        duplicate = self.bob.post("/v1/auth/register", json={"username": "ＡＬＩＣＥ", "password": "sample-test-password"})
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(self.alice.post("/v1/auth/logout").status_code, 204)
        self.assertEqual(self.bob.get("/v1/auth/me", headers={"Cookie": f"rag_session={token}"}).status_code, 401)
        bad_login = self.alice.post("/v1/auth/login", json={"username": "Alice", "password": "wrong-password"})
        self.assertEqual(bad_login.status_code, 401)
        self.assertEqual(self.alice.post("/v1/auth/login", json={
            "username": "alice", "password": "sample-test-password",
        }).status_code, 200)
        self.assertNotEqual(self.alice.cookies["rag_session"], token)
        self.register(self.alice, "Bob")
        self.assertEqual(self.alice.get("/v1/knowledge-bases", headers={"X-Workspace-User": user["id"]}).status_code, 401)
        self.assertEqual(self.alice.get("/v1/auth/me").json()["username"], "Bob")

    def test_shared_knowledge_and_private_saved_searches(self):
        alice = self.register(self.alice, "Alice").json()
        self.register(self.bob, "Bob")
        alice_kb = self.alice.post("/v1/knowledge-bases", json={"name": "共享手册"}).json()
        bob_kb = self.bob.post("/v1/knowledge-bases", json={"name": "共享周报"}).json()
        kb = alice_kb["id"]
        self.assertIn(bob_kb["id"], {item["id"] for item in self.alice.get("/v1/knowledge-bases").json()["items"]})
        document = self.indexed(self.bob, kb, word_bytes())
        self.assertEqual(self.alice.get(document["source_uri"]).status_code, 200)

        listing = "/v1/conversations"
        path = listing + "/alice-record"
        query = {"query": "冷却水温", "knowledge_base_id": kb, "retrieval_method": "bm25", "rerank": False}
        created = self.alice.post(listing, json={"id": "alice-record", "title": "Alice 的私有检索", "knowledge_base_id": kb})
        self.assertEqual(created.status_code, 201)
        answer = self.alice.post(path + "/turns/first", json=query)
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertGreater(answer.json()["total"], 0)
        self.assertIn("no-store", answer.headers["cache-control"])
        self.assertEqual(self.bob.get(listing, params={"knowledge_base_id": kb}).json()["items"], [])
        self.assertEqual(self.bob.get(path).status_code, 404)
        self.assertEqual(self.bob.patch(path, json={"title": "篡改"}).status_code, 404)
        self.assertEqual(self.bob.delete(path).status_code, 404)
        self.assertEqual(self.bob.post(path + "/turns/bob", json=query).status_code, 404)
        self.assertEqual(self.bob.get(path, headers={"X-API-Key": "qa-service-key"}).status_code, 404)
        self.assertEqual(self.bob.post("/v1/search", json=query).status_code, 200)

        self.assertEqual(self.alice.patch(path, json={"title": "已重命名"}).json()["title"], "已重命名")
        self.assertEqual(self.alice.post("/v1/auth/logout").status_code, 204)
        fresh = TestClient(self.app)
        self.addCleanup(fresh.close)
        self.assertEqual(fresh.post("/v1/auth/login", json={
            "username": "alice", "password": "sample-test-password",
        }).json()["id"], alice["id"])
        stored = fresh.get(path).json()
        self.assertEqual(stored["title"], "已重命名")
        self.assertEqual(stored["turns"][0]["request"]["query"], query["query"])
        self.assertEqual(stored["turns"][0]["result"], answer.json())
        self.assertEqual(fresh.delete(path).status_code, 204)
        self.assertEqual(fresh.get(path).status_code, 404)
        self.assertEqual(fresh.get(document["source_uri"]).status_code, 200)

    def test_every_account_can_manage_shared_and_legacy_resources(self):
        legacy_kb = "legacy"
        with closing(TestClient(self.app, headers={"X-API-Key": "qa-service-key"})) as machine:
            self.assertEqual(machine.post("/v1/knowledge-bases", json={"id": legacy_kb, "name": "旧资料"}).status_code, 201)
            legacy_document = self.indexed(machine, legacy_kb, word_bytes("历史文档"))
        self.register(self.alice, "Alice")
        kb = self.alice.post("/v1/knowledge-bases", json={"name": "甲创建的知识库"}).json()["id"]
        document = self.indexed(self.alice, kb, word_bytes("初始版本"))
        document_id = document["document_id"]
        path = f"/v1/knowledge-bases/{kb}"
        document_path = f"/v1/documents/{document_id}"
        parameters = {"knowledge_base_id": kb, "confirm": document_id}
        self.assertEqual(self.bob.patch(path, json={"name": "未登录"}).status_code, 401)
        self.assertEqual(self.bob.delete(document_path, params=parameters).status_code, 401)

        self.register(self.bob, "Bob")
        self.assertTrue(self.bob.get("/v1/auth/me").json()["manage_all"])
        self.assertTrue(self.bob.get(path).json()["can_manage"])
        updated = self.bob.patch(path, json={"name": "乙更新的知识库"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(self.alice.get(path).json()["name"], "乙更新的知识库")
        rows = self.bob.get("/v1/documents", params={"knowledge_base_id": kb}).json()["items"]
        self.assertTrue(rows[0]["can_manage"])
        revision = self.indexed(self.bob, kb, word_bytes("乙更新的文档版本"), document_id)
        self.assertEqual(revision["document_id"], document_id)
        self.assertEqual(revision["document_version"], 2)
        self.assertEqual(self.alice.get(document_path).json()["document_version"], 2)
        self.assertEqual(self.bob.delete(document_path, params=parameters).status_code, 200)
        self.assertEqual(self.alice.get(document_path).status_code, 404)
        self.assertEqual(self.bob.delete(path, params={"confirm": kb}).status_code, 200)
        self.assertEqual(self.alice.get(path).status_code, 404)

        legacy_path = f"/v1/knowledge-bases/{legacy_kb}"
        self.assertEqual(self.bob.patch(legacy_path, json={"description": "整理历史资料"}).status_code, 200)
        legacy_id = legacy_document["document_id"]
        self.assertEqual(self.bob.delete(f"/v1/documents/{legacy_id}", params={
            "knowledge_base_id": legacy_kb, "confirm": legacy_id,
        }).status_code, 200)
        self.assertEqual(self.bob.delete(legacy_path, params={"confirm": legacy_kb}).status_code, 200)
        self.assertEqual(self.bob.patch("/v1/knowledge-bases/default", json={"description": "共同管理"}).status_code, 200)
        self.assertEqual(self.bob.delete("/v1/knowledge-bases/default", params={"confirm": "default"}).status_code, 409)

    def test_legacy_schema_retains_shared_records(self):
        old = self.settings.data_dir / "old"
        old.mkdir()
        with closing(sqlite3.connect(old / "rag.sqlite3")) as db:
            db.executescript("""
                CREATE TABLE knowledge_bases (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO knowledge_bases VALUES ('existing','Existing','','2026-01-01','2026-01-01');
                CREATE TABLE documents (
                    id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                    filename TEXT NOT NULL, active_run_id TEXT, created_at TEXT NOT NULL
                );
                INSERT INTO documents VALUES ('existing-doc','existing','manual.docx',NULL,'2026-01-01');
            """)
        store = Store(old)
        self.assertEqual(store.knowledge_base("existing")["document_count"], 1)
        with store.connect() as db:
            self.assertIsNone(db.execute("SELECT owner_id FROM documents WHERE id='existing-doc'").fetchone()[0])
