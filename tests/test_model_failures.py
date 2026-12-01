import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.embeddings import Embedder
from rag_service.model_gateway import ModelServiceError, request_model
from test_service import verification_reply, word_bytes


def reply(status=200, body=None, headers=None):
    return httpx.Response(status, request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
                          json=body if body is not None else {"choices": [{"message": {"content": "冷却水温为二十至二十五摄氏度。[1]"}}]}, headers=headers)


class ModelGatewayTests(unittest.TestCase):
    def test_network_and_503_errors_are_retried_before_success(self):
        send = Mock(side_effect=[httpx.ConnectError("network"), reply(503), reply()])
        with self.assertLogs("rag_service.model_gateway", level="WARNING"), patch("rag_service.model_gateway.time.sleep") as sleep:
            result = request_model(send, stage="generation", model="test-model")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(send.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.4, .8])
        self.assertTrue(all(call.args[0].connect <= 5 for call in send.call_args_list))

    def test_authentication_and_quota_failures_are_not_retried_or_logged_with_secrets(self):
        for status, code in ((401, "authentication_failed"), (402, "quota_exhausted"), (404, "model_not_found")):
            with self.subTest(status=status):
                send = Mock(return_value=reply(status, {"error": "sk-private-test-value"}))
                with self.assertLogs("rag_service.model_gateway", level="WARNING") as logs, patch("rag_service.model_gateway.time.sleep") as sleep:
                    with self.assertRaises(ModelServiceError) as caught:
                        request_model(send, stage="embedding", model="test-model")
                self.assertEqual(send.call_count, 1)
                sleep.assert_not_called()
                self.assertEqual(caught.exception.code, code)
                self.assertFalse(caught.exception.retryable)
                self.assertNotIn("sk-private-test-value", str(caught.exception.public_details()) + str(logs.output))
                self.assertIn("stage=embedding", " ".join(logs.output))

    def test_429_honors_retry_after_but_does_not_exceed_budget(self):
        send = Mock(side_effect=[reply(429, headers={"Retry-After": "1"}), reply()])
        with self.assertLogs("rag_service.model_gateway", level="WARNING"), patch("rag_service.model_gateway.time.sleep") as sleep:
            self.assertEqual(request_model(send, stage="generation", model="test-model").status_code, 200)
        sleep.assert_called_once_with(1)
        with self.assertLogs("rag_service.model_gateway", level="WARNING"), patch("rag_service.model_gateway.time.sleep") as sleep:
            send = Mock(return_value=reply(429, headers={"Retry-After": "120"}))
            with self.assertRaises(ModelServiceError) as caught:
                request_model(send, stage="generation", model="test-model", budget_seconds=10)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(caught.exception.code, "rate_limited")
        sleep.assert_not_called()

    def test_persistent_transient_failure_stops_after_three_attempts(self):
        send = Mock(side_effect=lambda timeout: reply(502))
        with self.assertLogs("rag_service.model_gateway", level="WARNING"), patch("rag_service.model_gateway.time.sleep"):
            with self.assertRaises(ModelServiceError) as caught:
                request_model(send, stage="generation", model="test-model")
        self.assertEqual(send.call_count, 3)
        self.assertEqual(caught.exception.public_details()["upstream_status"], 502)
        self.assertTrue(caught.exception.retryable)

    def test_timeouts_and_delays_share_one_deadline(self):
        clock = [0.]
        timeouts = []
        def send(timeout):
            timeouts.append(timeout.read)
            clock[0] += min(4, timeout.read)
            raise httpx.ReadTimeout("timeout")
        def sleep(seconds):
            clock[0] += seconds
        with self.assertLogs("rag_service.model_gateway", level="WARNING"), patch("rag_service.model_gateway.time.monotonic", side_effect=lambda: clock[0]), patch("rag_service.model_gateway.time.sleep", side_effect=sleep):
            with self.assertRaises(ModelServiceError) as caught:
                request_model(send, stage="embedding", model="test-model", budget_seconds=10)
        self.assertLessEqual(clock[0], 10)
        self.assertLess(timeouts[-1], timeouts[0])
        self.assertEqual(caught.exception.code, "timeout")

    def test_embedding_uses_retries_and_rejects_invalid_model_output(self):
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                calls = []
                def respond(request):
                    calls.append(request)
                    if len(calls) == 1:
                        return httpx.Response(503)
                    return httpx.Response(200, json={"data": []} if invalid else {"data": [{"index": 0, "embedding": [1., 0.]}]})
                client = httpx.Client(transport=httpx.MockTransport(respond))
                settings = Settings(embedding_provider="openai-compatible", embedding_api_key="test-key")
                with patch("rag_service.embeddings.httpx.Client", return_value=client), patch("rag_service.model_gateway.time.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
                    if invalid:
                        with self.assertRaises(ModelServiceError) as caught:
                            Embedder(settings).embed(["冷却"], request_budget=20)
                        self.assertEqual(caught.exception.code, "invalid_response")
                    else:
                        self.assertEqual(Embedder(settings).embed(["冷却"], request_budget=20), [[1., 0.]])
                self.assertEqual(len(calls), 2)


class SearchModelFailureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.client = TestClient(create_app(Settings(data_dir=Path(self.temporary.name), chat_model="test-model", chat_api_key="test-key")))
        self.client.__enter__()
        task = self.client.post("/v1/documents", files={"file": ("manual.docx", word_bytes())}).json()
        for _ in range(300):
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                self.assertEqual(status["status"], "indexed", status)
                break
            time.sleep(.02)
        else:
            self.fail("任务超时")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def search(self, **fields):
        return self.client.post("/v1/search", json={"query": "冷却水温", "mode": "answer", **fields})

    def test_transient_generation_error_recovers_automatically(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=[reply(503), reply(), verification_reply()]) as post, patch("rag_service.model_gateway.asyncio.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
            response = self.search()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["generation"]["status"], "completed")
        self.assertTrue(response.json()["citations"])
        self.assertEqual(post.call_count, 3)

    def test_verification_revises_an_answer_with_a_valid_citation_and_wrong_value(self):
        draft = reply(body={"choices": [{"message": {"content": "功率为 25 W。[1]"}}]})
        verified_answer = "功率为 2.5 kW。[1]"
        review = verification_reply(status="revised", answer=verified_answer)
        with patch.object(httpx.AsyncClient, "post", side_effect=[draft, review]) as post:
            result = self.search(query="功率", retrieval_method="bm25", top_k=1).json()
        evidence = json.loads(json.loads(post.call_args.kwargs["content"])["messages"][1]["content"][0]["text"])
        self.assertEqual(evidence["draft"], "功率为 25 W。[1]")
        self.assertIn("2.5 kW", evidence["sources"][0]["text"])
        self.assertEqual(result["verification"]["status"], "revised")
        self.assertEqual(result["answer"], verified_answer)
        self.assertEqual(result["citations"][0]["chunk_id"], result["results"][0]["chunk_id"])

    def test_verification_withholds_answer_when_evidence_is_insufficient(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=[reply(), verification_reply(status="insufficient")]):
            result = self.search().json()
        self.assertEqual(result["verification"]["status"], "insufficient")
        self.assertIn("资料不足", result["answer"])
        self.assertEqual(result["citations"], [])
        self.assertGreater(result["total"], 0)

    def test_failed_or_invalid_verification_keeps_sources_and_withholds_draft(self):
        failures = [reply(401), reply(), verification_reply(status="revised", answer="错误引用 [99]")]
        for failure in failures:
            with self.subTest(failure=failure.status_code), patch.object(httpx.AsyncClient, "post", side_effect=[reply(), failure]), self.assertLogs("rag_service.model_gateway", level="WARNING"):
                result = self.search().json()
                self.assertEqual(result["generation"]["status"], "failed")
                self.assertEqual(result["generation"]["error"]["stage"], "verification")
                self.assertEqual(result["verification"]["status"], "failed")
                self.assertNotIn("answer", result)
                self.assertEqual(result["citations"], [])
                self.assertGreater(result["total"], 0)

    def test_generation_failure_preserves_retrieved_sources_and_reports_stage(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=lambda *args, **kwargs: reply(503)) as post, patch("rag_service.model_gateway.asyncio.sleep"), self.assertLogs("rag_service.model_gateway", level="WARNING"):
            response = self.search()
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertGreater(result["total"], 0)
        self.assertEqual(result["generation"]["status"], "failed")
        self.assertEqual(result["generation"]["error"]["stage"], "generation")
        self.assertEqual(result["generation"]["error"]["upstream_status"], 503)
        self.assertEqual(result["citations"], [])
        self.assertNotIn("answer", result)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(self.client.get(result["results"][0]["source_uri"]).status_code, 200)

    def test_invalid_generation_response_preserves_sources_without_inventing_citations(self):
        for body in ({"choices": []}, {"choices": [{"message": {"content": None}}]}, {"choices": [{"message": {"content": "没有引用"}}]}, {"choices": [{"message": {"content": "错误引用 [99]"}}]}):
            with self.subTest(body=body), patch.object(httpx.AsyncClient, "post", return_value=reply(body=body)), self.assertLogs("rag_service.model_gateway", level="WARNING"):
                result = self.search().json()
                self.assertEqual(result["generation"]["error"]["code"], "invalid_response")
                self.assertGreater(result["total"], 0)
                self.assertNotIn("answer", result)
                self.assertEqual(result["citations"], [])

    def test_embedding_failure_falls_back_to_bm25_with_explicit_provenance(self):
        error = ModelServiceError("embedding", "timeout", "嵌入模型请求超时，请稍后重试。", True)
        with patch.object(self.client.app.state.service.embedder, "aembed", side_effect=error):
            response = self.search(mode="search")
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["retrieval_method"], "bm25")
        self.assertEqual(result["retrieval"]["requested_method"], "hybrid")
        self.assertTrue(result["retrieval"]["degraded"])
        self.assertTrue(result["warnings"])
        self.assertEqual(result["retrieval"]["error"]["stage"], "embedding")
        self.assertTrue(all(hit["score_method"] == "bm25" and hit["retrieval_sources"] == ["bm25"] for hit in result["results"]))

    def test_vector_failure_and_hybrid_without_keyword_matches_are_explicit_errors(self):
        error = ModelServiceError("embedding", "authentication_failed", "嵌入模型认证失败。", False, 401)
        with patch.object(self.client.app.state.service.embedder, "aembed", side_effect=error):
            for fields in ({"retrieval_method": "vector"}, {"retrieval_method": "hybrid", "query": "UNMATCHEDXYZ123"}):
                with self.subTest(fields=fields):
                    response = self.search(mode="search", **fields)
                    self.assertEqual(response.status_code, 502)
                    self.assertEqual(response.json()["detail"]["stage"], "embedding")
                    self.assertEqual(response.json()["detail"]["upstream_status"], 401)

    def test_bm25_does_not_call_embedding_when_generator_is_unavailable(self):
        with patch.object(self.client.app.state.service.embedder, "aembed", side_effect=AssertionError("No embedding")), patch.object(httpx.AsyncClient, "post", return_value=reply(401)) as post, self.assertLogs("rag_service.model_gateway", level="WARNING"):
            result = self.search(retrieval_method="bm25").json()
        self.assertFalse(result["retrieval"]["embedding_used"])
        self.assertGreater(result["total"], 0)
        self.assertEqual(result["generation"]["error"]["code"], "authentication_failed")
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
