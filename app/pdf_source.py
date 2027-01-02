"""Read PDF evidence once and keep review markup out of all engine inputs."""
from contextlib import closing, contextmanager
from collections import defaultdict
from pathlib import Path
import re
import tempfile
from unicodedata import normalize

from readers import PDFIUM_LOCK
from paper import BIB, INLINE_ENTRY, ENTRY, condensed

WIDE_LATIN = re.compile(r"[Ａ-Ｚａ-ｚ０-９]")
# An en dash between words survives a line break, unlike a soft hyphen.
WRAPPED_DASH = re.compile(r"\b([A-Za-z]{4,40})–[ \t]*\n[ \t]*([a-z]{4,40})\b")


def advance(a, b):
    if not a["text"] or not b["text"] or a["fontname"] != b["fontname"]:
        return None
    if abs(a["top"]-b["top"]) > 1 or not a["size"]:
        return None
    return (b["x0"]-a["x0"]) / a["size"]


def glyph_widths(pages):
    # Pool by font across pages. A rare glyph may occur only at word endings
    # in the abstract but also inside words in the references.
    metrics = defaultdict(list)
    for chars in pages:
        for a, b in zip(chars, chars[1:]):
            if WIDE_LATIN.fullmatch(a["text"]) and WIDE_LATIN.fullmatch(b["text"]):
                v = advance(a, b)
                if v and .1 < v < 1.25:
                    metrics[a["fontname"], a["text"]].append(v)
    return {k: sorted(v)[len(v)//20] for k, v in metrics.items()}


def spacing_spans(chars, widths=None):
    """Some full-width PDF fonts have proportional advances but no space glyphs."""
    if widths is None:
        widths = glyph_widths([chars])
    pieces = []
    for i,a in enumerate(chars):
        b = chars[i+1] if i+1<len(chars) else None
        v = advance(a,b) if b else None
        if a["text"] in ("\ue011", "-", "－"):
            if v and 0 < v < 1.5:
                pieces.append("-")
            elif b and WIDE_LATIN.fullmatch(b["text"]):
                pieces.append("\u00ad")
            continue
        if not WIDE_LATIN.fullmatch(a["text"]):
            pieces.append("|")
            continue
        pieces.append(normalize("NFKC",a["text"]))
        if not b or not WIDE_LATIN.fullmatch(b["text"]):
            continue
        width = widths.get((a["fontname"],a["text"]), .67)
        if not v or v < 0 or v > width+.16:
            pieces.append(" ")
    def join_lines(s):
        if "\u00ad" not in s:
            return s
        from pdf_cleanup import WORDS
        def join(match):
            left, right = (word.lower() for word in match.groups())
            if left in WORDS and right in WORDS and left+right not in WORDS:
                return "-".join(match.groups())
            return "".join(match.groups())
        return re.sub(r"([a-zA-Z]+)\u00ad([a-zA-Z]+)", join, s).replace("\u00ad", "")
    return [join_lines(s) for s in "".join(pieces).split("|") if 3 <= len(s) <= 600]


def word_spacing(source, pages, stopped):
    import pdfplumber
    index = defaultdict(set)
    samples = []
    with pdfplumber.open(source) as pdf:
        for number in pages:
            if stopped():
                raise InterruptedError()
            page = pdf.pages[number]
            try:
                sample = []
                for char in page.chars:
                    if WIDE_LATIN.fullmatch(char["text"]) or char["text"] in ("\ue011", "-", "－"):
                        sample.append({k: char[k] for k in ("fontname", "top", "size", "x0", "text")})
                    elif sample and sample[-1]["text"]:
                        sample.append(dict(text="", fontname=None))
                samples.append(sample)
            finally:
                page.close()
    widths = glyph_widths(samples)
    for chars in samples:
        if stopped():
            raise InterruptedError()
        for span in spacing_spans(chars, widths):
            compact = re.sub(r"[ -]", "", span)
            if len(compact) < 3 or compact.isdigit():
                continue
            # Engine line breaks need not match the source PDF.
            for i in range(max(1, len(compact)-4)):
                index[compact[i:i+5]].add((compact, span, i))
    return index


def index_citations(text, evidence):
    compact = re.sub(r"\s+", "", text)
    # Save only short contexts for checking a duplicated OCR fragment at a
    # formula reference. This evidence is discarded before serialization.
    for m in re.finditer(r"式\(\d{1,4}(?:[-.]\d{1,4})?\)", compact):
        evidence.setdefault("mentions", []).append(compact[max(0, m.start()-5):m.end()+100])
    for match in re.finditer(r"\[(\d{1,3}(?:-\d{1,3})?)\]", compact):
        key = compact[max(0, match.start()-6):match.start()]
        if len(key) == 6:
            evidence["cites"].setdefault(key, set()).add(match[1])
    for match in re.finditer(r"(?m)^\s*\[(\d{1,3})\][ \t]*(.{5,})", text):
        key = (match[1], condensed(match[2])[:6])
        evidence["entries"].setdefault(key, []).append(text[max(0, match.start()-200):match.start()].strip())


def split_entry(text, evidence, stats):
    first = ENTRY.match(normalize("NFKC", text))
    if not first or not first[1]:
        return text
    previous = int(first[1])
    parts = []
    start = 0
    for match in INLINE_ENTRY.finditer(text):
        if int(match[1]) != previous + 1:
            continue
        key = (match[1], condensed(text[match.end():match.end()+30])[:6])
        tails = evidence["entries"].get(key, [])
        if len(tails) != 1:
            continue
        part = text[start:match.start()]
        # A column break can swallow the end of the preceding entry. Restore
        # only a short bibliographic suffix anchored uniquely in the PDF.
        anchor = part[-16:]
        if len(anchor) == 16 and tails[0].count(anchor) == 1:
            tail = tails[0].split(anchor)[1].strip()
            if re.fullmatch(r"[A-Za-z .,:;()0-9\-–]{3,90}", tail) and re.search(r"\d{4}", tail):
                part += " " + tail
                stats["reference_tails"] += 1
        parts.append(part)
        start = match.start()
        previous += 1
        stats["split_references"] += 1
    return "\n\n".join(parts + [text[start:].lstrip()]) if parts else text


REPEATED_MENTION = re.compile(
    r"(?P<start>^|[。！？])(?P<a>[\u3400-\u9fff])"
    r"(?P<phrase>式\s*[(（]\d{1,4}(?:[-.]\d{1,4})?[)）][\u3400-\u9fff]{8,65})"
    r"(?P<b>[\u3400-\u9fff])(?P<copy>式\s*[(（]\d{1,4}(?:[-.]\d{1,4})?[)）][\u3400-\u9fff]{8,65})"
)


def deduplicate_mentions(text, mentions, stats):
    def compact(s):
        return re.sub(r"\s+", "", normalize("NFKC", s))
    def repair(match):
        first = compact(match["a"] + match["phrase"])
        second = compact(match["b"] + match["copy"])
        if first[1:] != second[1:] or first == second:
            return match[0]
        if any(first in line for line in mentions) or not any(second in line for line in mentions):
            return match[0]
        stats["duplicate_mentions"] = stats.get("duplicate_mentions", 0) + 1
        return match["start"] + match["b"] + match["copy"]
    return REPEATED_MENTION.sub(repair, text)


def repair_citations(blocks, evidence):
    stats = {"fixed_citations": 0, "split_references": 0, "reference_tails": 0}
    if not evidence:
        return {}
    # A running journal header may be OCRed even when the title is correct.
    # Require the next title to match the first page and a single glyph error.
    if len(blocks) > 1 and blocks[1]["type"] == "heading":
        header = blocks[0]["text"]
        lines = evidence.get("header", [])
        candidates = [s for s in lines if len(s) == len(header)
                      and sum(a != b for a,b in zip(s, header)) == 1]
        if (len(candidates) == 1 and re.fullmatch(r"[\u3400-\u9fff]{7,28}", header)
                and condensed(blocks[1]["text"]) in lines):
            blocks[0].setdefault("raw_text", header)
            blocks[0]["text"] = candidates[0]
            stats["fixed_header"] = 1
    bibliography = False
    for b in blocks:
        old = b["text"]
        if (b["type"] in ("code", "table", "equation", "formula")
                or any(s in old for s in ("data:image/", "~~~", "\x60", "$$", "<table"))):
            continue
        if BIB.fullmatch(normalize("NFKC", old)):
            bibliography = True
            continue
        if bibliography:
            new = split_entry(old, evidence, stats)
        else:
            def fix(match):
                left = re.sub(r"\s+|<sup>", "", normalize("NFKC", old[max(0,match.start()-35):match.start()]))
                candidates = evidence["cites"].get(left[-6:], set())
                if len(candidates) != 1:
                    return match[0]
                value = next(iter(candidates))
                if value.replace("-", "") != match[1] or (match[2] and "-" not in value):
                    return match[0]
                stats["fixed_citations"] += 1
                return "[" + value + "]"
            new = re.sub(r"(?<![!\\])[\[［]([0-9]{1,6})([\]］](?!\()|(?=[\u3400-\u9fff]))", fix, old)
            if "式" in new:
                new = deduplicate_mentions(new, evidence.get("mentions", []), stats)
        if new != old:
            b.setdefault("raw_text", old)
            b["text"] = new
    return {k:v for k,v in stats.items() if v}


def inspect_source(source, target, stopped):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    # Never remove form fields, links, stamps or redactions.
    review = {raw.FPDF_ANNOT_TEXT, raw.FPDF_ANNOT_FREETEXT, raw.FPDF_ANNOT_INK,
              raw.FPDF_ANNOT_HIGHLIGHT, raw.FPDF_ANNOT_UNDERLINE, raw.FPDF_ANNOT_SQUIGGLY,
              raw.FPDF_ANNOT_STRIKEOUT, raw.FPDF_ANNOT_POPUP}
    removed = 0
    equations = {}
    wide_pages = []
    mixed_pages = []
    citations = {"cites": {}, "entries": {}}
    dashes = defaultdict(set)
    with PDFIUM_LOCK, closing(pdfium.PdfDocument(str(source))) as pdf:
        for number in range(len(pdf)):
            if stopped():
                raise InterruptedError()
            with closing(pdf[number]) as page:
                for index in reversed(range(raw.FPDFPage_GetAnnotCount(page))):
                    annot = raw.FPDFPage_GetAnnot(page, index)
                    if not annot:
                        continue
                    try:
                        subtype = raw.FPDFAnnot_GetSubtype(annot)
                    finally:
                        raw.FPDFPage_CloseAnnot(annot)
                    if subtype in review:
                        if not raw.FPDFPage_RemoveAnnot(page, index):
                            raise ValueError(f"第 {number+1} 页批注过滤失败")
                        removed += 1
                with closing(page.get_textpage()) as layer:
                    raw_text = layer.get_text_bounded()
                    # The first engine may export unpaged Markdown. Flag sparse
                    # mixed pages even outside the five-page routing sample.
                    if 0 < len(raw_text.strip()) < 240:
                        left, bottom, right, top = page.get_bbox()
                        area = (right - left) * (top - bottom)
                        image_area = image_count = 0
                        for image in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=1):
                            # pypdfium2 4.x exposed the same box as get_pos().
                            bounds = getattr(image, "get_bounds", None) or image.get_pos
                            x0, y0, x1, y1 = bounds()
                            visible = max(0, min(right, x1) - max(left, x0)) * max(0, min(top, y1) - max(bottom, y0))
                            if visible >= .005 * area:
                                image_area += visible
                                image_count += 1
                        if area and image_area >= (.20 if image_count >= 2 else .28) * area:
                            mixed_pages.append(number + 1)
                    if re.search(r"[Ａ-Ｚａ-ｚ]{10,}", raw_text):
                        wide_pages.append(number)
                    text = normalize("NFKC", raw_text).replace("\r", "")
                for left, right in WRAPPED_DASH.findall(text):
                    dashes[left+right].add(left+"–"+right)
                text = text.translate(str.maketrans("−–‐", "---"))
                if number == 0:
                    citations["header"] = [condensed(s.split("/")[-1]) for s in text.splitlines()[:6]]
                index_citations(text, citations)
                for line in text.splitlines():
                    label = re.search(r"\((\d{1,3}[-.]\d{1,3})\)\s*$", line)
                    if label and not re.search(r"[\u3400-\u9fff]|(?:fig|eq)\.?\s*$", line[:label.start()], re.I):
                        equations.setdefault(label[1], number + 1)
        if removed:
            pdf.save(str(target), flags=raw.FPDF_NO_INCREMENTAL)
            with closing(pdfium.PdfDocument(str(target))) as check:
                if len(check) != len(pdf):
                    raise ValueError("过滤后的 PDF 页数不一致")
    if dashes:
        citations["dashes"] = {key: next(iter(values)) for key, values in dashes.items()
                               if len(values) == 1}
    if wide_pages:
        try:
            citations["spacing"] = word_spacing(source, wide_pages, stopped)
        except InterruptedError:
            raise
        except Exception:
            # The independent dictionary pass still works without glyph coordinates.
            citations["spacing"] = {}
    return dict(annotations_filtered=removed, equation_pages=equations,
                mixed_pages=mixed_pages, _citations=citations)


@contextmanager
def engine_input(source, scratch, stopped):
    if source.suffix.lower() != ".pdf" or not source.is_file():
        yield source, {}
        return
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        target = Path(folder) / "document.pdf"
        try:
            evidence = inspect_source(source, target, stopped)
        except InterruptedError:
            raise
        except Exception as exc:
            evidence = {"filter_error": str(exc)[:180]}
        yield (target if evidence.get("annotations_filtered") else source), evidence
