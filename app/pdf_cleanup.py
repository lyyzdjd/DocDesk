"""Conservative PDF typography repair. Keep original data on changed blocks."""
from collections import Counter
from functools import lru_cache
import re
from readers import table_text

WIDTH = {n:n-0xfee0 for start, end in (("０","９"),("ａ","ｚ"),("Ａ","Ｚ"))
         for n in range(ord(start), ord(end)+1)}
WIDTH.update(str.maketrans("．－＠＿", ".-@_"))
LONG = re.compile(r"(?<![\w@/-])[a-zA-Z]{18,180}(?![\w@/-])")
WRAPPED = re.compile(r"(?<![\w@/-])([a-zA-Z]{12,100})[ \t]+([a-z]{12,80})(?![\w@/-])")
PROTECTED = re.compile(r"(\$\$[\s\S]*?\$\$|\$[^$\n]*\$|\\\[[\s\S]*?\\\]|\\\(.*?\\\)|"
                       r"\x60[^\x60]*\x60|!?\[[^\]\n]*\]\([^\n]*?\)|https?://\S+|10\.\d{4,9}/\S+|[\w.+-]+@[\w.-]+|<[^>]*>)")
# Only split long runs with a unique, complete cover. Never guess fragments.
WORDS = frozenset("""
a an the of at by or and from to with in is are as for on was were has have
this these that which using based used use it its can be shown results result
method methods approach approaches algorithm algorithms analysis research data
model models measurement measurements science technology engineering system systems
university school institute department laboratory optical light white laser signal
processing imaging image images surface detection vertical scan scanning frequency
domain phase shift time space wave wavelet transform function design control
interference interferometry interferometer coherent coherence peak position
addressing estimation performance comparison evaluation accuracy computation
between different precision calculation simulation study survey review experimental
experiments experiment application applications proposed paper report effect noise
speed interpolation fitting polynomial gaussian average weighted direct solution
curve envelope center gravity step length information national academy sciences
computer international journal letters applied advanced mathematical numerical
network learning deep high digital automatic principle sensor analysis error
two three dimensional classification extraction recognition text document
special technique techniques uses certain spectral width instead monochromatic
source according characteristics short very obvious obtained calculation large
applicability divided into advantages disadvantages various well limitations
analyzed simulating each optoelectronic key computational room aerospace innovation
chinese simulated performance parameters difference fiber machining power atom
process optical length order microscopy scanning spatial interferograms interferogram
topography approach estimating bandwidth extraction electronically scanned
objects microscopic profiler profiling fast use new gray techniques center
centre fringe noncontact fourier transforms spectroscopy efficient nonlinear
society america communications denoising structured stripe tool surface
micromechanical exact range sensors effective modulation microelectromechanical
sampling theory optics photoelectron extracting shape shearing strip crystal
characteristic apparatus wavelength wavelengths waveguide spectrometer infrared
""".split())
SHORT = re.compile(r"(?<![\w@/-])[A-Za-z]{10,17}(?![\w@/-])")
NUMBERED = re.compile(r"\b(the|The)([0-9]{1,4})([a-z]{5,20})\b")


@lru_cache(maxsize=2048)
def split_run(token):
    if token.lower() in WORDS or len(token) > 180:
        return token
    lower = token.lower()
    # At most two alternatives per prefix are needed to detect ambiguity.
    paths = {0:[()]}
    for pos in range(len(token)):
        if pos not in paths:
            continue
        for end in range(pos+1, min(pos+24, len(token))+1):
            if lower[pos:end] in WORDS and (token.isupper() or token[pos+1:end].lower()==token[pos+1:end]):
                choices = paths.setdefault(end, [])
                for old in paths[pos]:
                    if old and (old[-1] + token[pos:end]).lower() in {"into", "wavelength", "wavelengths"}:
                        continue
                    if len(choices) < 2:
                        choices.append(old+(token[pos:end],))
    choices = paths.get(len(token), [])
    if len(choices) == 1 and (len(choices[0]) >= 3 or
            (len(choices[0]) == 2 and (min(map(len, choices[0])) >= 5 or
             choices[0][0].lower() in ("two", "three")))):
        return " ".join(choices[0])
    return token


# A subset math font encodes 0..9 as U+0B34..3D and minus as U+0B3F.
# Only decode these inside numeric table contexts, never in normal prose.
MATH_DIGITS = str.maketrans("".join(map(chr, range(0xB34, 0xB3E))), "0123456789")
INDEX = re.compile(r"^([A-Za-z𝐴-𝑧])\s*([\u0b34-\u0b3d]{1,3})$")
EXPONENT = re.compile(r"(?<=\d)(\s*[×x]\s*10)\s*\u0b3f\s*(?:<sup>)?([\u0b34-\u0b3d]{1,2})(?:</sup>)?")


