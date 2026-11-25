import math
from io import BytesIO
from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from .models import Cell, ImageElement, ImagePayload, Location, ParagraphElement, ParagraphPayload, TableElement
from .parser_common import DocumentBuilder, normalized_bbox, payload_from_cells


PARSER_VERSION = "python-pptx-0.1"


def slide_shapes(shapes, transform=(1.0, 1.0, 0.0, 0.0), reliable=True):
    sx, sy, tx, ty = transform
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            group = shape._element.grpSpPr.xfrm
            scale_x = sx * group.ext.cx / max(group.chExt.cx, 1)
            scale_y = sy * group.ext.cy / max(group.chExt.cy, 1)
            child_transform = (scale_x, scale_y, tx + sx * group.off.x - scale_x * group.chOff.x,
                               ty + sy * group.off.y - scale_y * group.chOff.y)
            yield from slide_shapes(shape.shapes, child_transform, reliable and shape.rotation == 0)
        else:
            center_x = tx + sx * (shape.left + shape.width / 2)
            center_y = ty + sy * (shape.top + shape.height / 2)
            radians = math.radians(shape.rotation)
            width = abs(math.cos(radians) * sx * shape.width) + abs(math.sin(radians) * sx * shape.height)
            height = abs(math.sin(radians) * sy * shape.width) + abs(math.cos(radians) * sy * shape.height)
            box = (center_x - width / 2, center_y - height / 2, center_x + width / 2, center_y + height / 2)
            yield shape, box if reliable else None


def parse_pptx(content: bytes | Path, document_id: str, version: int, run_id: str, title: str, max_slides: int):
    builder = DocumentBuilder(document_id, version, run_id, title, PARSER_VERSION)
    presentation = Presentation(BytesIO(content) if isinstance(content, bytes) else str(content))
    if len(presentation.slides) > max_slides:
        raise ValueError(f"PPT 超过当前幻灯片数量限制 {max_slides}，可调整 RAG_MAX_DOCUMENT_PAGES")
    for number, slide in enumerate(presentation.slides, start=1):
        slide_title = slide.shapes.title.text.strip() if slide.shapes.title else ""
        canvas_id = f"{run_id}_slide_{number}"
        canvas_box = (0, 0, presentation.slide_width, presentation.slide_height)
        builder.result.canvases[canvas_id] = {
            "width": presentation.slide_width, "height": presentation.slide_height, "unit": "emu",
        }
        node = builder.node(slide_title or f"第 {number} 张幻灯片", Location(kind="slide", slide=number, canvas_id=canvas_id),
                            origin="source" if slide_title else "generated")
        for shape, bounds in slide_shapes(slide.shapes):
            location = Location(
                kind="slide", slide=number, shape_id=shape.shape_id, canvas_id=canvas_id,
                canvas_width=presentation.slide_width, canvas_height=presentation.slide_height,
                bbox=normalized_bbox(bounds, canvas_box) if bounds else None,
                coordinate_system="normalized_top_left" if bounds else None,
            )
            if shape.has_table:
                cells = []
                for row_index, row in enumerate(shape.table.rows):
                    for column, cell in enumerate(row.cells):
                        if cell.is_spanned:
                            continue
                        cells.append(Cell(id=f"r{row_index}c{column}", row=row_index, column=column,
                                          rowspan=cell.span_height, colspan=cell.span_width, text=cell.text))
                builder.result.elements.append(TableElement(
                    **builder.common(node, location), payload=payload_from_cells(cells),
                    search_text="\n".join(cell.text for cell in cells),
                ))
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                properties = shape._element.xpath("./p:nvPicPr/p:cNvPr")
                alt = properties[0].get("descr", "") if properties else ""
                asset = builder.asset(f"slide_{number}_shape_{shape.shape_id}.{shape.image.ext}", shape.image.blob, shape.image.content_type)
                builder.result.elements.append(ImageElement(
                    **builder.common(node, location), search_text=alt or f"第 {number} 张幻灯片图片",
                    payload=ImagePayload(image_uri=f"/v1/assets/{asset.id}", asset_id=asset.id, alt_text=alt),
                ))
            elif shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = paragraph.text.strip()
                    if text:
                        is_title = shape == slide.shapes.title
                        markdown = "# " + text if is_title else text
                        builder.result.elements.append(ParagraphElement(
                            **builder.common(node, location), search_text=text,
                            payload=ParagraphPayload(role="heading" if is_title else "body", markdown=markdown),
                        ))
            elif shape.has_chart:
                builder.result.warnings.append(f"第 {number} 张幻灯片的图表 {shape.shape_id} 需接入图表或整页渲染解析。")
            if bounds is None:
                builder.result.warnings.append(f"第 {number} 张幻灯片形状 {shape.shape_id} 位于旋转分组内，保留形状定位，BBox 待渲染补齐。")
    if not builder.result.elements:
        raise ValueError("PPT 中没有可解析的文字、表格或内嵌图片")
    builder.result.warnings.append("PPT 按形状顺序提取，文字 BBox 对应所属文本框，SmartArt 与整页排版渲染需进一步接入。")
    return builder.result
