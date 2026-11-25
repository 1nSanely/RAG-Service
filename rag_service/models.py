from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class KnowledgeBaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$", description="可选的固定标识，留空由服务生成。")
    name: str = Field(min_length=1, max_length=80, description="知识库显示名称")
    description: str = Field(default="", max_length=1000, description="知识库用途或内容说明")


class KnowledgeBaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=1000)


class Location(BaseModel):
    kind: Literal["docx_block", "page", "slide", "sheet_region"] = "docx_block"
    body_index: int | None = None
    xml_path: str | None = None
    page: int | None = None
    slide: int | None = None
    shape_id: int | None = None
    sheet_name: str | None = None
    cell_range: str | None = None
    canvas_id: str | None = None
    canvas_width: float | None = None
    canvas_height: float | None = None
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    coordinate_system: str | None = None


class DirectoryNode(BaseModel):
    id: str
    parent_id: str | None
    title: str
    level: int
    order: int
    origin: Literal["source", "generated"]
    locations: list[Location] = Field(default_factory=list)


class Cell(BaseModel):
    id: str
    row: int
    column: int
    rowspan: int = 1
    colspan: int = 1
    text: str
    address: str | None = None
    raw_value: Any = None
    display_value: str | None = None
    formula: str | None = None
    number_format: str | None = None


class ParagraphPayload(BaseModel):
    role: Literal["body", "heading", "list"]
    markdown: str


class TablePayload(BaseModel):
    html: str
    cells: list[Cell]
    kv_dict: dict[str, list[dict[str, Any]]]


class ImagePayload(BaseModel):
    image_uri: str
    asset_id: str
    asset_kind: Literal["embedded_image", "rendered_crop", "page_render"] = "embedded_image"
    alt_text: str
    vlm_caption: str | None = None
    ocr_text: str | None = None


class ElementBase(BaseModel):
    schema_version: str = "1.1"
    id: str
    document_id: str
    document_version: int
    parse_run_id: str
    directory_node_id: str
    section_path: list[str]
    order: int
    parent_id: str | None = None
    search_text: str
    locations: list[Location]
    provenance: dict[str, Any]


class ParagraphElement(ElementBase):
    type: Literal["paragraph"] = "paragraph"
    payload: ParagraphPayload


class TableElement(ElementBase):
    type: Literal["table"] = "table"
    payload: TablePayload


class ImageElement(ElementBase):
    type: Literal["image"] = "image"
    payload: ImagePayload


Element = Annotated[ParagraphElement | TableElement | ImageElement, Field(discriminator="type")]


class SourceSpan(BaseModel):
    element_id: str
    kind: Literal["text", "table_cells", "image"]
    field: str | None = None
    start_char: int | None = None
    end_char: int | None = None
    cell_ids: list[str] = Field(default_factory=list)
    asset_id: str | None = None


class Chunk(BaseModel):
    id: str
    document_id: str
    document_version: int
    parse_run_id: str
    directory_node_id: str
    section_path: list[str]
    search_text: str
    element_ids: list[str]
    source_spans: list[SourceSpan]


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_ids: list[str] = Field(default_factory=list, max_length=100, description="限定文档 ID，空数组表示查询当前知识库全部已发布文档。")
    types: list[Literal["paragraph", "table", "image"]] = Field(default_factory=list, description="限定段落、表格或图片，空数组表示全部类型。")


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    knowledge_base_id: str = Field(default="default", min_length=1, max_length=100, description="知识库标识，需与上传时保持一致。")
    query: str = Field(min_length=1, max_length=4000, description="使用自然语言描述需要查找的内容。", examples=["不锈钢板厚 2 毫米时推荐多大功率？"])
    top_k: int = Field(default=5, ge=1, le=50, description="最多返回的相关分块数，建议先使用 5。")
    retrieval_method: Literal["hybrid", "vector", "bm25"] = Field(default="hybrid", description="hybrid 使用向量与 BM25 双路召回并通过 RRF 融合；vector 仅使用向量；bm25 仅使用全文检索，不调用嵌入模型。")
    candidate_k: int = Field(default=50, ge=1, le=200, description="每一路最多保留的候选数量，实际至少为 top_k；融合、按需重排后再取 top_k。")
    rerank: bool = Field(default=True, description="服务器配置了重排模型时，默认对召回候选重排后再取 top_k；false 跳过重排。")
    filters: SearchFilters = Field(default_factory=SearchFilters)
    mode: Literal["search", "answer"] = Field(default="search", description="search 返回原文片段，answer 生成带引用的回答并复核原文。")


class AnswerVerification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    status: Literal["supported", "revised", "insufficient"]
    answer: str | None
    image_requested: bool
    matched_images: list[Annotated[int, Field(ge=1)]]


class ImageRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_ids: list[str] = Field(default_factory=list, description="指定要重试的图片资产。留空选择活动批次可重试的异常图片。")
    include_limit_reached: bool = Field(default=True, description="允许重试此前超出单文档识别上限的图片。")
