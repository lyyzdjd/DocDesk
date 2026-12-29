"""DocDesk batch CLI and GUI worker, UTF-8 on disk and on stdout."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from datetime import datetime
from uuid import uuid4
from readers import APP, FORMATS, validate
from engines import ROOT, PACKAGES, enabled
from dispatch import parse_document
from reuse import History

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
    prev = None
    for b in doc["blocks"]:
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
        reuse=True, offline=True, device="auto"):
    if not inputs or any(not str(i).strip() for i in inputs):
        raise ValueError("请先选择文件或文件夹。")
    if engine not in ["native", "auto", *PACKAGES] or ocr not in ("auto", "always", "off") or device not in ("auto","cpu"):
        raise ValueError("引擎或 OCR 参数无效")
    stopped = lambda: bool(stop and Path(stop).is_file())
    scan_warnings = []
    sources = list(files(inputs, scan_warnings))
    if not sources:
        raise ValueError("未找到可读取的文件。" + " ".join(scan_warnings[:3]))
    out = Path(destination).expanduser().resolve() / (datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:6])
    out.mkdir(parents=True, exist_ok=False)
    (out / MARKER).write_text(VERSION)
    (out / "docs").mkdir()
    options = {"engine":engine, "ocr":ocr, "device":device, "reuse":reuse,
               "offline":offline or enabled(os.getenv("DOCDESK_OFFLINE"))}
    history = History(out,options,scan_warnings)
    summary = dict(schema=VERSION, app_version=APP_VERSION, output=str(out), total=len(sources), options=options,
                   counts={k:0 for k in LABEL}, scan_warnings=scan_warnings, cancelled=False, files=[],
                   signature=history.signature, reused=0, retried=0)
    previews = []
    budget = 12_000_000
    with (out / "documents.jsonl").open("w", encoding="utf8") as data, \
         (out / "清单.csv").open("w", encoding="utf-8-sig", newline="") as manifest:
        writer = csv.writer(manifest)
        writer.writerow(["文件","状态","引擎","字符数","内容块","OCR 页数","表格数","原路径","Markdown","JSON","提示",
                         "预扫描","质量分","复用","候选记录","设备策略"])
        for index, source in enumerate(sources):
            if stopped():
                summary["cancelled"] = True
                break
            def progress(n=0, pages=0,stage="读取"):
                notify(event="progress", done=index, total=len(sources), name=source.name, page=n, pages=pages,stage=stage)
            progress()
            try:
                doc = read_one(source, options, out, stopped, progress,history)
            except InterruptedError:
                summary["cancelled"] = True
                break
            summary["counts"][doc["status"]] += 1
            summary["reused"] += int(doc["reused"])
            summary["retried"] += int(not doc["reused"] and len(doc["attempts"])>1)
            brief = {k:v for k,v in doc.items() if k not in ("blocks","text")}
            doc.pop("result_hash",None)
            score = str(doc["quality"].get("score",""))
            chain = " → ".join(a["engine"]+" "+str(a.get("quality",{}).get("score","失败")) for a in doc["attempts"])
            brief.update(chars=len(doc["text"]), blocks=len(doc["blocks"]),
                         ocr_pages=sum(b["type"] == "ocr" for b in doc["blocks"]),
                         tables=sum(b["type"] == "table" for b in doc["blocks"]))
            summary["files"].append(brief)
            if doc["status"] in ("ok", "warning"):
                data.write(json.dumps(doc, ensure_ascii=False) + "\n")
                data.flush()
            writer.writerow(map(csv_safe, [source.name, LABEL[doc["status"]], doc["engine"], str(brief["chars"]),
                str(brief["blocks"]), str(brief["ocr_pages"]), str(brief["tables"]), str(source), doc["markdown"],
                doc["json"], " | ".join(doc["warnings"]),doc["profile"].get("reason"),score,
                "是" if doc["reused"] else "否",chain,doc["resource"].get("reason")]))
            excerpt = doc["text"][:min(80000, budget)]
            budget -= len(excerpt)
            previews.append(dict(brief, excerpt=excerpt))
            notify(event="file", done=index+1, total=len(sources), name=source.name, status=LABEL[doc["status"]],
                   chars=brief["chars"], detail=(("复用 · " if doc["reused"] else "")+chain+
                     ("  选用 "+str(doc["engine"]) if score else "")+"  "+" | ".join(doc["warnings"]))[:420])
    (out / "manifest.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    payload = json.dumps(dict(summary, files=previews), ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    page = (APP / "preview.html").read_text(encoding="utf8").replace("/*DATA*/", payload)
    (out / "浏览结果.html").write_text(page, encoding="utf8")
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
    args = cli.parse_args()
    try:
        if args.job:
            result = run(**json.loads(args.job.read_text(encoding="utf-8-sig")))
        else:
            result = run(args.inputs, args.out, args.engine, args.ocr, reuse=not args.no_reuse,
                         offline=not args.allow_download,device=args.device)
        if result["counts"]["failed"] or result["scan_warnings"] or not (result["counts"]["ok"] + result["counts"]["warning"]):
            sys.exit(2)
    except Exception as exc:
        emit(event="error", detail=str(exc))
        sys.exit(1)
