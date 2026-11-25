from datetime import date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from .models import Cell, ImageElement, ImagePayload, Location, TableElement
from .parser_common import DocumentBuilder, payload_from_cells


PARSER_VERSION = "openpyxl-0.1"


def json_value(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    return value


def parse_excel(content: bytes | Path, document_id: str, version: int, run_id: str, title: str, max_cells: int):
    builder = DocumentBuilder(document_id, version, run_id, title, PARSER_VERSION)
    workbook = load_workbook(BytesIO(content) if isinstance(content, bytes) else content, data_only=False)
    cached_workbook = load_workbook(BytesIO(content) if isinstance(content, bytes) else content, data_only=True)
    scanned_cells = 0
    missing_formulas = 0
    try:
        for sheet in workbook.worksheets:
            cached_sheet = cached_workbook[sheet.title]
            scanned_cells += sheet.max_row * sheet.max_column
            if scanned_cells > max_cells:
                raise ValueError(f"工作簿范围超过当前单元格扫描限制 {max_cells}，可调整 RAG_MAX_SPREADSHEET_CELLS")
            node = builder.node(sheet.title, Location(kind="sheet_region", sheet_name=sheet.title, cell_range=sheet.calculate_dimension()))
            occupied = {}
            merged_anchors = {}
            merged_covered = set()
            for region in sheet.merged_cells.ranges:
                anchor = (region.min_row, region.min_col)
                merged_anchors[anchor] = region
                if sheet.cell(*anchor).value is not None:
                    for row in range(region.min_row, region.max_row + 1):
                        occupied.setdefault(row, []).extend([region.min_col, region.max_col])
                for row in range(region.min_row, region.max_row + 1):
                    for column in range(region.min_col, region.max_col + 1):
                        if (row, column) != anchor:
                            merged_covered.add((row, column))
            for row in sheet.iter_rows():
                for cell in row:
                    if cell.value is not None:
                        occupied.setdefault(cell.row, []).append(cell.column)
            groups = []
            for row_number in sorted(occupied):
                if not groups or row_number != groups[-1][-1] + 1:
                    groups.append([])
                groups[-1].append(row_number)
            for rows in groups:
                first_column = min(min(occupied[row]) for row in rows)
                last_column = max(max(occupied[row]) for row in rows)
                cells = []
                for row in rows:
                    for column in range(first_column, last_column + 1):
                        if (row, column) in merged_covered:
                            continue
                        source = sheet.cell(row, column)
                        formula = str(getattr(source.value, "text", source.value)) if source.data_type == "f" else None
                        cached_value = cached_sheet.cell(row, column).value
                        raw = json_value(cached_value if formula else source.value)
                        if formula and cached_value is None:
                            missing_formulas += 1
                        text = str(raw) if raw is not None else (formula or "")
                        merged = merged_anchors.get((row, column))
                        cells.append(Cell(
                            id=source.coordinate, row=row - rows[0], column=column - first_column,
                            rowspan=merged.max_row - row + 1 if merged else 1,
                            colspan=merged.max_col - column + 1 if merged else 1,
                            text=text, address=source.coordinate, raw_value=raw,
                            display_value=str(raw) if raw is not None else None,
                            formula=formula, number_format=source.number_format,
                        ))
                region = f"{get_column_letter(first_column)}{rows[0]}:{get_column_letter(last_column)}{rows[-1]}"
                location = Location(kind="sheet_region", sheet_name=sheet.title, cell_range=region)
                builder.result.elements.append(TableElement(
                    **builder.common(node, location), payload=payload_from_cells(cells),
                    search_text="\n".join(cell.text for cell in cells),
                ))
            # openpyxl exposes worksheet drawing images through this list.
            for index, image in enumerate(sheet._images):
                anchor = image.anchor._from
                address = f"{get_column_letter(anchor.col + 1)}{anchor.row + 1}"
                mime = "image/jpeg" if image.format.lower() in {"jpg", "jpeg"} else f"image/{image.format.lower()}"
                asset = builder.asset(f"sheet_{node.order}_image_{index}.{image.format}", image._data(), mime)
                builder.result.elements.append(ImageElement(
                    **builder.common(node, Location(kind="sheet_region", sheet_name=sheet.title, cell_range=address)),
                    search_text=f"{sheet.title} {address} 内嵌图片",
                    payload=ImagePayload(image_uri=f"/v1/assets/{asset.id}", asset_id=asset.id, alt_text=f"{sheet.title} {address}"),
                ))
    finally:
        workbook.close()
        cached_workbook.close()
    if not builder.result.elements:
        raise ValueError("工作簿中没有可解析的单元格或图片")
    builder.result.warnings.append("Excel 使用工作表与单元格定位，BBox 为 null，display_value 保存读取值，number_format 单独保留。")
    if missing_formulas:
        builder.result.warnings.append(f"{missing_formulas} 个公式缺少缓存结果，已保存公式文本，计算结果需由 Excel 或兼容引擎生成。")
    return builder.result
