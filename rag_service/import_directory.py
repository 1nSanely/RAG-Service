import argparse
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import Settings
from .parsers import FORMATS
from .process_lock import ProcessLock
from .service import RAGService


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _submit_file(service: RAGService, path: Path, info: os.stat_result, kb: str,
                 source_key: str, relative_path: str) -> dict:
    limit = service.settings.max_upload_bytes
    too_large = f"文件超过 {service.settings.max_upload_mb} MiB"
    if info.st_size > limit:
        raise ValueError(too_large)
    if info.st_size == 0:
        raise ValueError("文件为空")
    if path.resolve(strict=True) != path:
        raise ValueError("导入文件路径包含符号链接")

    stamp = _file_stamp(info)
    changed = "复制时源文件发生变化，请在写入完成后重新扫描"
    temp_dir = service.store.data_dir / "tmp"
    temp_dir.mkdir(exist_ok=True)
    staged = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as original:
            if _file_stamp(os.fstat(original.fileno())) != stamp:
                raise ValueError(changed)
            with NamedTemporaryFile(dir=temp_dir, suffix=path.suffix.lower(), delete=False) as target:
                staged = Path(target.name)
                total = 0
                while block := original.read(1024 * 1024):
                    total += len(block)
                    if total > limit:
                        raise ValueError(too_large)
                    target.write(block)
            if (total != info.st_size or _file_stamp(os.fstat(original.fileno())) != stamp
                    or _file_stamp(path.lstat()) != stamp):
                raise ValueError(changed)
        return service.submit(staged, path.name, kb, None, directory_source=(source_key, relative_path))
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def import_directory(service: RAGService, root: Path, kb: str, subdir: Path = Path(".")) -> dict:
    if subdir.anchor or ".." in subdir.parts:
        raise ValueError("--subdir 必须是 /imports 下的相对路径")
    root = root.resolve(strict=True)
    directory = root / subdir
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise ValueError("导入目录必须存在，且路径中不能包含符号链接")

    lock = ProcessLock(service.store.data_dir / ".directory-import.lock")
    try:
        lock.acquire()
    except RuntimeError as exc:
        raise RuntimeError("已有目录导入正在扫描，请在该次扫描结束后重试") from exc
    try:
        service.store.require_knowledge_base(kb)
        source_key = subdir.as_posix()
        seen = set()
        documents, errors, scan_errors = [], [], []

        for parent, folders, filenames in os.walk(directory, onerror=scan_errors.append):
            folders.sort()
            for filename in sorted(filenames):
                path = Path(parent) / filename
                if path.suffix.lower() not in FORMATS or filename.startswith("~$"):
                    continue
                relative_path = path.relative_to(directory).as_posix()
                try:
                    info = path.lstat()
                except OSError as exc:
                    scan_errors.append(exc)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                seen.add(relative_path)
                try:
                    task = _submit_file(service, path, info, kb, source_key, relative_path)
                except (OSError, LookupError, ValueError, sqlite3.Error) as exc:
                    errors.append({"relative_path": relative_path, "error": str(exc)})
                    continue
                documents.append({"relative_path": relative_path, **{key: task[key] for key in (
                    "document_id", "document_version", "task_id", "status", "status_url", "deduplicated",
                )}})

        missing = service.store.reconcile_directory(kb, source_key, seen, complete=not scan_errors)
        return {"knowledge_base_id": kb, "source_dir": str(directory), "scan_complete": not scan_errors,
                "documents": documents, "errors": errors, "scan_errors": [str(error) for error in scan_errors],
                "missing": missing}
    finally:
        lock.release()


def main() -> int:
    parser = argparse.ArgumentParser(description="从容器 /imports 目录增量提交知识库文档。")
    parser.add_argument("--knowledge-base", default="default", help="已有知识库 ID，默认为 default")
    parser.add_argument("--subdir", default=Path("."), type=Path, help="/imports 下的相对目录，默认扫描整个目录")
    args = parser.parse_args()
    try:
        service = RAGService(Settings.from_env())
        report = import_directory(service, Path("/imports"), args.knowledge_base, args.subdir)
    except (OSError, LookupError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["errors"] or report["scan_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
