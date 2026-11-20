"""Render saved Office documents for source previews."""

import json
import os
import shutil
import subprocess
from collections import defaultdict
from contextlib import closing
from ctypes import byref, c_float, c_int
from math import isclose, isfinite
from pathlib import Path
from unicodedata import category, normalize
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import pypdfium2 as pdfium
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from lxml import etree
from pypdfium2 import raw as pdfium_api

from .parser_common import normalized_bbox
from .pdf_parser import PDFIUM_LOCK


WORD_PREVIEW_VERSION = 2


class OfficeRenderError(RuntimeError):
    pass


def find_soffice(data_dir: Path, configured_path: str) -> str | None:
    if configured_path:
        configured = Path(configured_path).expanduser()
        return str(configured.resolve()) if configured.is_file() else shutil.which(configured_path)
    executable = "soffice.com" if os.name == "nt" else "soffice"
    local = data_dir / "runtime" / "libreoffice" / "program" / executable
    return str(local) if local.is_file() else shutil.which(executable)


def _mark_word_blocks(source: Path, target: Path, body_indices: set[int]) -> dict[str, str]:
    document_part = "word/document.xml"
    with ZipFile(source) as original:
        root = parse_xml(original.read(document_part))
        body = root.find(qn("w:body"))
        if body is None:
            raise OfficeRenderError("无法读取 Word 正文")
        id_attribute = qn("w:id")
        used_ids = {node.get(id_attribute) for node in root.iter(qn("w:bookmarkStart"), qn("w:bookmarkEnd"))}
        next_id = len(used_ids)
        prefix = "RagPreview" + uuid4().hex[:12] + "B"
        markers = {}
        for index in sorted(body_indices):
            if not 0 <= index < len(body):
                continue
            block = body[index]
            paragraph = block if block.tag == qn("w:p") else next(block.iterdescendants(qn("w:p")), None)
            if paragraph is None:
                continue
            while str(next_id) in used_ids:
                next_id += 1
            name = f"{prefix}{index}"
            start, end = OxmlElement("w:bookmarkStart"), OxmlElement("w:bookmarkEnd")
            start.set(qn("w:name"), name)
            start.set(id_attribute, str(next_id))
            end.set(id_attribute, str(next_id))
            offset = 1 if len(paragraph) and paragraph[0].tag == qn("w:pPr") else 0
            paragraph.insert(offset, start)
            paragraph.insert(offset + 1, end)
            markers[str(index)] = name
            next_id += 1

        with ZipFile(target, "w") as marked:
            for part in original.infolist():
                content = etree.tostring(root, encoding="UTF-8", xml_declaration=True) if part.filename == document_part else original.read(part)
                marked.writestr(part, content)
        return markers


def _word_positions(document, markers: dict[str, str], page_sizes: list[tuple[float, float]]) -> dict:
    positions = {}
    for body_index, name in markers.items():
        destination = pdfium_api.FPDF_GetNamedDestByName(document.raw, name.encode("ascii"))
        if not destination:
            continue
        page_index = pdfium_api.FPDFDest_GetDestPageIndex(document.raw, destination)
        if not 0 <= page_index < len(page_sizes):
            continue
        position = {"page": page_index + 1}
        width, height = page_sizes[page_index]
        has_x, has_y, has_zoom = c_int(), c_int(), c_int()
        x, y, zoom = c_float(), c_float(), c_float()
        located = pdfium_api.FPDFDest_GetLocationInPage(destination, byref(has_x), byref(has_y), byref(has_zoom),
                                                        byref(x), byref(y), byref(zoom))
        if located and has_y.value and isfinite(y.value):
            position["top"] = min(1.0, max(0.0, 1 - y.value / height))
            if has_x.value and isfinite(x.value):
                position["left"] = min(1.0, max(0.0, x.value / width))
        positions[body_index] = position
    return positions


def _normalized_text(text: str) -> str:
    return "".join(char for char in normalize("NFKC", text) if not char.isspace() and category(char) != "Cf")


def _page_text_index(text_page) -> tuple[str, list[int]]:
    tokens = []
    indices = []
    for index in range(text_page.count_chars()):
        codepoint = pdfium_api.FPDFText_GetUnicode(text_page.raw, index)
        if 0 < codepoint <= 0x10FFFF:
            token = _normalized_text(chr(codepoint))
            tokens.append(token)
            indices.extend([index] * len(token))
    return "".join(tokens), indices


def _paragraph_range(text_page, text_index, paragraph: str, x: float, y: float) -> tuple[int, int] | None:
    text, indices = text_index
    phrase = _normalized_text(paragraph)
    if not phrase:
        return None
    offset = text.find(phrase)
    closest = None
    best_distance = float("inf")
    while offset >= 0:
        first = indices[offset]
        left, bottom, _, top = text_page.get_charbox(first, loose=True)
        height = top - bottom
        dx, dy = abs(left - x), abs(top - y)
        distance = dx + 2 * dy
        # A duplicate elsewhere on the page must not replace the bookmark's location.
        if dx <= max(10, 2 * height) and dy <= max(5, .65 * height) and distance < best_distance:
            closest = first, indices[offset + len(phrase) - 1]
            best_distance = distance
        offset = text.find(phrase, offset + 1)
    return closest


