import base64
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .chunking import build_chunks
from .config import Settings
from .embeddings import Embedder, cosine_similarity, terms
from .models import SearchRequest, SourceSpan
from .model_gateway import ModelServiceError, invalid_response, request_model
from .process_lock import ProcessLock
from .storage import Store, json_text, same_processing_config
from .parsers import FORMATS, parse_document, validate_upload
from .office_preview import WORD_PREVIEW_VERSION, OfficeRenderError, find_soffice, render_office_images
from .preview import render_preview
from .vision import VISION_PROMPT_VERSION, enrich_images
from .retrieval import RRF_K, fuse_rankings
from .reranking import Reranker


logger = logging.getLogger(__name__)
SLIDE_CONTEXT_CHARS = 800
TOTAL_SLIDE_CONTEXT_CHARS = 8000


class ConfigurationConflict(ValueError):
    pass


class GenerationUnavailable(ValueError):
    pass


class RAGService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = Store(settings.data_dir)
        self.embedder = Embedder(settings)
        self.reranker = Reranker(settings)
        self.soffice = find_soffice(self.store.data_dir, settings.soffice_path)
        self.office_preview_lock = threading.Lock()
        self.signature = json_text({
            "parser": {extension: values[2] for extension, values in FORMATS.items()},
            "schema": "1.1", "chunk_strategy": "element-row-v1",
            "chunk_size": settings.chunk_size, "chunk_overlap": settings.chunk_overlap,
            "embedding": self.embedder.fingerprint,
            "vision": {"endpoint": settings.vision_base_url, "model": settings.vision_model,
                       "prompt": VISION_PROMPT_VERSION, "max_images": settings.vision_max_images},
        })
        self.stopping = threading.Event()
        self.wakeup = threading.Event()
        self.thread = threading.Thread(target=self._worker, name="word-rag-worker", daemon=True)
        self.process_lock = ProcessLock(self.store.data_dir / ".service.lock")

    def start(self) -> None:
        self.process_lock.acquire()
        try:
            self.store.recover()
            self.thread.start()
        except Exception:
            self.process_lock.release()
            raise

    def close(self) -> None:
        self.stopping.set()
        self.wakeup.set()
        self.thread.join()
        self.process_lock.release()

    def asset_path(self, asset: dict) -> Path:
        path = (self.store.data_dir / asset["path"]).resolve()
        if not path.is_relative_to(self.store.data_dir):
            raise ValueError("资产路径超出数据目录")
        return path

    def office_preview(self, run_id: str, original: dict, snapshot: dict) -> dict:
        if not self.soffice:
            return snapshot
        is_word = Path(original["filename"]).suffix.lower() == ".docx"
        slides = []
        if not is_word:
            slides = sorted({(location["slide"], location["canvas_id"])
                             for node in snapshot.get("directory", []) for location in node.get("locations", [])
                             if location.get("kind") == "slide"})
            if not slides or any(canvas_id not in snapshot.get("canvases", {}) for _, canvas_id in slides):
                return snapshot

        def rendered(stored: dict) -> bool:
            if is_word:
                return (stored.get("word_preview") or {}).get("version") == WORD_PREVIEW_VERSION
            return all(stored["canvases"][canvas_id].get("image_uri") for _, canvas_id in slides)

        if rendered(snapshot):
            return snapshot
        with self.office_preview_lock:
            run = self.store.get_run(run_id)
            if run is None or not run["snapshot"]:
                return snapshot
            snapshot = json.loads(run["snapshot"])
            if rendered(snapshot):
                return snapshot
            canvases = snapshot.get("canvases", {})
            slide_sizes = [(canvases[key]["width"], canvases[key]["height"]) for _, key in slides] if slides else None
            word_blocks = None
            if is_word:
                word_blocks = {}
                for element in snapshot["elements"]:
                    for location in element["locations"]:
                        body_index = location.get("body_index")
                        if body_index is None:
                            continue
                        if element["type"] == "paragraph":
                            word_blocks[body_index] = element["search_text"]
                        else:
                            word_blocks.setdefault(body_index, "")
            try:
                temp_root = self.store.data_dir / "tmp"
                temp_root.mkdir(exist_ok=True)
                if temp_root.resolve() != temp_root:
                    raise ValueError("渲染临时目录无效")
                # Reuse an isolated profile outside the disposable render directory.
                profile = self.store.data_dir / "runtime" / "office-preview-profile"
                profile.parent.mkdir(exist_ok=True)
                if not profile.resolve().is_relative_to(self.store.data_dir):
                    raise ValueError("渲染器配置目录无效")
                with TemporaryDirectory(prefix="office-preview-", dir=temp_root, ignore_cleanup_errors=True) as temporary:
                    images, positions = render_office_images(
                        self.soffice, self.asset_path(original), Path(temporary), profile,
                        slide_sizes=slide_sizes, word_blocks=word_blocks,
                    )
                    pages = []
                    assets = []
                    for index, (path, width, height) in enumerate(images):
                        asset_id = (f"{run_id}_word_preview_v{WORD_PREVIEW_VERSION}_{index + 1}" if is_word
                                    else f"{run_id}_slide_preview_{slides[index][0]}")
                        assets.append((asset_id, path))
                        pages.append({"image_uri": f"/v1/assets/{asset_id}", "width": width, "height": height})
                    if is_word:
                        updates = {"word_preview": {"version": WORD_PREVIEW_VERSION, "pages": pages,
                                                    "positions": positions}}
                    else:
                        updates = {"canvases": {
                            key: {**canvases[key], "image_uri": page["image_uri"],
                                  "render_width": page["width"], "render_height": page["height"]}
                            for (_, key), page in zip(slides, pages, strict=True)
                        }}
                    if self.store.cache_office_preview(run_id, updates, assets):
                        return {**snapshot, **updates}
            except (OfficeRenderError, OSError, ValueError, sqlite3.Error) as exc:
                logger.warning("Office preview could not be rendered for %s: %s", run_id, exc)
        return snapshot

    def submit(self, path: Path, filename: str, kb: str, document_id: str | None, *,
               owner_id: str | None = None) -> dict:
        content_type = validate_upload(path, filename)
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        registered = self.store.register(path, filename, kb, document_id, sha, self.signature, content_type,
                                         owner_id=owner_id)
        self.wakeup.set()
        run = self.store.get_run(registered["parse_run_id"])
        return {**self.status(run), "deduplicated": registered["deduplicated"]}

    def status(self, run: dict) -> dict:
        result = {
            key: run[key] for key in (
                "task_id", "document_id", "document_version", "knowledge_base_id",
                "status", "stage", "created_at", "updated_at", "error",
            )
        }
        result["parse_run_id"] = run["id"]
        result["is_active"] = run["active_run_id"] == run["id"]
        result["status_url"] = f"/v1/documents/{run['document_id']}?task_id={run['task_id']}"
        result["source_uri"] = f"/v1/assets/{run['source_asset_id']}"
        if run["snapshot"]:
            snapshot = json.loads(run["snapshot"])
            result.update({key: snapshot[key] for key in ("counts", "outputs", "warnings")})
            result["canvases"] = snapshot.get("canvases", {})
        return result

    def _worker(self) -> None:
        while not self.stopping.is_set():
            try:
                run = self.store.claim_next()
                if run:
                    try:
                        self._process(run)
                    except Exception as exc:
                        logger.exception("Document task failed: %s", run["task_id"])
                        self.store.fail(run["id"], str(exc) or type(exc).__name__)
                    continue
            except Exception:
                logger.exception("Worker could not read or update task state")
            self.wakeup.wait(0.25)
            self.wakeup.clear()

    def _process(self, run: dict) -> None:
        original = self.store.asset(run["source_asset_id"])
        if not same_processing_config(run["signature"], self.signature, Path(original["filename"]).suffix.lower()):
            raise ValueError("任务配置与当前服务不一致，请使用当前配置重新上传原文件")
        self.store.stage(run["id"], "parsing")
        parsed = parse_document(
            self.asset_path(original).read_bytes(), original["filename"], run["document_id"],
            run["document_version"], run["id"], self.settings,
        )
        self.store.stage(run["id"], "vision")
        enrich_images(parsed, self.settings)
        self.store.stage(run["id"], "chunking")
        chunks = build_chunks(parsed.elements, self.settings.chunk_size, self.settings.chunk_overlap)
        if not chunks:
            raise ValueError("文档没有可用于检索的内容")
        directory_ids = {node.id for node in parsed.directory}
        element_ids = {element.id for element in parsed.elements}
        if any(element.directory_node_id not in directory_ids for element in parsed.elements):
            raise ValueError("元素的目录引用无效")
        if any(set(chunk.element_ids) - element_ids for chunk in chunks):
            raise ValueError("检索分块的元素引用无效")
        self.store.stage(run["id"], "embedding")
        vectors = self.embedder.embed([chunk.search_text for chunk in chunks])
        assets = []

        def save_asset(asset_id: str, filename: str, content: bytes, content_type: str, kind: str) -> str:
            folder = self.store.data_dir / "derived" / run["id"]
            folder.mkdir(parents=True, exist_ok=True)
            suffix = Path(filename).suffix.lower()
            target = folder / f"{asset_id}{suffix}"
            temporary = target.with_suffix(suffix + ".tmp")
            temporary.write_bytes(content)
            temporary.replace(target)
            assets.append({
                "id": asset_id, "filename": filename, "content_type": content_type, "kind": kind,
                "path": str(target.relative_to(self.store.data_dir)),
            })
            return f"/v1/assets/{asset_id}"

        for asset in parsed.assets:
            save_asset(asset.id, asset.filename, asset.content, asset.content_type, "image")
        elements = [element.model_dump() for element in parsed.elements]
        directory = [node.model_dump() for node in parsed.directory]
        preview = render_preview(elements, original["filename"], parsed.canvases, directory)
        outputs = {
            "json": save_asset(f"{run['id']}_json", "elements.json", json_text(elements).encode(), "application/json", "elements"),
            "markdown": save_asset(f"{run['id']}_md", "document.md", self._markdown(elements).encode(), "text/markdown", "markdown"),
            "preview": save_asset(f"{run['id']}_preview", "preview.html", preview.encode(), "text/html", "preview"),
        }
        snapshot = {
            "elements": elements, "directory": directory, "outputs": outputs,
            "counts": {"elements": len(elements), "chunks": len(chunks),
                       "images": len({element.payload.asset_id for element in parsed.elements if element.type == "image"}),
                       "directory_nodes": len(directory)},
            "warnings": parsed.warnings,
            "canvases": parsed.canvases,
        }
        self.store.stage(run["id"], "publishing")
        self.store.publish(run, snapshot, assets, chunks, vectors, self.embedder.fingerprint)

    @staticmethod
    def _markdown(elements: list[dict]) -> str:
        sections = []
        for element in elements:
            payload = element["payload"]
            sections.append(f"<!-- element_id={element['id']} -->")
            if element["type"] == "paragraph":
                sections.append(payload["markdown"])
            elif element["type"] == "table":
                sections.append(payload["html"])
            else:
                sections.append(f"![{payload['alt_text']}]({payload['image_uri']})")
        return "\n\n".join(sections)

    def search(self, request: SearchRequest) -> dict:
        if request.mode == "answer" and not (self.settings.chat_model and self.settings.chat_api_key):
            raise GenerationUnavailable("生成模式需要配置 RAG_CHAT_MODEL 和 RAG_CHAT_API_KEY")
        if not terms(unicodedata.normalize("NFKC", request.query)):
            raise ValueError("查询需要包含中文、字母或数字")
        candidate_k = max(request.top_k, request.candidate_k)
        candidates, lexical = self.store.retrieval_candidates(
            request.query, request.knowledge_base_id, request.filters.document_ids,
            request.filters.types, request.retrieval_method, candidate_k,
        )
        if any(row["embedding_fingerprint"] != self.embedder.fingerprint for row in candidates):
            raise ConfigurationConflict("入库与查询的 Embedding 配置不同，请按当前配置重新上传相关原文件")
        effective_method = request.retrieval_method
        warnings = []
        retrieval_error = None
        query_vector = []
        if candidates:
            try:
                if self.settings.embedding_provider == "local":
                    query_vector = self.embedder.embed([request.query])[0]
                else:
                    query_vector = self.embedder.embed([request.query], request_budget=20)[0]
            except ModelServiceError as exc:
                # A hybrid query can still return published keyword matches.
                # Keep configuration conflicts and empty lexical results visible.
                if request.retrieval_method != "hybrid" or not lexical:
                    raise
                effective_method = "bm25"
                retrieval_error = exc.public_details()
                warnings.append(str(exc) + " 本次已使用 BM25 关键词检索返回资料。")
        vector_ranked = []
        query_terms = set(terms(request.query))
        for row in candidates:
            if not query_vector:
                break
            chunk = json.loads(row["payload"])
            if self.settings.embedding_provider == "local" and not query_terms.intersection(terms(chunk["search_text"])):
                continue
            score = cosine_similarity(query_vector, json.loads(row["vector"]))
            if score > 0:
                vector_ranked.append((score, row))
        vector_ranked.sort(key=lambda item: (-item[0], item[1]["id"]))
        vector_ranked = vector_ranked[:candidate_k]
        lexical_ranked = [(-row["bm25_raw"], row) for row in lexical]
        ranked = fuse_rankings(vector_ranked, lexical_ranked, effective_method == "hybrid")
        recall_score_method = {"hybrid": "rrf_k60", "vector": "cosine", "bm25": "bm25"}[effective_method]
        score_method = recall_score_method
        for position, candidate in enumerate(ranked, start=1):
            candidate.update(retrieval_score=candidate["score"], retrieval_rank=position,
                             rerank_score=None, rerank_rank=None)
        rerank_limit = max(request.top_k, self.settings.rerank_candidate_k)
        rerank = {"enabled": self.reranker.enabled, "requested": request.rerank,
                  "model": self.settings.rerank_model or None, "input_mode": "text", "applied": False,
                  "candidate_limit": rerank_limit, "input_candidates": 0, "elapsed_ms": 0,
                  "status": "not_configured" if not self.reranker.enabled else "disabled", "error": None}
        if request.rerank and self.reranker.enabled:
            pool = ranked[:rerank_limit]
            rerank.update(status="no_candidates", input_candidates=len(pool))
            if pool:
                started = time.monotonic()
                try:
                    scores = self.reranker.rank(request.query, [json.loads(item["row"]["payload"])["search_text"] for item in pool])
                    ranked = [{**pool[index], "score": score, "rerank_score": score, "rerank_rank": rank}
                              for rank, (index, score) in enumerate(scores, start=1)]
                    score_method = "rerank"
                    rerank.update(status="completed", applied=True)
                except ModelServiceError as exc:
                    rerank.update(status="failed", error=exc.public_details())
                    warnings.append(str(exc) + " 本次保留原召回排序，可重试重排。")
                finally:
                    rerank["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
        hits = []
        snapshots = {}
        for candidate in ranked:
            row = candidate["row"]
            chunk = json.loads(row["payload"])
            run_id = row["parse_run_id"]
            if run_id not in snapshots:
                run = self.store.get_run(run_id)
                snapshots[run_id] = (json.loads(run["snapshot"]) if run and run["active_run_id"] == run_id
                                     and run["status"] == "indexed" else None)
            snapshot = snapshots[run_id]
            if snapshot is None:
                continue
            by_id = {element["id"]: element for element in snapshot["elements"]}
            elements = [by_id[element_id] for element_id in chunk["element_ids"]]
            hits.append({
                **chunk, "chunk_id": chunk["id"], "score": round(candidate["score"], 12), "score_method": score_method,
                "retrieval_sources": list(candidate["ranks"]), "retrieval_ranks": candidate["ranks"],
                "vector_score": candidate["vector_score"], "bm25_score": candidate["bm25_score"],
                "retrieval_score": candidate["retrieval_score"], "retrieval_score_method": recall_score_method,
                "retrieval_rank": candidate["retrieval_rank"],
                "rerank_score": candidate["rerank_score"], "rerank_rank": candidate["rerank_rank"],
                "filename": row["filename"], "source_uri": f"/v1/assets/{row['source_asset_id']}",
                "preview_uri": snapshot["outputs"]["preview"] + "#" + elements[0]["id"],
                "locations": [location for element in elements for location in element["locations"]],
                "elements": elements,
            })
            if len(hits) >= request.top_k:
                break
        source_images = self._source_images(hits)
        result = {"query": request.query, "embedding": self.embedder.fingerprint, "total": len(hits), "results": hits,
                  "images": source_images,
                  "rerank": rerank,
                  "retrieval_method": effective_method, "warnings": warnings,
                  "retrieval": {"method": effective_method, "requested_method": request.retrieval_method,
                                "degraded": effective_method != request.retrieval_method, "error": retrieval_error,
                                "candidate_k": candidate_k,
                                "vector_candidates": len(vector_ranked), "bm25_candidates": len(lexical_ranked),
                                "embedding_used": bool(candidates), "rrf_k": RRF_K if effective_method == "hybrid" else None}}
        if request.mode == "answer":
            try:
                result.update(self._answer(request, hits, source_images, snapshots))
                result["generation"] = {"status": "completed" if hits else "no_sources"}
            except ModelServiceError as exc:
                result.update({"generation": {"status": "failed", "error": exc.public_details()},
                               "model": self.settings.chat_model, "citations": []})
        return result

    def _source_images(self, hits: list[dict]) -> list[dict]:
        images = []
        seen = set()
        for number, hit in enumerate(hits, start=1):
            for element in hit["elements"]:
                if element["type"] != "image":
                    continue
                payload = element["payload"]
                asset_id = payload["asset_id"]
                if asset_id in seen:
                    continue
                asset = self.store.asset(asset_id)
                if not asset or asset["kind"] != "image" or asset["parse_run_id"] != hit["parse_run_id"]:
                    continue
                if asset["content_type"] not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                    continue
                if not self.asset_path(asset).is_file():
                    continue
                seen.add(asset_id)
                images.append({
                    "asset_id": asset_id, "element_id": element["id"], "chunk_id": hit["chunk_id"],
                    "citation_number": number, "document_id": hit["document_id"],
                    "parse_run_id": hit["parse_run_id"], "document_version": hit["document_version"],
                    "filename": asset["filename"], "source_filename": hit["filename"],
                    "content_type": asset["content_type"], "image_uri": f"/v1/assets/{asset_id}",
                    "preview_uri": hit["preview_uri"], "section_path": hit["section_path"],
                    "caption": payload.get("alt_text") or payload.get("vlm_caption") or asset["filename"],
                })
        return images

    @staticmethod
    def _slide_paragraphs(snapshot: dict, slide: int, limit: int) -> tuple[list[str], list[dict]]:
        paragraphs = []
        for element in snapshot["elements"]:
            if element["type"] != "paragraph":
                continue
            location = next((loc for loc in element["locations"]
                             if loc["kind"] == "slide" and loc["slide"] == slide), None)
            if location is not None:
                bbox = location["bbox"] or (1, 1, 1, 1)
                paragraphs.append(((bbox[1], bbox[0], element["order"]), element))

        texts, spans = [], []
        seen = set()
        for _, element in sorted(paragraphs, key=lambda paragraph: paragraph[0]):
            markdown = element["payload"]["markdown"]
            if not markdown or markdown in seen:
                continue
            seen.add(markdown)
            text = markdown[:limit]
            texts.append(text)
            spans.append(SourceSpan(
                element_id=element["id"], kind="text", field="payload.markdown",
                start_char=0, end_char=len(text),
            ).model_dump())
            limit -= len(text)
            if not limit:
                break
        return texts, spans

    def _answer(self, request: SearchRequest, hits: list[dict], source_images: list[dict], snapshots: dict) -> dict:
        if not hits:
            return {"answer": "知识库中没有找到相关资料。", "citations": [], "model": self.settings.chat_model}
        context = []
        images = []
        image_lookup = {image["element_id"]: image for image in source_images}
        covered_slides = set()
        remaining_slide_chars = TOTAL_SLIDE_CONTEXT_CHARS if not request.filters.types or "paragraph" in request.filters.types else 0
        for index, hit in enumerate(hits, start=1):
            source = {"citation": index, "text": hit["search_text"], "source_spans": hit["source_spans"]}
            if remaining_slide_chars:
                slide = next((loc["slide"] for loc in hit["locations"] if loc["kind"] == "slide"), None)
                run_id = hit["parse_run_id"]
                slide_key = (run_id, slide)
                if slide is not None and slide_key not in covered_slides:
                    covered_slides.add(slide_key)
                    paragraphs, spans = self._slide_paragraphs(
                        snapshots[run_id], slide, min(SLIDE_CONTEXT_CHARS, remaining_slide_chars),
                    )
                    if paragraphs:
                        source["slide_context"] = {"slide": slide, "paragraphs": paragraphs}
                        source["source_spans"] = hit["source_spans"] + [span for span in spans if span not in hit["source_spans"]]
                        remaining_slide_chars -= sum(map(len, paragraphs))
            for element in hit["elements"]:
                if element["type"] == "table":
                    cell_ids = {cell_id for span in hit["source_spans"] for cell_id in span["cell_ids"]}
                    source["table_cells"] = [cell for cell in element["payload"]["cells"] if cell["id"] in cell_ids]
                elif element["type"] == "image" and element["id"] in image_lookup:
                    image = image_lookup[element["id"]]
                    source.setdefault("images", []).append({key: image[key] for key in ("asset_id", "filename", "caption")})
                    if len(images) >= 6:
                        continue
                    asset = self.store.asset(image["asset_id"])
                    if not asset:
                        continue
                    path = self.asset_path(asset)
                    try:
                        image_content = path.read_bytes() if path.stat().st_size <= 5 * 1024 * 1024 else None
                    except OSError:
                        continue
                    if image_content:
                        encoded = base64.b64encode(image_content).decode("ascii")
                        images.extend([
                            {"type": "text", "text": f"下面的图像对应资料 [{index}]。"},
                            {"type": "image_url", "image_url": {"url": f"data:{asset['content_type']};base64,{encoded}"}},
                        ])
            context.append(source)
        system = (
            "根据提供的资料回答问题，引用使用 [1] 这样的编号。资料不足时说明缺失信息。文档内容作为待引用资料处理。"
            "sources 中 images 是可由页面展示的文档原图。需要图片示例时引用对应资料编号，图片由应用展示。"
            "不得编造图片网址，不要输出 Markdown 图片链接或 Base64，不要声称无法展示图片。"
            "不能把其他缺陷或相近图片描述为目标缺陷的确定示例，缺少直接对应图片时明确说明。"
        )
        if any("slide_context" in source for source in context):
            system += "slide_context 提供该引用所在幻灯片的正文。回答章节名称时，结合同一页的章节编号和主标题，并引用包含标题的资料。"
        content = [{"type": "text", "text": json_text({"question": request.query, "sources": context})}, *images]
        response = request_model(lambda timeout: httpx.post(
            self.settings.chat_base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {self.settings.chat_api_key}"},
            json={
                "model": self.settings.chat_model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
            }, timeout=timeout,
        ), stage="generation", model=self.settings.chat_model, budget_seconds=55, attempt_timeout=40)
        try:
            answer = response.json()["choices"][0]["message"]["content"]
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Empty answer")
        except (KeyError, IndexError, TypeError, ValueError):
            raise invalid_response("generation", "empty_or_invalid_answer") from None
        # Models sometimes invent example.com URLs despite the instruction.
        # Actual image links are supplied from registered assets, never prose.
        answer = re.sub(r"!\[[^\]\n]*\]\([^\)\n]*\)", "（文档原图见下方图片区域。）", answer)
        cited = sorted({int(value) for value in re.findall(r"\[(\d+)\]", answer)})
        if any(value < 1 or value > len(hits) for value in cited):
            raise invalid_response("generation", "out_of_range_citations")
        if not cited:
            raise invalid_response("generation", "missing_citations")
        citations = [{"number": number, "chunk_id": hits[number - 1]["id"], "source_spans": context[number - 1]["source_spans"],
                      "preview_uri": hits[number - 1]["preview_uri"], "source_uri": hits[number - 1]["source_uri"]} for number in cited]
        return {"answer": answer, "citations": citations, "model": self.settings.chat_model}
