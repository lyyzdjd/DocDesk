"""Offline document readers. They never start Office or follow embedded hyperlinks."""
from collections import Counter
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
from unicodedata import normalize
from zipfile import ZipFile

import figures
from paper import condensed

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


def drawing_label(drawing, caption=""):
    props = drawing.xpath(".//wp:docPr | .//pic:cNvPr")
    explicit = (p.get(k) for k in ("title", "descr") for p in props)
    return figures.label(*explicit, caption, *(p.get("name") for p in props))


def read_docx(path, blocks):
    from docx import Document
    from docx.drawing import Drawing
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for item in Document(path).iter_inner_content():
        if isinstance(item, Table):
            put(blocks, "table", rows=[[c.text for c in r.cells] for r in item.rows])
            for drawing in item._element.xpath(".//w:drawing[.//a:blip]"):
                figures.add(blocks, drawing_label(drawing))
            continue
        style = item.style.name if item.style is not None else ""
        heading = re.match(r"(?:Heading|标题)\s*(\d+)", style, re.I)
        level = int(heading[1]) if heading else 1 if style in ("Title", "标题") else None
        kind = "heading" if level else "paragraph"
        drawings = item._element.xpath(".//w:drawing[.//a:blip]")
        if not drawings:
            put(blocks, kind, item.text, level=level)
            continue
        caption = ""
        following = item._element.getnext()
        if (len(drawings) == 1 and not item.text.strip() and following is not None
                and following.tag.endswith("}p") and not following.xpath(".//w:drawing")):
            below = Paragraph(following, item._parent)
            styled = below.style is not None and below.style.style_id in ("Caption", "题注")
            caption = figures.caption(below.text, styled)
        # A drawing can occur between two text nodes of the same run.
        parts = []
        for segment in item.iter_inner_content():
            for run in getattr(segment, "runs", (segment,)):
                for child in run.iter_inner_content():
                    if isinstance(child, str):
                        parts.append(child)
                    elif isinstance(child, Drawing) and child.has_picture:
                        put(blocks, kind, "".join(parts), level=level)
                        parts.clear()
                        name = drawing_label(child._drawing, caption)
                        figures.add(blocks, name)
                        if caption and name and name == figures.label(caption):
                            # Compare labels consistently but display the original
                            # spacing. The intact paragraph remains available for scoring.
                            blocks[-1].update(image_name=caption, caption_block=blocks[-1]["id"] + 1)
        put(blocks, kind, "".join(parts), level=level)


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
            for name in figures.sheet_names(book, sheet):
                figures.add(blocks, name, sheet=sheet.title)
    finally:
        book.close()


def read_pptx(path, blocks):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    def visit(shapes, page):
        for shape in sorted(shapes, key=lambda s: (s.top or 0, s.left or 0)):
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                visit(shape.shapes, page)
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                prop = shape._element.nvPicPr.cNvPr
                name = figures.label(prop.get("title"), prop.get("descr"), shape.name)
                figures.add(blocks, name, page=page)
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
        return re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", result.stdout.decode("utf8").replace("\r\n", "\n")).strip()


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


