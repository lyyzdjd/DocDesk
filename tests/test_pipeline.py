import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import parse
from readers import markdown


def fixtures(folder):
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import ImageReader
    from PIL import Image, ImageDraw, ImageFont
    folder.mkdir(parents=True,exist_ok=True)
    doc = Document()
    doc.add_heading("周报", 1)
    doc.add_paragraph("本周完成测试")
    t = doc.add_table(rows=2, cols=2)
    t.cell(0,0).text = "产品"
    t.cell(0,1).text = "数量"
    t.cell(1,0).text = "键盘"
    t.cell(1,1).text = "42"
    doc.add_paragraph("校对结束")
    doc.save(folder/"第一份.docx")
    book = Workbook()
    book.active.title = "汇总"
    book.active.append(["姓名","数据"])
    book.active.append(["王工",42])
    book.create_sheet("公式").append(["=1+1"])
    book.save(folder/"第一份.xlsx")
    deck = Presentation()
    for i in [1,2]:
        slide = deck.slides.add_slide(deck.slide_layouts[0])
        slide.shapes.title.text = f"会议纪要 {i}"
    deck.save(folder/"演示.pptx")
    (folder/"说明.md").write_text("# 说明\n\n测试", encoding="utf8")
    (folder/"数据.csv").write_text("部门,指标\n设计部,18", encoding="gb18030")
    (folder/"文本.txt").write_text("第一段\n\n第二段 </script><script>alert(1)</script>", encoding="utf8")
    (folder/"子文件夹").mkdir(exist_ok=True)
    (folder/"子文件夹"/"文本.txt").write_text("同名文件", encoding="utf8")
    (folder/"网页.html").write_text("<script>throw 123</script><p>正文</p>", encoding="utf8")
    (folder/"信息.json").write_text('{"业务": true}', encoding="utf8")
    (folder/"损坏.docx").write_text("not an archive")
    (folder/"跳过.abc").write_text("test")
    pic=Image.new("RGB",(1040,265),"white")
    import os
    font = "arial.ttf" if os.getenv("DOCDESK_TEST_NO_OCR") == "1" else "msyh.ttc"
    ImageDraw.Draw(pic).text((35,40),"本地文档测试 2026 ABC",font=ImageFont.truetype(font,70),fill="black")
    pic.save(folder/"扫描.png")
    pdf=Canvas(str(folder/"混排.pdf"),pagesize=(600,600))
    pdf.drawString(36,548,"Page 1 - test report for the monthly review")
    for x in (36,186,336):
        pdf.line(x,360,x,440)
    for y in (360,400,440):
        pdf.line(36,y,336,y)
    for x,y,text in [(50,414,"Name"),(200,414,"Count"),(50,374,"Item A"),(200,374,"1200")]:
        pdf.drawString(x,y,text)
    pdf.showPage()
    pdf.drawImage(ImageReader(pic),30,300,width=535,height=136)
    pdf.showPage()
    pdf.save()


