from collections import defaultdict

from .models import Chunk, Element, SourceSpan


def build_chunks(elements: list[Element], size: int, overlap: int) -> list[Chunk]:
    chunks = []
    for element in elements:
        pieces: list[tuple[str, SourceSpan]] = []
        if element.type == "paragraph":
            text = element.payload.markdown
            for start in range(0, len(text), size - overlap):
                end = min(start + size, len(text))
                pieces.append((text[start:end], SourceSpan(
                    element_id=element.id, kind="text", field="payload.markdown",
                    start_char=start, end_char=end,
                )))
                if end == len(text):
                    break
        elif element.type == "table":
            rows = defaultdict(list)
            for cell in element.payload.cells:
                rows[cell.row].append(cell)
            header = rows[min(rows)] if rows else []
            header_text = " | ".join(cell.text for cell in header)
            # Use row-level chunks so very long tables retain their source
            # cell references and each result carries the first-row context.
            for row_number, cells in rows.items():
                row_text = " | ".join(cell.text for cell in cells)
                prefix = "" if row_number == min(rows) else header_text + "\n"
                ids = list(dict.fromkeys(cell.id for cell in [*header, *cells]))
                # Split oversized row text without losing its cell mapping.
                for start in range(0, max(len(row_text), 1), size):
                    pieces.append((prefix + row_text[start:start + size], SourceSpan(
                        element_id=element.id, kind="table_cells", cell_ids=ids,
                    )))
        else:
            pieces.append((element.search_text, SourceSpan(
                element_id=element.id, kind="image", asset_id=element.payload.asset_id,
            )))
        for text, span in pieces:
            if not text.strip():
                continue
            chunks.append(Chunk(
                id=f"{element.parse_run_id}_c{len(chunks):06d}",
                document_id=element.document_id, document_version=element.document_version,
                parse_run_id=element.parse_run_id, directory_node_id=element.directory_node_id,
                section_path=element.section_path,
                search_text=" / ".join(element.section_path) + "\n" + text,
                element_ids=[element.id], source_spans=[span],
            ))
    return chunks
