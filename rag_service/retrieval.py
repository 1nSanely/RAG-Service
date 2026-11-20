"""Lexical tokenization and rank fusion, independent of model inference."""

import logging
import re
import unicodedata

import jieba


INDEX_VERSION = "jieba-0.42.1-search-v1"
RRF_K = 60
MAX_QUERY_TERMS = 64

jieba.setLogLevel(logging.WARNING)
_segmenter = jieba.Tokenizer()
_stopwords = frozenset("的 了 和 与 及 在 是 为 将 把 被 一个 这个 那个 什么 如何 怎么 多少 应该 请 请问 我 我们 是否 可以 需要 the a an of in and or to for is are was what how which please".split())
_units = r"(?:mm/s|m/min|kw|mw|w|mm|cm|um|nm|m|bar|mpa|kpa|pa|rpm|khz|hz|kg|g|v|a|°c|c|%)"


def lexical_terms(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).casefold().replace("μm", "um")
    output = []
    for match in re.finditer(r"[a-z0-9]+(?:[._/\-][a-z0-9]+)*|[\u3400-\u9fff]+", text):
        word = match.group()
        if re.match(r"[\u3400-\u9fff]", word):
            output.extend(part for part in _segmenter.cut_for_search(word, HMM=False) if part.strip() and part not in _stopwords)
        else:
            # Keep the full identifier and useful components (LASER-900, 2.5kW).
            if word not in _stopwords:
                output.append(word)
            parts = re.findall(r"[a-z]+|\d+(?:\.\d+)?", word)
            output.extend(part for part in parts if part != word and part not in _stopwords)
            if re.search(r"[a-z]", word) and re.search(r"\d", word):
                alias = re.sub(r"[-_/]", "", word)
                if alias != word:
                    output.append(alias)
    # Give spaced and attached number/unit expressions a common token.
    for match in re.finditer(r"(?<![a-z0-9_.])(\d+(?:\.\d+)?)\s*(" + _units + r")(?![a-z0-9])", text):
        # Attached ASCII units already yielded this token above. Add only the
        # missing alias, preserving equal term frequency for 8bar and 8 bar.
        if re.search(r"\s", match.group()) or re.search(r"[^a-z0-9/]+", match[2]):
            output.append(match[1] + match[2])
    return output


def _encoded(term: str) -> str:
    # ASCII tokens preserve punctuation/decimal identifiers through unicode61.
    # User text never becomes FTS query operators or syntax.
    return "x" + term.encode("utf-8").hex()


def index_text(text: str) -> str:
    return " ".join(_encoded(term) for term in lexical_terms(text))


def bm25_query(text: str) -> str:
    terms = list(dict.fromkeys(lexical_terms(text)))[:MAX_QUERY_TERMS]
    return " OR ".join('"' + _encoded(term) + '"' for term in terms)


def fuse_rankings(vector: list[tuple[float, dict]], lexical: list[tuple[float, dict]], hybrid: bool) -> list[dict]:
    merged = {}
    for source, rows in (("vector", vector), ("bm25", lexical)):
        for rank, (score, row) in enumerate(rows, start=1):
            item = merged.setdefault(row["id"], {"row": row, "ranks": {}, "vector_score": None, "bm25_score": None})
            if source not in item["ranks"]:
                item["ranks"][source] = rank
                item[source + "_score"] = score
    for item in merged.values():
        if hybrid:
            item["score"] = sum(1 / (RRF_K + rank) for rank in item["ranks"].values())
        else:
            item["score"] = item["vector_score"] if item["vector_score"] is not None else item["bm25_score"]
    return sorted(merged.values(), key=lambda item: (-item["score"], item["row"]["id"]))
