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
from rag_service.asset_storage import AssetStorageUnavailable
from rag_service.config import Settings
from test_service import PNG, verification_reply, word_bytes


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

    def test_draft_uses_descriptions_and_only_verification_receives_image_pixels(self):
        reply = self.reply(text="图片对应资料 [1]。\n![image1.png](https://example.com/image1.png)")
        review = verification_reply(image_requested=True, matched_images=[1])
        with patch.object(httpx.AsyncClient, "post", side_effect=[reply, review]) as post:
            result = self.search(mode="answer")
        self.assertEqual(result["generation"]["status"], "completed")
        self.assertNotIn("example.com", result["answer"])
        self.assertEqual(result["verification"], {"status": "supported", "checked_images": 1, "matched_images": 1})
        self.assertEqual(result["citations"][0]["number"], 1)
        body = json.loads(post.call_args_list[0].kwargs["content"])
        self.assertIn("不得编造图片网址", body["messages"][0]["content"])
        content = body["messages"][1]["content"]
        self.assertEqual([part["type"] for part in content], ["text"])
        source = json.loads(content[0]["text"])["sources"][0]
        self.assertEqual(source["images"][0]["asset_id"], result["images"][0]["asset_id"])
        self.assertIn("冷却系统工程图", source["text"])
        self.assertIn("caption", source["images"][0])
        self.assertIn("冷却系统工程图", result["results"][0]["search_text"])
        self.assertEqual(result["images"][0]["caption"], "文档原图")
        verification_content = json.loads(post.call_args.kwargs["content"])["messages"][1]["content"]
        self.assertEqual([part["type"] for part in verification_content], ["text", "text", "image_url"])
        self.assertTrue(verification_content[2]["image_url"]["url"].startswith("data:image/png;base64,"))
        verified_source = json.loads(verification_content[0]["text"])["sources"][0]
        self.assertEqual(verified_source["text"], "")
        self.assertEqual(verified_source["images"][0]["image_number"], 1)
        self.assertNotIn("caption", verified_source["images"][0])

    def test_answer_omits_images_rejected_by_visual_verification(self):
        review = verification_reply(status="insufficient", image_requested=True)
        with patch.object(httpx.AsyncClient, "post", side_effect=[self.reply(), review]):
            result = self.search(mode="answer")
        self.assertEqual(result["verification"], {"status": "insufficient", "checked_images": 1, "matched_images": 0})
        self.assertEqual(result["images"], [])
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_REJECTED_BY_VERIFICATION")
        self.assertEqual(result["warnings"], [diagnostics["summary"]])
        self.assertTrue(result["results"][0]["elements"])

    def test_verification_cannot_accept_an_image_whose_pixels_were_not_sent(self):
        review = verification_reply(image_requested=True, matched_images=[1])
        with patch.object(self.service.store.files, "size", return_value=10 * 1024 * 1024), patch.object(httpx.AsyncClient, "post", side_effect=[self.reply(), review]), self.assertLogs("rag_service.model_gateway", level="WARNING"):
            result = self.search(mode="answer")
        self.assertEqual(result["generation"]["error"]["stage"], "verification")
        self.assertEqual(result["images"], [])
        self.assertTrue(result["results"])

    def test_verification_failure_with_image_filter_does_not_count_as_rejection(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=[self.reply(), self.reply(text="{invalid")]), \
                self.assertLogs("rag_service.model_gateway", level="WARNING"):
            result = self.search(mode="answer")
        self.assertEqual(result["generation"]["status"], "failed")
        self.assertEqual(result["images"], [])
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_DROPPED_AT_DISPLAY")
        self.assertEqual(diagnostics["pipeline"]["rejected_by_verification"], 0)
        self.assertEqual(diagnostics["pipeline"]["dropped_at_display"]["verification_unavailable"], 1)

    def test_images_are_deduplicated_and_must_belong_to_the_source_run(self):
        hit = self.search()["results"][0]
        images, dropped = self.service._source_images([hit, copy.deepcopy(hit)])
        self.assertEqual(len(images), 1)
        self.assertFalse(dropped)
        unrelated = copy.deepcopy(hit)
        unrelated["parse_run_id"] = "another-parse-run"
        original = copy.deepcopy(hit)
        original["elements"][0]["payload"]["asset_id"] = self.document["source_uri"].rsplit("/", 1)[-1]
        for invalid in (unrelated, original):
            images, dropped = self.service._source_images([invalid, copy.deepcopy(invalid)])
            self.assertEqual(images, [])
            self.assertEqual(dropped, {"asset_missing": 1})

    def test_missing_or_unsupported_images_are_not_advertised_as_displayable(self):
        result = self.search()
        image = result["images"][0]
        path = self.service.asset_path(self.service.store.asset(image["asset_id"]))
        with patch.object(self.service.store.files, "local_path", return_value=path.with_name("does-not-exist.png")):
            missing = self.search()
        self.assertEqual(missing["images"], [])
        self.assertEqual(missing["image_diagnostics"]["pipeline"]["dropped_at_display"]["asset_missing"], 1)
        with patch.object(self.service.store.files, "size", side_effect=AssetStorageUnavailable("storage unavailable")):
            unavailable = self.search()["image_diagnostics"]
        self.assertEqual(unavailable["primary_code"], "IMAGES_DROPPED_AT_DISPLAY")
        self.assertEqual(unavailable["pipeline"]["dropped_at_display"]["asset_unavailable"], 1)
        self.assertEqual(unavailable["pipeline"]["dropped_at_display"]["asset_missing"], 0)
        with self.service.store.connect() as db:
            db.execute("UPDATE assets SET content_type='image/x-emf' WHERE id=?", (image["asset_id"],))
        result = self.search()
        self.assertEqual(result["images"], [])
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_DROPPED_AT_DISPLAY")
        self.assertEqual(diagnostics["pipeline"]["dropped_at_display"]["unsupported_display_format"], 1)
        self.assertIn("格式暂不支持展示", diagnostics["summary"])

    def test_generation_failure_keeps_images_available(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=lambda *args, **kwargs: self.reply(503)), patch("rag_service.model_gateway.asyncio.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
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
