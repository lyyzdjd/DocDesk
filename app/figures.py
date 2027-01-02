"""Represent untranscribed figures without counting their labels as recognized text."""
import posixpath
import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

from paper import INLINE_DATA

CAPTION = re.compile(r"^(?:图(?:表)?|Fig(?:ure)?\.?)\s*[（(]?(?:\d+(?:[.-]\d+)*|[一二三四五六七八九十]+)[）)]?"
                     r"[\s:：、.．\-–—]*(.+)$", re.I)
PREDICATE = re.compile(r"(?:展示|显示|给出|说明|表明|描述|呈现|体现|列出|比较了|对比了|反映|可见|可以|如图|所示|"
                       r"^(?:是|为|中)|\b(?:shows?|illustrates?|depicts?|compares?|presents?|describes?|is|are)\b)", re.I)


def caption(value, styled=False):
    """A hint for display only. Paragraphs are always retained independently."""
    text = value.strip()
    if not text or "\n" in text or len(text) > (160 if styled else 48):
        return ""
    if styled:
        return text
    match = CAPTION.fullmatch(text)
    if not match:
        return ""
    title = match[1].strip().rstrip("。.")
    if (not title or PREDICATE.search(title) or re.search(r"[，,。！？；;!?]|\b\w+ed\b", title)
            or "了" in title):
        return ""
    return text


def linked_caption(blocks, index):
    """Only collapse an adjacent exact duplicate in the rendered document."""
    if not index:
        return False
    prev, block = blocks[index-1], blocks[index]
    return (prev.get("caption_block") is not None and prev["caption_block"] == block.get("id")
            and prev["type"] == "image" and block["type"] == "paragraph"
            and prev.get("image_name") == block["text"])


GENERIC = re.compile(r"(?:image|picture|figure|photo|graphic|drawing|img|im|图片|图像|插图|对象|形状|图形|通过占位符)[ _-]*\d*|formxob\..*|[a-f0-9]{24,}", re.I)
# Fences are separated by the reader. A code span closes only on an
# equally long backtick run, even when it contains shorter runs.
# Non-rendered HTML may contain literal image syntax, even across blank lines.
RAW_TAGS = "script|style|pre|code|textarea|title|template|noscript"
LITERAL = r"(?P<escape>\\.)|(?P<ticks>\x60+)"
RAW_OPEN = re.compile(LITERAL + rf"|<!--|<(?P<tag>{RAW_TAGS})\b", re.I)


def after_literal(text, match):
    """Skip an escape or a code span delimited by equal-length backtick runs."""
    if match["ticks"]:
        closing = re.compile(r"(?<!\x60)" + match["ticks"] + r"(?!\x60)").search(text, match.end())
        if closing:
            return closing.end()
    return match.end()


def html_closer(line, pending=None):
    """Keep a multiline comment or raw element inside a single Markdown block."""
    if pending is None and "<" not in line:
        return None
    pos = 0
    while True:
        if pending is None:
            start = RAW_OPEN.search(line, pos)
            if not start:
                return None
            if start["ticks"] or start["escape"]:
                pos = after_literal(line, start)
                continue
            tag = start["tag"]
            pending = re.compile(r"</" + tag + r"\s*>", re.I) if tag else re.compile("-->")
            pos = start.end()
        end = pending.search(line, pos)
        if not end:
            return pending
        pending = None
        pos = end.end()


TOKEN = re.compile(
    LITERAL + r"|(?P<placeholder><!--\s*(?:image|picture)\s*-->)"
    rf"|(?P<hidden><!--.*?(?:-->|\Z)|<(?P<tag>{RAW_TAGS})\b.*?(?:</(?P=tag)\s*>|\Z))"
    r"|!\[(?P<alt>[^\]\n]*)\](?:\((?P<url>[^()\n]*(?:\([^()\n]*\)[^()\n]*)*)\)|\[(?P<ref>[^\]\n]*)\]|(?P<short>(?![\[(])))"
    r"""|(?P<html><img\b(?:[^>"']|"[^"]*"|'[^']*')*>)"""
    r"|^ {0,3}\[(?P<key>[^\]\n]+)\]:[ \t]*(?P<target>[^\n]+)$",
    re.S | re.I | re.M)


