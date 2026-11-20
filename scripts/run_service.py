"""Windows task entry point with file logging and no console window."""

import os
import sys
from datetime import datetime
from pathlib import Path


def main() -> None:
    project = Path(__file__).resolve().parent.parent
    os.chdir(project)
    logs = project / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    log = (logs / f"scheduled-service-{timestamp}.log").open("a", encoding="utf-8", buffering=1)
    sys.stdout = log
    sys.stderr = log
    print(f"Starting scheduled RAG service, PID {os.getpid()}", flush=True)
    (logs / "service.pid").write_text(str(os.getpid()), encoding="ascii")
    from rag_service.__main__ import main as run
    run()


if __name__ == "__main__":
    main()
