"""Render a source preview from the elements and canvases of one parse run."""

from dataclasses import dataclass, field
from html import escape
from pathlib import Path


PREVIEW_START = '<!doctype html>\n<html lang="zh-CN" data-preview-version="2">'
_STATIC = Path(__file__).with_name("static")
_STYLES = "\n".join((_STATIC / name).read_text(encoding="utf-8") for name in ("theme.css", "preview.css"))


@dataclass
class PreviewPage:
    label: str
    canvas: dict
    regions: list[str] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)


def _region_style(box) -> str:
    left, top, right, bottom = box
    return (f"left:{left * 100:.4f}%;top:{top * 100:.4f}%;"
            f"width:{(right - left) * 100:.4f}%;height:{(bottom - top) * 100:.4f}%")


def _region(box: list, anchor: str, element_id: str) -> str:
    return f'<span class="bbox" id="{anchor}" data-element="{element_id}" style="{_region_style(box)}"></span>'


def _word_regions(boxes: list[list[float]], anchor: str, element_id: str) -> str:
    if len(boxes) == 1:
        return _region(boxes[0], anchor, element_id)
    left = min(box[0] for box in boxes)
    top = min(box[1] for box in boxes)
    right = max(box[2] for box in boxes)
    bottom = max(box[3] for box in boxes)
    width, height = right - left, bottom - top
    lines = []
    for x0, y0, x1, y1 in boxes:
        local_box = ((x0 - left) / width, (y0 - top) / height, (x1 - left) / width, (y1 - top) / height)
        lines.append(f'<span class="bbox" style="{_region_style(local_box)}"></span>')
    style = _region_style((left, top, right, bottom))
    return f'<span class="word-region" id="{anchor}" data-element="{element_id}" style="{style}">{"".join(lines)}</span>'


def _word_anchor(position: dict, anchor: str, element_id: str) -> str:
    top = position.get("top", 0)
    label = "命中附近" if "top" in position else "命中所在页"
    return (f'<span class="page-marker" id="{anchor}" data-element="{element_id}" style="top:{top * 100:.4f}%">'
            f'<span class="page-marker-label">{label}</span></span>')


def _block(element: dict, location: dict, page_image: str | None) -> str:
    payload = element["payload"]
    if element["type"] == "paragraph":
        text = escape(element["search_text"])
        if payload.get("role") == "heading":
            level = min(6, max(2, len(element.get("section_path", []))))
            return f"<h{level}>{text}</h{level}>"
        if payload.get("role") == "list":
            return f'<p class="list-item">{text}</p>'
        return f"<p>{text}</p>"
    if element["type"] == "table":
        cell_range = location.get("cell_range")
        label = f'<figcaption>{escape(cell_range)}</figcaption>' if cell_range else ""
        return f'<figure>{label}<div class="table-scroll">{payload["html"]}</div></figure>'
    parts = []
    if payload["image_uri"] != page_image:
        parts.append(f'<img src="{escape(payload["image_uri"])}" alt="{escape(payload.get("alt_text") or "文档插图")}">')
    if payload.get("vlm_caption"):
        parts.append(f'<figcaption>{escape(payload["vlm_caption"])}</figcaption>')
    if payload.get("ocr_text"):
        parts.append(f'<pre>{escape(payload["ocr_text"])}</pre>')
    if not parts:
        parts.append('<p class="empty-page">这一页以扫描图保存，可在原始页面中查看。</p>')
    return "<figure>" + "".join(parts) + "</figure>"


def render_preview(elements: list[dict], filename: str, canvases: dict, directory: list[dict], *,
                   word_preview: dict | None = None) -> str:
    pages = {}
    word_positions = word_preview["positions"] if word_preview else {}

    def page_for(location: dict) -> PreviewPage:
        kind = location.get("kind") or "docx_block"
        if kind == "page":
            label = f'第 {location["page"]} 页'
        elif kind == "slide":
            label = f'第 {location["slide"]} 张幻灯片'
        elif kind == "sheet_region":
            label = location["sheet_name"]
        else:
            label = "正文"
        key = (kind, label)
        canvas = canvases.get(location.get("canvas_id"), {})
        if key not in pages:
            pages[key] = PreviewPage(label, canvas)
        elif canvas and not pages[key].canvas:
            pages[key].canvas = canvas
        return pages[key]

    if word_preview:
        for index, canvas in enumerate(word_preview["pages"], start=1):
            label = f"第 {index} 页"
            pages[("page", label)] = PreviewPage(label, canvas)
    else:
        # The directory also contains PDF pages and slides with no extracted elements.
        for node in directory:
            for location in node.get("locations", []):
                page_for(location)
    for element in elements:
        element_id = escape(element["id"])
        locations = element.get("locations") or [{}]
        # A citation keeps its original ID. Further representations get distinct anchors.
        seen_pages = set()
        for index, location in enumerate(locations):
            position = word_positions.get(str(location.get("body_index")))
            page = page_for({"kind": "page", "page": position["page"]} if position else location)
            anchor = element_id if index == 0 else f"loc-{index}-{element_id}"
            page_image = page.canvas.get("image_uri")
            if page_image and position:
                if element["type"] == "paragraph" and position.get("boxes"):
                    page.regions.append(_word_regions(position["boxes"], anchor, element_id))
                else:
                    page.regions.append(_word_anchor(position, anchor, element_id))
                anchor = "text-" + anchor
            elif page_image and location.get("bbox"):
                page.regions.append(_region(location["bbox"], anchor, element_id))
                anchor = "text-" + anchor
            if page.label not in seen_pages:
                seen_pages.add(page.label)
                content = _block(element, location, page_image)
                page.blocks.append(f'<section class="element" id="{anchor}" data-element="{element_id}">{content}</section>')

    articles = []
    for page in pages.values():
        label = escape(page.label)
        blocks = "".join(page.blocks) or '<p class="empty-page">此处没有提取到正文。</p>'
        reading = f'<div class="page-content">{blocks}</div>'
        canvas = page.canvas
        if canvas.get("image_uri"):
            width = round(canvas.get("render_width", canvas["width"]))
            height = round(canvas.get("render_height", canvas["height"]))
            content = (f'<div class="page-canvas"><img width="{width}" height="{height}" '
                       f'src="{escape(canvas["image_uri"])}" alt="{label}原始页面">'
                       + "".join(page.regions) + '</div><details class="transcript"><summary>提取内容</summary>'
                       + reading + '</details>')
        else:
            content = reading
        articles.append(f'<article class="preview-page" data-label="{label}"><h2 class="page-label">{label}</h2>{content}</article>')
    title = escape(filename)
    return (f'{PREVIEW_START}<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><style>{_STYLES}</style></head><body><main><h1>{title}</h1>'
            + "\n".join(articles) + '</main></body></html>')