class ImageTag(HTMLParser):
    def handle_starttag(self, tag, attrs):
        self.attrs = dict(attrs)


def tokens(text):
    """Image markers and definitions share the same literal/code exclusions."""
    pos = 0
    while match := TOKEN.search(text, pos):
        pos = match.end()
        if match["escape"] or match["ticks"]:
            pos = after_literal(text, match)
            continue
        if not match["hidden"]:
            yield match


def images(text, refs, *, include_definitions=False):
    for match in tokens(text):
        if match["key"] is not None:
            if include_definitions:
                yield match, None, None
            continue
        if match["html"]:
            parser = ImageTag()
            parser.feed(match[0])
            attrs = getattr(parser, "attrs", {})
            alt = label(attrs.get("alt"), attrs.get("title"))
            url = attrs.get("src")
        else:
            alt, url = match["alt"], match["url"]
            if match["ref"] is not None or match["short"] is not None:
                ref = (match["ref"] or alt).strip().casefold()
                if ref not in refs:
                    continue
                url = refs[ref]
                if match["short"] is not None or not match["ref"]:
                    # A shortcut key is an identifier, not an explicit title.
                    alt = link_label("", url) or alt
        yield match, alt, url


def label(*values):
    for value in values:
        title = " ".join((value or "").split())[:160]
        if not title or title.lower().startswith("data:"):
            continue
        title = re.sub(r"\.(?:png|jpe?g|gif|bmp|webp|tiff?|emf|wmf|svg)$", "", title, flags=re.I)
        if title and not GENERIC.fullmatch(title):
            return title
    return ""


def link_label(alt, url, nearby=""):
    if not url or url.lower().startswith("data:"):
        return label(alt, nearby)
    target, _, title = url.partition(' "')
    try:
        name = unquote(PurePosixPath(urlsplit(target.strip("<>").replace("\\", "/")).path).name)
    except ValueError:
        name = ""
    return label(alt, title.rstrip('"'), nearby, name)


def add(blocks, name="", page=None, sheet=None):
    blocks.append(dict(id=len(blocks)+1, type="image", page=page, sheet=sheet,
                       text="", image_name=label(name)))


def has_markup(block):
    text = block["text"]
    return (not block.get("fenced") and block["type"] in ("markdown", "heading", "table")
            and ("![" in text or "<!--" in text or "<img" in text.lower()))


def references(blocks):
    refs = {}
    for block in blocks:
        if block["type"] == "markdown" and not block.get("fenced") and "]:" in block["text"]:
            for match in tokens(block["text"]):
                if match["key"] and match["target"].strip():
                    refs.setdefault(match["key"].strip().casefold(), match["target"].strip())
    return refs


def has_images(blocks):
    refs = references(blocks)
    return any(b["type"] == "image" or (has_markup(b) and
               next(images(b["text"], refs), None)) for b in blocks)


def body_for_score(blocks):
    """Do not count HTML tags, reference targets or image descriptions as OCR."""
    refs = references(blocks)
    parts = []
    used = set()
    definitions = []
    for block in blocks:
        text = block["text"]
        check_refs = refs and block["type"] == "markdown" and not block.get("fenced") and "]:" in text
        if has_markup(block) or check_refs:
            pos = 0
            for match, _, _ in images(text, refs, include_definitions=check_refs):
                parts.append(text[pos:match.start()])
                pos = match.end()
                if match["key"]:
                    definitions.append((len(parts), match["key"].strip().casefold()))
                    parts.append(match[0])
                elif match["ref"] is not None or match["short"] is not None:
                    used.add((match["ref"] or match["alt"]).strip().casefold())
            text = text[pos:]
        parts.append(text)
    for index, key in definitions:
        if key in used:
            parts[index] = ""
    return "\n".join(parts)


