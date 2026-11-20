"""Page-local reading order and paragraph reconstruction in PDF points (top-left)."""

import re
from dataclasses import dataclass
from itertools import chain, groupby
from operator import itemgetter
from statistics import median

from pdfplumber.utils import cluster_objects

from .models import Cell, TablePayload
from .parser_common import payload_from_cells


Box = tuple[float, float, float, float]


@dataclass
class Block:
    kind: str
    box: Box
    content: str | TablePayload | None = None
    method: str = "native"


def enclosing(boxes) -> Box:
    left, top, right, bottom = zip(*boxes)
    return min(left), min(top), max(right), max(bottom)


def overlaps(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def word_box(word) -> Box:
    return word["x0"], word["top"], word["x1"], word["bottom"]


def line_fragments(words, vertical=False):
    """Wide horizontal whitespace separates cells/columns even on the same baseline."""
    rows = []
    baseline, start, end = ("x0", "top", "bottom") if vertical else ("top", "x0", "x1")
    for row in cluster_objects(words, itemgetter(baseline), tolerance=3):
        sizes = [w["x1"] - w["x0"] if vertical else w["bottom"] - w["top"] for w in row]
        gutter = max(12, 1.4 * median(sizes))
        groups = []
        for word in sorted(row, key=itemgetter(start)):
            if not groups or word[start] - groups[-1][-1][end] >= gutter:
                groups.append([])
            groups[-1].append(word)
        rows.append([Block("vertical" if vertical else "text", enclosing(word_box(w) for w in group),
                           " ".join(w["text"] for w in group)) for group in groups])
    return rows


# Only infer a borderless table when repeated, aligned rows contain actual numeric
# values. Two adjacent columns of prose must remain independently searchable.
_quantity = re.compile(r"[<>≤≥±+−-]?\s*\d[\d.,]*\s*(?:[%°℃μµA-Za-z/²³]+|毫米|厘米|千瓦|牛米)?", re.I)


def aligned_rows(header, previous, row):
    if len(header) != len(row) or len(row) < 2:
        return False
    height = median(cell.box[3] - cell.box[1] for cell in row)
    gap = min(cell.box[1] for cell in row) - max(cell.box[3] for cell in previous)
    return (-1 <= gap <= 1.5 * height and
            all(min(abs(a.box[0] - b.box[0]), abs(a.box[2] - b.box[2])) <= .65 * height
                for a, b in zip(header, row)))


def body_blocks(words, objects):
    horizontal = [w for w in words if w["upright"]]
    vertical_rows = line_fragments([w for w in words if not w["upright"]], vertical=True)
    blocks = list(chain.from_iterable(vertical_rows))
    rows = line_fragments(horizontal)
    start = 0
    while start < len(rows):
        header = rows[start]
        end = start + 1
        if len(header) >= 2 and all(len(cell.content) <= 32 and not _quantity.fullmatch(cell.content)
                                    for cell in header):
            while end < len(rows) and aligned_rows(header, rows[end - 1], rows[end]):
                if not any(_quantity.fullmatch(cell.content) for cell in rows[end][1:]):
                    break
                end += 1
        if end - start >= 3:
            grid = rows[start:end]
            box = enclosing(c.box for c in chain.from_iterable(grid))
            if not any(overlaps(box, obj.box) for obj in objects):
                cells = [Cell(id=f"r{r}c{c}", row=r, column=c, text=cell.content)
                         for r, row in enumerate(grid) for c, cell in enumerate(row)]
                blocks.append(Block("table", box, payload_from_cells(cells), "aligned_text"))
                start = end
                continue
        blocks.extend(header)
        start += 1
    return [*blocks, *objects]


def separated_groups(blocks, axis, min_gap):
    groups = []
    edge = float("-inf")
    for block in sorted(blocks, key=lambda block: block.box[axis]):
        if not groups or block.box[axis] - edge > min_gap:
            groups.append([])
        groups[-1].append(block)
        edge = max(edge, block.box[axis + 2])
    return groups


def order_columns(blocks, line_height):
    columns = separated_groups(blocks, 0, line_height)
    extents = [enclosing(b.box for b in column) for column in columns]
    if any(left[3] <= right[1] or right[3] <= left[1] for left, right in zip(extents, extents[1:])):
        # Isolated headings/footnotes can be indented without being side-by-side columns.
        columns = [blocks]
    for column in columns:
        yield from sorted(column, key=lambda obj: (obj.box[1], obj.box[0]))


def reading_order(blocks, line_height):
    """Read columns to the bottom, restarting after a spanning heading/table."""
    rows = separated_groups(blocks, 1, 0)
    paired = [obj for row in rows if len(row) > 1 for obj in row]
    columns = separated_groups(paired, 0, line_height)
    gutters = [(max(b.box[2] for b in left), min(b.box[0] for b in right))
               for left, right in zip(columns, columns[1:])]
    if not gutters:
        for band in separated_groups(blocks, 1, line_height * 1.25):
            yield from order_columns(band, line_height)
        return

    def spans(row):
        return any(b.box[0] < right and left < b.box[2] for b in row for left, right in gutters)

    for _, section in groupby(rows, key=spans):
        yield from order_columns(list(chain.from_iterable(section)), line_height)


_list_start = re.compile(r"^(?:[•●▪◆]|[-*]\s|(?:\d{1,3}|[一二三四五六七八九十]+)[、.)）]\s*(?!\d))")
_han = re.compile(r"[\u3400-\u9fff]")


def continues(previous, following):
    if previous.kind != "text" or following.kind != "text" or _list_start.match(following.content):
        return False
    left, top, right, bottom = previous.box
    x0, y0, x1, y1 = following.box
    height = bottom - top
    return (height > 0 and .82 * height <= y1 - y0 <= 1.2 * height
            and -1 <= y0 - bottom <= .8 * height
            and -2 * height <= x0 - left <= .65 * height and x0 < right and left < x1)


def page_blocks(words, objects):
    blocks = body_blocks(words, objects)
    heights = [w["bottom"] - w["top"] for w in words if w["upright"] and w["bottom"] > w["top"]]
    height = median(heights) if heights else 12
    paragraph = []
    for block in reading_order(blocks, height):
        if paragraph and not continues(paragraph[-1], block):
            yield paragraph_block(paragraph)
            paragraph = []
        if block.kind == "text":
            paragraph.append(block)
        else:
            yield block
    if paragraph:
        yield paragraph_block(paragraph)


def paragraph_block(lines):
    parts = [lines[0].content]
    for previous, line in zip(lines, lines[1:]):
        if not (_han.fullmatch(previous.content[-1]) and _han.fullmatch(line.content[0])):
            parts.append(" ")
        parts.append(line.content)
    return Block("text", enclosing(line.box for line in lines), "".join(parts))
