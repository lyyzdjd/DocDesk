"""Offline, synthetic DocDesk regression benchmark. Run with Python 3.12 on Windows."""
import argparse
import csv
import gc
import json
import re
from pathlib import Path
import sys
import tempfile
import time
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import parse

CASES = ("mixed", "scan", "columns", "table", "excel", "small", "memory", "duplicates", "resume")


def pdf_sample(path, case, pages):
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import ImageReader
    from PIL import Image, ImageDraw, ImageFont

    c = Canvas(str(path), pagesize=(600, 800))
    if case in ("mixed", "scan"):
        image = Image.new("RGB", (1000, 1200), "white")
        pen = ImageDraw.Draw(image)
        font = ImageFont.truetype("arial.ttf", 40)
        for i in range(15):
            pen.text((80, 50+i*65), f"Item number {i+1}  Mango  34752", fill="black", font=font)
        picture = ImageReader(image)
    for n in range(1, pages+1):
        if case == "mixed":
            c.drawString(40, 755, f"Quarterly inventory summary for branch number {n}")
        if case == "scan" or (case == "mixed" and n == 2):
            c.drawImage(picture, 40, 90, 520, 624)
        elif case == "columns":
            c.drawString(40, 755, f"Research study {n}")
            for i in range(16):
                c.drawString(40, 700-i*35, f"Left {n}-{i} control group.")
                c.drawString(335, 700-i*35, f"Right {n}-{i} experimental group.")
        else:
            for j in range(10):
                c.drawString(40, 700-j*43, f"Entry {n} section {j} - Total number of items received this month is {n*781+j*12}.")
        c.showPage()
    c.save()


def generate(folder, case, full):
    """Return input paths and a reference count of content markers."""
    if case in ("mixed", "scan", "columns"):
        count = {"mixed": 9, "scan": 300 if full else 8, "columns": 8}[case]
        path = folder / "sample.pdf"
        pdf_sample(path, case, count)
        return [path], {"mixed": 15, "scan": 15*count, "columns": 32*count}[case]
    if case in ("table", "excel"):
        from openpyxl import Workbook
        path = folder / "sheet.xlsx"
        book = Workbook(write_only=True)
        rows = (20000 if full else 1000) if case == "excel" else 100
        sheet = book.create_sheet("数据")
        for i in range(rows):
            sheet.append([f"R{i}C{j}" for j in range(10)] if case == "excel" else
                         [f"产品{i}", None, i, f"=C{i+1}*2", "甲|乙\n换行", "尾列"])
        book.save(path)
        return [path], rows
    count = {"small": 1000, "memory": 48, "duplicates": 50, "resume": 20}[case]
    files = []
    for i in range(count):
        path = folder / f"{i:04}.txt"
        value = "identical" if case == "duplicates" else f"{i:04}"
        if case == "memory":
            value += "example of document text for the batch. " * 12800
        path.write_text(value, encoding="utf8")
        files.append(path)
    return files, count


def check(summary, inputs, case):
    out = Path(summary["output"])
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf8"))
    names = [p.name for p in inputs]
    with (out / "清单.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f)
        next(rows)
        csv_names = [row[0] for row in rows]
    if names != csv_names or names != [d["name"] for d in manifest["files"]]:
        raise ValueError("CSV or manifest order mismatch")
    markers = 0
    with (out / "documents.jsonl").open(encoding="utf8") as f:
        for path, line in zip(inputs, f, strict=True):
            doc = json.loads(line)
            if (doc["name"] != path.name or doc != json.loads((out / doc["json"]).read_text(encoding="utf8"))
                    or (out / doc["markdown"]).read_text(encoding="utf8") != parse.render(doc)):
                raise ValueError("Inconsistent output for " + path.name)
            if case in ("mixed", "scan"):
                pages = [2] if case == "mixed" else range(1, doc["profile"]["pages"]+1)
                for n in pages:
                    text = "\n".join(b["text"] for b in doc["blocks"] if b["page"] == n)
                    # Windows OCR sometimes splits "11" or reads capital I as l.
                    ids = re.findall(r"\b[il1]tem\s+number\s*(\d(?:\s*\d)?)\s+Mango\s+34752\b", text, re.I)
                    markers += len({int("".join(i.split())) for i in ids} & set(range(1, 16)))
            elif case == "columns":
                for block in doc["blocks"]:
                    for i in range(16):
                        for side in ("Left", "Right"):
                            markers += int(f"{side} {block['page']}-{i} " in block["text"])
            elif case in ("table", "excel"):
                for i, row in enumerate(doc["blocks"][0]["rows"]):
                    expected = ([f"R{i}C{j}" for j in range(10)] if case == "excel" else
                                [f"产品{i}", "", str(i), f"=C{i+1}*2", "甲|乙\n换行", "尾列"])
                    markers += int(row == expected)
            else:
                markers += int(doc["text"] == path.read_text(encoding="utf8").strip())
    return markers


def measure(folder, case, full):
    files, expected = generate(folder, case, full)
    destination = folder / "output"
    opts = dict(engine="native", device="cpu", offline=True)
    if case == "resume":
        stop = folder / "stop"
        def cancel(**event):
            if event["event"] == "file" and event["done"] == 5:
                stop.touch()
        first = parse.run(files, destination, workers=1, stop=stop, notify=cancel, **opts)
        if not first["cancelled"] or check(first, files[:5], case) != 5:
            raise ValueError("Failed to preserve completed files")
    gc.collect()
    tracemalloc.start()
    start = time.perf_counter()
    try:
        result = parse.run(files, destination, workers=1 if case == "memory" else 3,
                           notify=lambda **kw: None, **opts)
        seconds = time.perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    hits = check(result, files, case)
    expected_reuse = {"duplicates": len(files)-1, "resume": 5}.get(case, 0)
    return dict(case=case, files=len(files), seconds=round(seconds, 3),
                files_per_s=round(len(files)/seconds, 2), peak_python_mib=round(peak/2**20, 2),
                hits=hits, expected=expected, reused=result["reused"],
                reuse_ratio=round(result["reused"]/len(files), 3), warnings=result["counts"]["warning"],
                passed=hits == expected and result["reused"] == expected_reuse)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--case", action="append", choices=CASES)
    cli.add_argument("--full", action="store_true", help="300 scan pages and 200,000 Excel cells")
    args = cli.parse_args()
    ok = True
    for case in args.case or CASES:
        try:
            with tempfile.TemporaryDirectory() as folder:
                record = measure(Path(folder), case, args.full)
        except Exception as exc:
            record = dict(case=case, passed=False, error=f"{type(exc).__name__}: {exc}")
        print(json.dumps(dict(version=parse.APP_VERSION, full=args.full, **record), ensure_ascii=False), flush=True)
        ok &= record["passed"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
