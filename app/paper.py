"""Observable loss signals for PDF conversions. No model imports or network I/O."""
from collections import Counter
import re
from unicodedata import normalize

PLACEHOLDER = re.compile(r"<!--\s*formula[-_ ]not[-_ ]decoded\s*-->", re.I)
NUMBER = r"(\d{1,4}(?:[ \t]*[-.−–‐][ \t]*\d{1,4})?)"
MENTION = re.compile(r"(?:式|公式|(?<![a-z])eq(?:uation)?s?\.?)\s*\(\s*" + NUMBER + r"\s*\)", re.I)
SYMBOL = re.compile(r"[∫∑√∂∏≈∇≤≥±∞]|[a-zA-Zα-ωΑ-Ω0-9)}]\s*=\s*[\w(+−-]")
DISPLAY = re.compile(r"\$\$\s*[^$\s][^$]*\$\$|\\\[[\s\S]*?\\\]|\\begin\{(?:equation|align|gather|multline)\*?\}")


def math_page(text):
    s = normalize("NFKC", text)
    return bool(MENTION.search(s) or len(SYMBOL.findall(s)) >= 3 or DISPLAY.search(s))


def condensed(text):
    return re.sub(r"[\W_]+", "", normalize("NFKC", text).casefold())


def page_samples(text):
    """Keep small, distributed samples in memory. Never export source snippets."""
    s = condensed(text)
    if len(s) < 100:
        return []
    return list(dict.fromkeys(s[i:i+10] for i in range(10, len(s)-10, max(10, len(s)//20))))


def coverage(samples, text):
    if not samples:
        return {}, []
    counts = Counter(chunk for chunks in samples.values() for chunk in chunks)
    target = condensed(text)
    hits = {}
    for page, chunks in samples.items():
        unique = [s for s in chunks if counts[s] == 1]
        if len(unique) >= 5:
            hits[page] = round(sum(s in target for s in unique)/len(unique), 3)
    return hits, [page for page, ratio in hits.items() if ratio < .25]


SECTION = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2}){1,3})[.、]?(?:\s|[\u3400-\u9fff])")
BIB = re.compile(r"(?im)^[ \t#*]*(?:参\s*考\s*文\s*献|references|bibliography)[ \t:：*]*$")
CITE = re.compile(r"(?<![!\\])\[\s*(\d{1,3}(?:\s*[,;、\-–—]\s*\d{1,3}){0,30})\s*\](?!\()")
ENTRY = re.compile(r"(?m)^[ \t]*(?:[-*•]\s*)?(?:\[\s*(\d{1,3})\s*\]|(\d{1,3})[.)、](?=\s))")


TRAILING_BIB = re.compile(r"(?im)[ \t]+(?:参\s*考\s*文\s*献|references|bibliography)\s*:[ \t]*$")
INLINE_ENTRY = re.compile(r"(?m)(?<=\S)[ \t]+\[(\d{1,3})\][ \t]*(?=[a-zA-Z\u3400-\u9fff])")
TAG = re.compile(r"\\tag\*?\s*\{\s*\(?\s*" + NUMBER + r"\s*\)?\s*\}")
PLAIN = re.compile(r"(?m)^[^=\n]{0,70}=[^\n]{1,120}?\(\s*" + NUMBER + r"\s*\)[ \t]*$")
IMAGE_LABEL = re.compile(r"(?m)^[ \t]*\(\s*" + NUMBER + r"\s*\)\s*!\[")
LABEL_AFTER_IMAGE = re.compile(r"(?m)!\[[^\]\n]*\]\([^\n)]*\)\s*\(\s*" + NUMBER + r"\s*\)[ \t]*$")
CODE = re.compile(r"(?ms)^[ \t]*(?P<fence>\x60{3,}|~{3,})[^\n]*\n.*?^(?P=fence)[ \t]*$|\x60[^\x60\n]+\x60")
NONCONTENT = re.compile(r"<!--.*?-->|!\[[^\]\n]*\]\([^\n)]*\)",re.S)


def reference_stats(s):
    s = normalize("NFKC", s)
    # A table of contents may contain an earlier copy of the heading.
    marker = next(reversed(list(BIB.finditer(s))), None)
    mixed = False
    if not marker:
        candidate = TRAILING_BIB.search(s)
        if candidate and ENTRY.search(s[candidate.end():]):
            marker, mixed = candidate, True
    body = s[:marker.start()] if marker else s
    cited = set()
    for match in CITE.finditer(body):
        for part in re.split(r"[,;、]", match[1]):
            limits = [int(x) for x in re.split(r"[\-–—]", part)]
            if len(limits) == 1:
                cited.add(limits[0])
            elif len(limits) == 2 and 0 <= limits[1]-limits[0] <= 100:
                cited.update(range(limits[0], limits[1]+1))
    cited.discard(0)
    entries = {int(a or b) for a, b in ENTRY.findall(s[marker.end():])} if marker else set()
    if marker:
        embedded = {int(n) for n in INLINE_ENTRY.findall(s[marker.end():])}
        if len(embedded) >= 3 and entries:
            mixed = True
            entries.update(embedded)
    # Without a bibliography heading, require several distinct citations.
    # Unnumbered references are not evidence of missing individual entries.
    missing = sorted(cited-entries) if entries else []
    gaps = sorted(set(range(1, max(entries, default=0)+1))-entries) if len(entries) >= 3 else []
    return dict(citation_max=max(cited, default=0), reference_count=len(entries), reference_gaps=gaps,
                mixed_references=mixed, missing_citations=missing, reference_section=bool(marker),
                missing_bibliography=not marker and len(cited) >= 4 and not ENTRY.search(s),
                empty_bibliography=bool(marker and cited and not s[marker.end():].strip()))


def equation_id(label):
    label = re.sub(r"\s+", "", label).translate(str.maketrans("−–‐", "---"))
    return int(label) if label.isdecimal() else label


def equation_key(label):
    return tuple(map(int, re.split(r"[-.]", str(label))))


def formula_stats(s, equation_pages=None):
    s = CODE.sub("", s)
    numbers = set(map(equation_id, MENTION.findall(s)))
    tagged = set(map(equation_id, TAG.findall(s)))
    unmarked = DISPLAY.sub("", s)
    plain = list(map(equation_id, PLAIN.findall(unmarked)))
    displays = len(DISPLAY.findall(s))
    found = tagged | set(plain)
    labels = IMAGE_LABEL.findall(unmarked) + LABEL_AFTER_IMAGE.findall(unmarked)
    images = set(map(equation_id, labels)) - found
    # Never infer missing numbers just from a gap in a chapter's numbering.
    expected = set(equation_pages or {}) if len(equation_pages or {}) >= 2 else set()
    if tagged or len(set(plain)) >= 2:
        expected.update(numbers)
    missing = sorted((expected | images) - found, key=equation_key)
    return dict(formula_placeholders=len(PLACEHOLDER.findall(s)),
                formula_mentions=len(MENTION.findall(s)), display_formulas=displays,
                formula_numbers=sorted(tagged, key=equation_key), missing_formulas=missing,
                image_formulas=sorted(images, key=equation_key),
                plain_numbered=len(plain),
                equation_order_breaks=sum(equation_key(a)>equation_key(b) for a,b in zip(plain,plain[1:])))


def paper_metrics(text, blocks, samples, equation_pages=None):
    s = normalize("NFKC", text).replace("\ue010", ".")
    ratios, missing = coverage(samples, NONCONTENT.sub("", s))
    numbers = []
    for b in blocks:
        if b["type"] == "heading":
            match = SECTION.match(normalize("NFKC", b["text"]).replace("\ue010", "."))
            if match:
                numbers.append(tuple(map(int, match[1].split("."))))
    gaps = []
    last = {}
    for current in numbers:
        start = last.get(current[:-1], 0)+1
        if len(numbers) >= 2 and current[-1] > start:
            gaps.append(".".join(map(str, current)))
        for i, part in enumerate(current):
            last[current[:i]] = part
    return dict(page_coverage=ratios, suspect_pages=missing, section_gaps=gaps[:10],
                **formula_stats(s, equation_pages), **reference_stats(CODE.sub("", s)))


def paper_losses(stats, math, text):
    missing = stats["suspect_pages"]
    if missing:
        yield 28, "抽样页文字匹配率低，疑似缺失或重排，第 " + "、".join(map(str, missing)) + " 页"
    if stats["section_gaps"]:
        yield 12, "章节编号疑似跳跃，请检查 " + "、".join(stats["section_gaps"]) + " 之前的正文"
    if stats["image_formulas"]:
        yield 0, "独立编号紧邻图片，公式可能仅保留为图片：" + "、".join(map(str, stats["image_formulas"][:12]))
    if stats["formula_placeholders"]:
        yield 32, f"有 {stats['formula_placeholders']} 处公式未解码，请检查公式模型或换用其他引擎"
    elif stats["missing_formulas"]:
        yield 18, "原文或引用的公式编号未匹配，请复核 " + "、".join(map(str, stats["missing_formulas"][:12]))
    elif stats["formula_mentions"] >= 2 and not stats["display_formulas"] and not re.search(
            r"(?m)^[^\n]{0,100}[=＝][^\n]{1,120}[(（]\d{1,4}[)）]\s*$", text):
        yield 22, "正文多次引用公式，未识别出独立公式，请复核"
    elif (math or stats["formula_mentions"]) and not stats["display_formulas"]:
        s = normalize("NFKC", text)
        if not (SYMBOL.search(s) or re.search(r"\\(?:frac|sqrt|sum|int)\b|\$[^$\n]+\$", s)):
            yield 22, "疑似缺少公式内容"
    if stats["equation_order_breaks"] >= 2 and stats["plain_numbered"] >= 4:
        yield 18, "多处等式编号逆序，疑似多栏串行或公式拆散，请对照原页"
    if stats["mixed_references"]:
        yield 12, "参考文献与其他文字出现在同一行，请检查多栏阅读顺序"
    if stats["reference_gaps"] and not stats["missing_citations"]:
        yield 10, "文末编号不连续，请复核 " + "、".join(map(str, stats["reference_gaps"][:12]))
    if stats["missing_citations"]:
        yield 18, (f"正文引用至 [{stats['citation_max']}]，文末识别到 {stats['reference_count']} 个编号，"
                   f"有 {len(stats['missing_citations'])} 个引用未匹配")
    elif stats["missing_bibliography"] or stats["empty_bibliography"]:
        yield 16, "存在多处引文或空的参考文献章节，未找到文献列表，请复核"


def text_for_score(text):
    return NONCONTENT.sub("", text)


INLINE_DATA = re.compile(r"!\[([^\]\n]*)\]\(data:image/[\w.+-]+;base64,[a-zA-Z0-9+/=\r\n]+\)", re.I)


def reading_text(text):
    """Keep image captions in plain text. Full images remain in blocks and Markdown."""
    return INLINE_DATA.sub(r"\1", text)


def finish_quality(result, metrics, math, text):
    if not metrics:
        return result
    result.update(metrics)
    for points, issue in paper_losses(metrics, math, text):
        result["issues"].append(issue)
        result["score"] = max(0, result["score"] - points)
    if result["bad_chars"] and not any("乱码" in s or "未映射" in s for s in result["issues"]):
        result["issues"].append(f"仍有 {result['bad_chars']} 处未映射字符，请对照原文")
        result["score"] = max(0, result["score"] - 5)
    return result
