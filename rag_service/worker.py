import logging
import signal

from .config import Settings
from .service import RAGService


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    service = RAGService(Settings.from_env())

    def shutdown(_signum, _frame):
        service.stop_worker()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        service.run_worker()
    finally:
        service.close()


if __name__ == "__main__":
    main()
