import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from starlette.concurrency import run_in_threadpool

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.model_gateway import ModelServiceError
from rag_service.reranking import Reranker
from test_service import verification_reply, word_bytes


def reply(results=None, status=200, body=None):
    return httpx.Response(status, request=httpx.Request("POST", "https://example.com/v1/rerank"),
                          json=body if body is not None else {"results": results or []})


class RerankerClientTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(rerank_model="Qwen/Qwen3-Reranker-4B", rerank_api_key="test-key")

    def test_request_schema_response_indices_and_stable_score_sorting(self):
        response = reply([{"index": 2, "relevance_score": .01}, {"index": 1, "relevance_score": .9}, {"index": 0, "relevance_score": .9}])
        with patch("rag_service.reranking.httpx.post", return_value=response) as post:
            results = Reranker(self.settings).rank("功率", ["first", "second", "third"])
        self.assertEqual(results, [(0, .9), (1, .9), (2, .01)])
        self.assertTrue(post.call_args.args[0].endswith("/v1/rerank"))
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["documents"], ["first", "second", "third"])
        self.assertEqual(body["top_n"], 3)
        self.assertFalse(body["return_documents"])
        self.assertIn("instruction", body)
        self.assertLessEqual(post.call_args.kwargs["timeout"].read, 8)

    def test_bge_uses_the_compatible_text_schema_without_qwen_instruction(self):
        with patch("rag_service.reranking.httpx.post", return_value=reply([{"index": 0, "relevance_score": 0}])) as post:
            result = Reranker(replace(self.settings, rerank_model="BAAI/bge-reranker-v2-m3")).rank("query", ["document"])
        self.assertEqual(result, [(0, 0.)])
        self.assertNotIn("instruction", post.call_args.kwargs["json"])

    def test_empty_candidates_do_not_call_the_model(self):
        with patch("rag_service.reranking.httpx.post", side_effect=AssertionError("No candidates")):
            self.assertEqual(Reranker(self.settings).rank("query", []), [])

    def test_malformed_scores_and_indices_are_rejected_instead_of_becoming_zero(self):
        payloads = [{}, {"results": "invalid"}, {"results": []},
                    {"results": [{"index": 0, "relevance_score": .4}, {"index": 0, "relevance_score": .5}]}]
        for index in (-1, 2, True, 1.0, "1"):
            payloads.append({"results": [{"index": 0, "relevance_score": .1}, {"index": index, "relevance_score": .2}]})
        for score in (None, True, "0.9", float("nan"), float("inf"), float("-inf")):
            payloads.append({"results": [{"index": 0, "relevance_score": .1}, {"index": 1, "relevance_score": score}]})
        for payload in payloads:
            with self.subTest(payload=payload):
                response = reply()
                with patch.object(response, "json", return_value=payload), patch("rag_service.reranking.httpx.post", return_value=response), self.assertLogs("rag_service.model_gateway", level="WARNING"):
                    with self.assertRaises(ModelServiceError) as caught:
                        Reranker(self.settings).rank("query", ["a", "b"])
                self.assertEqual(caught.exception.stage, "rerank")
                self.assertEqual(caught.exception.code, "invalid_response")

    def test_transient_rerank_errors_use_the_shared_retry_policy(self):
        with patch("rag_service.reranking.httpx.post", side_effect=[reply(status=503), reply([{"index": 0, "relevance_score": .6}])]) as post, patch("rag_service.model_gateway.time.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
            self.assertEqual(Reranker(self.settings).rank("q", ["a"]), [(0, .6)])
        self.assertEqual(post.call_count, 2)

    def test_rerank_configuration_is_validated_and_loaded_from_environment(self):
        for fields in ({"rerank_model": "model"}, {"rerank_api_key": "key"}, {"rerank_candidate_k": 0}, {"rerank_candidate_k": 201}, {"rerank_timeout_seconds": 0}, {"rerank_timeout_seconds": 11}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                Settings(**fields)
        variables = {"RAG_RERANK_MODEL": "Qwen/Qwen3-Reranker-4B", "RAG_RERANK_API_KEY": "test-key", "RAG_RERANK_CANDIDATE_K": "20", "RAG_RERANK_TIMEOUT_SECONDS": "5"}
        with patch.dict(os.environ, variables, clear=True), patch("rag_service.config.load_dotenv"):
            settings = Settings.from_env()
        self.assertEqual(settings.rerank_candidate_k, 20)
        self.assertEqual(settings.rerank_timeout_seconds, 5)
        self.assertTrue(Reranker(settings).enabled)


class RerankServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.temporary.name), rerank_model="Qwen/Qwen3-Reranker-4B", rerank_api_key="test-key", rerank_candidate_k=3, chat_model="test-chat", chat_api_key="test-key")
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()
        self.content = word_bytes(image=True)
        self.document = self.upload(self.content)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def upload(self, content, **fields):
        response = self.client.post("/v1/documents", files={"file": ("manual.docx", content)}, data=fields)
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()
        for _ in range(300):
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                self.assertEqual(status["status"], "indexed", status)
                return status
            time.sleep(.02)
        self.fail("任务超时")

    def search(self, **fields):
        response = self.client.post("/v1/search", json={"query": "冷却系统", "retrieval_method": "bm25", **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def reversed_response(url, **kwargs):
        size = len(kwargs["json"]["documents"])
        return reply([{"index": index, "relevance_score": index / max(size, 1)} for index in range(size)])

    def test_rerank_happens_before_top_k_and_keeps_recall_provenance(self):
        baseline = self.search(rerank=False, top_k=20)
        self.assertGreater(len(baseline["results"]), 3)
        with patch.object(httpx.AsyncClient, "post", side_effect=self.reversed_response) as post, patch.object(self.client.app.state.service.embedder, "aembed", side_effect=AssertionError("BM25 does not embed")):
            result = self.search(top_k=1)
        self.assertEqual(len(post.call_args.kwargs["json"]["documents"]), 3)
        hit = result["results"][0]
        self.assertEqual(hit["chunk_id"], baseline["results"][2]["chunk_id"])
        self.assertEqual(hit["score_method"], "rerank")
        self.assertEqual(hit["rerank_rank"], 1)
        self.assertEqual(hit["retrieval_rank"], 3)
        self.assertEqual(hit["retrieval_sources"], ["bm25"])
        self.assertAlmostEqual(hit["retrieval_score"], baseline["results"][2]["score"], places=10)
        self.assertEqual(hit["preview_uri"], baseline["results"][2]["preview_uri"])
        self.assertTrue(result["rerank"]["applied"])
        self.assertEqual(result["rerank"]["input_candidates"], 3)
        self.assertFalse(result["retrieval"]["embedding_used"])

    def test_rerank_can_be_disabled_and_empty_results_skip_model_calls(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=AssertionError("Must skip rerank")):
            disabled = self.search(rerank=False)
            empty = self.search(query="NOTFOUNDXYZ7842")
        self.assertEqual(disabled["rerank"]["status"], "disabled")
        self.assertEqual(disabled["results"][0]["score_method"], "bm25")
        self.assertEqual(empty["rerank"]["status"], "no_candidates")
        self.assertEqual(empty["total"], 0)

    def test_candidate_pool_expands_to_cover_top_k(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=self.reversed_response) as post:
            result = self.search(top_k=10, candidate_k=1)
        self.assertEqual(result["rerank"]["candidate_limit"], 10)
        self.assertGreater(len(post.call_args.kwargs["json"]["documents"]), 3)
        self.assertEqual(result["total"], len(post.call_args.kwargs["json"]["documents"]))

    def test_scope_and_type_filters_apply_before_external_rerank(self):
        self.client.post("/v1/knowledge-bases", json={"id": "other", "name": "其他库"})
        self.upload(word_bytes("OTHER_SCOPE_MARKER 冷却系统。"), knowledge_base_id="other")
        with patch.object(httpx.AsyncClient, "post", side_effect=self.reversed_response) as post:
            result = self.search(filters={"document_ids": [self.document["document_id"]], "types": ["table"]})
        documents = post.call_args.kwargs["json"]["documents"]
        self.assertTrue(all("OTHER_SCOPE_MARKER" not in text for text in documents))
        self.assertTrue(all(hit["document_id"] == self.document["document_id"] and hit["elements"][0]["type"] == "table" for hit in result["results"]))

    def test_failure_returns_original_order_with_an_explicit_warning(self):
        baseline = self.search(rerank=False, top_k=2)
        with patch.object(httpx.AsyncClient, "post", side_effect=lambda *args, **kwargs: reply(status=503)), patch("rag_service.model_gateway.asyncio.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
            result = self.search(top_k=2)
        self.assertEqual([hit["chunk_id"] for hit in result["results"]], [hit["chunk_id"] for hit in baseline["results"]])
        self.assertEqual(result["rerank"]["status"], "failed")
        self.assertEqual(result["rerank"]["error"]["stage"], "rerank")
        self.assertTrue(result["warnings"])
        self.assertTrue(all(hit["score_method"] == "bm25" and hit["rerank_score"] is None for hit in result["results"]))

    def test_images_and_answer_citations_follow_the_final_reranked_order(self):
        service = self.client.app.state.service
        service.settings = replace(self.settings, rerank_candidate_k=30)
        calls = []
        def respond(url, **kwargs):
            if url.endswith("/rerank"):
                documents = kwargs["json"]["documents"]
                return reply([{"index": index, "relevance_score": .99 if "工程图" in text else .01} for index, text in enumerate(documents)])
            body = json.loads(kwargs["content"])
            calls.append(body)
            evidence = json.loads(body["messages"][1]["content"][0]["text"])
            if "draft" in evidence:
                return verification_reply(matched_images=[1])
            return reply(body={"choices": [{"message": {"content": "可参考工程图 [1] 与说明 [2]。"}}]})
        with patch.object(httpx.AsyncClient, "post", side_effect=respond):
            result = self.search(top_k=2, mode="answer")
        self.assertEqual(result["results"][0]["elements"][0]["type"], "image")
        self.assertEqual(result["images"][0]["citation_number"], 1)
        self.assertEqual(result["images"][0]["chunk_id"], result["results"][0]["chunk_id"])
        self.assertEqual(result["citations"][0]["chunk_id"], result["results"][0]["chunk_id"])
        context = json.loads(calls[-1]["messages"][1]["content"][0]["text"])
        self.assertEqual(context["sources"][0]["images"][0]["asset_id"], result["images"][0]["asset_id"])

    def test_deletion_during_rerank_does_not_return_stale_results(self):
        async def delete_then_respond(url, **kwargs):
            response = await run_in_threadpool(
                self.client.delete, f"/v1/documents/{self.document['document_id']}",
                params={"knowledge_base_id": "default", "confirm": self.document["document_id"]},
            )
            self.assertEqual(response.status_code, 200)
            return self.reversed_response(url, **kwargs)
        with patch.object(httpx.AsyncClient, "post", side_effect=delete_then_respond):
            result = self.search()
        self.assertTrue(result["rerank"]["applied"])
        self.assertEqual(result["results"], [])
        self.assertEqual(result["images"], [])

    def test_rerank_configuration_does_not_change_the_ingestion_signature(self):
        signature = self.client.app.state.service.signature
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(replace(self.settings, rerank_model="Qwen/Qwen3-Reranker-8B")))
        self.client.__enter__()
        self.assertEqual(self.client.app.state.service.signature, signature)
        same = self.upload(self.content, document_id=self.document["document_id"])
        self.assertEqual(same["parse_run_id"], self.document["parse_run_id"])
        health = self.client.get("/health").json()
        self.assertTrue(health["rerank_enabled"])
        self.assertEqual(health["rerank_model"], "Qwen/Qwen3-Reranker-8B")


if __name__ == "__main__":
    unittest.main()
