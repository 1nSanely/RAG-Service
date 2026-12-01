import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    max_upload_mb: int = 20
    chunk_size: int = 800
    chunk_overlap: int = 100
    api_key: str = ""
    require_login: bool = False
    embedding_provider: str = "local"
    embedding_dimensions: int = 1024
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_model: str = "text-embedding-3-small"
    embedding_api_key: str = ""
    chat_base_url: str = "https://api.openai.com/v1"
    chat_model: str = ""
    chat_api_key: str = ""
    embedding_batch_size: int = 10
    embedding_output_dimensions: int = 0
    vision_base_url: str = "https://api.openai.com/v1"
    vision_model: str = ""
    vision_api_key: str = ""
    vision_max_images: int = 20
    max_document_pages: int = 200
    max_spreadsheet_cells: int = 200000
    rerank_base_url: str = "https://api.siliconflow.cn/v1"
    rerank_model: str = ""
    rerank_api_key: str = ""
    rerank_candidate_k: int = 30
    rerank_timeout_seconds: float = 8
    soffice_path: str = ""
    max_office_unpacked_mb: int = 200
    asset_backend: str = "local"
    minio_endpoint: str = ""
    minio_bucket: str = "rag-assets"
    minio_access_key: str = ""
    minio_secret_key: str = ""
    minio_secure: bool = True
    vector_backend: str = "sqlite"
    milvus_url: str = ""
    milvus_token: str = ""
    milvus_index_type: str = "FLAT"
    milvus_hnsw_m: int = 16
    milvus_hnsw_ef_construction: int = 200
    milvus_hnsw_ef: int = 64
    milvus_consistency_level: str = "Bounded"
    embedded_worker: bool = True
    api_workers: int = 1
    http_max_connections: int = 128
    http_keepalive_connections: int = 32
    snapshot_cache_max_runs: int = 128
    snapshot_cache_max_mb: int = 128

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    def __post_init__(self) -> None:
        if not 64 <= self.chunk_size <= 16000:
            raise ValueError("chunk_size must be between 64 and 16000")
        if not 0 <= self.chunk_overlap < self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        if not 64 <= self.embedding_dimensions <= 16384:
            raise ValueError("embedding_dimensions must be between 64 and 16384")
        if self.max_upload_mb < 1 or self.max_office_unpacked_mb < 1:
            raise ValueError("File size limits must be positive")
        if self.asset_backend not in {"local", "minio"}:
            raise ValueError("RAG_ASSET_BACKEND must be local or minio")
        if self.asset_backend == "minio" and not all((self.minio_endpoint, self.minio_bucket,
                                                       self.minio_access_key, self.minio_secret_key)):
            raise ValueError("MinIO endpoint, bucket and credentials are required")
        if self.vector_backend not in {"sqlite", "milvus"}:
            raise ValueError("RAG_VECTOR_BACKEND must be sqlite or milvus")
        if self.vector_backend == "milvus" and not self.milvus_url.startswith(("http://", "https://")):
            raise ValueError("RAG_MILVUS_URL must be an HTTP or HTTPS URL")
        if self.milvus_index_type not in {"FLAT", "HNSW"}:
            raise ValueError("RAG_MILVUS_INDEX_TYPE must be FLAT or HNSW")
        if not 4 <= self.milvus_hnsw_m <= 64:
            raise ValueError("RAG_MILVUS_HNSW_M must be between 4 and 64")
        if not max(8, self.milvus_hnsw_m) <= self.milvus_hnsw_ef_construction <= 512:
            raise ValueError("RAG_MILVUS_HNSW_EF_CONSTRUCTION must be 8–512 and at least M")
        if not 1 <= self.milvus_hnsw_ef <= 32768:
            raise ValueError("RAG_MILVUS_HNSW_EF must be between 1 and 32768")
        if self.milvus_consistency_level not in {"Strong", "Session", "Bounded", "Eventually"}:
            raise ValueError("RAG_MILVUS_CONSISTENCY_LEVEL must be Strong, Session, Bounded or Eventually")
        if self.api_workers < 1:
            raise ValueError("RAG_API_WORKERS must be positive")
        if self.embedded_worker and self.api_workers > 1:
            raise ValueError("RAG_API_WORKERS > 1 requires RAG_EMBEDDED_WORKER=false and a separate ingestion worker")
        if self.embedding_provider not in {"local", "openai-compatible"}:
            raise ValueError("Unknown embedding provider")
        if self.embedding_provider == "openai-compatible" and not self.embedding_api_key:
            raise ValueError("RAG_EMBEDDING_API_KEY is required")
        if not 1 <= self.embedding_batch_size <= 2048:
            raise ValueError("embedding_batch_size must be between 1 and 2048")
        if not 0 <= self.embedding_output_dimensions <= 16384:
            raise ValueError("embedding_output_dimensions must be between 0 and 16384")
        if bool(self.vision_model) != bool(self.vision_api_key):
            raise ValueError("RAG_VISION_MODEL and RAG_VISION_API_KEY must be configured together")
        if bool(self.rerank_model) != bool(self.rerank_api_key):
            raise ValueError("RAG_RERANK_MODEL and RAG_RERANK_API_KEY must be configured together")
        if not 1 <= self.rerank_candidate_k <= 200:
            raise ValueError("RAG_RERANK_CANDIDATE_K must be between 1 and 200")
        if not 0 < self.rerank_timeout_seconds <= 10:
            raise ValueError("RAG_RERANK_TIMEOUT_SECONDS must be greater than 0 and at most 10")
        if self.vision_max_images < 1 or self.max_document_pages < 1 or self.max_spreadsheet_cells < 1:
            raise ValueError("Document and image processing limits must be positive")
        if self.http_max_connections < 1 or self.http_keepalive_connections < 0:
            raise ValueError("Model HTTP pool connection limits are invalid")
        if self.snapshot_cache_max_runs < 0 or self.snapshot_cache_max_mb < 0:
            raise ValueError("Snapshot cache limits cannot be negative")

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            data_dir=Path(os.getenv("RAG_DATA_DIR", "data")).resolve(),
            max_upload_mb=int(os.getenv("RAG_MAX_UPLOAD_MB", "20")),
            chunk_size=int(os.getenv("RAG_CHUNK_SIZE", "800")),
            chunk_overlap=int(os.getenv("RAG_CHUNK_OVERLAP", "100")),
            api_key=os.getenv("RAG_API_KEY", ""),
            require_login=os.getenv("RAG_REQUIRE_LOGIN", "true").strip().lower() not in {"0", "false", "no", "off"},
            embedding_provider=os.getenv("RAG_EMBEDDING_PROVIDER", "local"),
            embedding_dimensions=int(os.getenv("RAG_EMBEDDING_DIMENSIONS", "1024")),
            embedding_base_url=os.getenv("RAG_EMBEDDING_BASE_URL", "https://api.openai.com/v1"),
            embedding_model=os.getenv("RAG_EMBEDDING_MODEL", "text-embedding-3-small"),
            embedding_api_key=os.getenv("RAG_EMBEDDING_API_KEY", ""),
            chat_base_url=os.getenv("RAG_CHAT_BASE_URL", "https://api.openai.com/v1"),
            chat_model=os.getenv("RAG_CHAT_MODEL", ""),
            chat_api_key=os.getenv("RAG_CHAT_API_KEY", ""),
            embedding_batch_size=int(os.getenv("RAG_EMBEDDING_BATCH_SIZE", "10")),
            embedding_output_dimensions=int(os.getenv("RAG_EMBEDDING_OUTPUT_DIMENSIONS", "0")),
            vision_base_url=os.getenv("RAG_VISION_BASE_URL", "https://api.openai.com/v1"),
            vision_model=os.getenv("RAG_VISION_MODEL", ""),
            vision_api_key=os.getenv("RAG_VISION_API_KEY", ""),
            vision_max_images=int(os.getenv("RAG_VISION_MAX_IMAGES", "20")),
            max_document_pages=int(os.getenv("RAG_MAX_DOCUMENT_PAGES", "200")),
            max_spreadsheet_cells=int(os.getenv("RAG_MAX_SPREADSHEET_CELLS", "200000")),
            rerank_base_url=os.getenv("RAG_RERANK_BASE_URL", "https://api.siliconflow.cn/v1"),
            rerank_model=os.getenv("RAG_RERANK_MODEL", ""),
            rerank_api_key=os.getenv("RAG_RERANK_API_KEY", ""),
            rerank_candidate_k=int(os.getenv("RAG_RERANK_CANDIDATE_K", "30")),
            rerank_timeout_seconds=float(os.getenv("RAG_RERANK_TIMEOUT_SECONDS", "8")),
            soffice_path=os.getenv("RAG_SOFFICE_PATH", ""),
            max_office_unpacked_mb=int(os.getenv("RAG_MAX_OFFICE_UNPACKED_MB", "200")),
            asset_backend=os.getenv("RAG_ASSET_BACKEND", "local"),
            minio_endpoint=os.getenv("RAG_MINIO_ENDPOINT", ""),
            minio_bucket=os.getenv("RAG_MINIO_BUCKET", "rag-assets"),
            minio_access_key=os.getenv("RAG_MINIO_ACCESS_KEY", ""),
            minio_secret_key=os.getenv("RAG_MINIO_SECRET_KEY", ""),
            minio_secure=os.getenv("RAG_MINIO_SECURE", "true").strip().lower() not in {"0", "false", "no", "off"},
            vector_backend=os.getenv("RAG_VECTOR_BACKEND", "sqlite"),
            milvus_url=os.getenv("RAG_MILVUS_URL", ""),
            milvus_token=os.getenv("RAG_MILVUS_TOKEN", ""),
            milvus_index_type=os.getenv("RAG_MILVUS_INDEX_TYPE", "FLAT").strip().upper(),
            milvus_hnsw_m=int(os.getenv("RAG_MILVUS_HNSW_M", "16")),
            milvus_hnsw_ef_construction=int(os.getenv("RAG_MILVUS_HNSW_EF_CONSTRUCTION", "200")),
            milvus_hnsw_ef=int(os.getenv("RAG_MILVUS_HNSW_EF", "64")),
            milvus_consistency_level=os.getenv("RAG_MILVUS_CONSISTENCY_LEVEL", "Bounded").strip().title(),
            embedded_worker=os.getenv("RAG_EMBEDDED_WORKER", "true").strip().lower() not in {"0", "false", "no", "off"},
            api_workers=int(os.getenv("RAG_API_WORKERS", "1")),
            http_max_connections=int(os.getenv("RAG_HTTP_MAX_CONNECTIONS", "128")),
            http_keepalive_connections=int(os.getenv("RAG_HTTP_KEEPALIVE_CONNECTIONS", "32")),
            snapshot_cache_max_runs=int(os.getenv("RAG_SNAPSHOT_CACHE_MAX_RUNS", "128")),
            snapshot_cache_max_mb=int(os.getenv("RAG_SNAPSHOT_CACHE_MAX_MB", "128")),
        )
