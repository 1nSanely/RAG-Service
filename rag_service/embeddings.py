import hashlib
import math
import re
import threading
from collections import Counter

import httpx

from .config import Settings
from .model_gateway import arequest_model, invalid_response, request_model


def terms(text: str) -> list[str]:
    text = text.casefold()
    tokens = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text)
    for segment in re.findall(r"[\u3400-\u9fff]+", text):
        tokens.extend(segment)
        tokens.extend(segment[index:index + 2] for index in range(len(segment) - 1))
    return tokens


def normalize(vector: list[float]) -> list[float]:
    if not vector or any(not math.isfinite(value) for value in vector):
        raise ValueError("Embedding 服务返回了无效向量")
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else vector


class Embedder:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()
        self.url = settings.embedding_base_url.rstrip("/") + "/embeddings"
        self.headers = {"Authorization": f"Bearer {settings.embedding_api_key}"}
        if settings.embedding_provider == "local":
            self.fingerprint = f"local-hash-v1:{settings.embedding_dimensions}"
        else:
            endpoint = hashlib.sha256(settings.embedding_base_url.rstrip("/").encode()).hexdigest()[:12]
            self.fingerprint = f"openai-compatible:{endpoint}:{settings.embedding_model}"
            if settings.embedding_output_dimensions:
                self.fingerprint += f":dimensions={settings.embedding_output_dimensions}"

    def embed(self, texts: list[str], *, request_budget: float = 60) -> list[list[float]]:
        if self.settings.embedding_provider == "local":
            return [self._local(text) for text in texts]
        if not texts:
            return []
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(timeout=60)
            client = self._client
        output = []
        for body in self._batches(texts):
            response = request_model(lambda timeout: client.post(self.url, headers=self.headers, json=body, timeout=timeout),
                                     stage="embedding", model=self.settings.embedding_model, budget_seconds=request_budget)
            output.extend(self._decode_batch(response, len(body["input"])))
        return self._validate_dimensions(output)

    async def aembed(self, client: httpx.AsyncClient | None, texts: list[str], *,
                     request_budget: float = 60) -> list[list[float]]:
        if self.settings.embedding_provider == "local":
            return [self._local(text) for text in texts]
        if client is None:
            raise ValueError("Remote embedding requires an HTTP client")
        output = []
        for body in self._batches(texts):
            response = await arequest_model(lambda timeout: client.post(self.url, headers=self.headers, json=body, timeout=timeout),
                                            stage="embedding", model=self.settings.embedding_model, budget_seconds=request_budget)
            output.extend(self._decode_batch(response, len(body["input"])))
        return self._validate_dimensions(output)

    def close(self) -> None:
        with self._client_lock:
            if self._client is not None:
                self._client.close()
                self._client = None

    def _batches(self, texts: list[str]):
        size = self.settings.embedding_batch_size
        for offset in range(0, len(texts), size):
            body = {"model": self.settings.embedding_model, "input": texts[offset:offset + size], "encoding_format": "float"}
            if self.settings.embedding_output_dimensions:
                body["dimensions"] = self.settings.embedding_output_dimensions
            yield body

    @staticmethod
    def _decode_batch(response: httpx.Response, count: int) -> list[list[float]]:
        try:
            data = sorted(response.json()["data"], key=lambda item: item["index"])
            if [item["index"] for item in data] != list(range(count)):
                raise ValueError("Embedding 返回数量或序号不匹配")
            return [normalize(item["embedding"]) for item in data]
        except (KeyError, IndexError, TypeError, ValueError):
            raise invalid_response("embedding", "invalid_vectors") from None

    @staticmethod
    def _validate_dimensions(output: list[list[float]]) -> list[list[float]]:
        if output and len({len(vector) for vector in output}) != 1:
            raise ValueError("Embedding 向量维度不一致")
        return output

    def _local(self, text: str) -> list[float]:
        vector = [0.0] * self.settings.embedding_dimensions
        for token, count in Counter(terms(text)).items():
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest, "big") % len(vector)
            vector[index] += 1 + math.log(count)
        return normalize(vector)


def cosine_similarity(query_vector: list[float], vector: list[float]) -> float:
    if len(query_vector) != len(vector):
        raise ValueError("查询与入库向量维度不同，请使用一致的 Embedding 配置")
    return max(0.0, sum(a * b for a, b in zip(query_vector, vector)))
