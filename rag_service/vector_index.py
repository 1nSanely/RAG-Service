import hashlib
import json
import logging
import math
import threading

import httpx

from .config import Settings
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
        self.client = httpx.Client(
            base_url=settings.milvus_url.rstrip("/") + "/v2/vectordb/",
            headers={"Authorization": f"Bearer {settings.milvus_token}"} if settings.milvus_token else {},
            timeout=httpx.Timeout(25, connect=3), trust_env=False,
        )
        self.loaded = set()
        self.lock = threading.Lock()
        self.init_lock_path = settings.data_dir / ".milvus-init.lock"

    def _post(self, operation: str, body: dict):
        try:
            response = self.client.post(operation, json=body)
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

    def collection(self, fingerprint: str, dimension: int) -> str:
        digest = hashlib.sha256(f"{fingerprint}\n{dimension}".encode()).hexdigest()[:16]
        return f"{self.namespace}_{digest}"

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
                        "indexParams": [{"fieldName": "embedding", "indexName": "cosine_idx",
                                         "metricType": "COSINE", "indexType": "FLAT"}],
                    })
                self._post("collections/load", {"collectionName": name})
                self.loaded.add(name)
            finally:
                init_lock.release()

    def upsert(self, run_id: str, fingerprint: str, entries: list[tuple[str, str, list[float]]]) -> str:
        dimension = len(entries[0][2])
        if dimension == 0 or any(len(vector) != dimension for _, _, vector in entries):
            raise ValueError("入库向量维度不一致")
        collection = self.collection(fingerprint, dimension)
        self._ensure_collection(collection, dimension)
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

    def search(self, collection: str, run_ids: list[str], types: list[str], vector: list[float],
               limit: int, *, excluded: dict[str, list[str]] | None = None) -> list[tuple[float, str]]:
        self._ensure_collection(collection, len(vector), create=False)
        hits = []
        for offset in range(0, len(run_ids), RUN_BATCH_SIZE):
            batch = run_ids[offset:offset + RUN_BATCH_SIZE]
            filters = ["parse_run_id in " + json.dumps(batch)]
            if types:
                filters.append("element_type in " + json.dumps(types))
            excluded_ids = [chunk_id for run_id in batch for chunk_id in (excluded or {}).get(run_id, [])]
            if excluded_ids:
                filters.append("id not in " + json.dumps(excluded_ids))
            data = self._post("entities/search", {
                "collectionName": collection, "annsField": "embedding", "data": [vector],
                "filter": " and ".join(filters), "limit": limit, "consistencyLevel": "Strong",
                "searchParams": {"metricType": "COSINE", "params": {}},
            })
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
        return sorted(hits, key=lambda hit: (-hit[0], hit[1]))[:limit]

    def delete_chunks(self, collection: str, chunk_ids: list[str]) -> None:
        for offset in range(0, len(chunk_ids), RUN_BATCH_SIZE):
            self._post("entities/delete", {"collectionName": collection,
                                           "filter": "id in " + json.dumps(chunk_ids[offset:offset + RUN_BATCH_SIZE])})

    def delete_runs(self, run_ids: list[str]) -> None:
        if not run_ids:
            return
        for name in self.collections():
            for offset in range(0, len(run_ids), RUN_BATCH_SIZE):
                self._post("entities/delete", {"collectionName": name,
                                               "filter": "parse_run_id in " + json.dumps(run_ids[offset:offset + RUN_BATCH_SIZE])})
