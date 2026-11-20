import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from test_service import PNG, word_bytes


class SourceImageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        settings = Settings(data_dir=Path(self.temporary.name), api_key="test-service-key", chat_model="test-model", chat_api_key="test-model-key")
        self.client = TestClient(create_app(settings), headers={"X-API-Key": "test-service-key"})
        self.client.__enter__()
        task = self.client.post("/v1/documents", files={"file": ("manual.docx", word_bytes(image=True))}).json()
        for _ in range(300):
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                self.assertEqual(status["status"], "indexed", status)
                self.document = status
                break
            time.sleep(.02)
        else:
            self.fail("任务超时")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    @property
    def service(self):
        return self.client.app.state.service

    def search(self, **fields):
        response = self.client.post("/v1/search", json={"query": "冷却系统工程图", "retrieval_method": "bm25", "filters": {"types": ["image"]}, **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def reply(status=200, text="参见原图 [1]。"):
        return httpx.Response(status, request=httpx.Request("POST", "https://example.com/v1/chat/completions"), json={"choices": [{"message": {"content": text}}]})

    def test_search_returns_registered_images_with_authentication_and_source_mapping(self):
        result = self.search()
        self.assertEqual(len(result["images"]), 1)
        image = result["images"][0]
        hit = result["results"][image["citation_number"] - 1]
        self.assertEqual(image["chunk_id"], hit["chunk_id"])
        self.assertEqual(image["element_id"], hit["elements"][0]["id"])
        self.assertEqual(image["image_uri"], "/v1/assets/" + image["asset_id"])
        self.assertEqual(image["parse_run_id"], self.document["parse_run_id"])
        self.assertEqual(image["source_filename"], "manual.docx")
        self.assertEqual(image["section_path"], hit["section_path"])
        self.assertEqual(self.client.get(image["image_uri"], headers={"X-API-Key": ""}).status_code, 401)
        response = self.client.get(image["image_uri"])
        self.assertEqual(response.content, PNG)
        self.assertEqual(response.headers["content-type"], "image/png")

    def test_answer_instructs_the_model_to_cite_real_images_and_removes_fabricated_urls(self):
        reply = self.reply(text="图片对应资料 [1]。\n![image1.png](https://example.com/image1.png)")
        with patch("rag_service.service.httpx.post", return_value=reply) as post:
            result = self.search(mode="answer")
        self.assertEqual(result["generation"]["status"], "completed")
        self.assertNotIn("example.com", result["answer"])
        self.assertIn("文档原图", result["answer"])
        self.assertEqual(result["citations"][0]["number"], 1)
        body = post.call_args.kwargs["json"]
        self.assertIn("不得编造图片网址", body["messages"][0]["content"])
        content = body["messages"][1]["content"]
        source = json.loads(content[0]["text"])["sources"][0]
        self.assertEqual(source["images"][0]["asset_id"], result["images"][0]["asset_id"])
        self.assertTrue(content[2]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_images_are_deduplicated_and_must_belong_to_the_source_run(self):
        hit = self.search()["results"][0]
        self.assertEqual(len(self.service._source_images([hit, copy.deepcopy(hit)])), 1)
        unrelated = copy.deepcopy(hit)
        unrelated["parse_run_id"] = "another-parse-run"
        self.assertEqual(self.service._source_images([unrelated]), [])
        original = copy.deepcopy(hit)
        original["elements"][0]["payload"]["asset_id"] = self.document["source_uri"].rsplit("/", 1)[-1]
        self.assertEqual(self.service._source_images([original]), [])

    def test_missing_or_unsupported_images_are_not_advertised_as_displayable(self):
        result = self.search()
        image = result["images"][0]
        path = self.service.asset_path(self.service.store.asset(image["asset_id"]))
        with patch.object(self.service, "asset_path", return_value=path.with_name("does-not-exist.png")):
            self.assertEqual(self.service._source_images(result["results"]), [])
        with self.service.store.connect() as db:
            db.execute("UPDATE assets SET content_type='image/x-emf' WHERE id=?", (image["asset_id"],))
        self.assertEqual(self.search()["images"], [])

    def test_generation_failure_keeps_images_available(self):
        with patch("rag_service.service.httpx.post", side_effect=lambda *args, **kwargs: self.reply(503)), patch("rag_service.model_gateway.time.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
            result = self.search(mode="answer")
        self.assertEqual(result["generation"]["status"], "failed")
        self.assertEqual(len(result["images"]), 1)
        self.assertEqual(self.client.get(result["images"][0]["image_uri"]).status_code, 200)

    def test_deleted_document_images_disappear_from_new_searches(self):
        image = self.search()["images"][0]
        response = self.client.delete(f"/v1/documents/{self.document['document_id']}", params={"knowledge_base_id": "default", "confirm": self.document["document_id"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(image["image_uri"]).status_code, 404)
        self.assertEqual(self.search()["images"], [])


if __name__ == "__main__":
    unittest.main()
