import json
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .auth import AccountAuth, NO_STORE, Principal
from .config import Settings
from .conversations import ConversationConflict, ConversationCreate, ConversationNotFound, ConversationStore, ConversationTitle
from .models import Element, KnowledgeBaseCreate, KnowledgeBaseUpdate, SearchRequest
from .model_gateway import ModelServiceError
from .parsers import FORMATS
from .preview import PREVIEW_START, render_preview
from .service import ConfigurationConflict, GenerationUnavailable, RAGService
from .storage import DocumentConflict, KnowledgeBaseConflict, KnowledgeBaseNotFound
from .retrieval import INDEX_VERSION, RRF_K


def shared_resource(record: dict) -> dict:
    result = dict(record)
    result.pop("owner_id", None)
    result["can_manage"] = True
    return result


def create_app(settings: Settings | None = None) -> FastAPI:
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
        service.start()
        try:
            yield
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
        return {
            "status": "ok", "embedding": service.embedder.fingerprint,
            "supported_formats": [extension.lstrip(".") for extension in FORMATS],
            "source_location": "docx_block",
            "source_locations": ["docx_block", "page", "sheet_region", "slide"],
            "vision_model": settings.vision_model or None,
            "worker_alive": service.thread.is_alive(),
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
                       "spreadsheet_cells": settings.max_spreadsheet_cells},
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

    @router.get("/documents", tags=["文档"], summary="查看知识库文档列表", description="返回文档最新任务、已发布版本、统计数据与分页信息。知识库标识需与上传时一致。")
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
        temp_dir.mkdir(parents=True, exist_ok=True)
        path = None
        try:
            with tempfile.NamedTemporaryFile(dir=temp_dir, suffix=Path(filename).suffix.lower(), delete=False) as target:
                path = Path(target.name)
                total = 0
                while block := await file.read(1024 * 1024):
                    total += len(block)
                    if total > settings.max_upload_mb * 1024 * 1024:
                        raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MB")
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
                description="可通过 task_id 查看指定处理任务，或通过 version 选择原文件版本。accepted 表示排队，processing 表示处理中，indexed 表示完成，failed 包含失败原因。")
    def document_status(document_id: str, task_id: str | None = None, version: int | None = Query(None, ge=1)):
        return service.status(get_run(document_id, task_id, version))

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
    def read_asset(asset_id: str):
        asset = service.store.asset(asset_id)
        if not asset:
            raise HTTPException(404, "资产不存在")
        path = service.asset_path(asset)
        if not path.is_file():
            raise HTTPException(404, "资产文件不存在")
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        }
        if settings.require_login or settings.api_key:
            headers.update(NO_STORE)
        if asset["kind"] == "preview":
            with path.open("rb") as saved:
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
        return FileResponse(
            path, media_type=asset["content_type"], filename=asset["filename"], headers=headers,
            content_disposition_type="inline" if inline else "attachment",
        )

    def execute_search(request: SearchRequest):
        try:
            return service.search(request)
        except ConfigurationConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except GenerationUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        except ModelServiceError as exc:
            raise HTTPException(502, exc.public_details()) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, "模型服务请求失败，请检查配置及服务端日志") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/search", tags=["检索"], summary="自然语言检索与带引用问答",
                 description="填写 query 和已有 knowledge_base_id。retrieval_method 默认 hybrid，使用向量与 BM25 双路召回并通过 RRF 融合；可选 vector 或 bm25。candidate_k 控制每路候选量，top_k 控制最终数量。mode=answer 增加带引用回答。score 仅用于当前模式排序，retrieval_sources 和 retrieval_ranks 记录召回来源。images 返回已注册的文档原图及其引用编号、来源分块和 image_uri。")
    def search(request: SearchRequest):
        return execute_search(request)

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
        def search_conversation(conversation_id: str, turn_id: str, request: SearchRequest,
                                principal: Principal = Depends(authorize)):
            if not turn_id or len(turn_id) > 80:
                raise HTTPException(422, "无效的检索记录标识")
            conversations.begin_turn(principal.user_id, conversation_id, turn_id, request)
            started = time.monotonic()
            try:
                result = execute_search(request)
            except HTTPException as exc:
                error = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
                conversations.finish_turn(conversation_id, turn_id, time.monotonic() - started,
                                          error=error or "检索失败，请重试。")
                raise
            except Exception:
                conversations.finish_turn(conversation_id, turn_id, time.monotonic() - started,
                                          error="检索失败，请重试。")
                raise
            conversations.finish_turn(conversation_id, turn_id, time.monotonic() - started, result=result)
            return result

        @router.delete("/conversations/{conversation_id}/turns/{turn_id}/pending", status_code=204,
                       tags=["对话"], summary="停止等待本次检索")
        def stop_conversation_turn(conversation_id: str, turn_id: str,
                                   principal: Principal = Depends(authorize)):
            conversations.cancel_turn(principal.user_id, conversation_id, turn_id)

    app.include_router(router)
    return app
