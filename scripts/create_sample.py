import argparse
from pathlib import Path

from docx import Document


def create_sample(path: Path) -> None:
    document = Document()
    document.add_heading("激光加工工艺手册", 0)
    document.add_heading("激光功率", 1)
    paragraph = document.add_paragraph("加工 2 毫米厚不锈钢时，推荐激光功率为 ")
    paragraph.add_run("2.5 kW").bold = True
    paragraph.add_run("。实际参数需结合材料和设备验证。")
    table = document.add_table(rows=1, cols=3)
    for cell, text in zip(table.rows[0].cells, ["材料", "板厚", "推荐功率"]):
        cell.text = text
    for values in [("不锈钢", "2 mm", "2.5 kW"), ("碳钢", "3 mm", "3.0 kW")]:
        for cell, text in zip(table.add_row().cells, values):
            cell.text = text
    document.add_heading("冷却与维护", 1)
    document.add_paragraph("冷却水温建议保持在 20 至 25 摄氏度，每周检查过滤器和水路。")
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成用于上传验证的 Word 样例")
    parser.add_argument("path", nargs="?", type=Path, default=Path("data/sample.docx"))
    create_sample(parser.parse_args().path)
