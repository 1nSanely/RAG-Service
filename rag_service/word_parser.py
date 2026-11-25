import hashlib
import re
from io import BytesIO
from pathlib import Path, PurePosixPath

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from .models import (
    Cell, DirectoryNode, Element, ImageElement, ImagePayload, Location,
    ParagraphElement, ParagraphPayload, TableElement, TablePayload,
)
from .parser_common import ParsedAsset, ParsedDocument, payload_from_cells


PARSER_VERSION = "docx-native-0.2"


def heading_level(paragraph: Paragraph) -> int | None:
    name = paragraph.style.name or ""
    match = re.match(r"(?:Heading\s*|标题\s*)([1-9])$", name, re.IGNORECASE)
    if match:
        return int(match.group(1))
    for element in (paragraph._p, paragraph.style.element):
        values = element.xpath("./w:pPr/w:outlineLvl/@w:val")
        if values and int(values[0]) < 9:
            return int(values[0]) + 1
    return None


def paragraph_markdown(paragraph: Paragraph, level: int | None) -> str:
    parts = []
    # Hyperlink text is included by Paragraph.text. Formatting falls back to
    # plain text when the run list does not cover the entire paragraph.
    if "".join(run.text for run in paragraph.runs) != paragraph.text:
        text = paragraph.text
    else:
        for run in paragraph.runs:
            text = run.text
            if text.strip() and run.bold:
                text = f"**{text}**"
            if text.strip() and run.italic:
                text = f"*{text}*"
            parts.append(text)
        text = "".join(parts)
    if level:
        return f"{'#' * level} {text}"
    if paragraph._p.xpath("./w:pPr/w:numPr") or "list" in paragraph.style.name.lower():
        return f"- {text}"
    return text


def table_payload(table: Table) -> TablePayload:
    cells: list[Cell] = []
    active_merges: dict[int, Cell] = {}
    for row_index, row in enumerate(table._tbl.tr_lst):
        before = row.xpath("./w:trPr/w:gridBefore/@w:val")
        column = int(before[0]) if before else 0
        next_merges = {}
        for cell_xml in row.tc_lst:
            spans = cell_xml.xpath("./w:tcPr/w:gridSpan/@w:val")
            colspan = int(spans[0]) if spans else 1
            merges = cell_xml.xpath("./w:tcPr/w:vMerge")
            continued = bool(merges) and merges[0].get(qn("w:val")) != "restart"
            if continued and column in active_merges:
                parent = active_merges[column]
                parent.rowspan += 1
                next_merges[column] = parent
            else:
                text = "\n".join(Paragraph(p, table).text for p in cell_xml.xpath("./w:p"))
                cell = Cell(
                    id=f"r{row_index}c{column}", row=row_index, column=column,
                    colspan=colspan, text=text,
                )
                cells.append(cell)
                if merges:
                    next_merges[column] = cell
            column += colspan
        active_merges = next_merges

    return payload_from_cells(cells)


def parse_word(content: bytes | Path, document_id: str, version: int, parse_run_id: str, title: str) -> ParsedDocument:
    document = Document(BytesIO(content) if isinstance(content, bytes) else str(content))
    root = DirectoryNode(id=f"{parse_run_id}_root", parent_id=None, title=title, level=0, order=0, origin="generated")
    directory = [root]
    stack = [root]
    elements: list[Element] = []
    assets: dict[str, ParsedAsset] = {}

    def common(block, body_index: int) -> dict:
        return {
            "id": f"{parse_run_id}_e{len(elements):06d}",
            "document_id": document_id,
            "document_version": version,
            "parse_run_id": parse_run_id,
            "directory_node_id": stack[-1].id,
            "section_path": [node.title for node in stack],
            "order": len(elements),
            "locations": [Location(body_index=body_index, xml_path=block.getroottree().getpath(block))],
            "provenance": {"extraction_method": "native", "parser_version": PARSER_VERSION},
        }

    for body_index, block in enumerate(document.element.body):
        parent_id = None
        if block.tag == qn("w:p"):
            paragraph = Paragraph(block, document)
            text = paragraph.text.strip()
            level = heading_level(paragraph)
            if text:
                if level:
                    while stack[-1].level >= level:
                        stack.pop()
                    node = DirectoryNode(
                        id=f"{parse_run_id}_d{len(directory):05d}", parent_id=stack[-1].id,
                        title=text, level=level, order=len(directory), origin="source",
                    )
                    directory.append(node)
                    stack.append(node)
                markdown = paragraph_markdown(paragraph, level)
                role = "heading" if level else "body"
                if markdown.startswith("- "):
                    role = "list"
                element = ParagraphElement(
                    **common(block, body_index), search_text=text,
                    payload=ParagraphPayload(role=role, markdown=markdown),
                )
                elements.append(element)
                parent_id = element.id
        elif block.tag == qn("w:tbl"):
            payload = table_payload(Table(block, document))
            element = TableElement(
                **common(block, body_index), payload=payload,
                search_text="\n".join(cell.text for cell in payload.cells),
            )
            elements.append(element)
            parent_id = element.id

        # Body markers such as bookmarks are plain lxml elements.
        for blip in block.iterdescendants(qn("a:blip")):
            relationship_id = blip.get(qn("r:embed"))
            if not relationship_id:
                continue
            part = document.part.related_parts[relationship_id]
            asset_id = "asset_" + hashlib.sha256(f"{parse_run_id}:{part.partname}".encode()).hexdigest()[:24]
            assets[asset_id] = ParsedAsset(
                id=asset_id, filename=PurePosixPath(str(part.partname)).name,
                content_type=part.content_type, content=part.blob,
            )
            placement = next(blip.iterancestors(qn("wp:inline"), qn("wp:anchor")), None)
            properties = placement.find(qn("wp:docPr")) if placement is not None else None
            alt_text = ""
            if properties is not None:
                alt_text = properties.get("descr") or properties.get("title") or ""
            image = ImageElement(
                **common(block, body_index), parent_id=parent_id,
                search_text=alt_text or f"内嵌图片 {assets[asset_id].filename}",
                payload=ImagePayload(image_uri=f"/v1/assets/{asset_id}", asset_id=asset_id, alt_text=alt_text),
            )
            image.provenance["description_status"] = "not_configured"
            elements.append(image)

    if not elements:
        raise ValueError("文档正文中没有可解析的段落、表格或内嵌图片")
    return ParsedDocument(
        directory=directory, elements=elements, assets=list(assets.values()),
        warnings=[
            "当前使用 DOCX 结构定位，page 和 bbox 为 null。",
            "当前提取正文、正文表格与 DrawingML 内嵌图片。",
        ],
    )