def scan_region(page):
    """Find a large image (possibly tiled) with little text inside its body."""
    x0, y0, x1, y1 = page.bbox
    area = page.width * page.height
    if not area:
        return None
    boxes = []
    coverage = 0
    for image in page.images:
        left, top = max(image["x0"], x0), max(image["top"], y0)
        right, bottom = min(image["x1"], x1), min(image["bottom"], y1)
        if right <= left or bottom <= top:
            continue
        fraction = (right - left) * (bottom - top) / area
        if fraction >= .005:
            boxes.append((left, top, right, bottom))
            coverage += fraction
    # Multiple separated pictures can take up less area than a single scan.
    threshold = .20 if len(boxes) >= 2 else .28
    if coverage < threshold:
        return None
    left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
    right, bottom = max(b[2] for b in boxes), max(b[3] for b in boxes)
    coverage = min(coverage, (right - left) * (bottom - top) / area)
    if coverage < threshold:
        return None
    # Page furniture and native text beside the scan cannot establish that
    # the image itself has a usable text layer.
    margin = page.height * .10
    def inside_image(c):
        x, y = (c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2
        if not (left <= x <= right and max(top, y0 + margin) <= y <= min(bottom, y1 - margin)):
            return False
        # A native title in the gap between separate scans is not a text layer.
        return len(boxes) > 8 or any(l <= x <= r and t <= y <= b for l, t, r, b in boxes)

    body = sum(len(c["text"].strip()) for c in page.chars if inside_image(c))
    if body >= max(24, 120 * coverage):
        return None
    return ((left - x0) / page.width, (top - y0) / page.height,
            (right - x0) / page.width, (bottom - y0) / page.height)


def line_key(line):
    # Whitespace can differ after OCR. Signs and decimal points matter.
    return "".join(normalize("NFKC", line).casefold().split())


def native_lines(blocks):
    known = Counter()
    for block in blocks:
        lines = (" ".join(row) for row in block["rows"]) if "rows" in block else block["text"].splitlines()
        known.update(line_key(line) for line in lines)
    return known


def extra_lines(text, original):
    # One native line can suppress at most one OCR line across the whole page.
    known = original if isinstance(original, Counter) else native_lines(original)
    result = []
    for line in text.splitlines():
        key = line_key(line)
        if known[key]:
            known[key] -= 1
        elif key:
            result.append(line)
    return "\n".join(result)


def sparse_scan(text, fraction):
    # Page headers, and other regions with good OCR, must not cover up
    # barely legible labels in a large scan.
    return len(condensed(text)) < max(12, round(60 * fraction))


def ocr_figures(page, images, bitmap, blocks, original, scratch, n, stopped, warnings):
    """Keep a name for a blank picture even if a different picture has text."""
    from PIL import ImageOps
    w, h = bitmap.size
    x, y = page.bbox[:2]
    known = native_lines(original)
    sparse = []
    for index, (image, name) in enumerate(zip(images, figures.pdf_names(page, images)), 1):
        if stopped():
            raise InterruptedError()
        box = (max(0, int((image["x0"]-x)*w/page.width)),
               max(0, int((image["top"]-y)*h/page.height)),
               min(w, int((image["x1"]-x)*w/page.width)+1),
               min(h, int((image["bottom"]-y)*h/page.height)+1))
        text = ""
        if box[2] > box[0] and box[3] > box[1]:
            try:
                # Leave a narrow OCR margin without including adjacent captions
                # or pixels belonging to the next picture.
                crop = ImageOps.expand(bitmap.crop(box), border=4, fill="white")
                text = extra_lines(ocr(crop, scratch), known)
            except InterruptedError:
                raise
            except Exception as exc:
                warnings.append(f"第 {n} 页图片识别异常。{exc}")
        fraction = max(0, box[2]-box[0]) * max(0, box[3]-box[1]) / (w*h)
        if fraction >= .03 and sparse_scan(text, fraction):
            sparse.append(str(index))
        if text:
            put(blocks, "ocr", text, n)
        else:
            figures.add(blocks, name, page=n)
    if sparse:
        warnings.append(f"第 {n} 页第 {'、'.join(sparse)} 张图片识别文字过少，请复核。")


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
            missing = False
            try:
                if page is not None and mode != "always":
                    pdf_blocks(page, n, blocks, warnings)
                weak = sum(len(b["text"].strip()) for b in blocks[before:]) < 24
                has_native = len(blocks) > before
                images = figures.pdf_images(page) if page is not None else []
                region = scan_region(page) if has_native and images else None
                # A few divider lines beside a logo do not make a scan. Keep
                # automatic OCR for more complex vector pages and outlined text.
                icons_only = (page is not None and page.images and not images and not page.curves
                              and len(page.lines) <= 4)
                need = (page is None or mode == "always" or (not has_native and not icons_only)
                        or region or (weak and images))
                missing = page is None or bool(images)
                if region and mode == "off":
                    warnings.append(f"第 {n} 页疑似含扫描正文，OCR 已关闭，请复核。")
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
                        if mode == "auto" and 2 <= len(images) <= 8 and page.cropbox == page.bbox:
                            # Bound process starts for tiled scans. Do not discard
                            # original table structure or replace other pictures.
                            ocr_figures(page, images, bitmap, blocks, blocks[before:], scratch, n, stopped, warnings)
                            missing = False
                            continue
                        if region and page.cropbox == page.bbox:
                            # pdfplumber uses top-origin coordinates, like PIL. If the
                            # visible box differs, use the full render to avoid clipping.
                            w, h = bitmap.size
                            left, top, right, bottom = region
                            bitmap = bitmap.crop((max(0, int(left*w)-3), max(0, int(top*h)-3),
                                                  min(w, int(right*w)+4), min(h, int(bottom*h)+4)))
                        if stopped():
                            raise InterruptedError()
                        text = ocr(bitmap, scratch)
                    else:
                        image.seek(i)
                        text = ocr(image, scratch)
                    if has_native:
                        text = extra_lines(text, blocks[before:])
                        if region and sparse_scan(text, (region[2]-region[0]) * (region[3]-region[1])):
                            warnings.append(f"第 {n} 页疑似含扫描正文，补充识别文字过少，请复核。")
                    if text:
                        put(blocks, "ocr", text, n)
                        missing = False
                elif page is not None and has_native and not region:
                    # A searchable full-page scan already has a text layer.
                    missing = any(im["width"] * im["height"] < .8 * page.width * page.height
                                  for im in images)
                if before == len(blocks) and not missing:
                    warnings.append(f"第 {n} 页无可提取文字" + ("，OCR 已关闭" if mode == "off" else ""))
            except InterruptedError:
                raise
            except Exception as exc:
                warnings.append(f"第 {n} 页处理异常。{exc}")
            finally:
                if page is not None:
                    try:
                        if missing:
                            for name in figures.pdf_names(page, images):
                                figures.add(blocks, name, page=n)
                    finally:
                        page.close()
                elif missing:
                    figures.add(blocks, path.stem if total == 1 else "", page=n)


class Body(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "noscript", "template"):
            self.hidden += 1
        if not self.hidden and tag == "img":
            info = dict(attrs)
            name = figures.link_label(figures.label(info.get("alt"), info.get("title")), info.get("src"))
            self.parts.extend(["\n", (name,), "\n"])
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
    def flush_code():
        # put() trims leading whitespace, which would turn indented code into
        # rendered Markdown on export.
        blocks.append(dict(id=len(blocks)+1, type="markdown", page=None, sheet=None,
                           text="\n".join(chunk).rstrip("\n"), fenced=True))
        chunk.clear()

    fence = raw_close = None
    indented = False
    for line in text.splitlines():
        if raw_close:
            chunk.append(line)
            raw_close = figures.html_closer(line, raw_close)
            continue
        if fence:
            chunk.append(line)
            if fence.fullmatch(line):
                flush_code()
                fence = None
            continue
        indent = line.expandtabs(4).startswith("    ")
        if indented and not indent and line.strip():
            flush_code()
            indented = False
        if indented or (not chunk and indent and line.strip()):
            indented = True
            chunk.append(line)
            continue
        opening = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line)
        if opening and not (opening[1][0] == "\x60" and "\x60" in opening[2]):
            flush()
            marker = opening[1]
            fence = re.compile(r" {0,3}" + marker[0] + "{%d,}" % len(marker) + r"[ \t]*")
            chunk.append(line)
            continue
        raw_close = figures.html_closer(line)
        if raw_close:
            chunk.append(line)
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            flush()
            put(blocks, "heading", heading[2], level=len(heading[1]))
        elif not line.strip():
            flush()
        else:
            chunk.append(line)
    if fence or indented:
        flush_code()
    else:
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
            buffer = []
            for part in [*parser.parts, None]:
                if isinstance(part, str):
                    buffer.append(part)
                    continue
                for line in "".join(buffer).splitlines():
                    put(blocks, "paragraph", line)
                buffer.clear()
                if part:
                    figures.add(blocks, part[0])
        elif ext == ".json":
            put(blocks, "code", json.dumps(json.loads(text), ensure_ascii=False, indent=2))
        elif ext == ".md":
            markdown(text, blocks)
        else:
            for part in re.split(r"\n\s*\n", text):
                put(blocks, "paragraph", part)
