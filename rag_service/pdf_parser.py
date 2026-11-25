import re
import unicodedata
from io import BytesIO
from math import ceil, floor
from pathlib import Path
from threading import Lock

import pdfplumber
from pdfplumber.utils import extract_words

from .models import Cell, ImageElement, ImagePayload, Location, ParagraphElement, ParagraphPayload, TableElement
from .parser_common import DocumentBuilder, normalized_bbox, payload_from_cells
from .pdf_layout import Block, enclosing, page_blocks, word_box


PARSER_VERSION = "pdfplumber-0.2"
PDFIUM_LOCK = Lock()


def pdf_table_payload(table):
    data = table.extract()
    boxes = [box for row in table.rows for box in row.cells if box is not None]
    xs = sorted({round(box[index], 3) for box in boxes for index in (0, 2)})
    ys = sorted({round(box[index], 3) for box in boxes for index in (1, 3)})
    cells = []
    seen = set()
    for row, texts in zip(table.rows, data):
        for box, text in zip(row.cells, texts):
            if box is None or box in seen:
                continue
            seen.add(box)
            x0, y0, x1, y1 = [round(value, 3) for value in box]
            column, row_index = xs.index(x0), ys.index(y0)
            cells.append(Cell(
                id=f"r{row_index}c{column}", row=row_index, column=column,
                colspan=xs.index(x1) - column, rowspan=ys.index(y1) - row_index,
                text=text or "",
            ))
    return payload_from_cells(cells)


def needs_page_ocr(chars):
    readable = unreadable = 0
    for char in chars:
        text = char["text"].strip()
        if not text:
            continue
        if text.startswith("(cid:") or all(c == "\ufffd" or unicodedata.category(c) in {"Co", "Cc", "Cn"} for c in text):
            unreadable += 1
        else:
            readable += 1
    return readable == 0 or unreadable > readable


def drawing_region(page):
    """A page header/footer can be the only selectable text on a vector drawing."""
    if page.images or not page.chars:
        return None
    left, top, right, bottom = page.bbox
    margin = page.height * .12
    if any(top + margin < (c["top"] + c["bottom"]) / 2 < bottom - margin for c in page.chars):
        return None
    paths = [word_box(obj) for obj in (*page.curves, *page.lines, *page.rects)
             if top + margin <= obj["top"] <= obj["bottom"] <= bottom - margin]
    if len(paths) < 8:
        return None
    x0, y0, x1, y1 = enclosing(paths)
    if (x1 - x0) * (y1 - y0) < .15 * page.width * page.height:
        return None
    return max(left, x0 - 2), max(top, y0 - 2), min(right, x1 + 2), min(bottom, y1 + 2)


def native_page_blocks(page, figures):
    page = page.dedupe_chars(tolerance=.35)
    objects = []
    for table in page.find_tables():
        payload = pdf_table_payload(table)
        if any(cell.text.strip() for cell in payload.cells):
            objects.append(Block("table", table.bbox, payload))
    table_boxes = [table.box for table in objects]
    objects.extend(Block("image", box) for box in figures)
    chars = page.chars
    if table_boxes:
        def in_table(char):
            x = (char["x0"] + char["x1"]) / 2
            y = (char["top"] + char["bottom"]) / 2
            return any(left <= x <= right and top <= y <= bottom for left, top, right, bottom in table_boxes)

        chars = [char for char in chars if not in_table(char)]
    return page_blocks(extract_words(chars), objects)


