"""Prepare shared storage before starting the API processes."""

import json
import logging

from .config import Settings
from .process_lock import ProcessLock
from .storage import Store


def initialize(settings: Settings, *, vectors_only: bool = False, drop_unused: bool = False) -> dict:
    store = Store(settings.data_dir, settings)
    try:
        # The previous release cannot read HNSW publication markers.
        legacy = ProcessLock(store.data_dir / ".service.lock")
        with store.startup_lock(), legacy.held():
            if vectors_only and store.vectors is None:
                raise ValueError("向量重建需要启用 Milvus")
            if drop_unused:
                if store.active_apis() or store.active_workers():
                    raise RuntimeError("清理旧集合前请停止使用此数据目录的 API 和解析 Worker")
            if vectors_only:
                report = store.sync_vectors()
            else:
                store.files.prepare()
                report = store.recover(legacy_lock_held=True)
            result = {"status": "ok", "vectors": report}
            if drop_unused:
                result["dropped_collections"] = store.drop_unused_vector_collections()
            return result
    finally:
        if store.vectors:
            store.vectors.client.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(initialize(Settings.from_env()), ensure_ascii=False))


if __name__ == "__main__":
    main()
