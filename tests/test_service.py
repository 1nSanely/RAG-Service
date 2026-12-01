import base64
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.service import RAGService


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")


def verification_reply(*, status="supported", answer=None, image_requested=False, matched_images=()):
    content = json.dumps({"status": status, "answer": answer, "image_requested": image_requested,
                          "matched_images": matched_images})
    return httpx.Response(200, request=httpx.Request("POST", "https://example.com/chat/completions"),
                          json={"choices": [{"message": {"content": content}}]})


def word_bytes(text="冷却水温保持在二十至二十五摄氏度。", image=False, merged=False):
    document = Document()
    document.add_heading("设备手册", 1)
    document.add_heading("冷却系统", 2)
    document.add_paragraph(text)
    table = document.add_table(rows=3, cols=2)
    for cells, values in zip(table.rows, [("参数", "数值"), ("功率", "2.5 kW"), ("型号", "LASER-900")]):
        for cell, value in zip(cells.cells, values):
            cell.text = value
    if merged:
        table.cell(1, 0).merge(table.cell(2, 0))
        table.cell(0, 0).merge(table.cell(0, 1))
    if image:
        shape = document.add_picture(BytesIO(PNG))
        shape._inline.docPr.set("descr", "冷却系统工程图")
    result = BytesIO()
    document.save(result)
    return result.getvalue()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.settings = Settings(data_dir=self.root / "data", chunk_size=80, chunk_overlap=10)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def upload(self, content=None, *, filename="manual.docx", **fields):
        response = self.client.post(
            "/v1/documents", files={"file": (filename, content or word_bytes())}, data=fields,
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def wait(self, task):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            response = self.client.get(task["status_url"])
            self.assertEqual(response.status_code, 200)
            status = response.json()
            if status["status"] in {"indexed", "failed"}:
                return status
            time.sleep(0.02)
        self.fail("任务未在测试时限内结束")

    def indexed(self, content=None, **fields):
        status = self.wait(self.upload(content, **fields))
        self.assertEqual(status["status"], "indexed", status)
        return status

    def search(self, query="冷却水温", **fields):
        response = self.client.post("/v1/search", json={"query": query, **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_ingestion_types_exports_and_source_links(self):
        original = word_bytes(image=True)
        status = self.indexed(original)
        self.assertTrue(status["is_active"])
        elements = self.client.get(f"/v1/documents/{status['document_id']}/elements").json()
        self.assertEqual({element["type"] for element in elements}, {"paragraph", "table", "image"})
        directory = self.client.get(f"/v1/documents/{status['document_id']}/directory").json()
        self.assertEqual(directory[-1]["title"], "冷却系统")
        self.assertTrue(all(element["locations"][0]["bbox"] is None for element in elements))
        self.assertEqual(self.client.get(status["source_uri"]).content, original)
        self.assertEqual(self.client.get(status["outputs"]["json"]).json(), elements)
        self.assertIn("<table>", self.client.get(status["outputs"]["markdown"]).text)
        image = next(element for element in elements if element["type"] == "image")
        self.assertEqual(self.client.get(image["payload"]["image_uri"]).content, PNG)
        hit = self.search()["results"][0]
        self.assertEqual(hit["document_id"], status["document_id"])
        self.assertTrue(hit["source_spans"])
        preview_path, anchor = hit["preview_uri"].split("#")
        self.assertIn(f'id="{anchor}"', self.client.get(preview_path).text)
        self.assertIn("冷却系统", hit["section_path"])
        self.assertIn("ParagraphElement", self.client.get("/openapi.json").json()["components"]["schemas"])

    def test_word_parses_body_bookmark_markers_and_embedded_images(self):
        document = Document(BytesIO(word_bytes(image=True)))
        paragraph = document.paragraphs[2]
        start = OxmlElement("w:bookmarkStart")
        start.set(qn("w:id"), "1")
        start.set(qn("w:name"), "CoolingRange")
        paragraph.runs[0]._r.addprevious(start)
        end = OxmlElement("w:bookmarkEnd")
        end.set(qn("w:id"), "1")
        paragraph._p.addnext(end)
        content = BytesIO()
        document.save(content)

        status = self.indexed(content.getvalue())
        elements = self.client.get(status["outputs"]["json"]).json()
        self.assertEqual({element["type"] for element in elements}, {"paragraph", "image", "table"})
        self.assertTrue(any(element["search_text"] == paragraph.text for element in elements))
        image = next(element for element in elements if element["type"] == "image")
        self.assertEqual(image["payload"]["alt_text"], "冷却系统工程图")
        self.assertEqual(self.client.get(image["payload"]["image_uri"]).content, PNG)

    def test_duplicate_and_concurrent_uploads_share_task(self):
        content = word_bytes()
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = list(pool.map(lambda _: self.upload(content), range(4)))
        self.assertEqual(len({task["task_id"] for task in tasks}), 1)
        first = self.wait(tasks[0])
        self.assertEqual(first["status"], "indexed")
        duplicate = self.upload(content)
        self.assertTrue(duplicate["deduplicated"])
        self.assertEqual(duplicate["document_version"], 1)

    def test_update_publishes_new_version_and_retains_old_source(self):
        original = word_bytes()
        first = self.indexed(original)
        second = self.indexed(word_bytes("最新规范的冷却水温为十摄氏度。"), document_id=first["document_id"])
        self.assertEqual(second["document_version"], 2)
        hits = self.search("冷却水温")["results"]
        self.assertTrue(hits)
        self.assertEqual({hit["document_version"] for hit in hits}, {2})
        self.assertEqual(self.client.get(first["source_uri"]).content, original)
        old_status = self.client.get(first["status_url"]).json()
        self.assertFalse(old_status["is_active"])

    def test_legacy_preview_uses_cited_version_and_asset_authentication(self):
        first = self.indexed(word_bytes("原版冷却水温"))
        hit = self.search()["results"][0]
        path, anchor = hit["preview_uri"].split("#")
        service = self.client.app.state.service
        legacy_file = service.asset_path(service.store.asset(path.split("/")[-1]))
        legacy_markup = "<!doctype html><title>old preview</title>"
        legacy_file.write_text(legacy_markup, encoding="utf-8")
        self.indexed(word_bytes("修订版冷却水温"), document_id=first["document_id"])
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(replace(self.settings, api_key="test-secret")))
        self.client.__enter__()
        self.assertEqual(self.client.get(path).status_code, 401)
        preview = self.client.get(path, headers={"X-API-Key": "test-secret"})
        self.assertEqual(preview.status_code, 200)
        self.assertIn("frame-ancestors 'none'", preview.headers["Content-Security-Policy"])
        self.assertIn('data-preview-version="2"', preview.text)
        self.assertIn(f'id="{anchor}"', preview.text)
        self.assertIn("原版冷却水温", preview.text)
        self.assertNotIn("修订版冷却水温", preview.text)
        self.assertEqual(legacy_file.read_text(encoding="utf-8"), legacy_markup)

    def test_kb_document_and_type_filters(self):
        self.assertEqual(self.client.post("/v1/knowledge-bases", json={"id": "factory", "name": "工厂资料"}).status_code, 201)
        first = self.indexed(knowledge_base_id="factory")
        self.assertEqual(self.search()["total"], 0)
        result = self.search("功率", knowledge_base_id="factory", filters={"types": ["table"], "document_ids": [first["document_id"]]})
        self.assertGreater(result["total"], 0)
        self.assertTrue(all(hit["elements"][0]["type"] == "table" for hit in result["results"]))
        self.assertEqual(self.search(knowledge_base_id="factory", filters={"document_ids": ["missing"]})["total"], 0)
        response = self.client.post("/v1/documents", files={"file": ("x.docx", word_bytes())}, data={"document_id": first["document_id"]})
        self.assertEqual(response.status_code, 404)

    def test_invalid_files_and_queries(self):
        for filename, content, expected in [("x.doc", b"old", 415), ("x.docx", b"fake", 422), ("x.docx", b"", 422)]:
            response = self.client.post("/v1/documents", files={"file": (filename, content)})
            self.assertEqual(response.status_code, expected)
        for query in ("", "   ", "!!!"):
            self.assertEqual(self.client.post("/v1/search", json={"query": query}).status_code, 422)
        self.assertEqual(self.client.get("/v1/assets/missing").status_code, 404)
        self.assertEqual(self.client.get("/v1/documents/missing").status_code, 404)

    def test_empty_document_task_reports_failure_and_can_retry(self):
        result = BytesIO()
        Document().save(result)
        with self.assertLogs("rag_service.service", level="ERROR"):
            first = self.wait(self.upload(result.getvalue()))
        self.assertEqual(first["status"], "failed")
        self.assertTrue(first["error"])
        with self.assertLogs("rag_service.service", level="ERROR"):
            retried = self.wait(self.upload(result.getvalue()))
        self.assertEqual(retried["task_id"], first["task_id"])

    def test_long_text_spans_and_merged_table(self):
        self.indexed(word_bytes("冷却系统说明。" * 100, merged=True))
        hits = self.search("冷却系统说明", top_k=50)["results"]
        self.assertGreater(len(hits), 2)
        for hit in hits:
            for span in hit["source_spans"]:
                if span["kind"] == "text":
                    markdown = hit["elements"][0]["payload"]["markdown"]
                    self.assertTrue(markdown[span["start_char"]:span["end_char"]])
                    self.assertLessEqual(span["end_char"], len(markdown))
        table = self.search("2.5", filters={"types": ["table"]})["results"][0]["elements"][0]
        self.assertTrue(any(cell["rowspan"] == 2 for cell in table["payload"]["cells"]))
        self.assertTrue(any(cell["colspan"] == 2 for cell in table["payload"]["cells"]))

    def test_restart_preserves_index_and_embedding_change_requires_reindex(self):
        content = word_bytes()
        status = self.indexed(content)
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        self.assertGreater(self.search()["total"], 0)
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(replace(self.settings, embedding_dimensions=2048)))
        self.client.__enter__()
        self.assertEqual(self.client.post("/v1/search", json={"query": "冷却"}).status_code, 409)
        reindexed = self.indexed(content, document_id=status["document_id"])
        self.assertEqual(reindexed["document_version"], 1)
        self.assertNotEqual(reindexed["parse_run_id"], status["parse_run_id"])
        self.assertGreater(self.search()["total"], 0)

    def test_processing_task_recovers_on_startup(self):
        separate = replace(self.settings, data_dir=self.root / "recovery")
        service = RAGService(separate)
        path = self.root / "pending.docx"
        path.write_bytes(word_bytes())
        task = service.submit(path, "pending.docx", "default", None)
        with service.store.claim_next() as run:
            self.assertIsNotNone(run)
        with TestClient(create_app(separate)) as client:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                status = client.get(task["status_url"]).json()
                if status["status"] in {"indexed", "failed"}:
                    break
                time.sleep(.02)
            self.assertEqual(status["status"], "indexed", status)

    def test_workers_skip_live_claims_and_reclaim_abandoned_runs(self):
        settings = replace(self.settings, data_dir=self.root / "claims", embedded_worker=False)
        first_worker, second_worker = RAGService(settings), RAGService(settings)
        for title in ("first run", "second run"):
            path = self.root / (title + ".docx")
            path.write_bytes(word_bytes(title))
            first_worker.submit(path, path.name, "default", None)
        with first_worker.store.claim_next() as first:
            with second_worker.store.claim_next() as second:
                self.assertNotEqual(first["id"], second["id"])
                self.assertIsNotNone(first["started_at"])
                second_worker.store.recover()
                self.assertEqual(first_worker.store.get_run(first["id"])["status"], "processing")
                with first_worker.store.claim_next() as idle:
                    self.assertIsNone(idle)
            with first_worker.store.claim_next() as recovered:
                self.assertEqual(second["id"], recovered["id"])
                self.assertGreater(recovered["started_at"], second["started_at"])

    def test_auth_and_upload_size_limit(self):
        settings = replace(self.settings, data_dir=self.root / "auth", api_key="test-secret", max_upload_mb=1)
        with TestClient(create_app(settings)) as client:
            self.assertEqual(client.post("/v1/search", json={"query": "冷却"}).status_code, 401)
            self.assertEqual(client.post("/v1/search", headers={"X-API-Key": "test-secret"}, json={"query": "冷却"}).status_code, 200)
            response = client.post("/v1/documents", headers={"X-API-Key": "test-secret"}, files={"file": ("huge.docx", b"x" * (1024 * 1024 + 1))})
            self.assertEqual(response.status_code, 413)

    def test_optional_generation_and_citations(self):
        self.assertEqual(self.client.post("/v1/search", json={"query": "冷却", "mode": "answer"}).status_code, 503)
        self.indexed()
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(replace(self.settings, chat_model="test-model", chat_api_key="test-key")))
        self.client.__enter__()
        response = httpx.Response(200, request=httpx.Request("POST", "https://example.com/chat/completions"),
                                  json={"choices": [{"message": {"content": "冷却水温为二十至二十五摄氏度。[1]"}}]})
        with patch.object(httpx.AsyncClient, "post", side_effect=[response, verification_reply()]) as post:
            result = self.search(mode="answer")
            self.assertEqual(result["citations"][0]["number"], 1)
            self.assertTrue(result["citations"][0]["source_spans"])
            self.assertEqual(result["verification"]["status"], "supported")
            sent = json.loads(post.call_args.kwargs["content"])["messages"][1]["content"]
            self.assertIn("sources", json.loads(sent[0]["text"]))

    def test_second_process_cannot_recover_active_worker(self):
        with self.assertRaisesRegex(RuntimeError, "数据目录"):
            with TestClient(create_app(self.settings)):
                pass

    def test_workbench_reference_and_local_assets(self):
        response = self.client.get("/docs")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="breadcrumb">文档入库与管理</span>', response.text)
        self.assertNotIn("文档工作台", response.text)
        self.assertNotIn('id="sidebar-documents"', response.text)
        self.assertNotIn('class="sidebar-bottom"', response.text)
        self.assertIn("使用指南", response.text)
        self.assertIn("/static/workbench.js", response.text)
        self.assertRegex(response.text, r'<input[^>]+id="document-file"[^>]+\bmultiple(?=[ >])')
        self.assertEqual(self.client.get("/").url.path, "/docs")
        reference = self.client.get("/api-docs")
        self.assertEqual(reference.status_code, 200)
        self.assertIn("/static/vendor/swagger-ui-bundle.js", reference.text)
        for path in ("workbench.js", "workbench.css", "api-reference.js", "vendor/swagger-ui-bundle.js", "vendor/swagger-ui.css"):
            self.assertEqual(self.client.get("/static/" + path).status_code, 200)
        schema = self.client.get("/openapi.json").json()
        self.assertEqual(schema["paths"]["/v1/documents"]["post"]["summary"], "上传并解析文档")
        self.assertNotIn("securitySchemes", schema["components"])
        health = self.client.get("/health").json()
        self.assertFalse(health["auth_required"])
        self.assertFalse(health["generation_enabled"])
        self.assertEqual(health["limits"]["upload_mb"], 20)

    def test_document_library_pagination_and_knowledge_base_scope(self):
        for kb in ("other", "empty"):
            self.assertEqual(self.client.post("/v1/knowledge-bases", json={"id": kb, "name": kb}).status_code, 201)
        first = self.indexed()
        second = self.indexed(word_bytes("不同版本的设备维护说明。"))
        self.indexed(knowledge_base_id="other")
        response = self.client.get("/v1/documents?limit=1")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["summary"]["indexed"], 2)
        self.assertEqual(len(data["items"]), 1)
        self.assertGreater(data["summary"]["chunks"], 0)
        other = self.client.get("/v1/documents?limit=1&offset=1").json()
        self.assertEqual({data["items"][0]["document_id"], other["items"][0]["document_id"]}, {first["document_id"], second["document_id"]})
        self.assertEqual(self.client.get("/v1/documents?knowledge_base_id=other").json()["total"], 1)
        empty = self.client.get("/v1/documents?knowledge_base_id=empty").json()
        self.assertEqual(empty["summary"], {"documents": 0, "indexed": 0, "processing": 0, "chunks": 0})

    def test_filename_filter_uses_latest_names_and_paginates_matches(self):
        self.assertEqual(self.client.post("/v1/knowledge-bases", json={"id": "other", "name": "其他库"}).status_code, 201)
        first = self.indexed(word_bytes("检查记录一"), filename="设备检查 ＣＡＦ２３.docx")
        second = self.indexed(word_bytes("检查记录二"), filename="CAF24_设备检查.docx")
        self.indexed(word_bytes("周报"), filename="行政周报.docx")
        self.indexed(filename="CAF25 设备检查.docx", knowledge_base_id="other")

        params = {"q": "caf2 检查", "limit": 1}
        page = self.client.get("/v1/documents", params=params).json()
        self.assertEqual(page["summary"]["documents"], 3)
        self.assertEqual(page["total"], 2)
        self.assertEqual([item["document_id"] for item in page["items"]], [second["document_id"]])
        following = self.client.get("/v1/documents", params={**params, "offset": 1}).json()
        self.assertEqual([item["document_id"] for item in following["items"]], [first["document_id"]])
        self.assertEqual(self.client.get("/v1/documents", params={"q": "检查 不匹配"}).json()["total"], 0)

        self.indexed(word_bytes("修订的检查记录"), filename="设备验收.docx", document_id=first["document_id"])
        self.assertEqual(self.client.get("/v1/documents", params=params).json()["total"], 1)
        renamed = self.client.get("/v1/documents", params={"q": "验收"}).json()
        self.assertEqual([item["document_id"] for item in renamed["items"]], [first["document_id"]])

    def test_document_library_reports_failed_update_and_published_version(self):
        first = self.indexed()
        result = BytesIO()
        Document().save(result)
        with self.assertLogs("rag_service.service", level="ERROR"):
            failed = self.wait(self.upload(result.getvalue(), document_id=first["document_id"]))
        self.assertEqual(failed["status"], "failed")
        data = self.client.get("/v1/documents").json()
        item = data["items"][0]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["document_version"], 2)
        self.assertEqual(item["active_version"], 1)
        self.assertEqual(item["active_task_id"], first["task_id"])
        self.assertEqual(data["summary"]["indexed"], 1)


if __name__ == "__main__":
    unittest.main()
