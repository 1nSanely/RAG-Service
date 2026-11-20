import argparse
import getpass
import os
import tempfile
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

from create_sample import create_sample


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="验证运行中的上传、解析、检索和来源读取接口")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--username", help="用于登录工作台的账号，密码在终端输入")
    parser.add_argument("--all-formats", action="store_true", help="同时验证 PDF、Excel、PPT，需要 test 依赖")
    arguments = parser.parse_args()
    headers = {}
    if not arguments.username and os.getenv("RAG_API_KEY"):
        headers["X-API-Key"] = os.environ["RAG_API_KEY"]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "sample.docx"
        create_sample(path)
        paths = [path]
        if arguments.all_formats:
            from create_samples import create_samples
            create_samples(Path(directory))
            paths.extend(Path(directory) / filename for filename in ("sample.pdf", "sample.xlsx", "sample.pptx"))
        with httpx.Client(base_url=arguments.base_url, headers=headers, timeout=arguments.timeout) as client:
            health = client.get("/health")
            health.raise_for_status()
            assert health.json()["worker_alive"], health.text
            if arguments.username:
                response = client.post("/v1/auth/login", json={
                    "username": arguments.username, "password": getpass.getpass("Account password: "),
                })
                response.raise_for_status()
            elif health.json().get("accounts_enabled") and not headers:
                parser.error("请输入 --username 登录，或配置 RAG_API_KEY")
            for path in paths:
                original = path.read_bytes()
                response = client.post("/v1/documents", files={"file": (path.name, original)})
                response.raise_for_status()
                task = response.json()
                deadline = time.monotonic() + arguments.timeout
                while time.monotonic() < deadline:
                    response = client.get(task["status_url"])
                    response.raise_for_status()
                    status = response.json()
                    if status["status"] in {"indexed", "failed"}:
                        break
                    time.sleep(.15)
                else:
                    raise TimeoutError("Document task did not finish")
                assert status["status"] == "indexed", status
                assert client.get(status["source_uri"]).content == original
                elements = client.get(status["outputs"]["json"])
                elements.raise_for_status()
                required = {"table"} if path.suffix == ".xlsx" else {"paragraph", "table"}
                assert {element["type"] for element in elements.json()} >= required
                query = "Power 2.5" if path.suffix == ".pdf" else "不锈钢板厚 2 毫米推荐功率"
                response = client.post("/v1/search", json={
                    "query": query, "top_k": 3, "filters": {"document_ids": [task["document_id"]]},
                })
                response.raise_for_status()
                hits = response.json()["results"]
                assert hits and any("2.5" in hit["search_text"] for hit in hits)
                hit = hits[0]
                preview_path, anchor = hit["preview_uri"].split("#")
                assert f'id="{anchor}"' in client.get(preview_path).text
                assert hit["source_spans"] and hit["locations"]
                print("PASS " + path.name + " upload -> parse -> persist -> embed -> search -> source")
                print("document_id=" + task["document_id"])
                print("task_id=" + task["task_id"])
                print("elements=" + str(status["counts"]["elements"]))
                print("chunks=" + str(status["counts"]["chunks"]))
                print("preview=" + arguments.base_url.rstrip("/") + hit["preview_uri"])


if __name__ == "__main__":
    main()
