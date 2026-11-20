"""Start a persistent local server and verify readiness before returning."""

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

from rag_service.config import Settings


def main() -> None:
    project = Path(__file__).resolve().parent.parent
    os.chdir(project)
    settings = Settings.from_env()
    host = os.getenv("RAG_HOST", "127.0.0.1")
    host = {"0.0.0.0": "127.0.0.1", "::": "[::1]"}.get(host, host)
    url = f"http://{host}:{int(os.getenv('RAG_PORT', '8000'))}"

    with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
        def ready() -> bool:
            try:
                response = client.get("/health")
                response.raise_for_status()
                status = response.json()
                return status.get("status") == "ok" and status.get("worker_alive") is True
            except (httpx.HTTPError, ValueError):
                return False

        if ready():
            print(f"Service is already running: {url}/docs")
            return

        task_file = project / "data" / "logs" / "service-task.txt"
        if os.name == "nt" and task_file.exists():
            task_name = task_file.read_text(encoding="ascii").strip()
            launched = subprocess.run(["schtasks.exe", "/Run", "/TN", task_name], capture_output=True)
            if launched.returncode:
                raise RuntimeError("Unable to start the registered Windows service task. Check Task Scheduler.")
            for _ in range(40):
                if ready():
                    print(f"Scheduled service is ready: {url}/docs")
                    return
                time.sleep(.5)
            raise TimeoutError("The scheduled service did not become ready. Inspect data/logs/scheduled-service-*.log")

        logs = settings.data_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        output_path = logs / f"service-{timestamp}.out.log"
        error_path = logs / f"service-{timestamp}.error.log"
        environment = os.environ.copy()
        environment["PYTHONUTF8"] = "1"
        environment["PYTHONUNBUFFERED"] = "1"
        options = {"start_new_session": True}
        if os.name == "nt":
            options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB}
        with output_path.open("ab") as output, error_path.open("ab") as error:
            process = subprocess.Popen(
                [sys.executable, "-m", "rag_service"], cwd=project,
                stdin=subprocess.DEVNULL, stdout=output, stderr=error,
                env=environment, close_fds=True, **options,
            )
        for _ in range(40):
            if process.poll() is not None:
                details = error_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(f"Service exited during startup. Log: {error_path}\n{details[-4000:]}")
            if ready():
                (logs / "service.pid").write_text(str(process.pid), encoding="ascii")
                print(f"Service started in background: {url}/docs")
                print(f"Process ID: {process.pid}")
                print(f"Log: {error_path}")
                return
            time.sleep(.5)
        raise TimeoutError(f"Service is still starting. Inspect its log: {error_path}")


if __name__ == "__main__":
    main()
