import asyncio
import hashlib
import json
import logging
import math
import threading

import httpx

from .config import Settings
from .model_gateway import http_pool_limits
from .process_lock import ProcessLock


logger = logging.getLogger(__name__)
RUN_BATCH_SIZE = 500


class VectorIndexUnavailable(OSError):
    def public_details(self) -> dict:
        return {"stage": "vector", "code": "vector_index_unavailable", "message": str(self),
                "retryable": True, "upstream_status": None}


class MilvusIndex:
    def __init__(self, namespace: str, settings: Settings):
        self.namespace = namespace
        self.settings = settings
        self._client_options = dict(
            base_url=settings.milvus_url.rstrip("/") + "/v2/vectordb/",
            headers={"Authorization": f"Bearer {settings.milvus_token}"} if settings.milvus_token else {},
            timeout=httpx.Timeout(25, connect=3), trust_env=False,
        )
        self.client = httpx.Client(**self._client_options)
        self.async_client: httpx.AsyncClient | None = None
        self._async_limits = http_pool_limits(settings, connection_cap=64)
        self._async_load_lock = asyncio.Lock()
        self._async_loaded: set[str] = set()
        self.loaded = set()
        self.lock = threading.Lock()
        self.init_lock_path = settings.data_dir / ".milvus-init.lock"

    def _post(self, operation: str, body: dict):
        try:
            return self._read_data(operation, self.client.post(operation, json=body))
        except httpx.HTTPError as exc:
            logger.warning("Milvus request failed operation=%s error=%s", operation, type(exc).__name__)
            raise VectorIndexUnavailable("Milvus 向量索引暂时不可用") from None

    async def _apost(self, operation: str, body: dict):
        if self.async_client is None:
            self.async_client = httpx.AsyncClient(**self._client_options, limits=self._async_limits)
        try:
            response = await self.async_client.post(operation, json=body)
        except httpx.HTTPError as exc:
            logger.warning("Milvus request failed operation=%s error=%s", operation, type(exc).__name__)
            raise VectorIndexUnavailable("Milvus 向量索引暂时不可用") from None
        return self._read_data(operation, response)

    @staticmethod
    def _read_data(operation: str, response: httpx.Response):
        try:
            response.raise_for_status()
            reply = response.json()
            code = reply["code"]
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Milvus request failed operation=%s error=%s", operation, type(exc).__name__)
            raise VectorIndexUnavailable("Milvus 向量索引暂时不可用") from None
        if code != 0:
            logger.warning("Milvus rejected operation=%s code=%s", operation, code if isinstance(code, int) else "invalid")
            raise VectorIndexUnavailable("Milvus 向量索引请求失败，请检查服务日志")
        return reply.get("data")

    async def aclose(self) -> None:
        if self.async_client is not None:
            await self.async_client.aclose()
            self.async_client = None
            self._async_load_lock = asyncio.Lock()
            self._async_loaded.clear()

    def collection(self, fingerprint: str, dimension: int) -> str:
        digest = self._embedding_hash(fingerprint, dimension)
        if self.settings.milvus_index_type == "FLAT":
            return f"{self.namespace}_{digest}"
        build = f"{self.settings.milvus_hnsw_m}:{self.settings.milvus_hnsw_ef_construction}"
        revision = hashlib.sha256(build.encode()).hexdigest()[:8]
        return f"{self.namespace}_hnsw_{digest}_{revision}"

    @staticmethod
    def _embedding_hash(fingerprint: str, dimension: int) -> str:
        return hashlib.sha256(f"{fingerprint}\n{dimension}".encode()).hexdigest()[:16]

    def matches_collection(self, name: str, fingerprint: str, dimension: int) -> bool:
        digest = self._embedding_hash(fingerprint, dimension)
        # Reads follow SQLite publication markers, including during an online rebuild.
        return name == f"{self.namespace}_{digest}" or name.startswith(f"{self.namespace}_hnsw_{digest}_")

    def is_hnsw_collection(self, collection: str) -> bool:
        return collection.startswith(f"{self.namespace}_hnsw_")

    def collections(self) -> set[str]:
        names = self._post("collections/list", {})
        if not isinstance(names, list):
            raise VectorIndexUnavailable("Milvus 返回了无效集合列表")
        return {name for name in names if isinstance(name, str) and name.startswith(self.namespace + "_")}

    def _ensure_collection(self, name: str, dimension: int, *, create: bool = True) -> None:
        with self.lock:
            if name in self.loaded:
                return
            init_lock = ProcessLock(self.init_lock_path)
            try:
                init_lock.acquire(timeout=55)
            except RuntimeError as exc:
                raise VectorIndexUnavailable("等待 Milvus 向量集合初始化超时") from exc
            try:
                if create and name not in self.collections():
                    index = {"fieldName": "embedding", "indexName": "cosine_idx", "metricType": "COSINE",
                             "indexType": "FLAT"}
                    if self.is_hnsw_collection(name):
                        index.update(indexType="HNSW", params={"M": self.settings.milvus_hnsw_m,
                                     "efConstruction": self.settings.milvus_hnsw_ef_construction})
                    self._post("collections/create", {
                        "collectionName": name,
                        "schema": {"autoID": False, "enableDynamicField": False, "fields": [
                            {"fieldName": "id", "dataType": "VarChar", "isPrimary": True,
                             "elementTypeParams": {"max_length": "100"}},
                            {"fieldName": "parse_run_id", "dataType": "VarChar",
                             "elementTypeParams": {"max_length": "64"}},
                            {"fieldName": "element_type", "dataType": "VarChar",
                             "elementTypeParams": {"max_length": "16"}},
                            {"fieldName": "embedding", "dataType": "FloatVector",
                             "elementTypeParams": {"dim": str(dimension)}},
                        ]},
                        "indexParams": [index],
                    })
                self._post("collections/load", {"collectionName": name})
                self.loaded.add(name)
            finally:
                init_lock.release()

    def upsert(self, run_id: str, fingerprint: str, entries: list[tuple[str, str, list[float]]], *,
               target_collection: str | None = None) -> str:
        dimension = len(entries[0][2])
        if dimension == 0 or any(len(vector) != dimension for _, _, vector in entries):
            raise ValueError("入库向量维度不一致")
        collection = target_collection or self.collection(fingerprint, dimension)
        if not self.matches_collection(collection, fingerprint, dimension):
            raise ValueError("Milvus 集合与写入向量维度不匹配")
        self._ensure_collection(collection, dimension, create=target_collection is None)
        batch_size = max(1, min(128, 128000 // dimension))
        for offset in range(0, len(entries), batch_size):
            batch = entries[offset:offset + batch_size]
            result = self._post("entities/upsert", {"collectionName": collection, "data": [
                {"id": chunk_id, "parse_run_id": run_id, "element_type": element_type, "embedding": vector}
                for chunk_id, element_type, vector in batch
            ]})
            if not isinstance(result, dict) or result.get("upsertCount") != len(batch):
                raise VectorIndexUnavailable("Milvus 未确认全部分块向量写入")
        return collection

    def count_run(self, collection: str, run_id: str) -> int:
        data = self._post("entities/query", {"collectionName": collection,
                          "filter": "parse_run_id == " + json.dumps(run_id), "outputFields": ["count(*)"],
                          "consistencyLevel": "Strong"})
        if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict)
                or type(data[0].get("count(*)")) is not int):
            raise VectorIndexUnavailable("Milvus 未确认分块向量可见")
        return data[0]["count(*)"]

    def drop_collection(self, collection: str) -> None:
        self._post("collections/drop", {"collectionName": collection})
        self.loaded.discard(collection)

    def search(self, collection: str, run_ids: list[str], types: list[str], vector: list[float],
               limit: int, *, excluded: dict[str, list[str]] | None = None) -> list[tuple[float, str]]:
        self._ensure_collection(collection, len(vector), create=False)
        hits = []
        for body in self._search_batches(collection, run_ids, types, vector, limit, excluded):
            hits.extend(self._decode_hits(self._post("entities/search", body)))
        return sorted(hits, key=lambda hit: (-hit[0], hit[1]))[:limit]

    async def _aensure_collection(self, name: str) -> None:
        if name not in self._async_loaded:
            async with self._async_load_lock:
                if name not in self._async_loaded:
                    # The worker creates collections before publishing runs to SQLite.
                    await self._apost("collections/load", {"collectionName": name})
                    self._async_loaded.add(name)

    async def asearch(self, collection: str, run_ids: list[str], types: list[str], vector: list[float],
                      limit: int, *, excluded: dict[str, list[str]] | None = None) -> list[tuple[float, str]]:
        await self._aensure_collection(collection)
        hits = []
        for body in self._search_batches(collection, run_ids, types, vector, limit, excluded):
            hits.extend(self._decode_hits(await self._apost("entities/search", body)))
        return sorted(hits, key=lambda hit: (-hit[0], hit[1]))[:limit]

    def _search_batches(self, collection: str, run_ids: list[str], types: list[str], vector: list[float], limit: int,
                        excluded: dict[str, list[str]] | None):
        params = {"ef": max(self.settings.milvus_hnsw_ef, limit * 4)} if self.is_hnsw_collection(collection) else {}
        for offset in range(0, len(run_ids), RUN_BATCH_SIZE):
            batch = run_ids[offset:offset + RUN_BATCH_SIZE]
            filters = ["parse_run_id in " + json.dumps(batch)]
            if types:
                filters.append("element_type in " + json.dumps(types))
            excluded_ids = [chunk_id for run_id in batch for chunk_id in (excluded or {}).get(run_id, [])]
            if excluded_ids:
                filters.append("id not in " + json.dumps(excluded_ids))
            yield {
                "collectionName": collection, "annsField": "embedding", "data": [vector],
                "filter": " and ".join(filters), "limit": limit, "consistencyLevel": self.settings.milvus_consistency_level,
                "searchParams": {"metricType": "COSINE", "params": params},
            }

    @staticmethod
    def _decode_hits(data) -> list[tuple[float, str]]:
        hits = []
        try:
            for hit in data:
                score = float(hit["distance"])
                chunk_id = hit["id"]
                if not isinstance(chunk_id, str) or not math.isfinite(score):
                    raise ValueError("Invalid hit")
                if score > 0:
                    hits.append((min(score, 1.0), chunk_id))
        except (TypeError, ValueError, KeyError) as exc:
            raise VectorIndexUnavailable("Milvus 返回了无效检索结果") from exc
        return hits

    def delete_chunks(self, collection: str, chunk_ids: list[str]) -> None:
        for offset in range(0, len(chunk_ids), RUN_BATCH_SIZE):
            self._post("entities/delete", {"collectionName": collection,
                                           "filter": "id in " + json.dumps(chunk_ids[offset:offset + RUN_BATCH_SIZE])})

    def delete_runs(self, run_ids: list[str]) -> None:
        if not run_ids:
            return
        for name in self.collections():
            self.delete_collection_runs(name, run_ids)

    def delete_collection_runs(self, collection: str, run_ids: list[str]) -> None:
        for offset in range(0, len(run_ids), RUN_BATCH_SIZE):
            self._post("entities/delete", {"collectionName": collection,
                                           "filter": "parse_run_id in " + json.dumps(run_ids[offset:offset + RUN_BATCH_SIZE])})