def parse_page(builder, page):
    number = page.page_number
    canvas_id = f"{builder.run_id}_page_{number}"

    def location(box):
        return Location(kind="page", page=number, canvas_id=canvas_id, canvas_width=page.width,
                        canvas_height=page.height, bbox=normalized_bbox(box, page.bbox),
                        coordinate_system="normalized_top_left")

    node = builder.node(f"第 {number} 页", location(page.bbox), origin="generated")
    whole_page = needs_page_ocr(page.chars)
    figures = list(dict.fromkeys(word_box(image) for image in page.images))
    if not whole_page:
        drawing = drawing_region(page)
        if drawing:
            figures.append(drawing)
    # Keep enough pixels for small print in scans, within the vision adapter's 2048px limit.
    large_figure = any((right - left) * (bottom - top) >= .25 * page.width * page.height
                       for left, top, right, bottom in figures)
    dpi = min(192 if whole_page or large_figure else 96, 2048 * 72 / max(page.width, page.height))
    with PDFIUM_LOCK:
        rendered = page.to_image(resolution=dpi, force_mediabox=True, antialias=True).original
    with rendered:
        stream = BytesIO()
        rendered.save(stream, format="JPEG", quality=90)
        canvas = builder.asset(f"page_{number}.jpg", stream.getvalue(), "image/jpeg")
        builder.result.canvases[canvas_id] = {
            "width": page.width, "height": page.height, "unit": "point",
            "rotation": page.rotation, "image_uri": f"/v1/assets/{canvas.id}",
        }
        if whole_page:
            if rendered.getextrema() == ((255, 255),) * 3:
                builder.result.warnings.append(f"第 {number} 页为空白页，已保留页面预览。")
                return
            blocks = [Block("image", page.bbox)]
        else:
            blocks = native_page_blocks(page, figures)

        for block in blocks:
            loc = location(block.box)
            if loc.bbox is None:
                continue
            common = builder.common(node, loc)
            if block.kind == "table":
                common["provenance"]["extraction_method"] = block.method
                element = TableElement(**common, payload=block.content,
                                       search_text="\n".join(c.text for c in block.content.cells))
            elif block.kind in {"text", "vertical"}:
                element = ParagraphElement(**common, search_text=block.content,
                                           payload=ParagraphPayload(role="body", markdown=block.content))
            else:
                asset = canvas
                if not whole_page:
                    x0, y0, x1, y1 = loc.bbox
                    rect = (floor(x0 * rendered.width), floor(y0 * rendered.height),
                            ceil(x1 * rendered.width), ceil(y1 * rendered.height))
                    with rendered.crop(rect) as region:
                        stream = BytesIO()
                        region.save(stream, format="PNG")
                    asset = builder.asset(f"page_{number}_figure_{len(builder.result.elements)}.png",
                                          stream.getvalue(), "image/png")
                label = f"第 {number} 页" + (" 扫描或图像页面" if whole_page else "图片区域")
                common["provenance"]["extraction_method"] = "render"
                element = ImageElement(**common, search_text=label, payload=ImagePayload(
                    asset_id=asset.id, image_uri=f"/v1/assets/{asset.id}", alt_text=label,
                    asset_kind="page_render" if whole_page else "rendered_crop"))
            builder.result.elements.append(element)


def link_continued_table(previous, elements):
    tables = [e for e in elements if e.type == "table"]
    if not tables:
        return None
    current = tables[0]
    # Repeated forms often share headers. Require a continuation caption as
    # well as matching columns and position before linking two source pages.
    if previous is not None:
        prev_box, box = previous.locations[0].bbox, current.locations[0].bbox
        caption = any(e.type == "paragraph" and len(e.search_text) <= 80
                      and 0 <= box[1] - e.locations[0].bbox[3] <= .10
                      and re.search(r"续表|表.{0,14}[（(]续[)）]|\bcontinued\b", e.search_text, re.I)
                      for e in elements)
        def header(table):
            first = min(c.row for c in table.payload.cells)
            return [(c.column, c.colspan, c.text.strip()) for c in table.payload.cells if c.row == first]

        if (caption and prev_box[3] >= .65 and box[1] <= .35 and
                max(abs(prev_box[i] - box[i]) for i in (0, 2)) <= .04 and header(previous) == header(current)):
            current.provenance["continued_from_element_id"] = previous.id
            previous.provenance["continued_by_element_id"] = current.id
    return tables[-1]


def parse_pdf(content: bytes | Path, document_id: str, version: int, run_id: str, title: str, max_pages: int):
    builder = DocumentBuilder(document_id, version, run_id, title, PARSER_VERSION)
    with pdfplumber.open(BytesIO(content) if isinstance(content, bytes) else content) as document:
        if len(document.pages) > max_pages:
            raise ValueError(f"PDF 超过当前页数限制 {max_pages}，可调整 RAG_MAX_DOCUMENT_PAGES")
        previous_table = None
        for page in document.pages:
            try:
                start = len(builder.result.elements)
                parse_page(builder, page)
                previous_table = link_continued_table(previous_table, builder.result.elements[start:])
            finally:
                page.close()
    if not builder.result.elements:
        raise ValueError("PDF 中没有可解析的内容")
    return builder.result
