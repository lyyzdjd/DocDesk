"""Run the queue for one file and compare results before exporting."""
# DocDesk paper checks R2
from paper_flow import rank, retry_formulas, annotate
from pdf_cleanup import cleanup
from pdf_source import engine_input, repair_citations
import figures
from contextlib import nullcontext
import time
from analysis_v2 import profile, quality, route
from engines import enhanced, installed_program
from readers import native
from resources import engine_gates, local_slots, locked_device_policy, model_slots


def parse_document(doc, source, options, out, stopped, progress):
    progress(stage="预扫描")
    p = doc["profile"] = profile(source,stopped)
    with engine_input(source, out, stopped) as (path, evidence):
        citations = evidence.pop("_citations", None)
        p.update(evidence)
        return _compare(doc, path, options, out, stopped, progress, citations)


def _compare(doc, source, options, out, stopped, progress, citations):
    p = doc["profile"]
    samples = p.pop("_samples", {})
    scoring = dict(p, _samples=samples)
    requested = options["engine"]
    candidates = route(p,source.suffix.lower(),requested,options["ocr"],installed_program)
    p["order"] = candidates
    best = None
    failures = []
    for engine in candidates:
        if stopped():
            raise InterruptedError()
        doc["engine"] = engine
        heavy = engine in ("docling","mineru")
        resource = {"mode":"cpu","reason":"基础解析","free_mib":None}
        started = time.monotonic()
        item = {"engine":engine}
        doc["attempts"].append(item)
        blocks, warnings = [], []
        progress(stage=("等待模型空位 · " if heavy else "解析 · ")+engine)
        try:
            gates = engine_gates(engine, options)
            with local_slots(stopped, engine, options.get("_local_limits")) if heavy else nullcontext():
                with model_slots(stopped, gates) if heavy else nullcontext():
                    if heavy:
                        # Never re-enable GPU after starting without the shared
                        # CUDA gate; a low-VRAM batch stays CPU if VRAM recovers.
                        resource = locked_device_policy(engine, options, gates)
                        progress(stage="解析 · "+engine+" / "+resource["mode"])
                    item["resource"] = resource
                    if engine=="native":
                        native(source,blocks,warnings,out,options["ocr"],stopped,progress)
                    else:
                        enhanced(engine,source,blocks,out,stopped,offline=options["offline"],device=resource["mode"],
                                 progress=progress)
                        if engine == "docling" and source.suffix.lower() == ".pdf":
                            def enrich(target):
                                if options["offline"] and source.is_file():
                                    from engine_health import current
                                    if current("docling").get("formulas") == "缺失":
                                        raise RuntimeError("离线检查已确认 Docling 公式模型缺失，未尝试下载。")
                                enhanced(engine, source, target, out, stopped, offline=options["offline"],
                                         device=resource["mode"], progress=progress, formulas=True)
                            blocks = retry_formulas(blocks, item, lambda result: quality(result, scoring, []),
                                                    enrich, stopped, progress, p.get("math", 0))
            if stopped():
                raise InterruptedError()
            if source.suffix.lower() == ".pdf":
                item["cleanup"] = cleanup(blocks, (citations or {}).get("spacing"),
                                          (citations or {}).get("dashes"))
                item["cleanup"].update(repair_citations(blocks, citations))
            q = quality(blocks,scoring,warnings)
            if engine != "native" and p.get("mixed_pages"):
                # Enhanced adapters cannot assign PDF output to individual pages.
                # A high document-wide text count is not proof of coverage.
                pages = "、".join(map(str, p["mixed_pages"][:20]))
                q["issues"].append(f"第 {pages} 页疑似含扫描正文，当前引擎无法逐页确认，请复核。")
                q["score"] = max(0, q["score"] - 15)
            annotate(item, q, p)
            item.update(quality=q, notes=warnings[:5])
            if not q["chars"] and not figures.has_images(blocks):
                raise ValueError("未提取到内容。" + " ".join(warnings[:2]))
            if best is None or (bool(q["chars"]), rank(q)) > (bool(best[0]["chars"]), rank(best[0])):
                best = (q,engine,blocks,warnings,resource)
            if not q["issues"]:
                break
        except InterruptedError:
            raise
        except Exception as error:
            item["error"] = (str(error) or type(error).__name__)[-650:]
            failures.append(engine+" · "+item["error"])
        finally:
            item["ms"] = round((time.monotonic()-started)*1000)
    if best is None:
        raise ValueError(" | ".join(failures) or "未找到可用引擎")
    q,engine,blocks,warnings,resource = best
    if sum(a.get("quality", {}).get("score")==q["score"] for a in doc["attempts"]) > 1:
        p["selection"] = "同分时比较抽样页覆盖、公式、引用、章节及去重字数，完全相同则沿用引擎顺序"
    warnings = list(warnings) + q["issues"]
    if p.get("filter_error"):
        warnings.append("PDF 批注过滤或原文核对失败，已使用原文件，请复核。")
    if failures:
        warnings.append("部分引擎运行失败，已保留 "+engine+" 的结果。详情见解析记录。")
    if p.get("inspection_error"):
        warnings.append(p["reason"])
    text = figures.finalize(doc, blocks)
    doc.update(quality=q, engine=engine, resource=resource, blocks=blocks,
               text=text, warnings=warnings,
               status="warning" if warnings else "ok")
