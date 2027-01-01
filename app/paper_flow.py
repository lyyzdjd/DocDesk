"""Per-document PDF decisions. Keep the caller's existing worker and model slot."""
from collections import Counter
from paper import DISPLAY, NONCONTENT, condensed


def rank(q):
    pages = q.get("page_coverage", {})
    coverage = sum(pages.values())/len(pages) if pages else 0
    clean = max(0, q["chars"] - q["bad_chars"]) * (1-q["duplicate_ratio"])
    return (q["score"], -len(q.get("suspect_pages", [])), coverage,
            -(q["blank_pages"] or 0), -q.get("formula_placeholders", 0),
            -len(q.get("missing_formulas", [])), -len(q.get("missing_citations", [])),
            -len(q.get("section_gaps", [])), q.get("display_formulas", 0),
            q.get("reference_count", 0), clean, q["tables"], q["headings"])


def retained(blocks, new):
    """Compare local prose in both passes, ignoring formula and image payloads."""
    def chunks(items):
        out = Counter()
        for b in items:
            s = condensed(DISPLAY.sub("", NONCONTENT.sub("", b["text"])))
            out.update(s[i:i+6] for i in range(0,len(s)-5,3))
        return out
    before, after = chunks(blocks), chunks(new)
    return round((before & after).total()/before.total(),3) if before else 1


def retry_formulas(blocks, item, evaluate, run, stopped, progress, math):
    if stopped():
        raise InterruptedError()
    base = evaluate(blocks)
    if not (base.get("formula_placeholders") or base.get("missing_formulas") or
            (base.get("formula_mentions") or math) and not base.get("display_formulas")):
        return blocks
    progress(stage="Docling · 公式增强")
    detail = item["formula_enrichment"] = {"before": base.get("formula_placeholders", 0)}
    new = []
    try:
        if stopped():
            raise InterruptedError()
        run(new)
        if stopped():
            raise InterruptedError()
        after = evaluate(new)
        detail.update(after=after.get("formula_placeholders", 0),
                      decoded=after.get("display_formulas", 0), retained=retained(blocks, new))
        improved = (detail["decoded"] > base.get("display_formulas", 0) or
                    (after.get("formula_numbers") and len(after.get("missing_formulas", []))
                     < len(base.get("missing_formulas", []))))
        if (improved and detail["retained"] >= .9 and detail["after"] <= detail["before"]
                and all(after.get(k,0) >= base.get(k,0) for k in ("reference_count","tables","headings","display_formulas"))
                and all(not set(after.get(k, []))-set(base.get(k, []))
                        for k in ("suspect_pages", "missing_citations", "section_gaps","missing_formulas"))
                and rank(after) >= rank(base)):
            detail["status"] = "已采用公式增强"
            return new
        detail["status"] = "公式增强未改善结果，保留初次输出"
    except InterruptedError:
        raise
    except Exception as exc:
        detail.update(status="公式增强失败，保留初次输出", error=(str(exc) or type(exc).__name__)[-400:])
    return blocks


def annotate(item, q, profile):
    if item.get("formula_enrichment", {}).get("error"):
        q["issues"].append("Docling 公式增强未完成，已保留初次结果，详情见解析记录")
    if item.get("cleanup", {}).get("unresolved_runs", 0) >= 3:
        q["issues"].append("存在较长的连续英文字母，请复核单词粘连")
        q["score"] = max(0, q["score"] - 5)
    if not q.get("equation_order_breaks") and profile.get("columns",0)>=2 and q.get("formula_mentions",0)>=2 and not q.get("display_formulas") and not q["headings"]:
        q["issues"].append("多栏论文未保留独立公式和标题，建议检查原页")
        q["score"] = max(0, q["score"] - 15)
