import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from rag_service.api import create_app
from rag_service.config import Settings
from rag_service.conversations import ConversationStore
from rag_service.init_service import initialize
from rag_service.model_gateway import ModelServiceError, arequest_model
from rag_service.models import ImageRetryRequest, SearchRequest
from rag_service.process_lock import ProcessLock
from rag_service.search_cache import RunSearchCache, RunSearchView
from rag_service.service import RAGService
from scripts.create_samples import image_bytes, ppt_bytes
from test_image_diagnostics import document_with_images, picture, vision_reply
from test_service import verification_reply, word_bytes


class RunSearchCacheTests(unittest.TestCase):
    @staticmethod
    def snapshot(text="one"):
        return json.dumps({"outputs": {"preview": "/v1/assets/preview"}, "elements": [
            {"id": "e", "type": "paragraph", "locations": [], "payload": {"markdown": text}},
        ]})

    def test_lru_entry_and_byte_limits_and_oversize_rejection(self):
        raw = self.snapshot()
        size = RunSearchView.from_snapshot("a", raw).approx_bytes
        revision = "elements.json"
        for cache in (RunSearchCache(2, size * 10), RunSearchCache(10, size * 2)):
            a = cache.get_or_load("a", revision, lambda: raw)
            b = cache.get_or_load("b", revision, lambda: raw)
            self.assertIs(cache.get_or_load("a", revision, lambda: self.fail("reloaded a")), a)
            cache.get_or_load("c", revision, lambda: raw)
            cache.get_or_load("large", revision, lambda: self.snapshot("x" * size * 3))
            self.assertIs(cache.get_or_load("a", revision, lambda: self.fail("oversized snapshot evicted a")), a)
            self.assertIsNot(cache.get_or_load("b", revision, lambda: raw), b)
            cache.invalidate(("b",))
            self.assertEqual(cache.get_or_load("b", revision, lambda: self.snapshot("new")).elements_by_id["e"]["payload"]["markdown"], "new")

    def test_cached_view_is_revision_bound_and_can_be_disabled(self):
        old, new = "old.json", "new.json"
        cache = RunSearchCache(2, 100000)
        view = cache.get_or_load("run", old, self.snapshot)
        refreshed = cache.get_or_load("run", new, lambda: self.snapshot("new"))
        self.assertIsNot(view, refreshed)
        self.assertEqual(refreshed.elements_by_id["e"]["payload"]["markdown"], "new")
        for disabled in (RunSearchCache(0, 100000), RunSearchCache(2, 0)):
            self.assertIsNot(disabled.get_or_load("run", new, self.snapshot),
                             disabled.get_or_load("run", new, self.snapshot))

    def test_cold_load_is_shared_across_threads(self):
        cache = RunSearchCache(10, 100000)
        revision = "elements.json"
        barrier = Barrier(10, timeout=5)
        loaded = []

        def load():
            loaded.append(True)
            time.sleep(.02)
            return self.snapshot()

        def lookup(_):
            barrier.wait()
            return cache.get_or_load("shared-run", revision, load)

        with ThreadPoolExecutor(max_workers=10) as pool:
            views = list(pool.map(lookup, range(10)))
        self.assertEqual(len(loaded), 1)
        self.assertTrue(all(view is views[0] for view in views))


class SearchCacheIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = Settings(data_dir=root, vision_model="fixture-vision", vision_api_key="fixture-key")
        self.app = create_app(self.settings)
        self.client = self.enterContext(TestClient(self.app))
        self.store = self.app.state.service.store

    def upload(self, content, document_id=None):
        added = self.client.post("/v1/documents", files={"file": ("fixture.docx", content)},
                                 data={"document_id": document_id} if document_id else None)
        self.assertEqual(added.status_code, 202, added.text)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.client.get(added.json()["status_url"]).json()
            if result["status"] in {"indexed", "failed"}:
                self.assertEqual(result["status"], "indexed", result)
                return result
            time.sleep(.02)
        self.fail("Upload never became searchable")

    def search(self, query):
        response = self.client.post("/v1/search", json={"query": query, "retrieval_method": "bm25", "rerank": False})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["results"]

    def test_hot_search_loads_and_decodes_once_and_excludes_old_or_deleted_runs(self):
        first = self.upload(word_bytes("FIRSTSEARCHCACHE"))
        with patch.object(self.store, "read_search_snapshot", wraps=self.store.read_search_snapshot) as read, \
                patch.object(RunSearchView, "from_snapshot", wraps=RunSearchView.from_snapshot) as decode:
            for _ in range(10):
                self.assertEqual(self.search("FIRSTSEARCHCACHE")[0]["parse_run_id"], first["parse_run_id"])
            self.assertEqual((read.call_count, decode.call_count), (1, 1))
            second = self.upload(word_bytes("SECONDSEARCHCACHE"), first["document_id"])
            self.assertEqual(self.search("FIRSTSEARCHCACHE"), [])
            self.assertEqual(self.search("SECONDSEARCHCACHE")[0]["parse_run_id"], second["parse_run_id"])
            self.assertEqual((read.call_count, decode.call_count), (2, 2))
            response = self.client.delete(f"/v1/documents/{first['document_id']}", params={
                "knowledge_base_id": "default", "confirm": first["document_id"],
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.search("SECONDSEARCHCACHE"), [])
            self.assertEqual((read.call_count, decode.call_count), (2, 2))

    def test_external_image_retry_refreshes_cached_view_for_the_same_run(self):
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("...")):
            document = self.upload(document_with_images([picture("red")]))
        self.assertEqual(self.search("DOCUMENTFACT")[0]["parse_run_id"], document["parse_run_id"])
        other_service = RAGService(self.settings)
        self.addCleanup(other_service.close)
        with patch("rag_service.vision.httpx.post", return_value=vision_reply("CACHEIMAGEUPDATE")):
            retried = other_service.retry_document_images(document["document_id"], ImageRetryRequest())
        self.assertEqual(retried["succeeded"], 1)
        result = self.search("CACHEIMAGEUPDATE")[0]
        self.assertEqual(result["parse_run_id"], document["parse_run_id"])
        self.assertEqual(result["elements"][0]["payload"]["vlm_caption"], "CACHEIMAGEUPDATE")

    def test_direct_synchronous_search_still_uses_the_shared_cache_and_response(self):
        self.upload(word_bytes("SYNCDIRECTCACHE"))
        request = SearchRequest(query="SYNCDIRECTCACHE", retrieval_method="bm25", rerank=False)
        service = self.app.state.service
        with patch.object(self.store, "read_search_snapshot", wraps=self.store.read_search_snapshot) as read:
            self.assertEqual(service.search(request)["results"], self.search(request.query))
            read.assert_called_once()


class MultiApiTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = Settings(data_dir=self.root, embedded_worker=False, api_workers=2, require_login=True)

    def test_embedded_worker_rejects_multiple_api_workers(self):
        with self.assertRaisesRegex(ValueError, "RAG_API_WORKERS.*RAG_EMBEDDED_WORKER=false"):
            Settings(data_dir=self.root, api_workers=2)

    def test_initializer_respects_the_running_legacy_api_lock(self):
        with ProcessLock(self.root / ".service.lock").held(), self.assertRaisesRegex(RuntimeError, "数据目录"):
            initialize(self.settings)

    def test_starting_another_api_keeps_the_live_turn_and_recovers_the_dead_owner(self):
        first = create_app(self.settings)
        first_service = first.state.service
        waiting = Event()
        release = Event()

        async def search(_):
            waiting.set()
            if not await asyncio.to_thread(release.wait, 10):
                self.fail("The test did not release the pending turn")
            return {"results": []}

        turn_path = "/v1/conversations/shared-api-check/turns/"
        body = {"query": "Lifecycle example"}
        with TestClient(first) as client:
            user = client.post("/v1/auth/register", json={"username": "Lifecycle", "password": "test-pass-long"})
            self.assertEqual(user.status_code, 201, user.text)
            self.assertEqual(client.post("/v1/conversations", json={"id": "shared-api-check", "title": "Lifecycle"}).status_code, 201)
            with patch.object(first_service, "asearch", side_effect=search), ThreadPoolExecutor(1) as executor:
                pending = executor.submit(client.post, turn_path + "live", json=body)
                try:
                    self.assertTrue(waiting.wait(10))
                    second = create_app(self.settings, initialized=True)
                    with TestClient(second) as observer:
                        response = observer.get("/v1/conversations/shared-api-check",
                                                headers={"Cookie": f"rag_session={client.cookies['rag_session']}"})
                        self.assertEqual(response.json()["turns"][0]["status"], "pending")
                        self.assertEqual(second.state.service.store.active_apis(), 2)
                finally:
                    release.set()
                self.assertEqual(pending.result(10).status_code, 200)

            conversations = ConversationStore(first_service.store)
            conversations.begin_turn(user.json()["id"], "shared-api-check", "orphan", SearchRequest(**body),
                                     instance_id=first_service.instance_id)

        with TestClient(create_app(self.settings, initialized=True)):
            with first_service.store.connect() as db:
                states = dict(db.execute("SELECT id,status FROM conversation_turns"))
        self.assertEqual(states, {"live": "complete", "orphan": "failed"})

    def test_word_and_powerpoint_render_in_parallel_and_use_one_render_per_run(self):
        first, second = RAGService(self.settings), RAGService(self.settings)
        for api in (first, second):
            self.addCleanup(api.close)
            api.start()
            api.soffice = "fixture-renderer"

        def indexed(filename, content):
            path = self.root / filename
            path.write_bytes(content)
            registered = first.submit(path, filename, "default", None)
            with first.store.claim_next() as run:
                first._process(run)
            run_id = registered["parse_run_id"]
            run = first.store.get_run(run_id)
            return run_id, first.store.asset(run["source_asset_id"]), json.loads(run["snapshot"])

        word = indexed("concurrent.docx", word_bytes())
        slides = indexed("concurrent.pptx", ppt_bytes())
        rendering = Barrier(2, timeout=10)
        profiles = []

        def render(executable, source, work_dir, profile, *, slide_sizes, word_blocks):
            self.assertEqual(profile.parent, work_dir)
            profiles.append(profile)
            rendering.wait()
            path = work_dir / "page.png"
            path.write_bytes(image_bytes())
            return [(path, 320, 120)], {}

        with patch("rag_service.service.render_office_images", side_effect=render) as renderer, ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(api.office_preview, *fixture) for fixture in (word, slides) for api in (first, second)]
            first_word, second_word, first_slides, second_slides = [future.result(15) for future in futures]
        self.assertEqual(renderer.call_count, 2)
        self.assertEqual(len(set(profiles)), 2)
        self.assertEqual(first_word["word_preview"], second_word["word_preview"])
        self.assertEqual(first_slides["canvases"], second_slides["canvases"])
        stored = second.store.asset(f"{slides[0]}_slide_preview_1")
        self.assertGreater(second.store.files.size(stored), 0)


class AsyncModelGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_rate_limit_and_read_timeout_and_closes_failed_response(self):
        request = httpx.Request("POST", "http://models.test/embeddings")
        throttled = httpx.Response(429, headers={"Retry-After": ".5"}, request=request)
        ok = httpx.Response(200, request=request)
        send = AsyncMock(side_effect=[throttled, httpx.ReadTimeout("provider detail"), ok])
        with patch("rag_service.model_gateway.asyncio.sleep") as sleep, \
                patch.object(throttled, "aclose", wraps=throttled.aclose) as close, \
                self.assertLogs("rag_service.model_gateway", "WARNING") as logs:
            self.assertIs(await arequest_model(send, stage="embedding", model="fixture"), ok)
        self.assertEqual(send.await_count, 3)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [.5, .8])
        close.assert_awaited_once()
        self.assertNotIn("provider detail", " ".join(logs.output))

    async def test_total_budget_bounds_async_wait(self):
        async def hang(_):
            await asyncio.Event().wait()

        send = AsyncMock(side_effect=hang)
        with self.assertLogs("rag_service.model_gateway", "WARNING"), self.assertRaises(ModelServiceError) as caught:
            await arequest_model(send, stage="generation", model="fixture", budget_seconds=.02)
        self.assertEqual(caught.exception.public_details()["code"], "timeout")
        send.assert_awaited_once()


