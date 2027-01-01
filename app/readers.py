"""Offline document readers. They never start Office or follow embedded hyperlinks."""
from pathlib import Path
import csv
import io
import json
import os
import re
import subprocess
import tempfile
import threading
from html.parser import HTMLParser
from zipfile import ZipFile

IMAGES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
OFFICE = {".docx", ".xlsx", ".pptx"}
FORMATS = OFFICE | IMAGES | {".pdf", ".txt", ".md", ".csv", ".tsv", ".html", ".htm", ".json"}
APP = Path(__file__).resolve().parent
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PDFIUM_LOCK = threading.RLock()  # PDFium is process-global, even for separate documents.


def cell(value):
    return "" if value is None else str(value).replace("\x00", "").strip()


def table_text(rows):
    def line(row):
        vals = [cell(c).replace("\\", "\\\\").replace("|", "\\|").replace("\r", "").replace("\n", "<br>") for c in row]
        return "| " + " | ".join(vals + [""] * (width - len(row))) + " |"
    width = max(map(len, rows))
    return "\n".join([line(rows[0]), line(["---"] * width)] + [line(r) for r in rows[1:]])


def put(blocks, kind, value="", page=None, sheet=None, level=None, rows=None):
    if rows is not None:
        rows = [[cell(c) for c in r] for r in rows]
        if not any(any(r) for r in rows):
            return
        value = table_text(rows)
    value = cell(value)
    if value:
        b = dict(id=len(blocks) + 1, type=kind, page=page, sheet=sheet, text=value)
        if level:
            b["level"] = level
        if rows is not None:
            b["rows"] = rows
        blocks.append(b)


def read_docx(path, blocks):
    from docx import Document
    from docx.table import Table
    for item in Document(path).iter_inner_content():
        if isinstance(item, Table):
            put(blocks, "table", rows=[[c.text for c in r.cells] for r in item.rows])
        else:
            style = item.style.name if item.style is not None else ""
            heading = re.match(r"(?:Heading|标题)\s*(\d+)", style, re.I)
            level = int(heading[1]) if heading else 1 if style in ("Title", "标题") else None
            put(blocks, "heading" if level else "paragraph", item.text, level=level)


def read_xlsx(path, blocks):
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                continue
            if (sheet.max_row or 1) * (sheet.max_column or 1) > 2_000_000:
                raise ValueError("工作表范围超过 200 万格，请先拆分或清除多余格式。")
            rows = []
            for i, row in enumerate(sheet.iter_rows(values_only=True)):
                if (i + 1) * len(row) > 2_000_000:
                    raise ValueError("工作表过大，请先拆分。")
                vals = [cell(v) for v in row]
                while vals and not vals[-1]:
                    vals.pop()
                rows.append(vals)
            while rows and not rows[-1]:
                rows.pop()
            if rows:
                width = max(map(len, rows))
                put(blocks, "table", sheet=sheet.title, rows=[r + [""] * (width - len(r)) for r in rows])
    finally:
        book.close()


def read_pptx(path, blocks):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    def visit(shapes, page):
        for shape in sorted(shapes, key=lambda s: (s.top or 0, s.left or 0)):
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                visit(shape.shapes, page)
            elif shape.has_table:
                put(blocks, "table", page=page, rows=[[c.text for c in r.cells] for r in shape.table.rows])
            elif shape.has_text_frame:
                title = shape == slide.shapes.title
                put(blocks, "heading" if title else "paragraph", shape.text, page, level=2 if title else None)
    for i, slide in enumerate(Presentation(path).slides, 1):
        visit(slide.shapes, i)


def ocr(image, scratch):
    if os.name != "nt":
        raise RuntimeError("此 OCR 需要 Windows 系统。")
    from PIL import ImageOps
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        file = Path(folder) / "page.png"
        bitmap = ImageOps.exif_transpose(image)
        bitmap.thumbnail((3800, 3800))
        if max(bitmap.size) < 1300:
            bitmap = bitmap.resize(tuple(2 * x for x in bitmap.size))
        rgba = bitmap.convert("RGBA")
        rgba.load()
        from PIL import Image
        white = Image.new("RGB", bitmap.size, "white")
        white.paste(rgba, mask=rgba.getchannel("A"))
        white.save(file)
        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-File", str(APP / "ocr.ps1"), str(file.resolve())],
                                capture_output=True, timeout=100, creationflags=HIDDEN)
        if result.returncode:
            raise RuntimeError("Windows OCR 失败，请检查语言包。" + result.stderr.decode("utf8","replace")[:220])
        return re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", result.stdout.decode("utf8")).strip()


def pdf_blocks(page, n, blocks, warnings):
    try:
        tables = page.find_tables()
        tables = [(t.bbox, t.extract()) for t in tables if len(t.rows) >= 2 and len(t.columns) >= 2]
        if not tables:
            put(blocks, "paragraph", page.extract_text(), n)
            return
        def outside(obj):
            if obj.get("object_type") != "char":
                return True
            x, y = (obj["x0"] + obj["x1"]) / 2, (obj["top"] + obj["bottom"]) / 2
            return not any(l <= x < r and top <= y < bot for (l, top, r, bot), _ in tables)
        items = [(bbox[1], bbox[0], "table", rows) for bbox, rows in tables]
        for line in page.filter(outside).extract_text_lines(return_chars=False):
            items.append((line["top"], line["x0"], "paragraph", line["text"]))
        for _, _, kind, value in sorted(items, key=lambda item: item[:2]):
            if kind == "table":
                put(blocks, kind, page=n, rows=value)
            else:
                put(blocks, kind, value, n)
    except Exception as exc:
        warnings.append(f"第 {n} 页表格识别异常，按纯文本读取。{exc}")
        put(blocks, "paragraph", page.extract_text(), n)


