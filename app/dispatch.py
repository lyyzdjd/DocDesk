"""Run the queue for one file and compare results before exporting."""
from contextlib import nullcontext
import time
from analysis_v2 import profile, quality, route
from engines import enhanced, ready
from readers import native
from resources import device_policy, model_slot


def parse_document(doc, source, options, out, stopped, progress):
    progress(stage="预扫描")
    p = doc["profile"] = profile(source,stopped)
    requested = options["engine"]
    candidates = route(p,source.suffix.lower(),requested,options["ocr"],ready)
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
            with model_slot(stopped) if heavy else nullcontext():
                if heavy:
                    resource = device_policy(options["device"])
                    progress(stage="解析 · "+engine+" / "+resource["mode"])
                item["resource"] = resource
                if engine=="native":
                    native(source,blocks,warnings,out,options["ocr"],stopped,progress)
                else:
                    enhanced(engine,source,blocks,out,stopped,offline=options["offline"],device=resource["mode"])
            if stopped():
                raise InterruptedError()
            q = quality(blocks,p,warnings)
            item.update(quality=q, notes=warnings[:5])
            if not q["chars"]:
                raise ValueError("未提取到内容。" + " ".join(warnings[:2]))
            # The first candidate wins ties, preserving the preferred engine.
            if best is None or q["score"]>best[0]["score"]:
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
    warnings = list(warnings) + q["issues"]
    if failures:
        warnings.append("部分引擎运行失败，已保留 "+engine+" 的结果。详情见解析记录。")
    if p.get("inspection_error"):
        warnings.append(p["reason"])
    doc.update(quality=q, engine=engine, resource=resource, blocks=blocks,
               text="\n\n".join(b["text"] for b in blocks), warnings=warnings,
               status="warning" if warnings else "ok")
