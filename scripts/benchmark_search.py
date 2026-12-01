"""Benchmark an isolated Docker RAG stack with synthetic documents and model responses."""

import argparse
import asyncio
import json
import math
import statistics
import time
from io import BytesIO
from pathlib import Path


KNOWLEDGE_BASE = "concurrent-search-benchmark"
HOT_QUERY = "BENCHHOTSPOT"
LARGE_PDF = "large-text-manual.pdf"
PICTURE_DECK = "slides-01.pptx"


def mock_server(port: int, delay: float) -> None:
    import uvicorn
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/v1/embeddings")
    async def embed(body: dict):
        await asyncio.sleep(.02)
        return {"data": [{"index": index, "embedding": [1.0, .25, .5, .75]}
                         for index, _ in enumerate(body["input"])]}

    @app.post("/v1/rerank")
    async def rerank(body: dict):
        await asyncio.sleep(.03)
        count = len(body["documents"])
        return {"results": [{"index": index, "relevance_score": (count - index) / count} for index in range(count)]}

    @app.post("/v1/chat/completions")
    async def chat(body: dict):
        evidence = json.loads(body["messages"][-1]["content"][0]["text"])
        if "draft" in evidence:
            await asyncio.sleep(.1)
            reply = json.dumps({"status": "supported", "answer": None, "image_requested": False, "matched_images": []})
        else:
            await asyncio.sleep(delay)
            reply = "The equipment manual provides the operating range [1]."
        return {"choices": [{"message": {"content": reply}, "finish_reason": "stop"}]}

    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning", access_log=False)


def fixture_documents(extra_pdfs=0):
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation
    from pptx.util import Inches
    from reportlab.pdfgen.canvas import Canvas

    from create_samples import image_bytes

    def pdf(number, pages, lines):
        buffer = BytesIO()
        canvas = Canvas(buffer, pagesize=(600, 800), invariant=True)
        for page in range(pages):
            canvas.setFont("Helvetica", 9)
            for line in range(lines):
                canvas.drawString(35, 770 - line * 24,
                                  f"{HOT_QUERY if pages > 1 else 'BenchPDF'} {number}-{page + 1}-{line + 1} "
                                  "Reference calibration and coolant operating range 20 to 25 C.")
            canvas.showPage()
        canvas.save()
        return buffer.getvalue()

    picture = image_bytes()
    for number in range(1, 15):
        doc = Document()
        doc.add_heading(f"Calibration manual {number}", 1)
        doc.add_paragraph("This synthetic manual records the coolant operating range in Celsius.")
        buffer = BytesIO()
        doc.save(buffer)
        yield f"manual-{number:02}.docx", buffer.getvalue()

        book = Workbook()
        book.active.append(["Machine", "Temperature (C)", "Pressure (bar)"])
        book.active.append([f"Equipment {number}", 25, 8])
        buffer = BytesIO()
        book.save(buffer)
        book.close()
        yield f"settings-{number:02}.xlsx", buffer.getvalue()

        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Calibration overview {number}"
        slide.shapes.add_picture(BytesIO(picture), Inches(1), Inches(2), width=Inches(3))
        buffer = BytesIO()
        deck.save(buffer)
        yield f"slides-{number:02}.pptx", buffer.getvalue()
        if number == 14:
            yield LARGE_PDF, pdf(number, 160, 30)
        else:
            yield f"reference-{number:02}.pdf", pdf(number, 1, 6)
    for number in range(extra_pdfs):
        yield f"large-text-manual-{number + 1:02}.pdf", pdf(100 + number, 160, 30)


async def seed(client, location: Path, extra_pdfs: int):
    response = await client.post("/v1/knowledge-bases", json={"id": KNOWLEDGE_BASE, "name": "并发检索压测资料"})
    fixtures = list(fixture_documents(extra_pdfs))
    tasks = {}
    if response.status_code == 409:
        listing = await client.get("/v1/documents", params={"knowledge_base_id": KNOWLEDGE_BASE, "limit": 100})
        tasks.update({item["filename"]: item["status_url"] for item in listing.raise_for_status().json()["items"]})
        if tasks.keys() - {name for name, _ in fixtures}:
            raise RuntimeError("Benchmark collection contains unexpected files")
    else:
        response.raise_for_status()
    for name, content in fixtures:
        if name in tasks:
            continue
        response = await client.post("/v1/documents", data={"knowledge_base_id": KNOWLEDGE_BASE},
                                     files={"file": (name, content)})
        response.raise_for_status()
        registered = response.json()
        if registered["deduplicated"]:
            raise RuntimeError(f"Fixture was deduplicated: {name}")
        tasks[name] = registered["status_url"]

    async def wait(name, path):
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            status = (await client.get(path)).raise_for_status().json()
            if status["status"] == "indexed":
                return status
            if status["status"] == "failed":
                raise RuntimeError(f"Fixture failed to index: {name}: {status['error']}")
            await asyncio.sleep(1)
        raise TimeoutError(f"Fixture did not finish: {name}")

    # Keep status polling light while the workers are indexing.
    large_pdf = None
    image_uri = None
    for name, path in tasks.items():
        status = await wait(name, path)
        if name == LARGE_PDF:
            large_pdf = status
        elif name == PICTURE_DECK:
            exported = (await client.get(status["outputs"]["json"])).raise_for_status().json()
            image_uri = next(element["payload"]["image_uri"] for element in exported
                             if element["type"] == "image")
    info = {"documents": len(fixtures), "pdf_pages": 160, "pdf_id": large_pdf["document_id"],
            "pdf_run_id": large_pdf["parse_run_id"], "image_uri": image_uri}
    location.write_text(json.dumps(info, indent=2), encoding="utf-8")
    return info


