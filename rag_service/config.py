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

    def __post_init__(self) -> None:
        if not 64 <= self.chunk_size <= 16000:
            raise ValueError("chunk_size must be between 64 and 16000")
        if not 0 <= self.chunk_overlap < self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        if not 64 <= self.embedding_dimensions <= 16384:
            raise ValueError("embedding_dimensions must be between 64 and 16384")
        if self.max_upload_mb <= 0:
            raise ValueError("max_upload_mb must be positive")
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
        )
