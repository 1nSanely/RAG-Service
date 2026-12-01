import tempfile
import time
import unittest
from collections import Counter
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from docx import Document
from fastapi.testclient import TestClient
from starlette.concurrency import run_in_threadpool

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.retrieval import INDEX_VERSION, MAX_QUERY_TERMS, bm25_query, fuse_rankings, lexical_terms
from test_service import verification_reply, word_bytes


def plain_word(text):
    document = Document()
    document.add_paragraph(text)
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


class TokenizationTests(unittest.TestCase):
    def test_chinese_identifiers_width_and_decimal_units(self):
        tokens = lexical_terms("请问冷却系统功率２.５ kW，型号ＬＡＳＥＲ－９００，压力8bar。")
        self.assertIn("冷却", tokens)
        self.assertIn("系统", tokens)
        for term in ("2.5", "2.5kw", "laser-900", "laser900", "8bar"):
            self.assertIn(term, tokens)
        self.assertNotIn("请问", tokens)
        self.assertNotIn("25", tokens)
        self.assertEqual(Counter(lexical_terms("8bar 8bar")), Counter(lexical_terms("8 bar 8 bar")))
        self.assertIn("5um", lexical_terms("5 μm"))

    def test_query_syntax_is_encoded_capped_and_stopwords_are_empty(self):
        query = bm25_query('LASER-900 " OR NEAR(foo) * : - 2.5')
        self.assertRegex(query, r'^"x[0-9a-f]+"(?: OR "x[0-9a-f]+")*$')
        self.assertEqual(bm25_query("请问 的 如何 the and"), "")
        self.assertEqual(len(bm25_query(" ".join(f"token{i}" for i in range(100))).split(" OR ")), MAX_QUERY_TERMS)

    def test_rrf_uses_ranks_deduplicates_and_breaks_ties_stably(self):
        a, b, c = ({"id": name} for name in ("a", "b", "c"))
        results = fuse_rankings([(0.99, a), (0.1, b)], [(1000, b), (0.001, c)], True)
        self.assertEqual([item["row"]["id"] for item in results], ["b", "a", "c"])
        self.assertAlmostEqual(results[0]["score"], 1 / 62 + 1 / 61)
        self.assertEqual(results[0]["ranks"], {"vector": 2, "bm25": 1})
        self.assertEqual(fuse_rankings([], [(0.03, b)], False)[0]["score"], .03)
        self.assertEqual([item["row"]["id"] for item in fuse_rankings([(1, b)], [(1, a)], True)], ["a", "b"])


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.temporary.name) / "data")
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    @property
    def service(self):
        return self.client.app.state.service

    def restart(self, settings=None):
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(settings or self.settings))
        self.client.__enter__()

    def upload(self, text, expected="indexed", **fields):
        content = text if isinstance(text, bytes) else plain_word(text)
        response = self.client.post("/v1/documents", files={"file": ("test.docx", content)}, data=fields)
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                self.assertEqual(status["status"], expected, status)
                return status
            time.sleep(.02)
        self.fail("任务超时")

    def search(self, query, **fields):
        response = self.client.post("/v1/search", json={"query": query, "retrieval_method": "bm25", **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def index_counts(self):
        with self.service.store.connect() as db:
            return tuple(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in ("chunk_search_index", "chunks_fts"))

    def test_chinese_model_numbers_decimal_parameters_and_source_links(self):
        status = self.upload(word_bytes(image=True))
        for query, element_type in (("冷却水温", "paragraph"), ("LASER900", "table"), ("2.5kW", "table"), ("冷却系统工程图", "image")):
            result = self.search(query, filters={"types": [element_type]})
            self.assertGreater(result["total"], 0, query)
            hit = result["results"][0]
            self.assertEqual(hit["retrieval_sources"], ["bm25"])
            self.assertEqual(hit["score_method"], "bm25")
            self.assertGreater(hit["score"], 0)
            self.assertTrue(hit["source_spans"])
            self.assertEqual(hit["parse_run_id"], status["parse_run_id"])
            self.assertEqual(self.client.get(hit["preview_uri"].split("#")[0]).status_code, 200)
        self.assertEqual(self.search("25", filters={"types": ["table"]})["total"], 0)
        self.assertGreater(self.search("ＬＡＳＥＲ－９００")["total"], 0)

    def test_bm25_does_not_embed_and_survives_embedding_configuration_change(self):
        self.upload("冷却水温保持二十摄氏度。")
        self.restart(replace(self.settings, embedding_dimensions=2048))
        with patch.object(self.service.embedder, "aembed", side_effect=AssertionError("BM25 must not embed")):
            result = self.search("冷却水温")
            self.assertGreater(result["total"], 0)
            self.assertFalse(result["retrieval"]["embedding_used"])
            self.assertEqual(result["retrieval"]["vector_candidates"], 0)
        for method in ("vector", "hybrid"):
            self.assertEqual(self.client.post("/v1/search", json={"query": "冷却水温", "retrieval_method": method}).status_code, 409)

    def test_methods_candidate_limits_default_hybrid_and_single_route_scores(self):
        self.upload(word_bytes())
        for method in ("hybrid", "vector", "bm25"):
            result = self.search("冷却系统", retrieval_method=method, top_k=5, candidate_k=1)
            self.assertEqual(result["retrieval"]["candidate_k"], 5)
            self.assertEqual(result["retrieval_method"], method)
            self.assertLessEqual(result["total"], 5)
            self.assertEqual(len({hit["chunk_id"] for hit in result["results"]}), result["total"])
            for hit in result["results"]:
                if method == "hybrid":
                    self.assertAlmostEqual(hit["score"], sum(1 / (60 + rank) for rank in hit["retrieval_ranks"].values()), places=10)
                else:
                    self.assertEqual(hit["retrieval_sources"], [method])
                    self.assertAlmostEqual(hit["score"], hit[method + "_score"], places=10)
            if method == "vector":
                self.assertEqual(result["retrieval"]["bm25_candidates"], 0)
        default = self.client.post("/v1/search", json={"query": "冷却"}).json()
        self.assertEqual(default["retrieval_method"], "hybrid")
        health = self.client.get("/health").json()
        self.assertTrue(health["bm25_enabled"])
        self.assertEqual(health["bm25_tokenizer"], INDEX_VERSION)
        for payload in ({"retrieval_method": "wrong"}, {"candidate_k": 0}, {"candidate_k": 201}):
            self.assertEqual(self.client.post("/v1/search", json={"query": "冷却", **payload}).status_code, 422)

    def test_filters_apply_before_candidate_limit_and_knowledge_bases_are_isolated(self):
        self.assertEqual(self.client.post("/v1/knowledge-bases", json={"id": "other", "name": "其他库"}).status_code, 201)
        other = self.upload("LASER-900 LASER-900 LASER-900", knowledge_base_id="other")
        self.upload("LASER-900 LASER-900")
        target = self.upload(word_bytes("本机使用 LASER-900。"))
        result = self.search("LASER900", top_k=1, candidate_k=1, filters={"document_ids": [target["document_id"]], "types": ["table"]})
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["results"][0]["document_id"], target["document_id"])
        self.assertEqual(result["results"][0]["elements"][0]["type"], "table")
        self.assertTrue(all(hit["document_id"] == other["document_id"] for hit in self.search("LASER900", knowledge_base_id="other")["results"]))
        self.assertEqual(self.search("LASER900", knowledge_base_id="other", filters={"document_ids": [target["document_id"]]})["total"], 0)

    def test_frequency_and_length_change_bm25_ranking(self):
        target = self.upload("ZX900 ZX900 ZX900")
        self.upload("ZX900 " + "无关维护内容 " * 150)
        self.upload("完全不同的文档内容")
        result = self.search("ZX900")
        self.assertEqual(result["results"][0]["document_id"], target["document_id"])

    def test_publication_replaces_searchable_version_and_failed_update_keeps_old_index(self):
        first = self.upload("OLDUNIQUE 冷却要求。")
        before = self.index_counts()
        with patch.object(self.service, "_process", side_effect=ValueError("controlled failure")):
            with self.assertLogs("rag_service.service", level="ERROR"):
                self.upload("FAILEDUNIQUE", expected="failed", document_id=first["document_id"])
        self.assertEqual(self.index_counts(), before)
        self.assertEqual(self.search("OLDUNIQUE")["total"], 1)
        self.assertEqual(self.search("FAILEDUNIQUE")["total"], 0)
        second = self.upload("NEWUNIQUE 新冷却要求。", document_id=first["document_id"])
        self.assertEqual(self.search("OLDUNIQUE")["total"], 0)
        self.assertEqual(self.search("NEWUNIQUE")["results"][0]["parse_run_id"], second["parse_run_id"])
        self.assertEqual(self.client.get(first["outputs"]["preview"]).status_code, 200)
        self.assertEqual(self.index_counts(), (1, 1))

    def test_document_and_knowledge_base_deletions_remove_fulltext_rows(self):
        self.client.post("/v1/knowledge-bases", json={"id": "other", "name": "其他库"})
        first = self.upload("DELETEUNIQUE")
        other = self.upload("KEEPUNIQUE", knowledge_base_id="other")
        self.assertEqual(self.index_counts(), (2, 2))
        self.assertEqual(self.client.delete(f"/v1/documents/{first['document_id']}", params={"knowledge_base_id": "default", "confirm": first["document_id"]}).status_code, 200)
        self.assertEqual(self.search("DELETEUNIQUE")["total"], 0)
        self.assertEqual(self.index_counts(), (1, 1))
        self.assertEqual(self.search("KEEPUNIQUE", knowledge_base_id="other")["results"][0]["document_id"], other["document_id"])
        self.assertEqual(self.client.delete("/v1/knowledge-bases/other?confirm=other").status_code, 200)
        self.assertEqual(self.index_counts(), (0, 0))

    def test_startup_backfill_uses_stored_text_without_model_calls_and_repairs_missing_rows(self):
        first = self.upload("MIGRATIONOLD")
        self.upload("MIGRATIONNEW", document_id=first["document_id"])
        with self.service.store.connect() as db:
            vectors = [tuple(row) for row in db.execute("SELECT id,vector FROM chunks ORDER BY id")]
            db.execute("DELETE FROM chunk_search_index")
            db.execute("DELETE FROM search_metadata")
        with patch("rag_service.embeddings.Embedder.embed", side_effect=AssertionError("No re-embedding")), patch("rag_service.service.enrich_images", side_effect=AssertionError("No vision calls")):
            self.restart()
            self.assertEqual(self.search("MIGRATIONNEW")["total"], 1)
            self.assertEqual(self.search("MIGRATIONOLD")["total"], 0)
        with self.service.store.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT id,vector FROM chunks ORDER BY id")], vectors)
            db.execute("DELETE FROM chunks_fts")
        self.restart()
        self.assertEqual(self.search("MIGRATIONNEW")["total"], 1)
        self.assertEqual(self.index_counts(), (1, 1))
        with self.service.store.connect() as db:
            db.execute("UPDATE search_metadata SET value='old-tokenizer'")
        self.restart()
        with self.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT value FROM search_metadata").fetchone()[0], INDEX_VERSION)
        with patch("rag_service.storage.index_text", side_effect=AssertionError("Unchanged index should be reused")):
            self.restart()

    def test_delete_during_embedding_does_not_return_stale_chunks(self):
        first = self.upload("RACEUNIQUE")
        original = self.service.embedder.aembed
        async def delete_then_embed(client, texts, **kwargs):
            result = await run_in_threadpool(
                self.client.delete, f"/v1/documents/{first['document_id']}",
                params={"knowledge_base_id": "default", "confirm": first["document_id"]},
            )
            self.assertEqual(result.status_code, 200)
            return await original(client, texts, **kwargs)
        with patch.object(self.service.embedder, "aembed", side_effect=delete_then_embed):
            self.assertEqual(self.search("RACEUNIQUE", retrieval_method="hybrid")["total"], 0)

    def test_empty_terms_reserved_syntax_and_parameterized_query(self):
        self.upload("冷却 LASER-900")
        self.assertEqual(self.search("请问 如何 the and")["total"], 0)
        self.assertEqual(self.search('" OR NEAR(*) : -- ; DROP TABLE chunks;')["total"], 0)
        self.assertGreater(self.search('LASER-900 " OR NEAR(*)')["total"], 0)
        self.assertGreater(self.search("冷却")["total"], 0)

    def test_bm25_answer_still_uses_generator_and_preserves_citations(self):
        self.upload("冷却水温保持二十摄氏度。")
        self.restart(replace(self.settings, chat_model="test-model", chat_api_key="test-key"))
        reply = httpx.Response(200, request=httpx.Request("POST", "https://example.com/chat/completions"), json={"choices": [{"message": {"content": "冷却水温为二十摄氏度。[1]"}}]})
        with patch.object(self.service.embedder, "aembed", side_effect=AssertionError("No embedding")), patch.object(httpx.AsyncClient, "post", side_effect=[reply, verification_reply()]) as generate:
            result = self.search("冷却水温", mode="answer")
            self.assertEqual(generate.call_count, 2)
            self.assertTrue(result["citations"][0]["source_spans"])
            self.assertFalse(result["retrieval"]["embedding_used"])


if __name__ == "__main__":
    unittest.main()
