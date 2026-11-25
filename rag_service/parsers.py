from pathlib import Path
from zipfile import BadZipFile, ZipFile

from . import excel_parser, pdf_parser, ppt_parser, word_parser


FORMATS = {
    ".docx": ("word/document.xml", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", word_parser.PARSER_VERSION),
    ".xlsx": ("xl/workbook.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", excel_parser.PARSER_VERSION),
    ".pptx": ("ppt/presentation.xml", "application/vnd.openxmlformats-officedocument.presentationml.presentation", ppt_parser.PARSER_VERSION),
    ".pdf": (None, "application/pdf", pdf_parser.PARSER_VERSION),
}


def validate_upload(path: Path, filename: str, *, max_office_unpacked_mb: int = 200) -> str:
    extension = Path(filename).suffix.lower()
    if extension not in FORMATS:
        raise ValueError("支持 DOCX、PDF、XLSX、PPTX，旧版 DOC、XLS、PPT 请先转换为对应的新格式")
    required, content_type, _ = FORMATS[extension]
    if extension == ".pdf":
        with path.open("rb") as source:
            if b"%PDF-" not in source.read(1024):
                raise ValueError("文件不是有效的 PDF 文件")
        return content_type
    try:
        with ZipFile(path) as package:
            entries = package.infolist()
            if len(entries) > 10000:
                raise ValueError("Office 文件内部条目超过 10000 个")
            if sum(entry.file_size for entry in entries) > max_office_unpacked_mb * 1024 * 1024:
                raise ValueError(f"Office 文件解压后的内容超过 {max_office_unpacked_mb} MiB")
            if required not in package.namelist() or "[Content_Types].xml" not in package.namelist():
                raise ValueError("文件缺少对应 Office 格式必需的文档结构")
            if any(entry.flag_bits & 1 for entry in entries):
                raise ValueError("请先解除文档加密后上传")
    except BadZipFile as exc:
        raise ValueError("文件不是有效的 Office Open XML 文件") from exc
    return content_type


def parse_document(content: bytes | Path, filename: str, document_id: str, version: int, run_id: str, settings):
    title = Path(filename).stem
    extension = Path(filename).suffix.lower()
    arguments = (content, document_id, version, run_id, title)
    if extension == ".docx":
        return word_parser.parse_word(*arguments)
    if extension == ".pdf":
        return pdf_parser.parse_pdf(*arguments, settings.max_document_pages)
    if extension == ".xlsx":
        return excel_parser.parse_excel(*arguments, settings.max_spreadsheet_cells)
    if extension == ".pptx":
        return ppt_parser.parse_pptx(*arguments, settings.max_document_pages)
    raise ValueError("无法识别的文件格式")