def fix_math_cell(cell, stats):
    def index(m):
        stats["math_cells"] += 1
        return m[1] + m[2].translate(MATH_DIGITS).translate(str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉"))
    def power(m):
        stats["math_cells"] += 1
        return m[1] + "⁻" + m[2].translate(MATH_DIGITS).translate(str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹"))
    return EXPONENT.sub(power, INDEX.sub(index, cell))


LATIN_SPAN = re.compile(r"(?<![a-zA-Z0-9_/@])[a-zA-Z0-9]+(?:[ \t\n\-‐\ue011]+[a-zA-Z0-9]+)*(?![a-zA-Z0-9_/@])")


def restore_spacing(text, index, stats):
    def fix(m):
        value = m[0]
        if len(value) > 600 or not (re.search(r"[a-zA-Z]{4}", value)
                                    or re.fullmatch(r"[A-Z][a-z][A-Z]", value)):
            return value
        caption = re.match(r"(?i)^(?:fig(?:ure)?|tab(?:le)?)\s+(?=\d)", value)
        prefix = caption[0] if caption else ""
        value = value[len(prefix):]
        key = re.sub(r"[^a-zA-Z0-9]", "", value)
        choices = set()
        for compact, span, start in index.get(key[:5], ()):
            if compact.startswith(key, start):
                if len(key) < 9 and key != compact:
                    continue
                pos = [i for i,c in enumerate(span) if c.isalnum()]
                candidate = span[pos[start]:pos[start+len(key)-1]+1]
                choices.add(candidate)
        if len(choices) > 1 and re.fullmatch(r"[A-Z][a-z]+[A-Z][a-zA-Z]?", value):
            # Initials can be spaced inconsistently. Only restore the boundary
            # after the surname if all matching occurrences agree on it.
            boundary = re.search(r"[a-z][A-Z]", value).start()+1
            prefix_name = value[:boundary]+" "
            if all(c.startswith(prefix_name) for c in choices):
                choices = {prefix_name+value[boundary:]}
        if len(choices) != 1:
            return m[0]
        candidate = choices.pop()
        if candidate == value or candidate.count("-") < value.count("-"):
            return m[0]
        if not (" " in candidate or "-" in candidate or candidate.lower() in WORDS):
            return m[0]
        stats["layout_spacing"] += 1
        return prefix + candidate
    return LATIN_SPAN.sub(fix, text)


DASH_RUN = re.compile(r"(?<![\w@/])[a-zA-Z]{4,80}(?:–[ \t\n]*[a-z]{4,40})?(?![\w@/])")


def cleanup(blocks, spacing=None, dashes=None):
    # This font family uses two private glyphs for decimal and hyphen.
    # Require repeated corroboration and restrict replacements to like contexts.
    source = "\n".join(b["text"] for b in blocks)
    decimal = len(re.findall(r"(?<=\d)\ue010(?=\d)", source)) >= 2
    hyphen = len(re.findall(r"(?<=[A-Za-zＡ-Ｚａ-ｚ0-9０-９])\ue011(?=[A-Za-zＡ-Ｚａ-ｚ0-9０-９])", source)) >= 2
    stats = Counter()

    def clean(text):
        if any(x in text for x in ("\x60\x60\x60", "~~~", r"\begin{", r"\end{")):
            return text
        if text.count("$$") % 2 or text.count(r"\[")!=text.count(r"\]"):
            return text
        parts = PROTECTED.split(text)
        for i in range(0, len(parts), 2):
            val = parts[i]
            s = val.translate(WIDTH)
            if spacing:
                s = restore_spacing(s, spacing, stats)
            if dashes:
                def restore_dash(match):
                    value = match[0]
                    key = re.sub(r"[–\s]", "", value)
                    candidate = dashes.get(key, value)
                    if candidate != value:
                        stats["layout_spacing"] += 1
                    return candidate
                s = DASH_RUN.sub(restore_dash, s)
            if decimal:
                s = re.sub(r"(?<=\d)\ue010(?=\d)", ".", s)
                # The same font uses its private period between sentences,
                # after affiliation numbers and in numbered captions.
                s = re.sub(r"(?<=[a-z])\ue010(?=[A-Z])", ". ", s)
                s = re.sub(r"\b(Fig|Tab|Eq|[A-Z])\ue010(?=[A-Z0-9])", r"\1. ", s)
                s = re.sub(r"(^|[（(])([0-9]{1,2})\ue010(?=[A-Z\u3400-\u9fff])", r"\1\2. ", s)
            if hyphen:
                s = re.sub(r"(?<=[a-zA-Z0-9])\ue011(?=[a-zA-Z0-9])", "-", s)
                s = re.sub(r"(?<=[a-zA-Z])\ue011[ \t]+(?=[a-z])", "-", s)
            s = re.sub(r"(?<=[\u3400-\u9fff])[ \u3000]+(?=[\u3400-\u9fff])", "", s)
            def unwrap(m):
                token = m[1]+m[2]
                if any(t.lower() in WORDS or split_run(t) != t for t in m.groups()):
                    return m[0]
                result = split_run(token)
                if result == token:
                    return m[0]
                stats["split_runs"] += 1
                return result
            def split(m):
                result = split_run(m[0])
                if result != m[0]:
                    stats["split_runs"] += 1
                elif m[0].lower() not in WORDS:
                    stats["unresolved_runs"] += 1
                return result
            s = WRAPPED.sub(unwrap, s)
            s = SHORT.sub(lambda m:split(m) if (split_run(m[0]).count(" ") >= 2
                          or m[0].lower().startswith(("two","three"))) else m[0], s)
            s = NUMBERED.sub(lambda m:" ".join(m.groups()) if m[3] in WORDS else m[0], s)
            s = LONG.sub(split, s)
            parts[i] = s
        return "".join(parts)

    for b in blocks:
        if b["type"] in {"code", "formula", "equation"}:
            continue
        old = b["text"]
        if "rows" in b:
            rows = [[clean(fix_math_cell(c, stats)) for c in row] for row in b["rows"]]
            if rows == b["rows"]:
                continue
            b.setdefault("raw_rows", b["rows"])
            b["rows"] = rows
            new = table_text(rows)
        else:
            new = old
            if "<table" in old.lower() and "~~~" not in old and "\x60" not in old:
                new = re.sub(r"(<t[dh]\b[^>]*>)(.*?)(</t[dh]>)",
                             lambda m: m[1]+fix_math_cell(m[2], stats)+m[3], old, flags=re.I|re.S)
            new = clean(new)
        if new != old:
            b.setdefault("raw_text", old)
            b["text"] = new
            stats["changed_blocks"] += 1
    return dict(stats)
