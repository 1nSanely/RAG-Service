import json
import re
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .asset_storage import BLOCK_SIZE, AssetStorageUnavailable
from .auth import AccountAuth, NO_STORE, Principal
from .config import Settings
from .conversations import ConversationConflict, ConversationCreate, ConversationNotFound, ConversationStore, ConversationTitle
from .models import Element, ImageRetryRequest, KnowledgeBaseCreate, KnowledgeBaseUpdate, SearchRequest
from .model_gateway import ModelServiceError
from .parsers import FORMATS
from .preview import PREVIEW_START, render_preview
from .service import ConfigurationConflict, GenerationUnavailable, RAGService
from .storage import DocumentConflict, ImageRetryInProgress, KnowledgeBaseConflict, KnowledgeBaseNotFound
from .retrieval import INDEX_VERSION, RRF_K
from .vector_index import VectorIndexUnavailable


def shared_resource(record: dict) -> dict:
    result = dict(record)
    result.pop("owner_id", None)
    result["can_manage"] = True
    return result


def create_initialized_app() -> FastAPI:
    return create_app(initialized=True)


def create_app(settings: Settings | None = None, *, initialized: bool = False) -> FastAPI:
    settings = settings or Settings.from_env()
    service = RAGService(settings)
    auth = AccountAuth(settings, service.store)
    conversations = ConversationStore(service.store)

    def anonymous() -> Principal:
        return Principal(None)

    if settings.require_login:
        authorize = auth.authorize
    elif settings.api_key:
        authorize = auth.authorize_key
    else:
        authorize = anonymous

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await run_in_threadpool(service.start, initialized=initialized)
        try:
            yield
        finally:
            try:
                await service.aclose()
            finally:
                await run_in_threadpool(service.close)

    app = FastAPI(
        title="RAG 知识库服务", version="0.2.0", lifespan=lifespan,
        description="Word、PDF、Excel、PPT 上传、异步解析、统一 JSON、分块向量化及来源定位。",
        docs_url=None,
        openapi_tags=[
            {"name": "运行状态", "description": "查看服务、解析 Worker、嵌入模型及可用功能。"},
            {"name": "账号", "description": "注册和登录账号，使用会话 Cookie 访问工作台。"},
            {"name": "对话", "description": "读取和管理当前账号的检索对话。"},
            {"name": "知识库", "description": "列出、创建、编辑和删除知识库。上传与检索使用已有知识库的 ID。"},
            {"name": "文档", "description": "上传文档后根据 task_id 查询状态，indexed 表示已完成索引并可检索。"},
            {"name": "检索", "description": "在上传时使用的知识库内查询，并通过返回的来源链接核对原文。"},
            {"name": "来源", "description": "读取原文件、提取图片、解析 JSON、Markdown 或带定位的预览。"},
        ],
    )
    app.state.service = service

    @app.exception_handler(KnowledgeBaseNotFound)
    async def knowledge_base_missing(request, exc):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(KnowledgeBaseConflict)
    async def knowledge_base_conflict(request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(AssetStorageUnavailable)
    async def asset_storage_unavailable(request, exc):
        return JSONResponse(status_code=503, content={"detail": str(exc)}, headers=NO_STORE)

    @app.exception_handler(ConversationNotFound)
    async def conversation_missing(request, exc):
        return JSONResponse(status_code=404, content={"detail": str(exc)}, headers=NO_STORE)

    @app.exception_handler(ConversationConflict)
    async def conversation_conflict(request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)}, headers=NO_STORE)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        if request.url.path in {"/v1/auth/register", "/v1/auth/login"}:
            return JSONResponse(status_code=422, content={"detail": "请填写用户名和密码"}, headers=NO_STORE)
        return await request_validation_exception_handler(request, exc)

    static_directory = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static_directory), name="static")

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/docs")

    @app.get("/docs", include_in_schema=False)
    def workbench():
        return FileResponse(static_directory / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api-docs", include_in_schema=False)
    def api_reference():
        return FileResponse(static_directory / "api-reference.html", headers={"Cache-Control": "no-cache"})
    router = APIRouter(prefix="/v1", dependencies=[Depends(authorize)])

    @app.get("/health", tags=["运行状态"], summary="查看服务与模型状态", description="检查 worker_alive，并查看 generation_enabled、vision_enabled 和上传限制。此接口返回公开运行信息。")
    def health():
        workers = service.worker_count()
        return {
            "status": "ok", "embedding": service.embedder.fingerprint,
            "asset_storage": settings.asset_backend,
            "vector_storage": settings.vector_backend,
            "api_workers": settings.api_workers,
            "milvus_index_type": settings.milvus_index_type if service.store.vectors else None,
            "milvus_consistency_level": settings.milvus_consistency_level if service.store.vectors else None,
            "supported_formats": [extension.lstrip(".") for extension in FORMATS],
            "source_location": "docx_block",
            "source_locations": ["docx_block", "page", "sheet_region", "slide"],
            "vision_model": settings.vision_model or None,
            "worker_alive": workers > 0, "worker_count": workers,
            "embedding_provider": settings.embedding_provider,
            "embedding_model": settings.embedding_model if settings.embedding_provider != "local" else "本地文本特征向量",
            "embedding_dimensions": (settings.embedding_dimensions if settings.embedding_provider == "local"
                                     else settings.embedding_output_dimensions or None),
            "generation_enabled": bool(settings.chat_model and settings.chat_api_key),
            "generation_model": settings.chat_model or None,
            "retrieval_methods": ["hybrid", "vector", "bm25"],
            "default_retrieval_method": "hybrid", "bm25_enabled": True,
            "bm25_tokenizer": INDEX_VERSION, "rrf_k": RRF_K,
            "rerank_enabled": service.reranker.enabled, "rerank_model": settings.rerank_model or None,
            "rerank_candidate_k": settings.rerank_candidate_k, "rerank_input_mode": "text",
            "vision_enabled": bool(settings.vision_model and settings.vision_api_key),
            "auth_required": settings.require_login or bool(settings.api_key),
            "accounts_enabled": settings.require_login,
            "service_key_enabled": bool(settings.api_key),
            "limits": {"upload_mb": settings.max_upload_mb, "pages": settings.max_document_pages,
                       "spreadsheet_cells": settings.max_spreadsheet_cells,
                       "office_unpacked_mb": settings.max_office_unpacked_mb},
        }

    @router.get("/knowledge-bases", tags=["知识库"], summary="查看全部知识库及统计")
    def knowledge_bases():
        listing = service.store.list_knowledge_bases()
        return {**listing, "items": [shared_resource(item) for item in listing["items"]]}

    @router.post("/knowledge-bases", status_code=201, tags=["知识库"], summary="创建知识库")
    def create_knowledge_base(payload: KnowledgeBaseCreate, principal: Principal = Depends(authorize)):
        item = service.store.create_knowledge_base(payload.name, payload.description, payload.id,
                                                   owner_id=principal.user["id"] if principal.user else None)
        return shared_resource(item)

    @router.get("/knowledge-bases/{knowledge_base_id}", tags=["知识库"], summary="查看知识库详情")
    def knowledge_base(knowledge_base_id: str):
        return shared_resource(service.store.knowledge_base(knowledge_base_id))

    @router.patch("/knowledge-bases/{knowledge_base_id}", tags=["知识库"], summary="修改知识库名称与说明")
    def update_knowledge_base(knowledge_base_id: str, payload: KnowledgeBaseUpdate):
        try:
            item = service.store.update_knowledge_base(knowledge_base_id, payload.model_dump(exclude_unset=True))
            return shared_resource(item)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.delete("/knowledge-bases/{knowledge_base_id}", tags=["知识库"], summary="删除知识库及全部文档",
                   description="永久删除文档、历史版本、解析资产与向量。默认知识库和有未完成任务的知识库不可删除。文件清理若被占用，会在服务重启后重试，返回 cleanup_pending=true。")
    def delete_knowledge_base(knowledge_base_id: str, confirm: str = Query(..., min_length=1, max_length=100, description="再次填写 knowledge_base_id，表示确认删除该库全部内容。")):
        try:
            return service.store.delete_knowledge_base(knowledge_base_id, confirm)
        except KnowledgeBaseConflict:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/documents", tags=["文档"], summary="查看知识库文档列表", description="返回最新任务、已发布版本、统计与分页。counts.image_vision 为图片入库统计，active_image_vision 为当前可检索批次的图片统计。")
    def documents(
        knowledge_base_id: str = Query("default", min_length=1, max_length=100, description="知识库标识"),
        limit: int = Query(50, ge=1, le=100, description="每页文档数量"),
        offset: int = Query(0, ge=0, description="跳过的文档数量"),
        q: str = Query("", max_length=256, description="匹配文档名片段。多个关键词用空格隔开，文档名需包含全部关键词。"),
    ):
        listing = service.store.list_documents(knowledge_base_id, limit, offset, q)
        return {**listing, "items": [shared_resource(item) for item in listing["items"]]}

    @router.post("/documents", status_code=202, tags=["文档"], summary="上传并解析文档",
                 description="选择文件并填写知识库标识。返回 HTTP 202 后，使用 status_url 查询进度。任务进入 indexed 后即可检索。重复文件与相同配置会复用已有任务。")
    async def upload_document(
        file: UploadFile = File(..., description="支持 DOCX、PDF、XLSX、PPTX。旧版 Office 文件请先转换。"),
        knowledge_base_id: str = Form("default", min_length=1, max_length=100, description="知识库标识，查询时使用同一个值。首次体验可使用 default。"),
        document_id: str | None = Form(None, description="留空创建文档，填写已有文档 ID 可提交更新版本。"),
        principal: Principal = Depends(authorize),
    ):
        kb = knowledge_base_id.strip()
        if not kb:
            raise HTTPException(422, "knowledge_base_id 不能为空")
        # Browsers and clients may submit Windows or POSIX path components.
        filename = (file.filename or "document.docx").replace("\\", "/").rsplit("/", 1)[-1]
        if Path(filename).suffix.lower() not in FORMATS:
            await file.close()
            raise HTTPException(415, "支持 DOCX、PDF、XLSX、PPTX，旧版 DOC、XLS、PPT 请先转换为对应的新格式")
        temp_dir = service.store.data_dir / "tmp"
        path = None
        try:
            max_bytes = settings.max_upload_bytes
            if file.size is not None and file.size > max_bytes:
                raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MiB")
            temp_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=temp_dir, suffix=Path(filename).suffix.lower(), delete=False) as target:
                path = Path(target.name)
                total = 0
                while block := await file.read(1024 * 1024):
                    total += len(block)
                    if total > max_bytes:
                        raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MiB")
                    target.write(block)
            if total == 0:
                raise HTTPException(422, "上传文件为空")
            return await run_in_threadpool(service.submit, path, filename, kb, document_id,
                                           owner_id=principal.user["id"] if principal.user else None)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            await file.close()
            if path:
                path.unlink(missing_ok=True)

    def get_run(document_id: str, task_id: str | None, version: int | None = None) -> dict:
        run = service.store.find_run(document_id, task_id, version)
        if not run:
            raise HTTPException(404, "文档、版本或任务不存在")
        return run

    @router.get("/documents/{document_id}", tags=["文档"], summary="查询文档处理进度",
                description="可通过 task_id 或 version 查询指定处理任务。indexed 表示已发布。counts.image_vision 记录识别、入库异常和素材事实统计。")
    def document_status(document_id: str, task_id: str | None = None, version: int | None = Query(None, ge=1)):
        return service.status(get_run(document_id, task_id, version))

    @router.get("/documents/{document_id}/images", tags=["文档"], summary="查看文档的图片入库明细",
                description="默认读取当前可检索批次，也可传 task_id 查历史批次。返回图片位置、资产链接、识别状态、错误码及当前批次是否正在处理图片。")
    def document_images(document_id: str, task_id: str | None = None,
                        full_caption: bool = Query(False, description="返回已保存的完整视觉描述。默认返回前 240 个字符。")):
        try:
            run = get_run(document_id, task_id) if task_id else service.store.active_document_run(document_id)
            return service.document_images(run, full_caption=full_caption)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except DocumentConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/documents/{document_id}/images/retry", tags=["文档"], summary="查看图片重试状态",
                description="in_progress 表示活动批次仍持有处理锁，可用于跟踪当前图片重试。")
    def image_retry_status(document_id: str):
        try:
            in_progress = service.store.image_retry_in_progress(document_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        return JSONResponse({"in_progress": in_progress}, headers=NO_STORE)

    @router.post("/documents/{document_id}/images/retry", tags=["文档"], summary="重试异常图片识别",
                 description="只重试活动批次的可重试异常图片，并更新相应索引与导出。同批次正在处理时返回 409 和 IMAGE_RETRY_IN_PROGRESS。")
    def retry_document_images(document_id: str, payload: ImageRetryRequest):
        try:
            return service.retry_document_images(document_id, payload)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ImageRetryInProgress as exc:
            raise HTTPException(409, {"code": "IMAGE_RETRY_IN_PROGRESS", "message": str(exc)}) from exc
        except DocumentConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ModelServiceError as exc:
            raise HTTPException(502, exc.public_details()) from exc
        except VectorIndexUnavailable as exc:
            raise HTTPException(503, exc.public_details()) from exc

    @router.delete("/documents/{document_id}", tags=["文档"], summary="删除文档及全部历史版本",
                   description="永久删除指定文档的全部版本、解析批次、原文件、图片、预览与向量。必须填写所属知识库和确认标识；有未完成入库任务时返回 409。文件清理未完成时返回 cleanup_pending=true，服务重启后重试。")
    def delete_document(
        document_id: str,
        knowledge_base_id: str = Query(..., min_length=1, max_length=100, description="文档所属知识库 ID"),
        confirm: str = Query(..., min_length=1, max_length=100, description="再次填写 document_id，表示确认删除全部历史版本"),
    ):
        try:
            return service.store.delete_document(document_id, knowledge_base_id, confirm)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except DocumentConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def snapshot(document_id: str, task_id: str | None) -> dict:
        run = get_run(document_id, task_id)
        if not run["snapshot"]:
            raise HTTPException(409, {"message": "解析结果尚未生成", "status": run["status"], "error": run["error"]})
        return json.loads(run["snapshot"])

    @router.get("/documents/{document_id}/elements", response_model=list[Element], tags=["文档"], summary="读取标准 JSON 元素",
                description="返回 paragraph、table、image 元素数组，包括 payload、目录关系与来源位置。结果尚未生成时返回 HTTP 409。")
    def document_elements(document_id: str, task_id: str | None = None):
        return snapshot(document_id, task_id)["elements"]

    @router.get("/documents/{document_id}/directory", tags=["文档"], summary="查看原始结构目录",
                description="查看章节、PDF 页面、Excel 工作表或 PPT 幻灯片的结构节点。origin 区分原生结构与生成的导航节点。")
    def document_directory(document_id: str, task_id: str | None = None):
        return snapshot(document_id, task_id)["directory"]

    @router.get("/assets/{asset_id}", tags=["来源"], summary="读取原文件与解析资产",
                description="访问上传响应、任务结果或检索结果中的资产链接。开启认证时可使用已登录会话或服务密钥。")
    def read_asset(asset_id: str, request: Request):
        asset = service.store.asset(asset_id)
        if not asset:
            raise HTTPException(404, "资产不存在")
        files = service.store.files
        try:
            size = files.size(asset)
        except FileNotFoundError as exc:
            raise HTTPException(404, "资产文件不存在") from exc
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        }
        if settings.require_login or settings.api_key:
            headers.update(NO_STORE)
        if asset["kind"] == "preview":
            with files.open(asset, length=min(size, len(PREVIEW_START))) as saved:
                current = saved.read(len(PREVIEW_START)) == PREVIEW_START.encode("ascii")
            # Historical citations refer to a specific parse run and original file version.
            run = service.store.get_run(asset["parse_run_id"])
            if run and run["snapshot"]:
                source = service.store.asset(run["source_asset_id"])
                if source:
                    is_office = Path(source["filename"]).suffix.lower() in {".pptx", ".docx"}
                    if is_office or not current:
                        stored = json.loads(run["snapshot"])
                        if is_office:
                            stored = service.office_preview(run["id"], source, stored)
                        markup = render_preview(stored["elements"], source["filename"], stored.get("canvases", {}),
                                                stored["directory"], word_preview=stored.get("word_preview"))
                        headers["Content-Disposition"] = 'inline; filename="preview.html"'
                        return HTMLResponse(markup, headers=headers)
        inline = asset["kind"] in {"preview", "elements"} or asset["content_type"] in {"image/png", "image/jpeg", "image/gif", "image/webp"}
        disposition = "inline" if inline else "attachment"
        if asset["backend"] == "local":
            return FileResponse(files.local_path(asset["path"]), media_type=asset["content_type"],
                                filename=asset["filename"], headers=headers, content_disposition_type=disposition)

        start, stop, status = 0, size, 200
        headers["Accept-Ranges"] = "bytes"
        byte_range = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", request.headers.get("range", "").strip())
        if byte_range and any(byte_range.groups()) and not request.headers.get("if-range"):
            first, last = byte_range.groups()
            if first:
                start = int(first)
                stop = min(size, int(last) + 1) if last else size
            else:
                start = max(0, size - int(last))
            if start >= stop:
                headers["Content-Range"] = f"bytes */{size}"
                return Response(status_code=416, headers=headers)
            status = 206
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
        headers["Content-Length"] = str(stop - start)
        filename = quote(asset["filename"], safe="")
        headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''{filename}"

        def stream():
            with files.open(asset, offset=start, length=stop - start if status == 206 else 0) as source:
                while block := source.read(BLOCK_SIZE):
                    yield block

        return StreamingResponse(stream(), media_type=asset["content_type"], headers=headers, status_code=status)

    async def execute_search(request: SearchRequest):
        try:
            return await service.asearch(request)
        except ConfigurationConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except GenerationUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        except VectorIndexUnavailable as exc:
            raise HTTPException(503, exc.public_details()) from exc
        except ModelServiceError as exc:
            raise HTTPException(502, exc.public_details()) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, "模型服务请求失败，请检查配置及服务端日志") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/search", tags=["检索"], summary="自然语言检索与带引用问答",
                 description=("填写 query 和已有 knowledge_base_id。默认使用向量与 BM25 双路召回和 RRF 融合。"
                              "candidate_k 控制每路候选量，top_k 控制最终数量。mode=answer 生成带引用的回答并核验原文。"
                              "images 返回可展示的原图。筛选图片或核验识别出找图意图且 images 为空时，"
                              "image_diagnostics.triggered 为 true，返回主诊断码、summary、检索过程计数、命中文档和知识库统计。"
                              "summary 同时写入 warnings。其他情况下 triggered 为 false。"))
    async def search(request: SearchRequest):
        return await execute_search(request)

    if settings.require_login:
        app.include_router(auth.router())

        @router.get("/conversations", tags=["对话"], summary="查看当前账号在指定知识库的最近对话")
        def list_conversations(knowledge_base_id: str = Query("default", min_length=1, max_length=100),
                               principal: Principal = Depends(authorize)):
            return conversations.list(principal.user_id, knowledge_base_id)

        @router.post("/conversations", status_code=201, tags=["对话"], summary="创建当前账号的对话")
        def create_conversation(payload: ConversationCreate, principal: Principal = Depends(authorize)):
            return conversations.create(principal.user_id, payload)

        @router.get("/conversations/{conversation_id}", tags=["对话"], summary="读取自己的一段对话及最近消息")
        def read_conversation(conversation_id: str, principal: Principal = Depends(authorize)):
            return conversations.get(principal.user_id, conversation_id)

        @router.patch("/conversations/{conversation_id}", tags=["对话"], summary="重命名自己的对话")
        def rename_conversation(conversation_id: str, payload: ConversationTitle,
                                principal: Principal = Depends(authorize)):
            return conversations.rename(principal.user_id, conversation_id, payload.title)

        @router.delete("/conversations/{conversation_id}", status_code=204, tags=["对话"], summary="删除自己的对话")
        def delete_conversation(conversation_id: str, principal: Principal = Depends(authorize)):
            conversations.delete(principal.user_id, conversation_id)

        @router.post("/conversations/{conversation_id}/turns/{turn_id}", tags=["对话"], summary="检索并保存提问与结果")
        async def search_conversation(conversation_id: str, turn_id: str, request: SearchRequest,
                                      principal: Principal = Depends(authorize)):
            if not turn_id or len(turn_id) > 80:
                raise HTTPException(422, "无效的检索记录标识")
            await run_in_threadpool(conversations.begin_turn, principal.user_id, conversation_id, turn_id, request,
                                    instance_id=service.instance_id)
            started = time.monotonic()
            try:
                result = await execute_search(request)
            except HTTPException as exc:
                error = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
                await run_in_threadpool(conversations.finish_turn, conversation_id, turn_id, time.monotonic() - started,
                                        error=error or "检索失败，请重试。")
                raise
            except Exception:
                await run_in_threadpool(conversations.finish_turn, conversation_id, turn_id, time.monotonic() - started,
                                        error="检索失败，请重试。")
                raise
            await run_in_threadpool(conversations.finish_turn, conversation_id, turn_id, time.monotonic() - started,
                                    result=result)
            return result

        @router.delete("/conversations/{conversation_id}/turns/{turn_id}/pending", status_code=204,
                       tags=["对话"], summary="停止等待本次检索")
        def stop_conversation_turn(conversation_id: str, turn_id: str,
                                   principal: Principal = Depends(authorize)):
            conversations.cancel_turn(principal.user_id, conversation_id, turn_id)

    app.include_router(router)
    return app
