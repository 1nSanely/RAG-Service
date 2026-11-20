import argparse
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as ExcelImage
from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.util import Inches
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas


def image_bytes() -> bytes:
    image = Image.new("RGB", (320, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.text((20, 20), "COOLANT 25 C\nPRESSURE 8 bar", fill="black")
    stream = BytesIO()
    image.save(stream, format="PNG")
    image.close()
    return stream.getvalue()


def pdf_bytes(scanned=False) -> bytes:
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(600, 800))
    picture = ImageReader(BytesIO(image_bytes()))
    if scanned:
        canvas.drawImage(picture, 50, 200, width=500, height=300)
    else:
        canvas.drawString(50, 750, "Laser process manual")
        for x in (50, 180, 350):
            canvas.line(x, 580, x, 700)
        for y in (580, 620, 660, 700):
            canvas.line(50, y, 350, y)
        for y, values in zip((675, 635, 595), (("Parameter", "Value"), ("Power", "2.5 kW"), ("Coolant", "25 C"))):
            canvas.drawString(60, y, values[0])
            canvas.drawString(190, y, values[1])
        canvas.drawImage(picture, 400, 590, width=160, height=60)
    canvas.save()
    return stream.getvalue()


def excel_bytes() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "工艺参数"
    sheet.append(["激光工艺参数", None, None])
    sheet.merge_cells("A1:C1")
    sheet.append(["材料", "板厚", "推荐功率"])
    sheet.append(["不锈钢", "2 mm", "2.5 kW"])
    sheet.add_image(ExcelImage(BytesIO(image_bytes())), "F2")
    settings = workbook.create_sheet("设备配置")
    settings.append(["参数", "数值"])
    settings.append(["功率", "2.5 kW"])
    settings.append(["计算示例", "=2*3"])
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


def ppt_bytes() -> bytes:
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "激光加工工艺"
    text = slide.shapes.add_textbox(Inches(1), Inches(1.5), Inches(4), Inches(1))
    text.text = "不锈钢板厚 2 毫米时，推荐功率为 2.5 kW。"
    table = slide.shapes.add_table(3, 2, Inches(1), Inches(3), Inches(5), Inches(1.5)).table
    table.cell(0, 0).merge(table.cell(0, 1))
    table.cell(0, 0).text = "工艺参数"
    table.cell(1, 0).text = "功率"
    table.cell(1, 1).text = "2.5 kW"
    table.cell(2, 0).text = "水温"
    table.cell(2, 1).text = "25 C"
    slide.shapes.add_picture(BytesIO(image_bytes()), Inches(6), Inches(2), width=Inches(2))
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(5), Inches(4), Inches(.5)).text = "分组文本 冷却系统"
    stream = BytesIO()
    presentation.save(stream)
    return stream.getvalue()


def create_samples(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for filename, content in (("sample.pdf", pdf_bytes()), ("scan.pdf", pdf_bytes(scanned=True)),
                              ("sample.xlsx", excel_bytes()), ("sample.pptx", ppt_bytes())):
        (directory / filename).write_bytes(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成 PDF、Excel、PPT 和扫描页样例，需要 test 依赖")
    parser.add_argument("directory", nargs="?", type=Path, default=Path("data/samples"))
    create_samples(parser.parse_args().directory)