class AsyncSearchTests(unittest.IsolatedAsyncioTestCase):
    def new_app(self, **settings):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return create_app(Settings(data_dir=directory, chat_model="fixture-chat", chat_api_key="fixture-key",
                                   **settings))

    async def upload(self, client, content):
        response = await client.post("/v1/documents", files={"file": ("fixture.docx", content)})
        self.assertEqual(response.status_code, 202, response.text)
        async with asyncio.timeout(10):
            while True:
                status = (await client.get(response.json()["status_url"])).json()
                if status["status"] in {"indexed", "failed"}:
                    self.assertEqual(status["status"], "indexed", status)
                    return status
                await asyncio.sleep(.02)

    @staticmethod
    def client(app):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://service.test")

    @staticmethod
    def draft():
        return httpx.Response(200, json={"choices": [{"message": {"content": "Answer [1]."}}]})

    async def test_sixty_slow_answers_leave_health_list_and_image_responsive(self):
        asyncio.get_running_loop().set_debug(False)
        app = self.new_app()
        all_waiting = asyncio.Event()
        generation_calls = 0

        async def respond(request):
            nonlocal generation_calls
            content = json.loads(request.content)["messages"][1]["content"][0]["text"]
            if "draft" in json.loads(content):
                return verification_reply()
            generation_calls += 1
            if generation_calls == 60:
                all_waiting.set()
            await all_waiting.wait()
            await asyncio.sleep(2)
            return self.draft()

        mock_chat = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        app.state.service._model_clients["chat"] = mock_chat
        async with app.router.lifespan_context(app), self.client(app) as client:
            indexed = await self.upload(client, document_with_images([picture("blue")]))
            exported = (await client.get(indexed["outputs"]["json"])).json()
            image_uri = next(element["payload"]["image_uri"] for element in exported
                             if element["type"] == "image")
            body = {"query": "DOCUMENTFACT", "mode": "answer", "retrieval_method": "bm25", "rerank": False}
            started = time.perf_counter()
            answers = [asyncio.create_task(client.post("/v1/search", json=body)) for _ in range(60)]

            async def check(path):
                tick = time.perf_counter()
                response = await client.get(path)
                self.assertEqual(response.status_code, 200)
                return time.perf_counter() - tick

            try:
                await asyncio.wait_for(all_waiting.wait(), timeout=4)
                times = await asyncio.gather(*(check(path) for path in ("/health", "/v1/documents", image_uri)))
                self.assertTrue(all(not answer.done() for answer in answers))
                self.assertLess(max(times), .2, times)
                responses = await asyncio.gather(*answers)
                self.assertLess(time.perf_counter() - started, 4)
                self.assertTrue(all(response.status_code == 200 and response.json()["generation"]["status"] == "completed"
                                    for response in responses))
            finally:
                await asyncio.gather(*answers, return_exceptions=True)
        self.assertTrue(mock_chat.is_closed)

    async def test_twenty_requests_reuse_separate_model_and_milvus_pools_and_close_them(self):
        app = self.new_app(embedding_provider="openai-compatible", embedding_api_key="fixture-key",
                           embedding_base_url="http://embedding.test/v1", rerank_model="fixture-rerank",
                           rerank_api_key="fixture-key", rerank_base_url="http://rerank.test/v1",
                           chat_base_url="http://chat.test/v1", vector_backend="milvus", milvus_url="http://milvus.test")
        service = app.state.service
        index = service.store.vectors
        operations = []
        pools = []

        def embedding(body):
            return httpx.Response(200, json={"data": [{"index": n, "embedding": [1., 0.]}
                                                      for n, _ in enumerate(body["input"])]})

        sync_embedding = httpx.Client(transport=httpx.MockTransport(lambda request: embedding(json.loads(request.content))))
        service.embedder._client = sync_embedding
        factory = httpx.AsyncClient
        self.enterContext(patch.object(index, "collections", return_value=set()))
        self.enterContext(patch.object(index, "upsert", side_effect=lambda _run, fingerprint, entries: index.collection(
            fingerprint, len(entries[0][2]))))
        async with app.router.lifespan_context(app), self.client(app) as client:
            await self.upload(client, word_bytes("POOLREUSE"))
            with service.store.connect() as db:
                chunk_id = db.execute("SELECT id FROM chunks WHERE payload LIKE '%POOLREUSE%'").fetchone()[0]

            async def respond(request):
                path = request.url.path
                operations.append((request.url.host, path))
                if path.endswith("/collections/load"):
                    await asyncio.sleep(.02)
                    return httpx.Response(200, json={"code": 0})
                if path.endswith("/entities/search"):
                    return httpx.Response(200, json={"code": 0, "data": [{"id": chunk_id, "distance": .9}]})
                body = json.loads(request.content)
                if path == "/v1/embeddings":
                    return embedding(body)
                if path == "/v1/rerank":
                    return httpx.Response(200, json={"results": [{"index": n, "relevance_score": .9}
                                                                 for n, _ in enumerate(body["documents"])]})
                if path == "/v1/chat/completions":
                    evidence = json.loads(body["messages"][1]["content"][0]["text"])
                    return verification_reply() if "draft" in evidence else self.draft()
                self.fail(f"Unexpected request path: {path}")

            def new_pool(**options):
                pooled_client = factory(transport=httpx.MockTransport(respond), **options)
                pools.append((pooled_client, options))
                return pooled_client

            body = {"query": "POOLREUSE", "mode": "answer", "retrieval_method": "vector"}
            with patch.object(httpx, "AsyncClient", side_effect=new_pool), \
                    patch.object(index, "search", side_effect=AssertionError("Blocking Milvus search")):
                responses = await asyncio.gather(*(client.post("/v1/search", json=body) for _ in range(2)))
                for _ in range(18):
                    responses.append(await client.post("/v1/search", json=body))
            for response in responses:
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertTrue(result["rerank"]["applied"])
                self.assertEqual(result["generation"]["status"], "completed")
            self.assertEqual(len(pools), 4)
            self.assertEqual(operations.count(("embedding.test", "/v1/embeddings")), 20)
            self.assertEqual(operations.count(("rerank.test", "/v1/rerank")), 20)
            self.assertEqual(operations.count(("chat.test", "/v1/chat/completions")), 40)
            self.assertEqual(operations.count(("milvus.test", "/v2/vectordb/collections/load")), 1)
            self.assertEqual(operations.count(("milvus.test", "/v2/vectordb/entities/search")), 20)
            self.assertFalse(next(options["trust_env"] for _, options in pools if "base_url" in options))
        self.assertTrue(all(client.is_closed for client, _ in pools))
        self.assertTrue(sync_embedding.is_closed)

    async def test_cancelled_conversation_turn_stays_cancelled_after_model_returns(self):
        app = self.new_app(require_login=True)
        model_waiting, release = asyncio.Event(), asyncio.Event()

        async def respond(request):
            content = json.loads(request.content)["messages"][1]["content"][0]["text"]
            if "draft" in json.loads(content):
                return verification_reply()
            model_waiting.set()
            await release.wait()
            return self.draft()

        app.state.service._model_clients["chat"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        async with app.router.lifespan_context(app), self.client(app) as client:
            response = await client.post("/v1/auth/register", json={"username": "AsyncUser", "password": "fixture-password"})
            self.assertEqual(response.status_code, 201, response.text)
            await self.upload(client, word_bytes("CANCELTURN"))
            response = await client.post("/v1/conversations", json={"id": "cancel-case", "title": "Cancelled turn"})
            self.assertEqual(response.status_code, 201, response.text)
            path = "/v1/conversations/cancel-case"
            turn = path + "/turns/first"
            query = {"query": "CANCELTURN", "mode": "answer", "retrieval_method": "bm25"}
            pending = asyncio.create_task(client.post(turn, json=query))
            try:
                await asyncio.wait_for(model_waiting.wait(), timeout=4)
                self.assertEqual((await client.delete(turn + "/pending")).status_code, 204)
            finally:
                release.set()
                result = await pending
            self.assertEqual(result.json()["generation"]["status"], "completed")
            stored = (await client.get(path)).json()["turns"][0]
            self.assertEqual(stored["status"], "cancelled")
            self.assertIsNone(stored["result"])