def measure(samples):
    ordered = sorted(samples)
    return {"requests": len(samples), "mean_ms": round(statistics.mean(samples), 2),
            "p95_ms": round(ordered[math.ceil(len(samples) * .95) - 1], 2)}


async def benchmark(client, fixture, phase, concurrency, search_scope):
    body = {"knowledge_base_id": KNOWLEDGE_BASE, "query": HOT_QUERY, "top_k": 5, "candidate_k": 20,
            "filters": {"types": ["paragraph"]}}
    if search_scope == "document":
        body["filters"]["document_ids"] = [fixture["pdf_id"]]

    async def search(mode):
        start = time.perf_counter()
        response = await client.post("/v1/search", json={**body, "mode": mode})
        elapsed = (time.perf_counter() - start) * 1000
        result = response.raise_for_status().json()
        if result["total"] != 5 or result["retrieval_method"] != "hybrid" or not result["rerank"]["applied"]:
            raise RuntimeError(f"Search returned incomplete results: {result.get('warnings')}")
        if mode == "answer" and (result["generation"]["status"] != "completed" or not result["citations"]):
            raise RuntimeError(f"Answer was not verified: {result.get('generation')}")
        return elapsed

    async def get(path, **kwargs):
        start = time.perf_counter()
        response = await client.get(path, **kwargs)
        response.raise_for_status()
        return (time.perf_counter() - start) * 1000

    report = dict(fixture)
    for _ in range(5):
        await search("search")
    if phase in {"search", "all"}:
        start = time.perf_counter()
        samples = []
        for _ in range(4):
            samples += await asyncio.gather(*(search("search") for _ in range(concurrency)))
        report[f"search_{concurrency}"] = {
            **measure(samples), "requests_per_second": round(len(samples) / (time.perf_counter() - start), 2),
            "scope": search_scope,
        }
    if phase in {"mixed", "all"}:
        for count in (30, 60):
            answers = [asyncio.create_task(search("answer")) for _ in range(count)]
            await asyncio.sleep(.4)
            documents, assets, health, replies = await asyncio.gather(
                asyncio.gather(*(get("/v1/documents", params={"knowledge_base_id": KNOWLEDGE_BASE, "limit": 10})
                                 for _ in range(5))),
                asyncio.gather(*(get(fixture["image_uri"]) for _ in range(5))),
                get("/health"), asyncio.gather(*answers),
            )
            report[f"mixed_{count}"] = {"answer": measure(replies), "documents": measure(documents),
                                       "image": measure(assets), "health_ms": round(health, 2)}
    return report


async def run(args):
    import httpx

    connections = max(128, getattr(args, "concurrency", 40))
    limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections // 2)
    async with httpx.AsyncClient(base_url=args.base_url, limits=limits, timeout=90, trust_env=False) as client:
        if args.action == "seed":
            return await seed(client, args.fixture, args.extra_pdfs)
        fixture = json.loads(args.fixture.read_text(encoding="utf-8"))
        return await benchmark(client, fixture, args.phase, args.concurrency, args.search_scope)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    mock = commands.add_parser("mock", help="Serve a test-only model gateway")
    mock.add_argument("--port", type=int, default=9000)
    mock.add_argument("--delay", type=float, default=2.0)
    for action in ("seed", "measure"):
        command = commands.add_parser(action)
        command.add_argument("--base-url", required=True, help="URL of the isolated benchmark stack")
        command.add_argument("--fixture", type=Path, required=True, help="Path for the synthetic corpus metadata")
        if action == "seed":
            command.add_argument("--extra-pdfs", type=int, default=0, help="Additional 160-page PDFs for the larger workload")
        else:
            command.add_argument("--phase", choices=("search", "mixed", "all"), default="all")
            command.add_argument("--concurrency", type=int, default=40, help="Parallel pure search requests per wave")
            command.add_argument("--search-scope", choices=("document", "knowledge-base"), default="document")
    args = parser.parse_args()
    if getattr(args, "concurrency", 40) < 1 or getattr(args, "extra_pdfs", 0) < 0:
        parser.error("concurrency must be positive and extra-pdfs cannot be negative")
    if args.action == "mock":
        mock_server(args.port, args.delay)
    else:
        print(json.dumps(asyncio.run(run(args)), indent=2))
