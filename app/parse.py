"""DocDesk batch CLI and GUI worker, UTF-8 on disk and on stdout."""
import argparse
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
import csv
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import sys
import threading
from datetime import datetime
from uuid import uuid4
from readers import APP, FORMATS, validate
from engines import ROOT, PACKAGES, enabled
from dispatch import parse_document
from figures import linked_caption
from reuse import History
from resources import batch_plan, heavy_slots

MARKER = ".docdesk-run"
VERSION = "2.0"
APP_VERSION = (ROOT / "VERSION").read_text(encoding="ascii").strip()
LABEL = {"ok":"成功", "warning":"需复核", "failed":"失败", "skipped":"跳过"}


def emit(**values):
    print(json.dumps(values, ensure_ascii=False), flush=True)


def files(inputs, warnings):
    seen = set()
    def visit(p, nested=False):
        try:
            if p.is_symlink() or getattr(p, "is_junction", lambda: False)():
                warnings.append(f"跳过链接 {p}")
                return
            p = p.resolve(strict=True)
            if p in seen:
                return
            seen.add(p)
            if p.is_dir():
                if (p / MARKER).exists() or (nested and p == ROOT) or p in {ROOT / "engines", ROOT / "app", ROOT / "tests", ROOT / ".venv", ROOT / "assets", ROOT / "tools", ROOT / "dist"}:
                    return
                for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
                    if not child.name.startswith(("~$", ".")):
                        yield from visit(child, True)
            elif p.is_file():
                yield p
        except (OSError, RuntimeError) as err:
            warnings.append(f"无法访问 {p}，{err}")
    for value in inputs:
        yield from visit(Path(value).expanduser())


def render(doc):
    parts = ["# " + doc["name"]]
    if doc.get("image_notice"):
        parts.insert(0, "> " + doc["image_notice"])
    prev = None
    for index, b in enumerate(doc["blocks"]):
        if linked_caption(doc["blocks"], index):
            continue
        context = (b["page"], b["sheet"])
        if context != prev:
            if b["sheet"]:
                parts.append("## 工作表 · " + b["sheet"])
            elif b["page"]:
                parts.append(f"## 第 {b['page']} 页")
            prev = context
        text = b["text"]
        if b["type"] == "heading":
            text = "#" * min(6, b["level"] + 1) + " " + text
        elif b["type"] == "code":
            text = "~~~json\n" + text + "\n~~~"
        parts.append(text)
    return "\n\n".join(parts) + "\n"


