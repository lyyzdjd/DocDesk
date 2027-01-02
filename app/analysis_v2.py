"""Local format inspection, routing, and quality indicators. No model imports."""
# DocDesk paper checks R2
import paper
import figures
import re
from collections import Counter
from zipfile import ZipFile
from readers import IMAGES

ROUTES = {
    "text": ("native",),
    "sheet": ("native",),
    "office": ("markitdown", "native", "docling"),
    "office_layout": ("docling", "native", "markitdown"),
    "photo": ("native", "mineru", "docling"),
    "scan": ("mineru", "docling", "native"),
    "pdf": ("native", "markitdown", "docling", "mineru"),
    "layout": ("docling", "native", "mineru", "markitdown"),
    "equation": ("mineru", "docling", "native"),
}


def sample_indices(n):
    return sorted({i * (n-1)//4 for i in range(5)}) if n else []


def inspect_pdf(path, p, stopped):
    import pdfplumber
    with pdfplumber.open(path) as pdf:
        p["pages"] = len(pdf.pages)
        for i in sample_indices(p["pages"]):
            if stopped():
                raise InterruptedError()
            page = pdf.pages[i]
            try:
                words = page.extract_words()
                text = " ".join(w["text"] for w in words)
                p["sample"].append(i+1)
                p["text_hint"] += len(re.sub(r"\s", "", text))
                image_area = sum(x["width"]*x["height"] for x in page.images)
                if image_area > (.35 if words else .05)*page.width*page.height and len(text.strip()) < 90:
                    p["scans"] += 1
                p.setdefault("_samples", {})[i+1] = paper.page_samples(text)
                if paper.math_page(text) or (len(re.findall('[∫∑√∂∏≈∇≤≥±∞]|[A-Za-z0-9]\\s*=\\s*[\\w(]', text)) >= 3):
                    p["math"] += 1
                horizontal = [e for e in page.edges if e["orientation"] == "h" and e["width"] > 35]
                vertical = [e for e in page.edges if e["orientation"] == "v" and e["height"] > 15]
                if len(horizontal) >= 3 and len(vertical) >= 3:
                    p["tables"] += 1
                elif len(words) >= 12:
                    # Look for a persistent central gutter on overlapping lines of text.
                    mid = page.width/2
                    left = {int(w["top"]//14) for w in words if w["x1"] < mid-4}
                    right = {int(w["top"]//14) for w in words if w["x0"] > mid+4}
                    crossing = {int(w["top"]//14) for w in words if w["x0"] <= mid+4 and w["x1"] >= mid-4}
                    if len(left & right) >= 5 and len(crossing) < .2*len(left & right):
                        p["columns"] += 1
            finally:
                page.close()
    if p["scans"]:
        return "scan", f"抽查 {len(p['sample'])} 页，发现 {p['scans']} 页疑似扫描件"
    if p["math"]:
        return "equation", "检测到密集数学符号"
    if p["tables"] or p["columns"]:
        return "layout", "检测到表格线或多栏正文"
    return "pdf", "普通电子 PDF，优先保留页码"


def inspect_office(path, p):
    with ZipFile(path) as book:
        if path.suffix.lower()==".docx":
            parts = ["word/document.xml"]
        else:
            slides = sorted((n for n in book.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml",n)),
                            key=lambda n:int(re.search(r"(\d+)\.",n)[1]))
            p["pages"] = len(slides)
            parts = [slides[i] for i in sample_indices(len(slides))]
        for part in parts:
            with book.open(part) as f:
                xml = f.read(4_000_000)
            p["tables"] += len(re.findall(rb"<(?:w|a):tbl(?:\s|>)",xml))
            p["math"] += xml.count(b"<m:oMath")
            p["columns"] += len(re.findall(rb'<w:cols\b[^>]*w:num="[2-9]',xml))
            p["headings"] += len(re.findall(rb'<w:pStyle\b[^>]*w:val="(?:Heading|Title)',xml,re.I))
            p["figures"] += xml.count(b"<w:drawing")+xml.count(b"<p:pic>")
            p["text_hint"] += sum(len(t.decode("utf8","replace").strip()) for t in
                                  re.findall(rb"<[wa]:t(?:\s[^>]*)?>(.*?)</[wa]:t>",xml,re.S))
    if p["tables"] or p["columns"] or p["math"] or p["figures"] >= 3:
        return "office_layout", "Office 含表格、公式、多栏或多幅插图"
    return "office", "普通办公文档，优先轻量转换"


def profile(path, stopped):
    ext = path.suffix.lower()
    p = dict(pages=0, sample=[], text_hint=0, tables=0, columns=0, math=0, headings=0, scans=0, figures=0)
    try:
        if ext == ".pdf":
            kind, note = inspect_pdf(path,p,stopped)
        elif ext in IMAGES:
            from PIL import Image
            with Image.open(path) as im:
                p.update(width=im.width, height=im.height, pages=getattr(im,"n_frames",1))
                if p["pages"]>1 or im.width*im.height >= 1_500_000:
                    kind,note = "scan","多页或高分辨率图片"
                else:
                    kind,note = "photo","小幅图片，优先 Windows OCR"
        elif ext in {".docx",".pptx"}:
            kind, note = inspect_office(path,p)
        elif ext==".xlsx":
            kind,note="sheet","保留工作表和 Excel 公式"
        elif ext in {".htm",".html"}:
            kind,note="office","网页文档，优先轻量转换"
        else:
            kind,note="text","文本或结构化数据"
    except InterruptedError:
        raise
    except Exception as error:
        kind = "pdf" if ext==".pdf" else "photo" if ext in IMAGES else "office_layout"
        note = "预扫描未完成，尝试直接读取"
        p["inspection_error"]=str(error)[:180]
    p.update(kind=kind, reason=note)
    return p


def route(p, ext, requested, mode, available):
    if requested!="auto":
        return [requested]
    if (ext==".pdf" or ext in IMAGES) and mode!="auto":
        p["reason"]="按所选 OCR 模式使用基础版"
        return ["native"]
    return [n for n in ROUTES[p["kind"]] if n=="native" or available(n)]


def quality(blocks, p, warnings):
    """Score observable loss and corruption, not OCR confidence."""
    text = "\n".join(b["text"] for b in blocks)
    is_pdf = p["kind"] in {"pdf","layout","equation"} or bool(p.get("sample"))
    metrics = {}
    if is_pdf:
        metrics = paper.paper_metrics(text, blocks, p.get("_samples", {}), p.get("equation_pages"))
        text = paper.text_for_score(text)
    elif any(figures.has_markup(b) for b in blocks):
        text = figures.body_for_score(blocks)
    count = len(re.sub(r"\s","",text))
    bad = len(re.findall(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f\ue000-\uf8ff]|\(cid:\d+\)",text))
    if is_pdf:
        # Broken embedded math fonts can still produce valid Unicode codepoints.
        bad += len(re.findall(r"(?<=[A-Za-z0-9𝐴-𝑧])[ \t]*[\u0b34-\u0b3f]|(?<=<sup>)[\u0b34-\u0b3f]", text))
    lines = [s.strip() for s in text.splitlines() if len(s.strip()) >= 18 and not s.startswith("|")]
    repeats = sum(max(0,n-1) for n in Counter(lines).values())
    dup = repeats/len(lines) if len(lines)>=5 else 0
    # A label can locate a figure but cannot establish that the page was read.
    pages = {b["page"] for b in blocks if b.get("page") and b["type"] != "image"}
    blank = max(0,p["pages"]-len(pages)) if pages and p["pages"] else None
    tables = sum(b["type"]=="table" for b in blocks)+len(re.findall(r"<table\b",text,re.I))
    headings = sum(b["type"]=="heading" for b in blocks)
    # text_hint only covers the sampled pages. Compare it with the whole output
    # using a full-document estimate, otherwise a short fragment always
    # saturates the ratio at 1 and can never trigger a fallback.
    expected = p["text_hint"]
    if p.get("pages") and p.get("sample"):
        expected = p["text_hint"] * p["pages"] / len(p["sample"])
    ratio = min(1,count/expected) if expected else None
    score,issues = 100,[]
    def loss(points, reason):
        nonlocal score
        score -= points
        issues.append(reason)
    if not count:
        loss(100,"未提取到正文")
    if bad and (bad/count if count else 1)>=.005:
        loss(45,"含较多乱码或未映射字符")
    if ratio is not None and ratio<.65 and p["text_hint"]>=24:
        loss(35,"提取量明显少于抽样估算的全文文字量")
    if dup>=.4:
        loss(25,"长行重复率较高")
    if blank:
        loss(30,f"有 {blank} 页未提取到内容")
    if p["tables"] and not tables:
        loss(25,"预扫描发现表格，结果未保留表格结构")
    elif p["tables"]>tables:
        loss(15,"提取表格数量少于抽样结果")
    if p["headings"]>=2 and not headings:
        loss(20,"未保留检测到的章节标题")
    if not is_pdf and p['math'] and (not re.search('[\\u2200-\\u22ff=]|\\\\(?:frac|sqrt|sum|int)|\\$', text)):
        loss(22, '疑似缺少公式内容')
    if p["kind"]=="scan" and count<12*max(1,p["scans"]):
        loss(30,"扫描件识别文字过少")
    if warnings:
        loss(20,"解析器报告异常")
    return paper.finish_quality(dict(score=max(0,score),issues=issues,chars=count,bad_chars=bad,blank_pages=blank,
                    duplicate_ratio=round(dup,3),sample_coverage=round(ratio,3) if ratio is not None else None,
                    tables=tables,headings=headings), metrics, p.get("math",0), text)