def _line_boxes(text_page, first: int, last: int, width: float, height: float) -> list[list[float]]:
    rectangles = [text_page.get_rect(index) for index in range(text_page.count_rects(first, last - first + 1))]
    lines = []
    for left, bottom, right, top in sorted(rectangles, key=lambda rect: rect[1] + rect[3], reverse=True):
        # PDFium can return several adjacent rectangles for fonts or styles on the same line.
        if lines and bottom < lines[-1][3] and lines[-1][1] < top:
            x0, y0, x1, y1 = lines[-1]
            lines[-1] = min(x0, left), min(y0, bottom), max(x1, right), max(y1, top)
        else:
            lines.append((left, bottom, right, top))
    bounds = (0, 0, width, height)
    return [box for left, bottom, right, top in lines
            if (box := normalized_bbox((left - 1, height - top - 1, right + 1, height - bottom + 1), bounds))]


def _add_word_boxes(document, positions: dict, word_blocks: dict[int, str],
                    page_sizes: list[tuple[float, float]]) -> None:
    by_page = defaultdict(list)
    for index, position in positions.items():
        paragraph = word_blocks.get(int(index))
        if paragraph and "top" in position and "left" in position:
            by_page[position["page"] - 1].append((position, paragraph))
    for page_index, blocks in by_page.items():
        width, height = page_sizes[page_index]
        try:
            with closing(document[page_index]) as page, closing(page.get_textpage()) as text_page:
                text_index = _page_text_index(text_page)
                text_page.count_rects()  # Initialize PDFium's text rectangles before querying ranges.
                for position, paragraph in blocks:
                    match = _paragraph_range(text_page, text_index, paragraph,
                                             position["left"] * width, (1 - position["top"]) * height)
                    if match is not None:
                        boxes = _line_boxes(text_page, *match, width, height)
                        if boxes:
                            position["boxes"] = boxes
        except pdfium.PdfiumError:
            # A page without usable text keeps its bookmark-based navigation.
            continue


def render_office_images(executable: str, source: Path, work_dir: Path, profile: Path, *,
                         slide_sizes: list[tuple[float, float]] | None = None,
                         word_blocks: dict[int, str] | None = None) -> tuple[list[tuple[Path, int, int]], dict]:
    try:
        markers = {}
        prefix = "office-preview"
        if slide_sizes is None:
            prefix = f"word-preview-v{WORD_PREVIEW_VERSION}"
            marked_docx = work_dir / "preview.docx"
            markers = _mark_word_blocks(source, marked_docx, set(word_blocks or {}))
            source = marked_docx
            filter_name, filter_option = "writer_pdf_Export", "ExportBookmarksToPDFDestination"
        else:
            filter_name, filter_option = "impress_pdf_Export", "ExportHiddenSlides"
        options = json.dumps({filter_option: {"type": "boolean", "value": "true"}}, separators=(",", ":"))
        subprocess.run([
            executable, "-env:UserInstallation=" + profile.as_uri(),
            "--headless", "--nologo", "--nodefault", "--norestore",
            "--convert-to", f"pdf:{filter_name}:{options}",
            "--outdir", str(work_dir), str(source),
        ], cwd=work_dir, timeout=90, check=True, capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        with PDFIUM_LOCK, pdfium.PdfDocument(work_dir / (source.stem + ".pdf")) as document:
            if not len(document) or (slide_sizes is not None and len(document) != len(slide_sizes)):
                raise OfficeRenderError("渲染页数量无效")
            pages = []
            page_sizes = []
            for index in range(len(document)):
                page = document[index]
                try:
                    width, height = page.get_size()
                    if width <= 0 or height <= 0:
                        raise OfficeRenderError("渲染页面尺寸无效")
                    if slide_sizes is not None:
                        slide_width, slide_height = slide_sizes[index]
                        if not isclose(width * slide_height, height * slide_width, rel_tol=.01):
                            raise OfficeRenderError("渲染页面与源幻灯片比例不一致")
                    page_sizes.append((width, height))
                    bitmap = page.render(scale=1800 / max(width, height))
                    try:
                        target = work_dir / f"{prefix}-{index + 1:03d}.png"
                        with bitmap.to_pil() as image:
                            image.save(target, format="PNG", compress_level=3)
                            pages.append((target, image.width, image.height))
                    finally:
                        bitmap.close()
                finally:
                    page.close()
            positions = _word_positions(document, markers, page_sizes)
            if word_blocks:
                _add_word_boxes(document, positions, word_blocks, page_sizes)
            return pages, positions
    except (OSError, ValueError, KeyError, BadZipFile, etree.XMLSyntaxError, subprocess.SubprocessError, pdfium.PdfiumError) as exc:
        raise OfficeRenderError(f"文档渲染失败（{type(exc).__name__}）") from exc
