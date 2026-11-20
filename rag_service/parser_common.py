import hashlib
import html
from collections import defaultdict
from dataclasses import dataclass, field

from .models import Cell, DirectoryNode, Element, Location, TablePayload


@dataclass
class ParsedAsset:
    id: str
    filename: str
    content_type: str
    content: bytes


@dataclass
class ParsedDocument:
    directory: list[DirectoryNode]
    elements: list[Element]
    assets: list[ParsedAsset]
    warnings: list[str]
    canvases: dict[str, dict] = field(default_factory=dict)


def payload_from_cells(cells: list[Cell]) -> TablePayload:
    rows: dict[int, list[Cell]] = defaultdict(list)
    for cell in cells:
        rows[cell.row].append(cell)
    html_rows = []
    kv_dict: dict[str, list[dict]] = defaultdict(list)
    header_keys = {"参数", "项目", "属性", "名称", "parameter", "name"}
    header_values = {"数值", "值", "内容", "value"}
    for row_index in sorted(rows):
        row_cells = sorted(rows[row_index], key=lambda cell: cell.column)
        tags = []
        for cell in row_cells:
            attrs = f' rowspan="{cell.rowspan}" colspan="{cell.colspan}"'
            text = html.escape(cell.text).replace("\n", "<br>")
            tags.append(f"<td{attrs}>{text}</td>")
        html_rows.append("<tr>" + "".join(tags) + "</tr>")
        if len(row_cells) == 2 and all(cell.text.strip() for cell in row_cells):
            key, value = row_cells
            if key.text.strip().casefold() in header_keys and value.text.strip().casefold() in header_values:
                continue
            kv_dict[key.text].append({"value": value.text, "source_cell_ids": [value.id]})
    return TablePayload(html="<table>" + "".join(html_rows) + "</table>", cells=cells, kv_dict=dict(kv_dict))


def normalized_bbox(box, canvas_box) -> list[float] | None:
    x0, y0, x1, y1 = canvas_box
    width, height = x1 - x0, y1 - y0
    values = [(box[0] - x0) / width, (box[1] - y0) / height,
              (box[2] - x0) / width, (box[3] - y0) / height]
    values = [max(0.0, min(1.0, float(value))) for value in values]
    if values[0] >= values[2] or values[1] >= values[3]:
        return None
    return values


class DocumentBuilder:
    def __init__(self, document_id: str, version: int, run_id: str, title: str, parser_version: str):
        self.document_id = document_id
        self.version = version
        self.run_id = run_id
        self.parser_version = parser_version
        self.result = ParsedDocument(
            directory=[DirectoryNode(id=f"{run_id}_root", parent_id=None, title=title, level=0, order=0, origin="generated")],
            elements=[], assets=[], warnings=[],
        )

    def node(self, title: str, location: Location, origin="source") -> DirectoryNode:
        node = DirectoryNode(
            id=f"{self.run_id}_d{len(self.result.directory):05d}",
            parent_id=self.result.directory[0].id, title=title, level=1,
            order=len(self.result.directory), origin=origin, locations=[location],
        )
        self.result.directory.append(node)
        return node

    def common(self, node: DirectoryNode, location: Location) -> dict:
        return {
            "id": f"{self.run_id}_e{len(self.result.elements):06d}",
            "document_id": self.document_id, "document_version": self.version,
            "parse_run_id": self.run_id, "directory_node_id": node.id,
            "section_path": [self.result.directory[0].title, node.title],
            "order": len(self.result.elements), "locations": [location],
            "provenance": {"extraction_method": "native", "parser_version": self.parser_version},
        }

    def asset(self, name: str, content: bytes, content_type: str) -> ParsedAsset:
        digest = hashlib.sha256(f"{self.run_id}:{name}".encode()).hexdigest()[:24]
        asset = ParsedAsset(id="asset_" + digest, filename=name, content=content, content_type=content_type)
        self.result.assets.append(asset)
        return asset