class Batch(unittest.TestCase):
    def test_markdown(self):
        blocks=[]
        markdown("# 预算\n\n| 类别 | 金额 |\n| --- | ---: |\n| 办公 | 320 |",blocks)
        self.assertEqual(blocks[0]["type"],"heading")
        self.assertEqual(blocks[1]["rows"][1],["办公","320"])

    @patch("readers.ocr", return_value="本地文档测试 2026 ABC")
    def test_workflow(self, ocr):
        self.check_workflow()
        self.assertEqual(ocr.call_count, 2)

    @unittest.skipIf(os.getenv("DOCDESK_TEST_NO_OCR") == "1", "Windows OCR integration disabled")
    def test_winrt_workflow(self):
        self.check_workflow()

    def check_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)/"带 空格"
            fixtures(folder)
            result = parse.run([folder,folder/"说明.md"],folder/"结果",engine="native",notify=lambda **x:None)
            self.assertEqual(result["counts"], {"ok":11,"warning":0,"failed":1,"skipped":1}, result["files"])
            out = Path(result["output"])
            self.assertEqual(len(list((out/"docs").glob("*.json"))),11)
            documents = [json.loads(line) for line in (out/"documents.jsonl").read_text(encoding="utf8").splitlines()]
            self.assertEqual(len(documents),11)
            for d in documents:
                self.assertEqual(d,json.loads((out/d["json"]).read_text(encoding="utf8")))
                self.assertTrue((out/d["markdown"]).exists())
                self.assertTrue(d["text"])
            byname = {d["name"]:d for d in documents}
            self.assertEqual(byname["第一份.xlsx"]["blocks"][1]["sheet"], "公式")
            self.assertEqual(byname["第一份.xlsx"]["blocks"][1]["rows"][0][0], "=1+1")
            self.assertEqual(byname["第一份.docx"]["blocks"][2]["rows"][1][1], "42")
            self.assertEqual(byname["演示.pptx"]["blocks"][1]["page"],2)
            self.assertEqual(byname["网页.html"]["text"], "正文")
            self.assertIn("设计部",byname["数据.csv"]["text"])
            self.assertNotIn("</script><script>alert", (out/"浏览结果.html").read_text(encoding="utf8"))
            self.assertIn("本地文档",byname["扫描.png"]["text"])
            blocks=byname["混排.pdf"]["blocks"]
            self.assertEqual(blocks[-1]["page"],2)
            self.assertEqual(blocks[-1]["type"],"ocr")
            self.assertIn("2026",blocks[-1]["text"])
            self.assertTrue(any(b.get("rows",[])==[["Name","Count"],["Item A","1200"]] for b in blocks),blocks)
            self.assertEqual(len(list(parse.files([folder],[]))),13)

    def test_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp)/"demo.txt"
            f.write_text("123")
            from analysis_v2 import route
            def simulated_route(p,ext,requested,mode,available):
                return ["mineru","native"] if requested=="auto" else route(p,ext,requested,mode,available)
            with patch("dispatch.route",side_effect=simulated_route), patch("dispatch.enhanced",side_effect=RuntimeError("mock error")):
                r=parse.run([f],tmp,engine="auto",notify=lambda **x:None)
                self.assertEqual(r["counts"]["warning"],1)
                self.assertEqual(r["files"][0]["engine"],"native")
                r=parse.run([f],tmp,engine="mineru",notify=lambda **x:None)
                self.assertEqual(r["counts"]["failed"],1)
            r=parse.run([f],tmp,stop=str(f),notify=lambda **x:None)
            self.assertTrue(r["cancelled"])
            self.assertEqual(r["files"],[])

    def test_cancel_flushes_documents_completed_after_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)/"输入"
            folder.mkdir()
            (folder/"a.txt").write_text("first",encoding="utf8")
            (folder/"b.txt").write_text("second",encoding="utf8")
            (folder/"c.txt").write_text("third",encoding="utf8")
            stop=str(Path(tmp)/"stop.flag")
            written={"b.txt":threading.Event(),"c.txt":threading.Event()}
            original_add=parse.History.add

            def tracking_add(self, doc, out):
                original_add(self, doc, out)
                if doc.get("name") in written:
                    written[doc["name"]].set()

            def fake(doc,source,options,out,stopped,progress):
                if source.name=="a.txt":
                    if not written["b.txt"].wait(5) or not written["c.txt"].wait(5):
                        raise RuntimeError("后续文件未在触发停止前完成")
                    results=sorted((out/"docs").glob("*.json"))
                    previews=sorted((out/"docs").glob("*.md"))
                    if len(results)!=2 or len(previews)!=2:
                        raise RuntimeError("后续文件尚未完成落盘")
                    Path(stop).write_text("1",encoding="utf8")
                    progress(stage="stop")
                text=source.read_text(encoding="utf8")
                doc.update(status="ok",engine="native",blocks=[{"type":"paragraph","text":text,"page":None,"sheet":None}],text=text)
                doc["quality"]={"score":100}
            with patch.object(parse,"parse_document",side_effect=fake), patch.object(parse.History,"add",tracking_add):
                r=parse.run([folder],Path(tmp)/"结果",engine="native",workers=3,stop=stop,notify=lambda **x:None)
            out=Path(r["output"])
            # Index 0 stopped after index 1 had already written its docs files.
            self.assertTrue(r["cancelled"])
            self.assertEqual(r["counts"],{"ok":2,"warning":0,"failed":0,"skipped":0})
            self.assertEqual([f["name"] for f in r["files"]],["b.txt","c.txt"])
            manifest=json.loads((out/"manifest.json").read_text(encoding="utf8"))
            self.assertTrue(manifest["cancelled"])
            self.assertEqual([f["name"] for f in manifest["files"]],["b.txt","c.txt"])
            self.assertEqual(manifest["counts"],{"ok":2,"warning":0,"failed":0,"skipped":0})
            self.assertEqual(len(list((out/"docs").glob("*.md"))),2)
            self.assertEqual(len(list((out/"docs").glob("*.json"))),2)
            docs=[json.loads(line) for line in (out/"documents.jsonl").read_text(encoding="utf8").splitlines()]
            self.assertEqual([d["name"] for d in docs],["b.txt","c.txt"])
            for doc in docs:
                self.assertEqual(doc,json.loads((out/doc["json"]).read_text(encoding="utf8")))
                self.assertTrue((out/doc["markdown"]).is_file())
                self.assertEqual(doc["text"],"second" if doc["name"]=="b.txt" else "third")
                self.assertIn(doc["markdown"],[f["markdown"] for f in manifest["files"]])
                self.assertIn(doc["json"],[f["json"] for f in manifest["files"]])
            rows=(out/"清单.csv").read_text(encoding="utf-8-sig").splitlines()
            self.assertEqual(len(rows),3)
            self.assertEqual([row.split(",")[0] for row in rows[1:]],["b.txt","c.txt"])
            self.assertIn("b.txt",(out/"浏览结果.html").read_text(encoding="utf8"))
            self.assertIn("c.txt",(out/"浏览结果.html").read_text(encoding="utf8"))
            html=(out/"浏览结果.html").read_text(encoding="utf8")
            self.assertIn("second",html)
            self.assertIn("third",html)
            self.assertNotIn('"name": "a.txt"',html)
            self.assertNotIn('"excerpt": "first"',html)

if __name__ == "__main__":
    unittest.main(verbosity=2)
