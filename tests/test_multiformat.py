import json
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
import pypdfium2 as pdfium
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.embeddings import Embedder
from rag_service.pdf_parser import needs_page_ocr
from rag_service.office_preview import WORD_PREVIEW_VERSION, OfficeRenderError, _add_word_boxes
from scripts.create_samples import excel_bytes, image_bytes, pdf_bytes, ppt_bytes
from test_service import verification_reply


class MultiFormatTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.settings = Settings(data_dir=self.root / "data")
        self.client = TestClient(create_app(self.settings))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temporary.cleanup()

    def upload(self, filename, content, **data):
        response = self.client.post("/v1/documents", files={"file": (filename, content)}, data=data)
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = self.client.get(task["status_url"]).json()
            if status["status"] in {"indexed", "failed"}:
                break
            time.sleep(.02)
        self.assertEqual(status["status"], "indexed", status)
        elements_response = self.client.get(status["outputs"]["json"])
        self.assertEqual(elements_response.status_code, 200)
        return status, elements_response.json()

    def assert_bbox(self, box):
        self.assertEqual(len(box), 4)
        self.assertTrue(all(0 <= value <= 1 for value in box), box)
        self.assertLess(box[0], box[2])
        self.assertLess(box[1], box[3])

    def test_pdf_text_table_image_and_page_coordinates(self):
        original = pdf_bytes()
        status, elements = self.upload("manual.pdf", original)
        self.assertEqual({element["type"] for element in elements}, {"paragraph", "table", "image"})
        self.assertEqual(self.client.get(status["source_uri"]).headers["content-type"], "application/pdf")
        self.assertEqual(self.client.get(status["source_uri"]).content, original)
        for element in elements:
            location = element["locations"][0]
            self.assertEqual(location["page"], 1)
            self.assert_bbox(location["bbox"])
            self.assertIn(location["canvas_id"], status["canvases"])
        table = next(element for element in elements if element["type"] == "table")
        self.assertIn("Power", table["payload"]["kv_dict"])
        paragraphs = [element for element in elements if element["type"] == "paragraph"]
        self.assertFalse(any("2.5" in element["search_text"] for element in paragraphs))
        response = self.client.post("/v1/search", json={"query": "Power 2.5", "filters": {"types": ["table"]}})
        self.assertEqual(response.status_code, 200)
        self.assertGreater(response.json()["total"], 0)
        self.assertIn('class="bbox"', self.client.get(status["outputs"]["preview"]).text)

    def test_pdf_column_reading_order_paragraphs_and_search_citations(self):
        stream = BytesIO()
        page = Canvas(stream, pagesize=(500, 620))
        page.setFont("Helvetica-Bold", 18)
        page.drawCentredString(250, 575, "Inspection of bearings and cooling pumps")
        page.setFont("Helvetica", 12)
        for y, left, right in [
            (525, "Bearing A", "Pump B"), (508, "runs at 12 rpm.", "requires coolant."),
            (472, "Replace seal A.", "Inspect filter B."),
        ]:
            page.drawString(45, y, left)
            page.drawString(285, y - 2, right)
        page.save()
        _, elements = self.upload("columns.pdf", stream.getvalue())
        self.assertEqual([e["search_text"] for e in elements], [
            "Inspection of bearings and cooling pumps", "Bearing A runs at 12 rpm.",
            "Replace seal A.", "Pump B requires coolant.", "Inspect filter B."])
        hit = self.client.post("/v1/search", json={"query": "Bearing", "retrieval_method": "bm25",
                                                   "rerank": False, "top_k": 5}).json()
        source = next(r for r in hit["results"] if "12 rpm." in r["search_text"])
        self.assertNotIn("coolant", source["search_text"])
        span = source["source_spans"][0]
        self.assertEqual(elements[1]["id"], span["element_id"])
        self.assertEqual(source["preview_uri"].split("#")[-1], span["element_id"])
        location = source["locations"][0]
        self.assertEqual(location["page"], 1)
        self.assertLess(location["bbox"][2], .5)
        self.assertGreater(location["bbox"][3] - location["bbox"][1], 20 / 620)

    def test_pdf_borderless_parameter_rows_keep_header_and_cells(self):
        stream = BytesIO()
        page = Canvas(stream, pagesize=(500, 620))
        page.drawString(45, 560, "Specification sheet")
        for y, row in [(495, ("Model", "Power", "Speed")), (475, ("MX4", "2.5 kW", "12 rpm")),
                       (455, ("MX8", "3.0 kW", "16 rpm"))]:
            for x, value in zip((45, 180, 300), row):
                page.drawString(x, y, value)
        page.drawString(45, 390, "Refer to the nameplate.")
        page.save()
        _, elements = self.upload("values.pdf", stream.getvalue())
        self.assertEqual([e["type"] for e in elements], ["paragraph", "table", "paragraph"])
        table = elements[1]
        self.assertEqual(table["provenance"]["extraction_method"], "aligned_text")
        self.assertEqual([c["text"] for c in table["payload"]["cells"] if c["row"] == 2], ["MX8", "3.0 kW", "16 rpm"])
        result = self.client.post("/v1/search", json={"query": "MX8", "retrieval_method": "bm25",
            "filters": {"types": ["table"]}}).json()["results"][0]
        self.assertIn("Model | Power | Speed", result["search_text"])
        self.assertIn("r2c1", result["source_spans"][0]["cell_ids"])
        self.assertEqual(result["locations"][0]["bbox"], table["locations"][0]["bbox"])

    def test_pdf_mixed_page_blank_page_and_vector_drawing(self):
        stream = BytesIO()
        page = Canvas(stream, pagesize=(500, 620))
        page.drawString(30, 590, "Revision A")
        picture = ImageReader(BytesIO(image_bytes()))
        page.drawImage(picture, 30, 80, width=440, height=450)
        page.drawImage(picture, 30, 80, width=440, height=450)
        page.showPage()
        page.showPage()
        page.drawString(30, 592, "Page 3")
        for i in range(8):
            page.line(50, 120 + 30*i, 410, 138 + 30*i)
        page.save()
        status, elements = self.upload("mixed.pdf", stream.getvalue())
        self.assertEqual([e["type"] for e in elements], ["paragraph", "image", "paragraph", "image"])
        self.assertEqual([e["locations"][0]["page"] for e in elements], [1, 1, 3, 3])
        self.assertEqual(len(status["canvases"]), 3)
        preview = self.client.get(status["outputs"]["preview"]).text
        self.assertEqual(preview.count('class="page-canvas"'), 3)
        self.assertIn('data-label="第 2 页"', preview)
        for canvas in status["canvases"].values():
            self.assertEqual(preview.count(f'src="{canvas["image_uri"]}"'), 1)
        for element in elements:
            self.assertEqual(preview.count(f'id="{element["id"]}"'), 1)
            self.assertIn(f'id="text-{element["id"]}"', preview)
        crop = elements[1]
        self.assertEqual(crop["payload"]["asset_kind"], "rendered_crop")
        self.assertEqual(crop["locations"][0]["bbox"], [30/500, 90/620, 470/500, 540/620])
        with Image.open(BytesIO(self.client.get(crop["payload"]["image_uri"]).content)) as asset:
            self.assertGreater(asset.width, 440 * 96 / 72)
        self.assertEqual(elements[3]["payload"]["asset_kind"], "rendered_crop")
        self.assertTrue(needs_page_ocr([{"text": "(cid:7)"}, {"text": "\ufffd"}, {"text": "2"}]))
        self.assertFalse(needs_page_ocr([{"text": "中"}, {"text": "A"}, {"text": "1"}]))

    def test_pdf_continued_table_links_only_captioned_adjacent_pages(self):
        stream = BytesIO()
        page = Canvas(stream, pagesize=(500, 620))
        for number, (top, bottom) in enumerate([(250, 50), (530, 70), (530, 70)], start=1):
            if number == 2:
                page.drawString(40, top + 12, "Table 1 (continued)")
            for x in (40, 160, 270):
                page.line(x, bottom, x, top)
            for y in (top, top - 30, bottom):
                page.line(40, y, 270, y)
            page.drawString(45, top - 20, "Part")
            page.drawString(165, top - 20, "Weight")
            page.drawString(45, top - 54, f"Part {number}")
            page.drawString(165, top - 54, f"{number} kg")
            page.showPage()
        page.save()
        _, elements = self.upload("continued.pdf", stream.getvalue())
        first, continued, separate = [e for e in elements if e["type"] == "table"]
        self.assertEqual(first["provenance"]["continued_by_element_id"], continued["id"])
        self.assertEqual(continued["provenance"]["continued_from_element_id"], first["id"])
        self.assertEqual(continued["locations"][0]["page"], 2)
        self.assertNotIn("continued_from_element_id", separate["provenance"])

    def test_parser_upgrade_only_reprocesses_changed_format(self):
        pdf, xlsx = pdf_bytes(), excel_bytes()
        service = self.client.app.state.service
        current = service.signature
        old = json.loads(current)
        old["parser"][".pdf"] = "pdfplumber-0.1"
        service.signature = json.dumps(old)
        original, _ = self.upload("a.pdf", pdf)
        other, _ = self.upload("b.xlsx", xlsx)
        service.signature = current
        unchanged, _ = self.upload("b.xlsx", xlsx)
        updated, _ = self.upload("a.pdf", pdf)
        self.assertEqual(unchanged["task_id"], other["task_id"])
        self.assertNotEqual(updated["task_id"], original["task_id"])
        self.assertEqual(updated["document_version"], original["document_version"])
        self.assertEqual(updated["document_id"], original["document_id"])

    def test_excel_cells_formula_merges_and_images(self):
        original = excel_bytes()
        status, elements = self.upload("manual.xlsx", original)
        tables = [element for element in elements if element["type"] == "table"]
        self.assertEqual({element["locations"][0]["sheet_name"] for element in tables}, {"工艺参数", "设备配置"})
        cells = [cell for element in tables for cell in element["payload"]["cells"]]
        self.assertTrue(any(cell["colspan"] == 3 and cell["address"] == "A1" for cell in cells))
        formula = next(cell for cell in cells if cell["formula"])
        self.assertEqual(formula["formula"], "=2*3")
        self.assertIsNone(formula["raw_value"])
        self.assertTrue(any("缓存" in warning for warning in status["warnings"]))
        self.assertEqual(status["counts"]["images"], 1)
        self.assertTrue(all(element["locations"][0]["cell_range"] for element in elements))
        self.assertEqual(self.client.get(status["source_uri"]).content, original)

    def test_ppt_text_table_image_group_and_slide_coordinates(self):
        status, elements = self.upload("manual.pptx", ppt_bytes())
        self.assertEqual({element["type"] for element in elements}, {"paragraph", "table", "image"})
        for element in elements:
            location = element["locations"][0]
            self.assertEqual(location["slide"], 1)
            self.assertTrue(location["shape_id"])
            self.assert_bbox(location["bbox"])
        table = next(element for element in elements if element["type"] == "table")
        self.assertEqual(table["payload"]["cells"][0]["colspan"], 2)
        self.assertTrue(any("分组文本" in element["search_text"] for element in elements))
        self.assertTrue(status["canvases"])

    def test_saved_ppt_preview_adds_page_images_and_keeps_citation_anchors(self):
        original = ppt_bytes()
        status, _ = self.upload("manual.pptx", original)
        hit = self.client.post("/v1/search", json={"query": "分组文本", "retrieval_method": "bm25"}).json()["results"][0]
        url, anchor = hit["preview_uri"].split("#")
        service = self.client.app.state.service
        service.soffice = "test-renderer"
        with patch("rag_service.service.render_office_images", side_effect=OfficeRenderError("failed render")):
            with self.assertLogs("rag_service.service", level="WARNING"):
                fallback = self.client.get(url)
        self.assertEqual(fallback.status_code, 200)
        self.assertIn(f'id="{anchor}"', fallback.text)

        image = image_bytes()

        def render_fixture(executable, source, directory, profile, *, slide_sizes, word_blocks):
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(len(slide_sizes), 1)
            target = directory / "ppt-preview-001.png"
            target.write_bytes(image)
            return [(target, 320, 120)], {}

        with patch("rag_service.service.render_office_images", side_effect=render_fixture) as render:
            preview = self.client.get(url)
            self.assertEqual(self.client.get(url).text, preview.text)
        render.assert_called_once()
        self.assertIn(f'class="bbox" id="{anchor}"', preview.text)
        self.assertIn(f'id="text-{anchor}"', preview.text)
        canvas = next(iter(self.client.get(status["status_url"]).json()["canvases"].values()))
        self.assertEqual(canvas["unit"], "emu")
        self.assertEqual(self.client.get(canvas["image_uri"]).content, image)
        self.assertEqual(self.client.get(status["source_uri"]).content, original)

    def test_word_preview_locates_a_later_page_and_keeps_unmapped_content(self):
        document = Document()
        document.add_paragraph("First page text")
        document.add_page_break()
        document.add_paragraph("Turning inspection checklist")
        document.add_paragraph("Bookmark only")
        stream = BytesIO()
        document.save(stream)
        original = stream.getvalue()
        status, elements = self.upload("report.docx", original)
        hit = self.client.post("/v1/search", json={"query": "checklist", "retrieval_method": "bm25"}).json()["results"][0]
        url, anchor = hit["preview_uri"].split("#")
        body_index = hit["locations"][0]["body_index"]
        service = self.client.app.state.service
        service.soffice = "test-renderer"
        run_id = status["parse_run_id"]
        image = image_bytes()
        legacy_asset = f"{run_id}_word_preview_1"
        legacy_image = self.root / "office-preview-001.png"
        legacy_image.write_bytes(image)
        service.store.cache_office_preview(run_id, {"word_preview": {
            "pages": [{"image_uri": f"/v1/assets/{legacy_asset}", "width": 320, "height": 120}],
            "positions": {"0": {"page": 1, "left": .1, "top": .2}},
        }}, [(legacy_asset, legacy_image)])

        def render_fixture(executable, source, directory, profile, *, slide_sizes, word_blocks):
            self.assertEqual(source.read_bytes(), original)
            self.assertIsNone(slide_sizes)
            self.assertEqual(word_blocks[body_index], "Turning inspection checklist")
            pages = []
            for number in range(1, 3):
                path = directory / f"page-{number}.png"
                path.write_bytes(image)
                pages.append((path, 320, 120))
            return pages, {
                str(body_index): {"page": 2, "boxes": [[.1, .25, .5, .32], [.1, .35, .3, .42]]},
                str(body_index + 1): {"page": 2, "left": .1, "top": .55},
            }

        with patch("rag_service.service.render_office_images", side_effect=render_fixture) as render:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.get(url).text, response.text)
        render.assert_called_once()
        preview = response.text
        self.assertEqual(preview.count('class="page-canvas"'), 2)
        second_page = preview.split('data-label="第 2 页"', 1)[1].split("</article>", 1)[0]
        self.assertIn(f'class="word-region" id="{anchor}"', second_page)
        self.assertEqual(second_page.count('class="bbox"'), 2)
        self.assertIn('class="page-marker-label">命中附近</span>', second_page)
        self.assertIn(f'id="text-{anchor}"', second_page)
        self.assertIn("First page text", preview.split('data-label="正文"', 1)[1])
        self.assertEqual(self.client.get(f"/v1/assets/{run_id}_word_preview_v{WORD_PREVIEW_VERSION}_2").content, image)
        self.assertEqual(self.client.get(f"/v1/assets/{legacy_asset}").content, image)
        self.assertEqual(self.client.get(status["outputs"]["json"]).json(), elements)
        self.assertEqual(self.client.get(status["source_uri"]).content, original)

    def test_word_preview_matches_repeated_and_wrapped_text_near_the_bookmark(self):
        stream = BytesIO()
        page = Canvas(stream, pagesize=(400, 300))
        page.drawString(44, 240, "Repeated title")
        page.drawString(70, 160, "Repeated title")
        page.drawString(44, 110, "Two lines of text")
        page.drawString(44, 90, "under one paragraph")
        page.drawString(44, 70, "Unrelated text")
        page.save()
        positions = {
            "1": {"page": 1, "left": 70 / 400, "top": 1 - 171 / 300},
            "2": {"page": 1, "left": 44 / 400, "top": 1 - 121 / 300},
            "3": {"page": 1, "left": 44 / 400, "top": .9},
        }
        paragraphs = {1: "Repeated title", 2: "Two lines of text under one paragraph", 3: "Repeated title"}
        with pdfium.PdfDocument(stream.getvalue()) as rendered:
            _add_word_boxes(rendered, positions, paragraphs, [(400, 300)])
        repeated, = positions["1"]["boxes"]
        self.assertAlmostEqual(repeated[0], 70 / 400, delta=.01)
        self.assertAlmostEqual(repeated[1], 1 - 171 / 300, delta=.01)
        first, second = positions["2"]["boxes"]
        for box in (repeated, first, second):
            self.assert_bbox(box)
        self.assertLess(first[3], second[1])
        self.assertLess(second[3], 1 - 82 / 300)
        self.assertNotIn("boxes", positions["3"])

    def test_ppt_answer_includes_the_topic_next_to_a_matched_section_number(self):
        self.client.__exit__(None, None, None)
        configured = replace(self.settings, chat_model="test-model", chat_api_key="test-key")
        self.client = TestClient(create_app(configured))
        self.client.__enter__()

        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(2), Inches(5), Inches(1)).text = "长征精神历史背景"
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = "第一部分"
        other_slide = deck.slides.add_slide(deck.slide_layouts[6])
        other_slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = "后续章节"
        stream = BytesIO()
        deck.save(stream)
        _, elements = self.upload("report.pptx", stream.getvalue())
        topic_id = next(element["id"] for element in elements if element["search_text"] == "长征精神历史背景")

        reply = httpx.Response(
            200, request=httpx.Request("POST", "https://example.com/chat/completions"),
            json={"choices": [{"message": {"content": "第一部分是长征精神历史背景。[1]"}}]},
        )
        with patch.object(httpx.AsyncClient, "post", side_effect=[reply, verification_reply()]) as generate:
            response = self.client.post("/v1/search", json={
                "query": "第一部分的内容是什么", "retrieval_method": "bm25", "mode": "answer", "top_k": 1,
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["total"], 1)
        self.assertTrue(result["results"][0]["search_text"].endswith("\n第一部分"))
        prompt = json.loads(generate.call_args_list[0].kwargs["content"])["messages"][1]["content"][0]["text"]
        source = json.loads(prompt)["sources"][0]
        self.assertEqual(source["slide_context"], {"slide": 1, "paragraphs": ["第一部分", "长征精神历史背景"]})
        self.assertIn(topic_id, {span["element_id"] for span in result["citations"][0]["source_spans"]})

    def test_excel_dates_and_elapsed_time_are_json_serializable(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["日期", datetime(2026, 11, 15)])
        sheet.append(["运行时长", timedelta(hours=27, minutes=30)])
        sheet["B2"].number_format = "[h]:mm:ss"
        stream = BytesIO()
        workbook.save(stream)
        workbook.close()
        _, elements = self.upload("time.xlsx", stream.getvalue())
        cells = elements[0]["payload"]["cells"]
        self.assertTrue(any("2026-11-15" in cell["text"] for cell in cells))
        self.assertTrue(any("3:30:00" in cell["text"] for cell in cells))

    def test_scan_page_has_asset_and_honest_pending_vision_state(self):
        status, elements = self.upload("scan.pdf", pdf_bytes(scanned=True))
        self.assertEqual(len(elements), 1)
        image = elements[0]
        self.assertEqual(image["payload"]["asset_kind"], "page_render")
        self.assertEqual(image["provenance"]["description_status"], "not_configured")
        self.assertEqual(image["locations"][0]["bbox"], [0, 0, 1, 1])
        self.assertTrue(self.client.get(image["payload"]["image_uri"]).content)

    def test_cloud_vision_ocr_is_persisted_and_searchable(self):
        self.client.__exit__(None, None, None)
        configured = replace(self.settings, vision_model="qwen3-vl-plus", vision_api_key="test-key")
        self.client = TestClient(create_app(configured))
        self.client.__enter__()
        response = httpx.Response(200, request=httpx.Request("POST", "https://example.com/chat/completions"), json={
            "choices": [{"message": {"content": '```json\n{"ocr_text":"压力 8 bar", "description":"冷却系统参数图"}\n```'}}],
        })
        with patch("rag_service.vision.httpx.post", return_value=response) as post:
            _, elements = self.upload("scan.pdf", pdf_bytes(scanned=True))
            image = elements[0]
            self.assertEqual(image["payload"]["ocr_text"], "压力 8 bar")
            self.assertEqual(image["provenance"]["description_status"], "completed")
            sent = post.call_args.kwargs["json"]["messages"][0]["content"][1]
            self.assertTrue(sent["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        with patch.object(self.client.app.state.service.embedder, "aembed", side_effect=AssertionError("BM25 does not embed")):
            result = self.client.post("/v1/search", json={"query": "压力8bar", "retrieval_method": "bm25", "filters": {"types": ["image"]}}).json()
        self.assertGreater(result["total"], 0)
        self.assertIn("压力 8 bar", result["results"][0]["search_text"])
        self.assertEqual(result["results"][0]["retrieval_sources"], ["bm25"])

    def test_cloud_vision_ocr_line_arrays_are_normalized_and_searchable(self):
        self.client.__exit__(None, None, None)
        configured = replace(self.settings, vision_model="Qwen/Qwen3-VL-32B-Instruct", vision_api_key="test-key")
        self.client = TestClient(create_app(configured))
        self.client.__enter__()
        response = httpx.Response(200, request=httpx.Request("POST", "https://example.com/chat/completions"), json={
            "choices": [{"message": {"content": json.dumps({"ocr_text": ["压力 8 bar", "温度 20 至 25 摄氏度"], "description": "冷却系统参数图"})}}],
        })
        with patch("rag_service.vision.httpx.post", return_value=response):
            _, elements = self.upload("scan.pdf", pdf_bytes(scanned=True))
        image = elements[0]
        self.assertEqual(image["payload"]["ocr_text"], "压力 8 bar\n温度 20 至 25 摄氏度")
        self.assertEqual(image["provenance"]["description_status"], "completed")
        self.assertEqual(image["provenance"]["vision_prompt_version"], "document-image-v3")
        found = self.client.post("/v1/search", json={"query": "温度 20 至 25 摄氏度"}).json()
        self.assertGreater(found["total"], 0)
        self.assertIn("温度 20 至 25 摄氏度", found["results"][0]["search_text"])

    def test_cloud_embedding_batch_limit_and_dimensions(self):
        settings = replace(self.settings, embedding_provider="openai-compatible", embedding_api_key="test-key",
                           embedding_model="text-embedding-v4", embedding_output_dimensions=64)
        batches = []

        def respond(request):
            body = json.loads(request.content)
            batches.append(body)
            return httpx.Response(200, json={"data": [
                {"index": index, "embedding": [1.0] + [0.0] * 63} for index in reversed(range(len(body["input"])))
            ]})

        remote_client = httpx.Client(transport=httpx.MockTransport(respond))
        with patch("rag_service.embeddings.httpx.Client", return_value=remote_client):
            vectors = Embedder(settings).embed(["文本"] * 23)
        self.assertEqual([len(batch["input"]) for batch in batches], [10, 10, 3])
        self.assertTrue(all(batch["dimensions"] == 64 for batch in batches))
        self.assertEqual(len(vectors), 23)
        self.assertEqual(len(vectors[0]), 64)

    def test_format_validation_and_cross_format_version_update(self):
        response = self.client.post("/v1/documents", files={"file": ("wrong.docx", excel_bytes())})
        self.assertEqual(response.status_code, 422)
        first, _ = self.upload("manual.xlsx", excel_bytes())
        second, _ = self.upload("manual.pdf", pdf_bytes(), document_id=first["document_id"])
        self.assertEqual(second["document_version"], 2)
        response = self.client.post("/v1/search", json={"query": "Power", "filters": {"document_ids": [first["document_id"]]}})
        self.assertTrue(response.json()["results"])
        self.assertEqual(response.json()["results"][0]["filename"], "manual.pdf")


if __name__ == "__main__":
    unittest.main()
