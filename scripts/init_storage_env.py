import argparse
import os
import secrets
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="为 Docker Compose 创建对象存储凭证文件。")
    parser.add_argument("path", nargs="?", type=Path, default=Path("data/storage.env"))
    path = parser.parse_args().path
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"已使用现有凭证文件 {path}")
        return
    user = "rag-storage"
    password = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(f"MINIO_ROOT_USER={user}\nMINIO_ROOT_PASSWORD={password}\n"
                     f"RAG_MINIO_ACCESS_KEY={user}\nRAG_MINIO_SECRET_KEY={password}\n")
    print(f"已创建对象存储凭证文件 {path}")


if __name__ == "__main__":
    main()