def read_pages(path, blocks, warnings, scratch, mode, stopped, progress):
    from contextlib import ExitStack
    with ExitStack() as stack:
        pdf = None
        raster = None
        if path.suffix.lower() == ".pdf":
            import pdfplumber
            pdf = stack.enter_context(pdfplumber.open(path))
            total = len(pdf.pages)
        else:
            from PIL import Image
            image = stack.enter_context(Image.open(path))
            total = getattr(image, "n_frames", 1)
        for i in range(total):
            if stopped():
                raise InterruptedError()
            n = i + 1
            progress(n, total)
            before = len(blocks)
            page = pdf.pages[i] if pdf is not None else None
            try:
                if page is not None and mode != "always":
                    pdf_blocks(page, n, blocks, warnings)
                weak = sum(len(b["text"].strip()) for b in blocks[before:]) < 24
                need = page is None or mode == "always" or (mode == "auto" and
                    (before == len(blocks) or (weak and page.images)))
                if need and mode != "off":
                    if page is not None:
                        from contextlib import closing
                        import pypdfium2
                        def close_raster():
                            with PDFIUM_LOCK:
                                raster.close()
                        with PDFIUM_LOCK:
                            if raster is None:
                                raster = pypdfium2.PdfDocument(str(path))
                                stack.callback(close_raster)
                            with closing(raster[i]) as p, closing(p.render(scale=min(2.6, 3700/max(p.get_size())))) as render:
                                bitmap = render.to_pil().copy()
                        text = ocr(bitmap, scratch)
                    else:
                        image.seek(i)
                        text = ocr(image, scratch)
                    if text and (before == len(blocks) or len(text) > sum(len(b["text"]) for b in blocks[before:])):
                        del blocks[before:]
                        put(blocks, "ocr", text, n)
                if before == len(blocks):
                    warnings.append(f"第 {n} 页无可提取文字" + ("，OCR 已关闭" if mode == "off" else ""))
            except Exception as exc:
                warnings.append(f"第 {n} 页处理异常。{exc}")
            finally:
                if page is not None:
                    page.close()


class Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "noscript", "template"):
            self.hidden += 1
        if not self.hidden and tag in ("br","p","div","li","tr","h1","h2","h3","h4","section"):
            self.parts.append("\n")
        if tag in ("td","th"):
            self.parts.append("\t")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "noscript", "template"):
            self.hidden = max(0, self.hidden - 1)
        if tag in ("p","div","li","tr","h1","h2","h3","h4","section"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def decode(path):
    raw = path.read_bytes()
    for enc in (["utf-16"] if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ["utf-8-sig", "gb18030"]):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    raise ValueError("无法识别编码，请另存为 UTF-8。")


def markdown(text, blocks):
    chunk = []
    def flush():
        def split(row):
            return [v.strip().replace(r"\|","|") for v in re.split(r"(?<!\\)\|", row.strip().strip("|"))]
        if len(chunk)>=2 and "|" in chunk[0] and all(re.fullmatch(r":?-{3,}:?", c) for c in split(chunk[1])) and all("|" in row for row in chunk):
            put(blocks, "table", rows=[split(chunk[0])] + [split(row) for row in chunk[2:]])
        else:
            put(blocks, "markdown", "\n".join(chunk))
        chunk.clear()
    fence = None
    for line in text.splitlines():
        if line.strip().startswith(("\x60\x60\x60", "~~~")):
            marker = line.strip()[:3]
            fence = None if fence == marker else (fence or marker)
            chunk.append(line)
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if not fence and heading:
            flush()
            put(blocks, "heading", heading[2], level=len(heading[1]))
        elif not fence and not line.strip():
            flush()
        else:
            chunk.append(line)
    flush()


def validate(path):
    if path.stat().st_size > 250 * 1024**2:
        raise ValueError("文件超过 250 MB，请先拆分。")
    if path.suffix.lower() in OFFICE:
        with ZipFile(path) as z:
            if sum(i.file_size for i in z.infolist()) > 768 * 1024**2:
                raise ValueError("Office 解压体积过大，请先拆分。")


def native(path, blocks, warnings, scratch, mode, stopped, progress):
    ext = path.suffix.lower()
    if ext in OFFICE:
        {".docx": read_docx, ".xlsx": read_xlsx, ".pptx": read_pptx}[ext](path, blocks)
    elif ext in IMAGES or ext == ".pdf":
        read_pages(path, blocks, warnings, scratch, mode, stopped, progress)
    else:
        text = decode(path)
        if ext in (".csv", ".tsv"):
            delimiter = "\t" if ext == ".tsv" else ","
            put(blocks, "table", rows=list(csv.reader(io.StringIO(text), delimiter=delimiter)))
        elif ext in (".htm", ".html"):
            parser = Body()
            parser.feed(text)
            parser.close()
            for line in "".join(parser.parts).splitlines():
                put(blocks, "paragraph", line)
        elif ext == ".json":
            put(blocks, "code", json.dumps(json.loads(text), ensure_ascii=False, indent=2))
        elif ext == ".md":
            markdown(text, blocks)
        else:
            for part in re.split(r"\n\s*\n", text):
                put(blocks, "paragraph", part)