def sheet_names(book, sheet):
    # In read-only mode openpyxl skips drawings. Follow only this visible
    # worksheet's internal relationships, never external links or other sheets.
    source = getattr(sheet, "_worksheet_path", None)
    archive = getattr(book, "_archive", None)
    if not source or archive is None:
        return
    folder, filename = posixpath.split(source)
    try:
        relations = archive.read(f"{folder}/_rels/{filename}.rels")
    except KeyError:
        return
    for rel in ElementTree.fromstring(relations):
        if not rel.get("Type", "").endswith("/drawing") or rel.get("TargetMode") == "External":
            continue
        path = posixpath.normpath(posixpath.join(folder, rel.get("Target", ""))).lstrip("/")
        if path not in archive.NameToInfo or not path.startswith("xl/drawings/"):
            continue
        for prop in ElementTree.fromstring(archive.read(path)).findall(".//{*}pic/{*}nvPicPr/{*}cNvPr"):
            yield label(prop.get("title"), prop.get("descr"), prop.get("name"))


def pdf_images(page):
    # Ignore small decorations on text pages, including repeated header icons.
    area = page.width * page.height
    images = [im for im in page.images if not (max(im["width"], im["height"]) <= 32
                                               and im["width"]*im["height"] < .005*area)]
    return sorted(images, key=lambda im: (im["top"], im["x0"]))


def pdf_names(page, images):
    """Prefer an adjacent printed caption over PDF resource identifiers."""
    try:
        captions = [line for line in page.extract_text_lines(return_chars=False)
                    if caption(line["text"])]
    except (ValueError, TypeError, KeyError):
        captions = []
    for image in images:
        near = [line for line in captions if line["x0"] < image["x1"] and line["x1"] > image["x0"]
                and -5 <= line["top"]-image["bottom"] <= 45]
        title = min(near, key=lambda line: line["top"])["text"] if near else ""
        yield label(title, image.get("name"))


def finalize(doc, blocks):
    """Use one document-level notice. Keep binary image data out of searchable text."""
    refs = references(blocks)
    count = unnamed = embedded = 0

    def marker(name):
        nonlocal count, unnamed
        count += 1
        if not name:
            unnamed += 1
            name = f"图片 {unnamed}"
        return f"【{name}】"

    parts = []
    chars = 0
    for i, b in enumerate(blocks):
        text = b["text"]
        chars += len(text)
        plain = text
        if b["type"] == "image":
            plain = b["text"] = marker(b["image_name"])
        elif has_markup(b):
            pos = 0
            rendered, searchable = [], []
            for match, alt, url in images(text, refs):
                nearby = ""
                if match[0] == text.strip() and i+1 < len(blocks):
                    nearby = caption(blocks[i+1]["text"])
                pair = (text[pos:match.start()], marker(link_label(alt, url, nearby)))
                rendered.extend(pair)
                searchable.extend(pair)
                if INLINE_DATA.fullmatch(match[0]):
                    embedded += 1
                    rendered.append(match[0])
                chars -= len(match[0])
                pos = match.end()
            if pos:
                rendered.append(text[pos:])
                b["text"] = "".join(rendered)
                plain = "".join(searchable) + text[pos:]
        if not linked_caption(blocks, i):
            parts.append(plain)
    if count:
        notice = f"图片提示：有 {count} 张图片未转为文字。"
        if count > unnamed:
            notice += f"其中 {count-unnamed} 张以图名标示。"
        if unnamed:
            notice += f"{unnamed} 张无图名，按出现顺序编号。"
        doc.update(image_notice=notice, image_count=count, embedded_images=embedded,
                   body_chars=chars + 2*max(0, len(parts)-1))
        parts.insert(0, notice)
    return "\n\n".join(parts)
