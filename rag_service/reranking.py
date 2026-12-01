"""Text reranking through the SiliconFlow-compatible /rerank endpoint."""

import math

import httpx

from .config import Settings
from .model_gateway import arequest_model, invalid_response, request_model


class Reranker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.enabled = bool(settings.rerank_model and settings.rerank_api_key)
        self.url = settings.rerank_base_url.rstrip("/") + "/rerank"
        self.headers = {"Authorization": f"Bearer {settings.rerank_api_key}"}

    def rank(self, query: str, documents: list[str]) -> list[tuple[int, float]]:
        if not documents:
            return []
        body = self._body(query, documents)
        response = request_model(lambda timeout: httpx.post(self.url, headers=self.headers, json=body, timeout=timeout),
                                 stage="rerank", model=self.settings.rerank_model,
                                 budget_seconds=self.settings.rerank_timeout_seconds,
                                 attempt_timeout=self.settings.rerank_timeout_seconds)
        return self._decode_ranks(response, len(documents))

    async def arank(self, client: httpx.AsyncClient, query: str, documents: list[str]) -> list[tuple[int, float]]:
        if not documents:
            return []
        body = self._body(query, documents)
        response = await arequest_model(lambda timeout: client.post(self.url, headers=self.headers, json=body, timeout=timeout),
                                        stage="rerank", model=self.settings.rerank_model,
                                        budget_seconds=self.settings.rerank_timeout_seconds,
                                        attempt_timeout=self.settings.rerank_timeout_seconds)
        return self._decode_ranks(response, len(documents))

    def _body(self, query: str, documents: list[str]) -> dict:
        body = {"model": self.settings.rerank_model, "query": query, "documents": documents,
                "top_n": len(documents), "return_documents": False}
        if self.settings.rerank_model.startswith("Qwen/Qwen3-Reranker-"):
            body["instruction"] = "根据用户问题评价候选资料能否直接回答问题。结合章节主题、具体缺陷名称、型号、数值和单位判断相关性，不要把外观相似但属于其他缺陷类别的描述混为一类。"
        return body

    @staticmethod
    def _decode_ranks(response: httpx.Response, count: int) -> list[tuple[int, float]]:
        try:
            results = response.json()["results"]
            if not isinstance(results, list) or len(results) != count:
                raise ValueError("Incomplete ranking")
            seen = set()
            ranked = []
            for item in results:
                index = item["index"]
                score = item["relevance_score"]
                if type(index) is not int or index < 0 or index >= count or index in seen:
                    raise ValueError("Invalid ranking index")
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                    raise ValueError("Invalid ranking score")
                seen.add(index)
                ranked.append((index, float(score)))
        except (KeyError, IndexError, TypeError, ValueError):
            raise invalid_response("rerank", "invalid_or_incomplete_ranking") from None
        # Preserve incoming recall order when the model gives equal scores.
        return sorted(ranked, key=lambda item: (-item[1], item[0]))
