"""Rebuild Milvus collections from the published SQLite vector copies."""

import argparse
import json
import logging

from .config import Settings
from .init_service import initialize


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--drop-unused", action="store_true", help="停止共享数据目录的 API 和 Worker 后，删除不再使用的集合")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    result = initialize(Settings.from_env(), vectors_only=True, drop_unused=args.drop_unused)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
