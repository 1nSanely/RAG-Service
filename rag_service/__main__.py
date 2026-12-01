import argparse
import os

import uvicorn

from .config import Settings
from .init_service import initialize


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--initialized", action="store_true", help="共享存储已由一次性初始化服务准备")
    args = parser.parse_args()
    settings = Settings.from_env()
    factory = "rag_service.api:create_app"
    if not settings.embedded_worker:
        if not args.initialized:
            initialize(settings)
        factory = "rag_service.api:create_initialized_app"
    elif args.initialized:
        parser.error("--initialized requires RAG_EMBEDDED_WORKER=false")
    uvicorn.run(
        factory,
        factory=True,
        host=os.getenv("RAG_HOST", "127.0.0.1"),
        port=int(os.getenv("RAG_PORT", "8000")),
        workers=settings.api_workers,
    )


if __name__ == "__main__":
    main()
