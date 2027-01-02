"""Regression cases for mixed scans, bounded batches, reuse and release metadata."""
from concurrent.futures import ThreadPoolExecutor
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import weakref

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "tools")]
import benchmark
import engine_health
import figures
import package
import parse
import readers
import reuse


class Regression(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "test.txt"
        self.path.write_text("hello", encoding="utf8")

    def job(self, *inputs, **kwargs):
        opts = dict(engine="native", device="cpu", notify=lambda **event: None)
        return parse.run(inputs or [self.path], self.root / "out", **(opts | kwargs))

    def mixed(self):
        path = self.root / "mixed.pdf"
        benchmark.pdf_sample(path, "mixed", 9)
        return path

    def test_automatic_recovery_outside_sample(self):
        path = self.mixed()
        def recover(image, scratch):
            self.assertLess(image.height, 1800)  # full page is 2080 px
            return "Quarterly inventory summary for branch number 2\n" + "\n".join(
                f"Item number {i} Mango 34752" for i in range(1, 16))
        with patch("readers.ocr", side_effect=recover) as ocr, patch("dispatch.installed_program", return_value=False):
            result = self.job(path, engine="auto")
        self.assertEqual(ocr.call_count, 1)
        self.assertEqual(benchmark.check(result, [path], "mixed"), 15)
        item = result["files"][0]
        self.assertNotIn(2, item["profile"]["sample"])
        self.assertEqual(item["profile"]["mixed_pages"], [2])
        self.assertEqual(item["status"], "ok", item["warnings"])
        doc = json.loads((Path(result["output"]) / item["json"]).read_text(encoding="utf8"))
        self.assertEqual(doc["text"].count("branch number 2"), 1)
        self.assertEqual(item["ocr_pages"], 1)

    def test_unconfirmed_scan_never_gets_full_marks(self):
        path = self.mixed()
        for mode, value in [("auto", ""), ("auto", "tiny"), ("auto", RuntimeError("offline")), ("off", None)]:
            with self.subTest(mode=mode, value=value), patch("readers.ocr", side_effect=[value]) as ocr:
                item = self.job(path, ocr=mode)["files"][0]
                self.assertEqual(ocr.call_count, int(mode == "auto"))
                self.assertEqual(item["status"], "warning")
                self.assertLess(item["quality"]["score"], 100)
                self.assertIn("第 2 页", " ".join(item["warnings"]))

    def test_unpaged_fallback_does_not_hide_missing_scan(self):
        path = self.mixed()
        def partial(name, src, blocks, *a, **kw):
            readers.put(blocks, "markdown", "Only the electronic text. " * 260)
        with patch("dispatch.enhanced", side_effect=partial):
            item = self.job(path, engine="markitdown")["files"][0]
        self.assertLess(item["quality"]["score"], 100)
        self.assertIn("第 2 页", " ".join(item["warnings"]))

    def test_keep_table_and_repeated_scan_rows(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "table.pdf"
        pdf = Canvas(str(path), pagesize=(600, 800))
        for x in (50, 150, 250):
            pdf.line(x, 690, x, 770)
        for y in (690, 730, 770):
            pdf.line(50, y, 250, y)
        for x, y, text in [(60, 745, "Name"), (160, 745, "Count"), (60, 705, "Item"), (160, 705, "42")]:
            pdf.drawString(x, y, text)
        pdf.drawImage(ImageReader(Image.new("RGB", (32, 32), "white")), 30, 40, 540, 600)
        pdf.save()
        with patch("readers.ocr", return_value="Name Count\nItem 42\nMango 34752\nMango 34752"):
            result = self.job(path)
        doc = json.loads((Path(result["output"]) / "documents.jsonl").read_text(encoding="utf8"))
        self.assertEqual(doc["blocks"][0]["rows"], [["Name", "Count"], ["Item", "42"]])
        self.assertEqual(doc["blocks"][1]["text"], "Mango 34752\nMango 34752")

    def test_dedup_preserves_distinct_numbers(self):
        self.assertEqual(readers.extra_lines("１２３\n-123\n1.23", [{"text": "123"}]), "-123\n1.23")

    def test_image_with_dense_text_layer_not_ocrd(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "dense.pdf"
        pdf = Canvas(str(path), pagesize=(600, 800))
        pdf.drawImage(ImageReader(Image.new("RGB", (32, 32), "white")), 0, 0, 600, 800)
        for n in range(20):
            pdf.drawString(40, 700-n*30, f"Native text row {n} is already searchable.")
        pdf.save()
        with patch("readers.ocr") as ocr:
            self.assertEqual(self.job(path)["counts"]["ok"], 1)
            ocr.assert_not_called()

    def test_bounded_futures_slow_first_and_order(self):
        files = [self.root / f"{n:02}.txt" for n in range(24)]
        for i, f in enumerate(files):
            f.write_text(f"body {i}", encoding="utf8")
        complete = threading.Event()
        read = parse.read_one
        refs = weakref.WeakSet()
        held = []
        class TrackedPool(ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                refs.add(future)
                held.append(len(refs))
                return future
        def delay(source, *args):
            if source == files[0] and not complete.wait(10):
                raise RuntimeError("Queue stalled behind the first document")
            result = read(source, *args)
            if source == files[-1]:
                gc.collect()
                complete.set()
            return result
        with patch("parse.ThreadPoolExecutor", TrackedPool), patch("parse.read_one", delay):
            result = self.job(*files, workers=3)
        self.assertLessEqual(max(held), 3)
        self.assertEqual(benchmark.check(result, files, "small"), len(files))
        self.assertTrue(all("result_hash" in f for f in result["files"]))
        self.assertEqual(self.job(*files, workers=1)["reused"], len(files))

    def test_stop_then_resume(self):
        report = benchmark.measure(self.root, "resume", False)
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["reused"], 5)

    def test_reuse_ignores_only_scheduling_changes(self):
        first = self.job(workers=1)
        with patch.dict(os.environ, DOCDESK_HEAVY_WORKERS="2"), patch(
                "parse.batch_plan", return_value=({"docling": 2, "mineru": 2}, "cuda", 2)):
            second = self.job(workers=8)
        self.assertEqual(second["signature"], first["signature"])
        self.assertEqual(second["reused"], 1)
        self.assertEqual(self.job(ocr="off")["reused"], 0)
        self.assertEqual(self.job(device="auto")["reused"], 0)
        with patch("reuse.ocr_environment", return_value={"languages": ["changed"]}):
            self.assertEqual(self.job()["reused"], 0)

    def test_weight_stamp_invalidates_reuse(self):
        weights = self.root / "weights.bin"
        with patch("reuse.installed_program", side_effect=lambda n: n == "docling"), \
                patch.object(engine_health, "model_roots", return_value=[weights]), \
                patch.object(engine_health, "exe", return_value=self.root / "Scripts/python.exe"):
            weights.write_bytes(b"before")
            self.job(engine="auto")
            self.assertEqual(self.job(engine="auto")["reused"], 1)
            weights.write_bytes(b"updated")
            self.assertEqual(self.job(engine="auto")["reused"], 0)

    def test_unreadable_environment_disables_reuse(self):
        with patch.object(reuse, "ocr_environment", side_effect=OSError()):
            report = self.job()
        self.assertEqual(report["counts"]["ok"], 1)
        self.assertTrue(report["scan_warnings"])
        self.assertIsNone(report["signature"])

    def test_preview_version_comes_from_batch(self):
        with patch.object(parse, "APP_VERSION", "9.8.7"):
            report = self.job()
        self.assertEqual(report["schema"], "2.0")
        html = (Path(report["output"]) / "浏览结果.html").read_text(encoding="utf8")
        self.assertIn("DocDesk 9.8.7 ", html)
        self.assertNotIn("{{APP_VERSION}}", html)
        self.assertEqual(parse.APP_VERSION, package.VERSION)

    def read_output(self, path, **opts):
        report = self.job(path, **opts)
        output = Path(report["output"])
        item = report["files"][0]
        self.assertIn(item["status"], ("ok", "warning"), item)
        doc = json.loads((output / item["json"]).read_text(encoding="utf8"))
        self.assertEqual(doc, json.loads((output / "documents.jsonl").read_text(encoding="utf8")))
        md = (output / item["markdown"]).read_text(encoding="utf8")
        self.assertTrue(md.startswith("> 图片提示"))
        self.assertTrue(doc["text"].startswith("图片提示"))
        self.assertEqual(md.count("图片提示"), 1)
        self.assertEqual(doc["text"].count("图片提示"), 1)
        self.assertIn(doc["image_notice"], (output / "浏览结果.html").read_text(encoding="utf8"))
        return doc

    def test_inline_figure_names_and_reuse(self):
        path = self.root / "note.md"
        path.write_text("正文\n\n![流程图](image1.png)\n\n![](image2.png)\n\n"
                        "![](images/柱状图.png)\n\n<!-- image -->\n\n"
                        "~~~\n![code](image3.png)\n~~~", encoding="utf8")
        for repeated in (False, True):
            doc = self.read_output(path)
            self.assertEqual(doc["image_count"], 4)
            self.assertEqual(doc["reused"], repeated)
            for marker in ("【流程图】", "【图片 1】", "【柱状图】", "【图片 2】", "![code](image3.png)"):
                self.assertIn(marker, doc["text"])
        page = self.root / "web.html"
        page.write_text('<p>说明<img alt="标志" src="data:image/png;base64,AAAA"></p><img>', encoding="utf8")
        doc = self.read_output(page)
        self.assertIn("【标志】", doc["text"])
        self.assertIn("【图片 1】", doc["text"])

    def test_no_text_image_is_reviewable_not_recognized(self):
        from PIL import Image
        path = self.root / "场地规划.png"
        Image.new("RGB", (180, 120), "white").save(path)
        for value in ("", RuntimeError("no OCR")):
            with patch("readers.ocr", side_effect=[value]):
                doc = self.read_output(path)
                self.assertEqual(doc["status"], "warning")
                self.assertEqual(doc["quality"]["chars"], 0)
                self.assertIn("【场地规划】", doc["text"])

    def test_image_placeholder_does_not_mask_empty_page(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "blank.pdf"
        pdf = Canvas(str(path), pagesize=(600, 800))
        pdf.drawString(50, 700, "Page one is readable")
        pdf.showPage()
        pdf.drawImage(ImageReader(Image.new("RGB", (60, 30), "white")), 50, 50, 500, 620)
        pdf.save()
        with patch("readers.ocr", return_value=""):
            doc = self.read_output(path)
        self.assertEqual(doc["quality"]["blank_pages"], 1)
        self.assertEqual(doc["status"], "warning")
        self.assertIn("【图片 1】", doc["text"])

    def test_pdf_named_and_unnamed_in_one_page(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "diagrams.pdf"
        pdf = Canvas(str(path), pagesize=(600, 800))
        for y in (540, 290, 40):
            pdf.drawImage(ImageReader(Image.new("RGB", (60, 30), "white")), 50, y, 500, 205)
        pdf.drawString(50, 522, "Figure 1 Sales")
        pdf.save()
        with patch("readers.ocr", side_effect=["", "Recovered figures and measurements", ""]):
            doc = self.read_output(path)
        self.assertEqual(doc["image_count"], 2)
        self.assertIn("【Figure 1 Sales】", doc["text"])
        self.assertIn("Recovered figures and measurements", doc["text"])
        self.assertIn("【图片 1】", doc["text"])

    def test_office_images(self):
        from PIL import Image
        from docx import Document
        from pptx import Presentation
        from openpyxl import Workbook
        from openpyxl.drawing.image import Image as SheetImage
        picture = self.root / "销售趋势.png"
        Image.new("RGB", (90, 50), "white").save(picture)
        word = Document()
        word.add_picture(str(picture))
        word.add_paragraph("图 1 年度销量")
        path = self.root / "test.docx"
        word.save(path)
        self.assertIn("【图 1 年度销量】", self.read_output(path)["text"])
        slides = Presentation()
        slide = slides.slides.add_slide(slides.slide_layouts[6])
        slide.shapes.add_picture(str(picture), 0, 0)
        path = self.root / "test.pptx"
        slides.save(path)
        self.assertIn("【销售趋势】", self.read_output(path)["text"])
        book = Workbook()
        book.active.add_image(SheetImage(str(picture)), "A1")
        hidden = book.create_sheet()
        hidden.sheet_state = "hidden"
        hidden.add_image(SheetImage(str(picture)), "B2")
        path = self.root / "test.xlsx"
        book.save(path)
        doc = self.read_output(path)
        self.assertEqual(doc["image_count"], 1)
        self.assertIn("【图片 1】", doc["text"])

    def pdf_with_pictures(self, size, title="Quarterly review", count=2):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "regions.pdf"
        canvas = Canvas(str(path), pagesize=(600, 800))
        for n, line in enumerate(title.splitlines()):
            canvas.drawString(40, 760-25*n, line)
        for i in range(count):
            pic = ImageReader(Image.new("RGB", (100, 80), "white"))
            canvas.drawImage(pic, 40, 50+320*i, *size)
        canvas.save()
        return path

    def test_each_large_region_needs_enough_text(self):
        path = self.pdf_with_pictures((520, 280))
        for first in ("ACME", "Verified text from the upper region. " * 3):
            with self.subTest(first=first), patch("readers.ocr", side_effect=[first, "Purchasing"]):
                item = self.job(path)["files"][0]
                self.assertEqual(item["status"], "warning")
                self.assertLess(item["quality"]["score"], 100)
                self.assertIn("第 1 页", " ".join(item["warnings"]))

    def test_repeated_rows_consumed_at_most_once(self):
        path = self.pdf_with_pictures((520, 600), "Summary\nTotal 100", 1)
        with patch("readers.ocr", return_value="Total 100\nTotal 100\nClosing note"):
            report = self.job(path)
        text = json.loads((Path(report["output"]) / "documents.jsonl").read_text(encoding="utf8"))["text"]
        self.assertIn("Summary", text)
        self.assertIn("Closing note", text)
        self.assertGreaterEqual(text.count("Total 100"), 2)

    def test_decorative_icons_are_not_scans(self):
        path = self.pdf_with_pictures((24, 24))
        with patch("readers.ocr", return_value="") as ocr:
            item = self.job(path)["files"][0]
        ocr.assert_not_called()
        self.assertNotIn("image_notice", item)

    def test_docx_narrative_is_not_a_caption(self):
        from docx import Document
        from PIL import Image
        file = self.root / "image1.png"
        Image.new("RGB", (60, 30), "white").save(file)
        text = "图1展示了年度销售趋势，随后正文继续解释地区差异、渠道变化、库存周转和交付周期。"
        path = self.root / "report.docx"
        word = Document()
        word.add_picture(str(file))
        word.add_paragraph(text)
        word.add_picture(str(file))
        word.add_paragraph("图1展示了销售趋势")
        word.save(path)
        doc = self.read_output(path)
        self.assertEqual(doc["text"].count(text), 1)
        self.assertIn("【图片 1】", doc["text"])
        self.assertIn("【图片 2】", doc["text"])

    def test_inline_docx_and_caption_precedence(self):
        from docx import Document
        from PIL import Image
        file = self.root / "image1.png"
        Image.new("RGB", (60, 30), "white").save(file)
        path = self.root / "report.docx"
        word = Document()
        run = word.add_paragraph().add_run("上文")
        shape = run.add_picture(str(file))
        shape._inline.docPr.set("title", "分布图")
        run.add_text("下文")
        word.add_paragraph("图 1 另一段落")
        word.add_picture(str(file))
        word.add_paragraph("图 2 保存按钮")
        word.save(path)
        text = self.read_output(path)["text"]
        self.assertLess(text.index("上文"), text.index("【分布图】"))
        self.assertLess(text.index("【分布图】"), text.index("下文"))
        self.assertEqual(text.count("图 2 保存按钮"), 1)

    def test_markdown_literals_are_untouched(self):
        literals = [r"正文 \![示意图](image.png) 完", "\x60\x60![不是图片](image.png)\x60\x60",
                    "\x60\x60\x60\x60md\n\x60\x60\x60\n\n![不是图片](image.png)\n\n\x60\x60\x60\n\x60\x60\x60\x60",
                    "~~~~md\n~~~\n![不是图片](image.png)\n~~~\n~~~~"]
        path = self.root / "literals.md"
        for sample in literals:
            with self.subTest(sample=sample):
                path.write_text(sample+"\n\n![真实图片](image.png)", encoding="utf8")
                doc = self.read_output(path)
                self.assertIn(sample, doc["text"])
                self.assertEqual(doc["image_count"], 1)

    def test_markdown_reference_and_html_labels(self):
        path = self.root / "references.md"
        path.write_text('![image1](chart.png)  \n\n图 1 销售趋势\n\n![][label]\n\n'
                        '[label]: flow.png "流程图"\n\n<img alt="image1" title="布局" src="a.png">',
                        encoding="utf8")
        doc = self.read_output(path)
        self.assertEqual(doc["image_count"], 3)
        for name in ("图 1 销售趋势", "流程图", "布局"):
            self.assertIn(f"【{name}】", doc["text"])
        html = self.root / "picture.html"
        html.write_text('<img alt="image1" title="布局" src="a.png">', encoding="utf8")
        self.assertIn("【布局】", self.read_output(html)["text"])

    def test_reference_and_tag_alone_are_not_body_text(self):
        path = self.root / "only.md"
        path.write_text('![][key]\n\n[key]: flow.png "流程图"\n\n<img title="布局">', encoding="utf8")
        doc = self.read_output(path)
        self.assertEqual(doc["quality"]["chars"], 0)
        self.assertEqual(doc["status"], "warning")
        self.assertEqual(doc["image_count"], 2)

    def test_benchmark_requires_distinct_items(self):
        path = self.mixed()
        for text in ("34752 " * 15, "Item number 1 Mango 34752\n" * 15):
            with patch("readers.ocr", return_value=text):
                report = self.job(path, reuse=False)
            self.assertLessEqual(benchmark.check(report, [path], "mixed"), 1)

    def test_benchmark_tolerates_only_spacing_and_ocr_case(self):
        path = self.mixed()
        text = "ltem number4 Mango 34752\nItem number 4 Mango 34752\nItem number 1 1\nMango 34752\nItem number 5 Mango 34753"
        with patch("readers.ocr", return_value=text):
            report = self.job(path)
        self.assertEqual(benchmark.check(report, [path], "mixed"), 2)

    def test_engine_source_edit_invalidates_reuse(self):
        module = self.root / "Lib/site-packages/docling/sub/logic.py"
        module.parent.mkdir(parents=True)
        module.write_text("a=1")
        previous = module.stat()
        with patch.object(engine_health, "exe", return_value=self.root / "Scripts/python.exe"), \
                patch.object(engine_health, "model_roots", return_value=[]):
            stamp = engine_health.stamp("docling")
            module.write_text("a=2")
            os.utime(module, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            self.assertNotEqual(stamp, engine_health.stamp("docling"))

    def test_docx_preserves_caption_and_narrative_paragraphs(self):
        from docx import Document
        from PIL import Image
        pic = self.root / "image1.png"
        Image.new("RGB", (100, 60), "white").save(pic)
        cases = [
            ("图1：直观展示了年度销售趋势", False, None),
            ("图 1 比较了华东与华南的季度销量", False, None),
            ("Figure 1 compares regional sales across four channels", False, None),
            ("图 1 华东与华南季度销量对比", True, None),
            ("图1年度销售趋势。", True, None),
            ("各渠道季度销量", True, "Caption"),
        ]
        for sentence, is_title, style in cases:
            with self.subTest(sentence=sentence):
                path = self.root / "fig.docx"
                word = Document()
                word.add_picture(str(pic))
                word.add_paragraph(sentence, style=style)
                word.save(path)
                doc = self.read_output(path)
                self.assertEqual([b["text"] for b in doc["blocks"] if b["type"] == "paragraph"], [sentence])
                self.assertEqual(doc["quality"]["chars"], len("".join(sentence.split())))
                self.assertEqual(doc["text"].count(sentence), 1)
                self.assertEqual(parse.render(doc).count(sentence), 1)
                self.assertEqual(doc["blocks"][0]["image_name"], sentence if is_title else "")
                self.assertEqual(doc["status"], "ok")

    def test_caption_whitespace_is_preserved_once(self):
        from docx import Document
        from PIL import Image
        pic = self.root / "image1.png"
        Image.new("RGB", (100, 60), "white").save(pic)
        path = self.root / "spacing.docx"
        for style in (None, "Caption"):
            for gap in ("  ", "\t", "\u3000\xa0"):
                with self.subTest(style=style, gap=gap):
                    title = f"图1{gap}季度销量"
                    word = Document()
                    word.add_picture(str(pic))
                    word.add_paragraph(title, style=style)
                    word.save(path)
                    doc = self.read_output(path)
                    image, paragraph = doc["blocks"]
                    self.assertEqual(paragraph["text"], title)
                    self.assertEqual(image.get("caption_block"), paragraph["id"])
                    self.assertEqual(doc["quality"]["chars"], len("图1季度销量"))
                    for output in (doc["text"], parse.render(doc)):
                        self.assertEqual(output.count("季度销量"), 1)
                        self.assertIn(f"【{title}】", output)

    def test_caption_link_requires_explicit_ids(self):
        pic = dict(type="image", image_name="图1趋势", text="【图1趋势】")
        paragraph = dict(type="paragraph", text="图1趋势")
        self.assertFalse(figures.linked_caption([pic, paragraph], 1))
        pic["caption_block"] = 2
        self.assertFalse(figures.linked_caption([pic, paragraph], 1))
        paragraph["id"] = 2
        self.assertTrue(figures.linked_caption([pic, paragraph], 1))

    def test_docx_explicit_title_and_description_before_caption(self):
        from docx import Document
        from PIL import Image
        pic = self.root / "流程图.png"
        Image.new("RGB", (100, 60), "white").save(pic)
        word = Document()
        for n in (1, 2):
            prop = word.add_picture(str(pic))._inline.docPr
            prop.set("descr", f"说明{n}")
            if n == 1:
                prop.set("title", "标题优先")
            word.add_paragraph(f"图{n}季度销售。")
        path = self.root / "explicit.docx"
        word.save(path)
        doc = self.read_output(path)
        self.assertEqual([b["image_name"] for b in doc["blocks"] if b["type"] == "image"],
                         ["标题优先", "说明2"])
        for n in (1, 2):
            self.assertEqual(doc["text"].count(f"图{n}季度销售。"), 1)

    def test_markdown_hidden_definitions_and_embedded_counts(self):
        path = self.root / "sample.md"
        data = "![sample](data:image/png;base64,SGVsbG8=)"
        sample = ("![flow]\n\n<!--\n[flow]: secret.png\n-->\n\n"
                  "<script>\n[flow]: script.png\n</script>\n\n"
                  "``example ` " + data + " ``\n\n    " + data)
        path.write_text(sample + "\n\n![示意图](img.png)", encoding="utf8")
        doc = self.read_output(path)
        self.assertIn(sample, doc["text"])
        self.assertEqual(doc["image_count"], 1)
        self.assertEqual(self.job(path)["files"][0]["embedded_images"], 0)

    def test_icon_only_page_avoids_automatic_ocr(self):
        path = self.pdf_with_pictures((24, 24), "")
        with patch("readers.ocr", return_value="") as ocr:
            self.job(path)
        ocr.assert_not_called()

    def test_icon_and_decorative_rule_skip_auto_ocr(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "icon.pdf"
        pdf = Canvas(str(path), pagesize=(600, 800))
        pdf.drawImage(ImageReader(Image.new("RGB", (24, 24), "white")), 40, 730, 24, 24)
        pdf.line(40, 710, 560, 710)
        pdf.save()
        with patch("readers.ocr", return_value="LOGO") as ocr:
            item = self.job(path)["files"][0]
            ocr.assert_not_called()
            self.assertNotEqual(item["status"], "ok")
            self.job(path, ocr="always")
            ocr.assert_called_once()

    def test_title_element_does_not_render_images(self):
        path = self.root / "title.md"
        for hidden in ('<title><img alt="标题图" src="t.png"></title>',
                       '<TITLE>\n\n![标题图](t.png)\n\n[flow]: hidden.png\n</TITLE>'):
            with self.subTest(hidden=hidden):
                path.write_text(hidden+"\n\n![flow]\n\n![真图](a.png)", encoding="utf8")
                doc = self.read_output(path)
                self.assertEqual(doc["image_count"], 1)
                for output in (doc["text"], parse.render(doc)):
                    self.assertIn(hidden, output)
                    self.assertIn("![flow]", output)
                    self.assertIn("【真图】", output)

    def test_literal_html_openers_do_not_swallow_headings(self):
        for literal in ("`<!--`", r"\<!--", "例子 ```<!--```", "`<title>`", r"\<script>"):
            with self.subTest(literal=literal):
                blocks = []
                readers.markdown(literal+"\n\n# 标题\n\n![真图](a.png)", blocks)
                self.assertEqual([b["type"] for b in blocks], ["markdown", "heading", "markdown"])
                doc = {}
                text = figures.finalize(doc, blocks)
                self.assertEqual(doc["image_count"], 1)
                self.assertIn(literal, text)
                self.assertIn("【真图】", text)

    def test_nonrendered_markdown_never_becomes_figures(self):
        path = self.root / "code.md"
        for literal in ('<!-- <img alt="注释图" src="c.png"> -->',
                        """<script>var x = '<img src="a.png">';</script>""",
                        '<style>\n\nx { content: "![sample](x.jpg)" }\n</style>',
                        '文字 <!--\n\n![foo](x.png)\n\n--> 结尾',
                        "    ![不是图片](image.png)", "\t![test](x.png)",
                        "    ![code](data:image/png;base64,SGVsbG8=)"):
            with self.subTest(literal=literal):
                path.write_text(literal+"\n\n![真图](a.png)", encoding="utf8")
                doc = self.read_output(path)
                self.assertIn(literal, doc["text"])
                self.assertIn(literal, parse.render(doc))
                self.assertIn("【真图】", doc["text"])
                self.assertEqual(doc["image_count"], 1)

    def test_shortcut_reference_requires_definition(self):
        path = self.root / "flow.md"
        path.write_text('![flow] 未定义 ![other]\n\n[flow]: flow.png "流程图"', encoding="utf8")
        doc = self.read_output(path)
        self.assertEqual(doc["image_count"], 1)
        self.assertIn("【流程图】", doc["text"])
        self.assertIn("![other]", doc["text"])

    def test_sparse_pair_just_below_single_picture_threshold(self):
        path = self.pdf_with_pictures((200,330), "Quarterly inventory branch name 12345")
        with patch("readers.ocr", side_effect=["ACME", "Purchasing"]) as ocr:
            item = self.job(path)["files"][0]
        self.assertEqual(ocr.call_count, 2)
        self.assertLess(item["quality"]["score"], 100)
        self.assertEqual(item["status"], "warning")

    def test_native_text_between_two_scans_is_not_a_text_layer(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        from PIL import Image
        path = self.root / "separate.pdf"
        pdf = Canvas(str(path), pagesize=(600, 800))
        for y in (30, 440):
            pdf.drawImage(ImageReader(Image.new("RGB", (100, 80), "white")), 40, y, 200, 330)
        pdf.drawString(40, 410, "Quarterly inventory report 2026")
        pdf.drawString(40, 385, "Comparison with previous year")
        pdf.save()
        with patch("readers.ocr", side_effect=["Recovered item details for the top region", "ACME"]) as ocr:
            item = self.job(path)["files"][0]
        self.assertEqual(ocr.call_count, 2)
        self.assertIn("第 2 张图片", " ".join(item["warnings"]))

    def test_release_rejects_stale_files(self):
        get = Path.read_bytes
        for name in ("app/preview.html", "CHANGELOG.md", "使用说明.md"):
            def stale(path):
                return b"DocDesk 2.1" if path == ROOT/name else get(path)
            with self.subTest(name=name), patch.object(Path, "read_bytes", stale):
                with self.assertRaises(ValueError):
                    package.build(self.root)


if __name__ == "__main__":
    unittest.main()
