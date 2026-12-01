"""Compare FLAT and HNSW on a synthetic corpus in an isolated Milvus instance."""

import argparse
import asyncio
import json
import math
import random
import statistics
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from rag_service.config import Settings
from rag_service.embeddings import normalize
from rag_service.service import RAGService
from rag_service.vector_index import MilvusIndex


DIMENSION = 128
DOCUMENTS = 56
SMALL_DOCUMENT_CHUNKS = 24
CHUNKS_PER_DOCUMENT = 360
FINGERPRINT = "synthetic-milvus-evaluation"
QUERY_COUNT = 100
BOUNDED_SETTLE_SECONDS = 6


def fixtures():
    rng = random.Random(2081)
    topics = [[rng.gauss(0, 1) for _ in range(DIMENSION)] for _ in range(48)]
    rows = {}
    for document in range(DOCUMENTS):
        size = SMALL_DOCUMENT_CHUNKS if document == 0 else CHUNKS_PER_DOCUMENT
        run = f"parse_bench_{document:03}"
        entries = []
        for chunk in range(size):
            topic = topics[0] if document == 0 else topics[rng.randrange(len(topics))]
            vector = normalize([value + rng.gauss(0, .65) for value in topic])
            entries.append((f"{run}_{chunk}", "image" if chunk % 10 == 0 else "paragraph", vector))
        rows[run] = entries
    return rows


def queries(rows):
    rng = random.Random(4171)
    runs = list(rows)
    first = runs[0]
    full, filtered = [], []
    for _ in range(QUERY_COUNT):
        for run, scope, target in ((rng.choice(runs), runs, full), (first, [first], filtered)):
            seed = rng.choice(rows[run])[2]
            vector = normalize([value + rng.gauss(0, .015) for value in seed])
            target.append((scope, vector))
    return {"full": full, "single_small_document": filtered}


def seal_and_wait(index, collection, expected, *, flush):
    if flush:
        index._post("collections/flush", {"collectionName": collection})
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        description = index._post("indexes/describe", {"collectionName": collection, "indexName": "cosine_idx"})
        if description and description[0].get("indexedRows", 0) >= expected:
            return description[0]
        time.sleep(1)
    raise RuntimeError(f"Milvus index did not cover all {expected} rows")


async def top_ids(index, collection, tests):
    results = []
    for runs, vector in tests:
        hits = await index.asearch(collection, runs, ["paragraph"], vector, 5)
        if len(hits) != 5:
            raise RuntimeError(f"{collection}: received {len(hits)} results across {len(runs)} eligible documents")
        results.append({chunk_id for _, chunk_id in hits})
    return results


def recall(reference, candidate):
    return round(statistics.mean(len(left & right) / 5 for left, right in zip(reference, candidate, strict=True)), 4)


async def load_test(index, collection, cases, concurrency):
    async def search(case):
        runs, vector = case
        start = time.perf_counter()
        result = await index.asearch(collection, runs, ["paragraph"], vector, 5)
        if len(result) != 5:
            raise RuntimeError("Incomplete result during load test")
        return (time.perf_counter() - start) * 1000

    start = time.perf_counter()
    samples = []
    for wave in range(4):
        samples.extend(await asyncio.gather(*(search(cases[(wave * concurrency + offset) % len(cases)])
                                              for offset in range(concurrency))))
    return {"concurrency": concurrency, "requests": len(samples),
            "requests_per_second": round(len(samples) / (time.perf_counter() - start), 2),
            "p95_ms": round(sorted(samples)[math.ceil(len(samples) * .95) - 1], 2)}


async def compare(flat, hnsw, tests, rows, concurrency):
    flat_name, hnsw_name = (index.collection(FINGERPRINT, DIMENSION) for index in (flat, hnsw))
    try:
        references = {scope: await top_ids(flat, flat_name, cases) for scope, cases in tests.items()}
        small_scope = tests["single_small_document"]
        small_run = next(iter(rows))
        copies = [{"id": chunk, "vector": json.dumps(vector)} for chunk, kind, vector in rows[small_run] if kind == "paragraph"]
        exact = [{row["id"] for _, row in RAGService._local_dense_recall(copies, vector, 5, lambda _: True)}
                 for _, vector in small_scope]
        overlaps = {}
        for ef in (64, 128, 256, 512):
            hnsw.settings = replace(hnsw.settings, milvus_hnsw_ef=ef)
            overlaps[ef] = {scope: recall(references[scope], await top_ids(hnsw, hnsw_name, cases))
                            for scope, cases in tests.items()}
            if min(overlaps[ef].values()) >= .98:
                break
        return {"top5_overlap": overlaps, "ef_tested_under_load": ef,
                "exact_filtered_top5_overlap": recall(references["single_small_document"], exact),
                "flat_strong": await load_test(flat, flat_name, tests["full"], concurrency),
                "hnsw_bounded": await load_test(hnsw, hnsw_name, tests["full"], concurrency)}
    finally:
        await asyncio.gather(flat.aclose(), hnsw.aclose())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--milvus-url", required=True, help="URL of the isolated Milvus instance")
    parser.add_argument("--concurrency", type=int, default=80)
    parser.add_argument("--reuse-namespace", help="Rerun the benchmark on previously generated synthetic collections")
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("concurrency must be positive")
    rows = fixtures()
    vector_count = sum(map(len, rows.values()))
    namespace = args.reuse_namespace or "rag_index_bench_" + uuid4().hex[:12]
    if not namespace.startswith("rag_index_bench_"):
        parser.error("reuse-namespace must identify a synthetic benchmark collection")
    with TemporaryDirectory() as root:
        settings = Settings(data_dir=Path(root), vector_backend="milvus", milvus_url=args.milvus_url,
                            milvus_consistency_level="Strong")
        flat = MilvusIndex(namespace, settings)
        hnsw = MilvusIndex(namespace, replace(settings, milvus_index_type="HNSW", milvus_consistency_level="Bounded"))
        try:
            index_details = {}
            for name, index in (("flat", flat), ("hnsw", hnsw)):
                collection = index.collection(FINGERPRINT, DIMENSION)
                if not args.reuse_namespace:
                    for run, entries in rows.items():
                        index.upsert(run, FINGERPRINT, entries)
                description = seal_and_wait(index, collection, vector_count, flush=not args.reuse_namespace)
                index_details[name] = {key: description.get(key) for key in ("indexType", "indexedRows", "totalRows")}
            if not args.reuse_namespace:
                time.sleep(BOUNDED_SETTLE_SECONDS)
            report = asyncio.run(compare(flat, hnsw, queries(rows), rows, args.concurrency))
        finally:
            for index in (flat, hnsw):
                index.client.close()
    print(json.dumps({"namespace": namespace, "vectors": vector_count, "dimensions": DIMENSION, "documents": DOCUMENTS,
                      "small_document_vectors": SMALL_DOCUMENT_CHUNKS, "queries_per_scope": QUERY_COUNT,
                      "bounded_settle_seconds": None if args.reuse_namespace else BOUNDED_SETTLE_SECONDS,
                      "indexes": index_details, **report}, indent=2))


if __name__ == "__main__":
    main()