def read_one(source, options, out, stopped, progress, history):
    ext = source.suffix.lower()
    doc = dict(schema=VERSION, name=source.name, source=str(source), format=ext[1:], sha256=None,
               status="skipped", engine=None, warnings=[], blocks=[], text="", markdown=None, json=None,
               profile={},attempts=[],quality={},reused=False,reused_from=None,resource={})
    if ext not in FORMATS:
        doc["warnings"].append("不支持的格式。旧版 Office 请先另存为 DOCX、XLSX 或 PPTX。")
        return doc
    try:
        stat = source.stat()
        validate(source)
        with source.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        doc["sha256"] = digest
        uid = hashlib.sha256(str(source).encode("utf8")).hexdigest()[:12]
        doc["id"] = uid + "-" + digest[:12]
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", source.stem[:48]) + "_" + uid
        history.reserve(doc)
        try:
            if not history.get(doc):
                parse_document(doc, source, options, out, stopped, progress)
            else:
                progress(stage="复用已校验的结果")
            after = source.stat()
            if (stat.st_size,stat.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                raise ValueError("解析过程中源文件被修改，请重新解析。")
            doc["markdown"] = f"docs/{name}.md"
            doc["json"] = f"docs/{name}.json"
            (out / doc["markdown"]).write_text(render(doc), encoding="utf8")
            raw = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf8")
            (out / doc["json"]).write_bytes(raw)
            doc["result_hash"] = hashlib.sha256(raw).hexdigest()
            history.add(doc,out)
        finally:
            history.release(doc)
    except InterruptedError:
        raise
    except Exception as err:
        doc.update(status="failed", blocks=[], text="", markdown=None, json=None)
        doc["warnings"].append(str(err)[:1000] or type(err).__name__)
    return doc


def csv_safe(val):
    val = str(val or "")
    return "'" + val if val.lstrip().startswith(("=", "+", "-", "@")) else val


def run(inputs, destination, engine="auto", ocr="auto", stop=None, notify=emit,
        reuse=True, offline=True, device="auto", workers=3):
    if not inputs or any(not str(i).strip() for i in inputs):
        raise ValueError("请先选择文件或文件夹。")
    if engine not in ["native", "auto", *PACKAGES] or ocr not in ("auto", "always", "off") or device not in ("auto","cpu"):
        raise ValueError("引擎或 OCR 参数无效")
    try:
        workers = int(workers)
    except (TypeError, ValueError):
        raise ValueError("并行数无效")
    if not 1 <= workers <= 8:
        raise ValueError("并行数须在 1 到 8 之间")
    stopped = lambda: bool(stop and Path(stop).is_file())
    scan_warnings = []
    sources = list(files(inputs, scan_warnings))
    if not sources:
        raise ValueError("未找到可读取的文件。" + " ".join(scan_warnings[:3]))
    out = Path(destination).expanduser().resolve() / (datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:6])
    out.mkdir(parents=True, exist_ok=False)
    (out / MARKER).write_text(VERSION)
    (out / "docs").mkdir()
    slots, engine_group, gpu_slots = batch_plan(workers, device)
    options = {"engine":engine, "ocr":ocr, "device":device, "reuse":reuse,
               "offline":offline or enabled(os.getenv("DOCDESK_OFFLINE")),
               "heavy_slots":heavy_slots(workers, device),
               "engine_slots":slots,
               "engine_group":engine_group,
               "gpu_slots":gpu_slots}
    # Per-batch concurrency caps are enforced with in-process semaphores.
    # Physical GPU/RAM gates are acquired separately by dispatch/resources.
    local_limits = {}
    if engine_group == "heavy":
        local_limits["heavy"] = threading.Semaphore(1)
    elif engine_group == "cuda" and gpu_slots:
        local_limits["cuda"] = threading.Semaphore(gpu_slots)
    for name in ("docling", "mineru"):
        local_limits[name] = threading.Semaphore(max(1, int(slots.get(name, 1))))
    options["_local_limits"] = local_limits
    public_options = {key: value for key, value in options.items() if not key.startswith("_")}
    history = History(out,public_options,scan_warnings)
    summary = dict(schema=VERSION, app_version=APP_VERSION, output=str(out), total=len(sources), options=public_options,
                   workers=workers, counts={k:0 for k in LABEL}, scan_warnings=scan_warnings, cancelled=False, files=[],
                   signature=history.signature, reused=0, retried=0)
    previews = []
    budget = 12_000_000
    total = len(sources)
    state = {"done": 0, "active": {}, "cancelled": False}
    lock = threading.Lock()
    notify_lock = threading.Lock()

    def send(**values):
        with notify_lock:
            notify(**values)

    def active_snapshot():
        # Caller holds lock.
        return [dict(index=index, **info) for index, info in sorted(state["active"].items())]

    def worker(index, source):
        if stopped():
            raise InterruptedError()
        with lock:
            state["active"][index] = {"name": source.name, "stage": "读取", "page": 0, "pages": 0}
            snapshot, done = active_snapshot(), state["done"]
        send(event="progress", done=done, total=total, name=source.name, page=0, pages=0, stage="读取", active=snapshot)

        def progress(n=0, pages=0, stage="读取"):
            if stopped():
                raise InterruptedError()
            with lock:
                info = state["active"].setdefault(index, {"name": source.name, "stage": stage, "page": 0, "pages": 0})
                info.update(stage=stage, page=n, pages=pages)
                snapshot, done = active_snapshot(), state["done"]
            send(event="progress", done=done, total=total, name=source.name, page=n, pages=pages,
                 stage=stage, active=snapshot)

        try:
            return read_one(source, options, out, stopped, progress, history)
        finally:
            with lock:
                state["active"].pop(index, None)

    with (out / "documents.jsonl").open("w", encoding="utf8") as data, \
         (out / "清单.csv").open("w", encoding="utf-8-sig", newline="") as manifest:
        writer = csv.writer(manifest)
        writer.writerow(["文件","状态","引擎","字符数","内容块","OCR 页数","表格数","原路径","Markdown","JSON","提示",
                         "预扫描","质量分","复用","候选记录","设备策略"])
        results = {}
        next_index = 0

        def flush_one(index):
            nonlocal budget
            source = sources[index]
            doc = results.pop(index)
            if "text" not in doc:
                # Only out-of-order successes need a second read. Never include
                # modified bytes in JSONL under the original result hash.
                raw = (out / doc["json"]).read_bytes()
                digest = doc["result_hash"]
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError(f"汇总前结果文件已改变：{doc['json']}")
                doc = json.loads(raw)
                doc["result_hash"] = digest
                del raw
            summary["counts"][doc["status"]] += 1
            summary["reused"] += int(doc["reused"])
            summary["retried"] += int(not doc["reused"] and len(doc["attempts"])>1)
            brief = {k:v for k,v in doc.items() if k not in ("blocks","text")}
            doc.pop("result_hash",None)
            score = str(doc["quality"].get("score",""))
            chain = " → ".join(a["engine"]+" "+str(a.get("quality",{}).get("score","失败")) for a in doc["attempts"])
            brief.update(chars=doc.get("body_chars", len(doc["text"])), blocks=len(doc["blocks"]),
                         embedded_images=doc.get("embedded_images", 0),
                         ocr_pages=len({b["page"] for b in doc["blocks"] if b["type"] == "ocr"}),
                         tables=doc["quality"].get("tables", sum(b["type"] == "table" for b in doc["blocks"])))
            summary["files"].append(brief)
            if doc["status"] in ("ok", "warning"):
                data.write(json.dumps(doc, ensure_ascii=False) + "\n")
                data.flush()
            writer.writerow(map(csv_safe, [source.name, LABEL[doc["status"]], doc["engine"], str(brief["chars"]),
                str(brief["blocks"]), str(brief["ocr_pages"]), str(brief["tables"]), str(source), doc["markdown"],
                doc["json"], " | ".join(filter(None, [doc.get("image_notice"), *doc["warnings"]])),doc["profile"].get("reason"),score,
                "是" if doc["reused"] else "否",chain,doc["resource"].get("reason")]))
            start = len(doc["image_notice"]) + 2 if doc.get("image_notice") else 0
            excerpt = doc["text"][start:start+min(80000, budget)]
            budget -= len(excerpt)
            previews.append(dict(brief, excerpt=excerpt, truncated=start+len(excerpt) < len(doc["text"])))
            with lock:
                snapshot, done = active_snapshot(), state["done"]
            send(event="file", done=done, total=total, name=source.name, status=LABEL[doc["status"]],
                 chars=brief["chars"], detail=(("复用 · " if doc["reused"] else "")+chain+
                   ("  选用 "+str(doc["engine"]) if score else "")+"  "+" | ".join(doc["warnings"]))[:420],
                 active=snapshot)

        def flush_ready():
            # Parallel workers finish out of order; results are written in input order.
            nonlocal next_index
            while next_index in results:
                flush_one(next_index)
                next_index += 1

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="docdesk") as pool:
            pending = {}
            submitted = 0
            ready = set()
            while pending or submitted < total:
                if stopped() and submitted < total:
                    state["cancelled"] = True
                while not state["cancelled"] and submitted < total and len(pending) < workers:
                    pending[pool.submit(worker, submitted, sources[submitted])] = submitted
                    submitted += 1
                if not pending:
                    break
                if not ready:
                    ready = wait(pending, return_when=FIRST_COMPLETED).done
                future = ready.pop()
                index = pending.pop(future)
                try:
                    doc = future.result()
                except CancelledError:
                    state["cancelled"] = True
                    continue
                except InterruptedError:
                    state["cancelled"] = True
                    for other in pending:
                        other.cancel()
                    continue
                except Exception as exc:
                    # read_one already converts engine failures; this keeps one bad file from ending the batch.
                    source = sources[index]
                    doc = dict(schema=VERSION, name=source.name, source=str(source), format=source.suffix.lower()[1:],
                               sha256=None, status="failed", engine=None,
                               warnings=[str(exc)[:1000] or type(exc).__name__], blocks=[], text="", markdown=None,
                               json=None, profile={}, attempts=[], quality={}, reused=False, reused_from=None, resource={})
                with lock:
                    state["done"] += 1
                # A slow first file must not pin every later document in RAM.
                if index != next_index and doc.get("result_hash"):
                    doc = {"json": doc["json"], "result_hash": doc["result_hash"]}
                results[index] = doc
                del doc, future
                flush_ready()
        # A stop/interrupt leaves gaps for unfinished inputs; they have no result
        # and no docs files. Flush every finished document in input order so the
        # manifest, CSV, JSONL and preview always match the docs on disk.
        for index in sorted(results):
            flush_one(index)
        if state["cancelled"]:
            summary["cancelled"] = True
    with (out / "manifest.json").open("w", encoding="utf8") as dest:
        json.dump(summary, dest, ensure_ascii=False, indent=2)
    # Do not materialize several copies of the entire 12M-character preview.
    template = (APP / "preview.html").read_text(encoding="utf8")
    head, tail = template.replace("{{APP_VERSION}}", escape(summary["app_version"])).split("/*DATA*/")
    with (out / "浏览结果.html").open("w", encoding="utf8") as dest:
        dest.write(head)
        for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(dict(summary, files=previews)):
            dest.write(chunk.replace("<", "\\u003c").replace(">", "\\u003e"))
        dest.write(tail)
    notify(event="done", output=str(out), cancelled=summary["cancelled"], counts=summary["counts"],
           issues=len(scan_warnings),reused=summary["reused"],retried=summary["retried"])
    return summary


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    cli = argparse.ArgumentParser(description="DocDesk 本地文档解析")
    cli.add_argument("inputs", nargs="*")
    cli.add_argument("--job", type=Path)
    cli.add_argument("--out", default=str(ROOT / "结果"))
    cli.add_argument("--engine", choices=["native", "auto", *PACKAGES], default="auto")
    cli.add_argument("--device", choices=["auto","cpu"], default="auto")
    cli.add_argument("--no-reuse", action="store_true",help="每份文件都重新解析")
    cli.add_argument("--allow-download", action="store_true",help="缺少模型时允许联网补齐")
    cli.add_argument("--ocr", choices=["auto", "always", "off"], default="auto")
    cli.add_argument("--workers", type=int, default=3, help="同时解析的文件数（1-8，默认 3）")
    args = cli.parse_args()
    try:
        if args.job:
            result = run(**json.loads(args.job.read_text(encoding="utf-8-sig")))
        else:
            result = run(args.inputs, args.out, args.engine, args.ocr, reuse=not args.no_reuse,
                         offline=not args.allow_download,device=args.device,workers=args.workers)
        if result["counts"]["failed"] or result["scan_warnings"] or not (result["counts"]["ok"] + result["counts"]["warning"]):
            sys.exit(2)
    except Exception as exc:
        emit(event="error", detail=str(exc))
        sys.exit(1)
