import hashlib
import shutil
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from .config import Settings


BLOCK_SIZE = 1024 * 1024


class AssetStorageUnavailable(OSError):
    pass


class AssetStorage:
    def __init__(self, root: Path, settings: Settings | None = None):
        self.root = root
        self.backend = settings.asset_backend if settings else "local"
        self.client = None
        if self.backend == "minio":
            from minio import Minio
            from urllib3 import PoolManager, Retry, Timeout

            self.bucket = settings.minio_bucket
            self.client = Minio(
                settings.minio_endpoint, access_key=settings.minio_access_key,
                secret_key=settings.minio_secret_key, secure=settings.minio_secure,
                http_client=PoolManager(timeout=Timeout(connect=3, read=20), retries=Retry(total=1)),
            )

    @staticmethod
    def _key(relative: str) -> str:
        path = PurePosixPath(relative.replace("\\", "/"))
        if not path.parts or path.parts[0] not in {"originals", "derived"} or ".." in path.parts:
            raise ValueError("资产路径超出数据目录")
        return path.as_posix()

    def local_path(self, relative: str) -> Path:
        path = (self.root / self._key(relative)).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("资产路径超出数据目录")
        return path

    @contextmanager
    def _remote(self):
        if self.client is None:
            raise AssetStorageUnavailable("资产保存在 MinIO，请检查对象存储配置")
        from minio.error import MinioException, S3Error
        from urllib3.exceptions import HTTPError

        try:
            yield self.client
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchObject"}:
                raise FileNotFoundError("资产文件不存在") from exc
            raise AssetStorageUnavailable(f"MinIO 资产访问失败（{exc.code}）") from exc
        except (MinioException, HTTPError) as exc:
            raise AssetStorageUnavailable("MinIO 资产存储暂时不可用") from exc

    def prepare(self) -> None:
        if self.backend == "minio":
            from minio.error import S3Error

            with self._remote() as client:
                if not client.bucket_exists(self.bucket):
                    try:
                        client.make_bucket(self.bucket)
                    except S3Error as exc:
                        if exc.code != "BucketAlreadyOwnedByYou":
                            raise

    def write(self, relative: str, source: Path | bytes, content_type: str) -> None:
        if self.backend == "local":
            path = self.local_path(relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(source, Path):
                source.replace(path)
            else:
                temporary = path.with_suffix(path.suffix + ".tmp")
                try:
                    temporary.write_bytes(source)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
            return
        key = self._key(relative)
        with self._remote() as client:
            if isinstance(source, Path):
                client.fput_object(self.bucket, key, str(source), content_type=content_type)
            else:
                client.put_object(self.bucket, key, BytesIO(source), len(source), content_type=content_type)

    def size(self, asset: dict) -> int:
        if asset["backend"] == "local":
            path = self.local_path(asset["path"])
            if not path.is_file():
                raise FileNotFoundError("资产文件不存在")
            return path.stat().st_size
        with self._remote() as client:
            return client.stat_object(self.bucket, self._key(asset["path"])).size

    @contextmanager
    def open(self, asset: dict, *, offset: int = 0, length: int = 0):
        if asset["backend"] == "local":
            with self.local_path(asset["path"]).open("rb") as handle:
                if offset:
                    handle.seek(offset)
                yield handle
            return
        with self._remote() as client:
            handle = client.get_object(self.bucket, self._key(asset["path"]), offset=offset, length=length)
            try:
                yield handle
            finally:
                handle.close()
                handle.release_conn()

    @contextmanager
    def materialize(self, asset: dict):
        if asset["backend"] == "local":
            yield self.local_path(asset["path"])
            return
        temp_root = self.root / "tmp"
        temp_root.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="minio-", dir=temp_root) as directory:
            path = Path(directory) / ("asset" + Path(asset["filename"]).suffix)
            with self.open(asset) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target, BLOCK_SIZE)
            yield path

    def migrate(self, asset: dict) -> None:
        source = self.local_path(asset["path"])
        self.write(asset["path"], source, asset["content_type"])
        with source.open("rb") as handle:
            expected = hashlib.file_digest(handle, "sha256").digest()
        actual = hashlib.sha256()
        with self.open({**asset, "backend": "minio"}) as handle:
            while block := handle.read(BLOCK_SIZE):
                actual.update(block)
        if actual.digest() != expected:
            raise OSError("迁移后资产校验不一致")

    def delete_prefix(self, relative: str) -> None:
        if self.backend != "minio":
            raise AssetStorageUnavailable("资产清理需要 MinIO 对象存储配置")
        from minio.deleteobjects import DeleteObject

        with self._remote() as client:
            objects = client.list_objects(self.bucket, prefix=self._key(relative) + "/", recursive=True)
            for error in client.remove_objects(self.bucket, (DeleteObject(item.object_name) for item in objects)):
                raise AssetStorageUnavailable(f"MinIO 资产删除失败（{error.code}）")

    def delete(self, relative: str) -> None:
        if self.backend == "local":
            self.local_path(relative).unlink(missing_ok=True)
        else:
            with self._remote() as client:
                client.remove_object(self.bucket, self._key(relative))
