import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.storage import json_text
from rag_service.vector_index import VectorIndexUnavailable
from tests.test_service import verification_reply


def picture(color, *, format="PNG", solid=False):
    with Image.new("RGB", (36, 36), "white") as image, BytesIO() as data:
        if not solid:
            ImageDraw.Draw(image).rectangle((3, 6, 29, 30), fill=color)
        image.save(data, format=format)
        return data.getvalue()


def document_with_images(images, paragraphs=None):
    doc = Document()
    paragraphs = ["正文包含唯一关键词 DOCUMENTFACT，属于设备资料。"] if paragraphs is None else paragraphs
    for paragraph in paragraphs:
        doc.add_paragraph(paragraph)
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "电压"
    table.cell(0, 1).text = "48 V"
    for index, image in enumerate(images):
        shape = doc.add_picture(BytesIO(image))
        shape._inline.docPr.set("descr", f"样例插图 {index + 1}")
    with BytesIO() as data:
        doc.save(data)
        return data.getvalue()


def vision_reply(description="已识别图片", *, ocr="", quality="normal", status=200, content=None):
    raw = content if content is not None else json.dumps({"ocr_text": ocr, "description": description, "source_quality": quality})
    return httpx.Response(status, request=httpx.Request("POST", "https://example.com/v1/chat/completions"),
                          json={"choices": [{"message": {"content": raw}}]})


class ImageDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.temporary.name), vision_model="test-vision", vision_api_key="test-key")
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    @property
    def service(self):
        return self.client.app.state.service

    def restart(self, **settings):
        self.client.__exit__(None, None, None)
        self.settings = replace(self.settings, **settings)
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def upload(self, *images, document_id=None, filename="images.docx", paragraphs=None):
        response = self.client.post("/v1/documents", files={"file": (filename, document_with_images(images, paragraphs))},
                                    data={"document_id": document_id} if document_id else None)
        self.assertEqual(response.status_code, 202, response.text)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            status = self.client.get(response.json()["status_url"]).json()
            if status["status"] in ("indexed", "failed"):
                self.assertEqual(status["status"], "indexed", status)
                return status
            time.sleep(.02)
        self.fail("Document did not finish")

    def images(self, status, **params):
        response = self.client.get(f"/v1/documents/{status['document_id']}/images", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def retry(self, status, **payload):
        return self.client.post(f"/v1/documents/{status['document_id']}/images/retry", json=payload)

    def search(self, query, method="bm25", **fields):
        response = self.client.post("/v1/search", json={"query": query, "retrieval_method": method, **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def search_with_verification(self, query, *, image_requested=True, matched_images=(), **fields):
        replies = [vision_reply(content="相关资料见 [1]。"),
                   verification_reply(image_requested=image_requested, matched_images=matched_images)]
        with patch.object(httpx.AsyncClient, "post", side_effect=replies) as post:
            result = self.search(query, mode="answer", **fields)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(result["generation"]["status"], "completed")
        return result

    def test_429_is_retried_and_the_next_images_timeout_is_isolated(self):
        replies = [vision_reply("ALPHAFIG"), vision_reply(status=429), vision_reply("BETAFIG"),
                   *(httpx.ReadTimeout("sensitive upstream diagnostic") for _ in range(3))]
        with patch("rag_service.vision.httpx.post", side_effect=replies) as post:
            status = self.upload(picture("red"), picture("blue"), picture("green"))
        self.assertEqual(post.call_count, 6)
        timeouts = [call.kwargs["timeout"].read for call in post.call_args_list]
        self.assertTrue(all(timeout <= 45 for timeout in timeouts))
        images = self.images(status)
        self.assertEqual([item["status"] for item in images["items"]], ["completed", "completed", "failed"])
        self.assertEqual(images["items"][2]["error_code"], "VISION_TIMEOUT")
        self.assertTrue(images["items"][2]["retryable"])
        self.assertEqual(status["counts"]["image_vision"]["abnormal"], 1)
        listed = self.client.get("/v1/documents").json()["items"][0]
        self.assertEqual(listed["counts"]["image_vision"], images["image_vision"])
        for query in ("ALPHAFIG", "BETAFIG"):
            self.assertEqual(len(self.search(query, filters={"types": ["image"]})["images"]), 1)
        self.assertGreater(self.search("DOCUMENTFACT")["total"], 0)

    def test_configuration_failure_short_circuits_the_remaining_images(self):
        with patch("rag_service.vision.httpx.post", return_value=vision_reply(status=401)) as post:
            status = self.upload(*(picture(color) for color in ("red", "blue", "green", "purple", "orange")))
        self.assertEqual(post.call_count, 1)
        images = self.images(status)
        self.assertEqual(images["image_vision"]["failed"], 5)
        self.assertTrue(all(item["error_code"] == "VISION_AUTH_FAILED" and item["retryable"] for item in images["items"]))
        self.assertGreater(self.search("DOCUMENTFACT")["total"], 0)

    def test_punctuation_only_output_is_anomalous_and_a_short_caption_is_valid(self):
        replies = [vision_reply("。。。---", ocr=" \n\u200b "), vision_reply("蓝眼犬"), vision_reply(content="{invalid")]
        with patch("rag_service.vision.httpx.post", side_effect=replies):
            status = self.upload(picture("red"), picture("blue"), picture("green"))
        images = self.images(status)
        first, second, third = images["items"]
        self.assertEqual((first["status"], first["error_code"], first["retryable"]), ("low_quality", "VISION_EMPTY_OUTPUT", True))
        self.assertEqual((second["status"], second["vlm_caption"]), ("completed", "蓝眼犬"))
        self.assertEqual((third["status"], third["error_code"]), ("failed", "VISION_INVALID_RESPONSE"))
        result = self.search("DOCUMENTFACT", filters={"types": ["image", "paragraph"]}, top_k=1)
        self.assertIn("VISION_EMPTY_OUTPUT", result["image_diagnostics"]["matched_documents"]["abnormal_by_code"])
        self.assertIn("模型输出为空", result["image_diagnostics"]["summary"])

    def test_image_details_can_include_the_full_saved_caption(self):
        caption = "流程图展示主要步骤与分支。" * 21 + "\n描述结束。"
        with patch("rag_service.vision.httpx.post", return_value=vision_reply(caption)):
            status = self.upload(picture("blue"))
        self.assertGreater(len(caption), 240)
        with patch("rag_service.vision.describe_image", side_effect=AssertionError("Stored caption expected")):
            summary = self.images(status)["items"][0]["vlm_caption"]
            full = self.images(status, task_id=status["task_id"], full_caption=True)["items"][0]["vlm_caption"]
        self.assertEqual(summary, caption[:240])
        self.assertEqual(full, caption)

    def test_source_facts_are_neutral_and_explained_when_no_image_is_returned(self):
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("原图太模糊", quality="blurry_or_unreadable")) as post:
            status = self.upload(picture("white", solid=True), picture("blue"))
            response = self.retry(status)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["retried"], 0)
        images = self.images(status)
        expected = {"blank_or_solid": 1, "blurry_or_unreadable": 1}
        self.assertEqual(images["image_vision"]["source_facts"], expected)
        self.assertEqual(images["image_vision"]["abnormal"], 0)
        self.assertFalse(any("图片入库异常" in warning or "待配置" in warning for warning in status["warnings"]))
        self.assertTrue(all(item["status"] == "completed" and not item["retryable"] for item in images["items"]))
        result = self.search("DOCUMENTFACT", filters={"types": ["image", "paragraph"]}, top_k=1)
        self.assertEqual(result["images"], [])
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_SOURCE_QUALITY_LIMITED")
        self.assertEqual(diagnostics["matched_documents"]["source_facts"], expected)
        self.assertEqual(diagnostics["matched_documents"]["abnormal_total"], 0)
        for phrase in ("纯色或空白图", "原图本身模糊"):
            self.assertIn(phrase, diagnostics["summary"])
        self.assertNotIn("重试", diagnostics["summary"])

    def test_answer_image_intent_reports_both_abnormal_and_neutral_facts(self):
        self.restart(chat_model="test-chat", chat_api_key="test-key")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("---")):
            self.upload(picture("white", solid=True), picture("red"))
        result = self.search_with_verification("DOCUMENTFACT 并提供照片", top_k=1)
        self.assertEqual(result["images"], [])
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_DEGRADED_AT_INGESTION")
        self.assertEqual(diagnostics["matched_documents"]["abnormal_total"], 1)
        self.assertEqual(diagnostics["matched_documents"]["source_facts"]["blank_or_solid"], 1)
        self.assertEqual(result["warnings"], [diagnostics["summary"]])
        failure, fact, trailing = diagnostics["summary"].split("。")
        self.assertEqual(trailing, "")
        self.assertIn("入库时处理异常", failure)
        self.assertIn("1 张原图本身是纯色或空白图", fact)

    def test_image_diagnostics_stays_inactive_without_intent_or_with_returned_images(self):
        self.restart(chat_model="test-chat", chat_api_key="test-key")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("NORMALFIG")):
            self.upload(picture("red"))
        store = self.service.store
        unexpected = AssertionError("Inactive diagnostics queried SQLite")
        with patch.object(store, "summarize_run_images", side_effect=unexpected), \
                patch.object(store, "summarize_kb_images", side_effect=unexpected):
            text = self.search_with_verification("DOCUMENTFACT", image_requested=False)
            raw = self.search("NORMALFIG", filters={"types": ["image"]})
            verified = self.search_with_verification("NORMALFIG", matched_images=[1])
            replies = [vision_reply(content="相关资料见 [1]。"), vision_reply(content="{invalid")]
            with patch.object(httpx.AsyncClient, "post", side_effect=replies):
                failed = self.search("NORMALFIG", mode="answer")
        self.assertEqual(text["images"], [])
        self.assertEqual((len(raw["images"]), len(verified["images"])), (1, 1))
        self.assertEqual(failed["generation"]["status"], "failed")
        for result in (text, raw, verified, failed):
            self.assertEqual(result["image_diagnostics"], {"triggered": False, "primary_code": None, "summary": None})
            self.assertEqual(result["warnings"], [])

    def test_verification_rejection_takes_priority_and_keeps_truncation_and_limit_counts(self):
        self.restart(chat_model="test-chat", chat_api_key="test-key")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("MATCHFIG")):
            self.upload(*(picture(color) for color in ("red", "blue", "green", "orange")))
        for top_k, checked, outside, over_limit in [(2, 2, 2, 0), (5, 3, 0, 1)]:
            with self.subTest(top_k=top_k):
                result = self.search_with_verification("MATCHFIG", top_k=top_k)
                self.assertEqual(result["images"], [])
                diagnostics = result["image_diagnostics"]
                pipeline = diagnostics["pipeline"]
                self.assertEqual(diagnostics["primary_code"], "IMAGES_REJECTED_BY_VERIFICATION")
                self.assertEqual((pipeline["checked_by_verification"], pipeline["rejected_by_verification"]), (checked, checked))
                self.assertEqual(pipeline["candidate_images_outside_topk"], outside)
                self.assertEqual(pipeline["dropped_at_display"]["exceeds_answer_image_limit"], over_limit)
                self.assertEqual(result["warnings"], [diagnostics["summary"]])
                self.assertNotIn("暂未核验到", diagnostics["summary"])

    def test_oversize_image_is_a_verification_limit_only(self):
        self.restart(chat_model="test-chat", chat_api_key="test-key")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("LARGEFIG")):
            self.upload(picture("red"))
        with patch.object(self.service.store.files, "size", return_value=5 * 1024 * 1024 + 1), \
                patch.object(self.service.store.files, "open", side_effect=AssertionError("Oversize image was read")):
            result = self.search_with_verification("LARGEFIG")
            raw = self.search("LARGEFIG", filters={"types": ["image"]})
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_DROPPED_AT_DISPLAY")
        self.assertEqual(diagnostics["pipeline"]["dropped_at_display"]["exceeds_max_bytes"], 1)
        self.assertEqual(diagnostics["pipeline"]["dropped_at_display"]["total"], 1)
        self.assertEqual(diagnostics["pipeline"]["checked_by_verification"], 0)
        self.assertIn("5 MiB", diagnostics["summary"])
        self.assertEqual(len(raw["images"]), 1)
        self.assertFalse(raw["image_diagnostics"]["triggered"])

    def test_image_rank_outside_top_k_uses_order_after_reranking(self):
        self.restart(chat_model="test-chat", chat_api_key="test-key", rerank_model="test-rerank", rerank_api_key="test-key")
        replies = [vision_reply("DOGTOPIC picture"), vision_reply(content="{invalid"),
                   vision_reply("画面难以辨认", quality="blurry_or_unreadable")]
        with patch("rag_service.vision.httpx.post", side_effect=replies):
            self.upload(picture("red"), picture("blue"), picture("green"), filename="dogs.docx",
                        paragraphs=[f"DOGTOPIC section {num}" for num in range(6)])

        def rerank(client, query, texts):
            self.assertEqual(len(texts), 7)
            image = next(i for i, text in enumerate(texts) if "DOGTOPIC picture" in text)
            order = [i for i in range(len(texts)) if i != image]
            order.insert(5, image)
            return [(index, 1 - rank / len(order)) for rank, index in enumerate(order)]

        with patch.object(self.service.reranker, "arank", side_effect=rerank) as rank:
            result = self.search_with_verification("DOGTOPIC", top_k=5)
        rank.assert_called_once()
        self.assertTrue(result["rerank"]["applied"])
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_FILTERED_BY_RERANK")
        pipeline = diagnostics["pipeline"]
        self.assertEqual((pipeline["candidate_images_outside_topk"], pipeline["best_candidate_image_rank"],
                          pipeline["best_candidate_image_filename"]), (1, 6, "dogs.docx"))
        self.assertEqual(diagnostics["matched_documents"]["abnormal_by_code"], {"VISION_INVALID_RESPONSE": 1})
        self.assertEqual(diagnostics["matched_documents"]["source_facts"]["blurry_or_unreadable"], 1)
        self.assertEqual(diagnostics["summary"].count("。"), 2)
        self.assertIn("入库时处理异常", diagnostics["summary"])
        self.assertIn("原图本身模糊", diagnostics["summary"])

    def test_ingestion_error_codes_and_abnormal_document_names(self):
        self.restart(vision_max_images=1)
        with patch("rag_service.vision.httpx.post", side_effect=httpx.ReadTimeout("test timeout")):
            status = self.upload(picture("red"), picture("green"), filename="diagnosis.docx")
        result = self.search("DOCUMENTFACT", filters={"types": ["paragraph", "image"]})
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_DEGRADED_AT_INGESTION")
        matched = diagnostics["matched_documents"]
        self.assertEqual((matched["document_count"], matched["total_images"], matched["abnormal_total"]), (1, 2, 2))
        self.assertEqual(matched["abnormal_by_code"], {"VISION_TIMEOUT": 1, "VISION_LIMIT_REACHED": 1})
        self.assertEqual(matched["documents_with_abnormal_images"], [{"document_id": status["document_id"],
                         "filename": "diagnosis.docx", "total_images": 2, "abnormal_total": 2}])
        for phrase in ("diagnosis.docx", "识别超时", "超出单文档识别上限"):
            self.assertIn(phrase, diagnostics["summary"])

    def test_failed_recognition_and_blurry_source_are_explained_separately(self):
        replies = [*(httpx.ReadTimeout("test timeout") for _ in range(3)),
                   vision_reply("画面模糊", quality="blurry_or_unreadable")]
        with patch("rag_service.vision.httpx.post", side_effect=replies):
            self.upload(picture("red"), picture("blue"))
        diagnostics = self.search("DOCUMENTFACT", filters={"types": ["paragraph", "image"]})["image_diagnostics"]
        matched = diagnostics["matched_documents"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_DEGRADED_AT_INGESTION")
        self.assertEqual(matched["abnormal_by_code"], {"VISION_TIMEOUT": 1})
        self.assertEqual(matched["source_facts"]["blurry_or_unreadable"], 1)
        failure, fact, trailing = diagnostics["summary"].split("。")
        self.assertEqual(trailing, "")
        self.assertIn("识别超时", failure)
        self.assertIn("原图本身模糊", fact)
        self.assertNotIn("异常", fact)

    def test_completed_asset_appearing_twice_is_counted_once_when_not_retrieved(self):
        asset = picture("red")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("OTHERFIG")) as post:
            self.upload(asset, asset)
        post.assert_called_once()
        diagnostics = self.search("DOCUMENTFACT", filters={"types": ["paragraph", "image"]})["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_EXIST_BUT_NOT_RETRIEVED")
        self.assertEqual(diagnostics["matched_documents"]["completed_normal"], 1)
        self.assertEqual(diagnostics["matched_documents"]["total_images"], 1)
        self.assertEqual(diagnostics["knowledge_base"], {"total_images": 1, "abnormal_total": 0})

    def test_no_images_diagnoses_matched_documents_and_kb_separately(self):
        self.upload(filename="text.docx")
        filters = {"types": ["paragraph", "image"]}
        empty = self.search("DOCUMENTFACT", filters=filters)["image_diagnostics"]
        self.assertEqual(empty["primary_code"], "NO_IMAGES_IN_KB")
        self.assertEqual(empty["knowledge_base"], {"total_images": 0, "abnormal_total": 0})
        self.assertIn("已发布", empty["summary"])
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("OTHERFIG")):
            self.upload(picture("red"), paragraphs=["UNRELATEDTEXT"])
        normal = self.search("DOCUMENTFACT", filters=filters)["image_diagnostics"]
        self.assertEqual(normal["primary_code"], "NO_IMAGES_IN_MATCHED_DOCS")
        self.assertEqual(normal["matched_documents"]["total_images"], 0)
        self.assertEqual(normal["knowledge_base"], {"total_images": 1, "abnormal_total": 0})
        self.assertIn("均已完成处理", normal["summary"])
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("...")):
            self.upload(picture("blue"), paragraphs=["UNRELATEDTEXT"])
        failed = self.search("DOCUMENTFACT", filters=filters)["image_diagnostics"]
        self.assertEqual(failed["primary_code"], "NO_IMAGES_IN_MATCHED_DOCS")
        self.assertEqual(failed["knowledge_base"], {"total_images": 2, "abnormal_total": 1})
        self.assertIn("1 张存在入库异常", failed["summary"])
        no_hits = self.search("NORESULTS", filters={"types": ["image"]})["image_diagnostics"]
        self.assertEqual(no_hits["primary_code"], "NO_IMAGES_IN_MATCHED_DOCS")
        self.assertEqual(no_hits["matched_documents"]["document_count"], 0)
        self.assertIn("未命中相关资料", no_hits["summary"])

    def test_image_diagnosis_uses_the_hit_run_and_ignores_historical_abnormal_images(self):
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("...")):
            previous = self.upload(picture("red"), filename="old.docx")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("OTHERFIG")):
            active = self.upload(picture("blue"), filename="current.docx", document_id=previous["document_id"])
        self.assertNotEqual(active["parse_run_id"], previous["parse_run_id"])
        self.assertEqual(active["document_version"], 2)
        result = self.search("DOCUMENTFACT", filters={"types": ["paragraph", "image"]})
        self.assertEqual({hit["parse_run_id"] for hit in result["results"]}, {active["parse_run_id"]})
        diagnostics = result["image_diagnostics"]
        self.assertEqual(diagnostics["primary_code"], "IMAGES_EXIST_BUT_NOT_RETRIEVED")
        self.assertEqual(diagnostics["matched_documents"]["documents_with_abnormal_images"], [])
        self.assertEqual(diagnostics["knowledge_base"], {"total_images": 1, "abnormal_total": 0})
        self.assertIn("current.docx", diagnostics["summary"])
        old_run = self.service.store.summarize_run_images([previous["parse_run_id"]])
        self.assertEqual([(row["filename"], row["error_code"]) for row in old_run], [("old.docx", "VISION_EMPTY_OUTPUT")])

    def test_bmp_and_tiff_are_saved_as_displayable_assets(self):
        with patch("rag_service.vision.httpx.post", side_effect=[vision_reply("BMPFIG"), vision_reply("TIFFFIG")]):
            self.upload(picture("red", format="BMP"), picture("blue", format="TIFF"))
        for query, original_type in (("BMPFIG", "image/bmp"), ("TIFFFIG", "image/tiff")):
            with self.subTest(original_type=original_type):
                result = self.search(query, filters={"types": ["image"]})
                image = result["images"][0]
                provenance = result["results"][0]["elements"][0]["provenance"]
                self.assertEqual(provenance["original_content_type"], original_type)
                self.assertTrue(provenance["display_supported"])
                saved = self.client.get(image["image_uri"])
                self.assertEqual(saved.headers["content-type"], "image/png")
                with Image.open(BytesIO(saved.content)) as decoded:
                    self.assertEqual(decoded.format, "PNG")

    def test_retry_embeds_only_changed_images_and_updates_exports_and_both_indexes(self):
        self.restart(vision_max_images=3)
        replies = [vision_reply("VALIDIMAGE"), vision_reply(content="{invalid"), vision_reply("。。。。")]
        with patch("rag_service.vision.httpx.post", side_effect=replies) as post:
            status = self.upload(*(picture(color) for color in ("red", "blue", "green", "purple")))
        self.assertEqual(post.call_count, 3)
        before = self.images(status)
        self.assertEqual([item["status"] for item in before["items"]], ["completed", "failed", "low_quality", "limit_reached"])
        store = self.service.store
        with store.connect() as db:
            unchanged = [tuple(row) for row in db.execute("SELECT * FROM chunks WHERE element_type<>'image' ORDER BY id")]
            original_image = db.execute("SELECT * FROM chunks WHERE payload LIKE '%VALIDIMAGE%'").fetchone()
        replies = [vision_reply("RESTOREDFIRST"), vision_reply("RESTOREDSECOND")]
        with patch("rag_service.service.parse_document", side_effect=AssertionError("No reparse")), \
                patch("rag_service.vision.httpx.post", side_effect=replies) as post, \
                patch.object(self.service.embedder, "embed", wraps=self.service.embedder.embed) as embed:
            result = self.retry(status, include_limit_reached=False)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["succeeded"], 2)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(len(embed.call_args.args[0]), 2)
        selected = [before["items"][0]["asset_id"], before["items"][3]["asset_id"]]
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("RESTOREDTHIRD")) as post:
            result = self.retry(status, asset_ids=selected)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((result.json()["retried"], result.json()["succeeded"], result.json()["still_failed"]), (1, 1, 0))
        self.assertEqual(post.call_count, 1)
        self.assertEqual(result.json()["image_vision"]["abnormal"], 0)
        with store.connect() as db:
            self.assertEqual(unchanged, [tuple(row) for row in db.execute("SELECT * FROM chunks WHERE element_type<>'image' ORDER BY id")])
            self.assertEqual(tuple(original_image), tuple(db.execute("SELECT * FROM chunks WHERE id=?", (original_image["id"],)).fetchone()))
        for method in ("bm25", "vector"):
            result = self.search("RESTOREDTHIRD", method=method, filters={"types": ["image"]})
            self.assertTrue(result["images"])
            self.assertEqual(result["images"][0]["asset_id"], selected[1])
        latest = self.client.get(status["status_url"]).json()
        self.assertEqual(latest["parse_run_id"], status["parse_run_id"])
        self.assertEqual(latest["outputs"], status["outputs"])
        self.assertIn("RESTOREDTHIRD", self.client.get(latest["outputs"]["json"]).text)
        preview = store.asset(latest["outputs"]["preview"].rsplit("/", 1)[-1])
        with store.files.open(preview) as served:
            self.assertIn(b"RESTOREDTHIRD", served.read())

    def test_legacy_snapshot_backfills_without_models_and_is_removed_on_delete(self):
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("OLDIMAGE")):
            status = self.upload(picture("red"))
        store = self.service.store
        snapshot = json.loads(store.get_run(status["parse_run_id"])["snapshot"])
        snapshot["counts"].pop("image_vision")
        element = next(item for item in snapshot["elements"] if item["type"] == "image")
        for key in ("source_fact", "display_supported", "description_error"):
            element["provenance"].pop(key)
        with store.connect() as db:
            db.execute("DELETE FROM image_diagnostics")
            db.execute("UPDATE runs SET snapshot=? WHERE id=?", (json_text(snapshot), status["parse_run_id"]))
        with patch("rag_service.vision.describe_image", side_effect=AssertionError("No model call")):
            self.restart()
        self.assertEqual(self.images(status)["image_vision"]["completed"], 1)
        with self.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT source_fact FROM image_diagnostics").fetchone()[0], "normal")
        response = self.client.delete(f"/v1/documents/{status['document_id']}", params={
            "knowledge_base_id": "default", "confirm": status["document_id"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        with self.service.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM image_diagnostics").fetchone()[0], 0)

    def test_retry_holds_the_run_lock_against_a_second_retry_and_deletion(self):
        with patch("rag_service.vision.httpx.post", return_value=vision_reply(content="{invalid")):
            status = self.upload(picture("red"))
        retry_url = f"/v1/documents/{status['document_id']}/images/retry"
        self.assertEqual(self.client.get(retry_url).json(), {"in_progress": False})
        self.assertFalse(self.images(status)["retry_in_progress"])
        entered, continue_request = threading.Event(), threading.Event()

        def blocked(*args, **kwargs):
            entered.set()
            if not continue_request.wait(5):
                raise AssertionError("Retry was not released")
            return vision_reply("CONTINUEDIMAGE")

        with patch("rag_service.vision.httpx.post", side_effect=blocked), ThreadPoolExecutor(max_workers=1) as workers:
            future = workers.submit(self.retry, status)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.client.get(retry_url).json(), {"in_progress": True})
                self.assertTrue(self.images(status)["retry_in_progress"])
                conflict = self.retry(status)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()["detail"]["code"], "IMAGE_RETRY_IN_PROGRESS")
                response = self.client.delete(f"/v1/documents/{status['document_id']}", params={
                    "knowledge_base_id": "default", "confirm": status["document_id"],
                })
                self.assertEqual(response.status_code, 409)
            finally:
                continue_request.set()
            self.assertEqual(future.result(timeout=5).status_code, 200)
        self.assertEqual(self.client.get(retry_url).json(), {"in_progress": False})
        published = self.images(status)
        self.assertFalse(published["retry_in_progress"])
        self.assertEqual(published["items"][0]["status"], "completed")

    def test_failed_sqlite_publication_keeps_staged_milvus_ids_and_exports_invisible(self):
        index = Mock(asearch=AsyncMock(return_value=[]), aclose=AsyncMock())
        index.collection.return_value = "qa-collection"
        index.collections.return_value = {"qa-collection"}
        index.upsert.return_value = "qa-collection"
        store = self.service.store
        store.vectors = index
        with patch("rag_service.vision.httpx.post", return_value=vision_reply(content="{invalid")):
            status = self.upload(picture("red"))
        export_uri = status["outputs"]["json"]
        original = self.client.get(export_uri).content
        index.delete_chunks.side_effect = VectorIndexUnavailable("simulated cleanup outage")
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("UNCOMMITTED")), \
                patch.object(store, "_write_image_diagnostics", side_effect=sqlite3.OperationalError("simulated rollback")):
            with self.assertRaises(sqlite3.OperationalError):
                self.retry(status)
        self.assertEqual(self.client.get(export_uri).content, original)
        self.assertEqual(self.images(status)["image_vision"]["abnormal"], 1)
        self.assertEqual(self.search("UNCOMMITTED")["total"], 0)
        [staged] = store.excluded_image_vectors([status["parse_run_id"]])[status["parse_run_id"]]
        self.search("UNCOMMITTED", method="vector")
        self.assertEqual(index.asearch.call_args.kwargs["excluded"], {status["parse_run_id"]: [staged]})
        index.delete_chunks.side_effect = None
        store.cleanup_image_vectors(status["parse_run_id"])
        index.delete_chunks.assert_called_with("qa-collection", [staged])
        self.assertEqual(store.excluded_image_vectors([status["parse_run_id"]]), {})
