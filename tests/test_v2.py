import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
import parse
import analysis_v2 as v2
import resources
from readers import put
from test_pipeline import fixtures


class V2(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.out=self.base/"results"
        self.a=self.base/"例子.txt"
        self.a.write_text("第一段测试内容",encoding="utf8")

    def job(self, *inputs, **kwargs):
        return parse.run(inputs,self.out,notify=lambda **kw:None,**kwargs)

    def test_content_choices(self):
        folder=self.base/"multi"
        fixtures(folder)
        from docx import Document
        d=Document()
        d.add_paragraph("一份便笺")
        d.save(folder/"便笺.docx")
        from reportlab.pdfgen.canvas import Canvas
        for name in ["正文","多栏","公式"]:
            canvas=Canvas(str(folder/(name+".pdf")))
            for i in range(9):
                canvas.drawString(30,680-i*25, "x = a + b" if name=="公式" else "This is sample text.")
                if name=="多栏":
                    canvas.drawString(335,680-i*25,"A second column of text.")
            canvas.save()
        for file, expected in [("便笺.docx","markitdown"),("第一份.docx","docling"),
                ("第一份.xlsx","native"),("混排.pdf","mineru"),("扫描.png","native"),
                ("正文.pdf","native"),("多栏.pdf","docling"),("公式.pdf","mineru")]:
            with self.subTest(file=file):
                source = folder/file
                p=v2.profile(source,lambda:False)
                self.assertEqual(v2.route(p,source.suffix,"auto","auto",lambda x:True)[0],expected,p)
                self.assertEqual(v2.route(p,source.suffix,"auto","auto",lambda x:False),["native"])

    def test_weak_output_retried(self):
        def bad(engine,source,blocks,*args,**kw):
            put(blocks,"paragraph","\ufffd"*100)
        with patch("dispatch.route",return_value=["markitdown","native"]),patch("dispatch.enhanced",side_effect=bad):
            result=self.job(self.a)
        item=result["files"][0]
        self.assertEqual(result["retried"],1)
        self.assertEqual(item["engine"],"native")
        self.assertGreater(item["quality"]["score"],item["attempts"][0]["quality"]["score"])
        self.assertEqual(item["status"],"ok")

    def test_keep_highest_when_all_weak(self):
        def bad(engine,source,blocks,*args,**kw):
            put(blocks,"paragraph","a repeated line of text\n"*7 if engine=="markitdown" else "\ufffd"*80)
        with patch("dispatch.route",return_value=["markitdown","native"]),patch("dispatch.enhanced",side_effect=bad),patch(
                "dispatch.native",side_effect=lambda source,blocks,*a: put(blocks,"paragraph","\ufffd"*80)):
            item=self.job(self.a)["files"][0]
        self.assertEqual(item["engine"],"markitdown")
        self.assertEqual(item["status"],"warning")
        self.assertTrue(item["quality"]["issues"])

    def test_source_preserved_and_reuse(self):
        b=self.base/"相同.txt"
        b.write_bytes(self.a.read_bytes())
        first=self.job(self.a,b)
        self.assertEqual(first["reused"],1)
        docs=[json.loads(line) for line in (Path(first["output"])/"documents.jsonl").read_text(encoding="utf8").splitlines()]
        self.assertNotEqual(docs[0]["source"],docs[1]["source"])
        self.assertNotEqual(docs[0]["id"],docs[1]["id"])
        with patch("parse.parse_document",side_effect=AssertionError("should reuse")):
            self.assertEqual(self.job(self.a)["reused"],1)
        self.assertEqual(self.job(self.a,ocr="off")["reused"],0)
        self.assertEqual(self.job(self.a,reuse=False)["reused"],0)
        self.a.write_text("修改过",encoding="utf8")
        self.assertEqual(self.job(self.a)["reused"],0)

    def test_tampered_output_not_reused(self):
        first=self.job(self.a)
        (Path(first["output"])/first["files"][0]["json"]).write_text("not json")
        self.assertEqual(self.job(self.a)["reused"],0)

    def test_explicit_selection(self):
        with patch("dispatch.enhanced",side_effect=RuntimeError("forced failure")) as handler:
            item=self.job(self.a,engine="markitdown")["files"][0]
            self.assertEqual(handler.call_count,1)
            self.assertEqual(item["status"],"failed")
            self.assertTrue(handler.call_args.kwargs["offline"])

    def test_memory_policy_and_stop(self):
        with patch("resources.free_vram",return_value=1800):
            self.assertEqual(resources.device_policy("auto")["mode"],"cpu")
        with patch("resources.free_vram",return_value=6400):
            self.assertEqual(resources.device_policy("auto")["mode"],"auto")
            self.assertEqual(resources.device_policy("cpu")["mode"],"cpu")
        with self.assertRaises(InterruptedError):
            with resources.model_slot(lambda:True):
                self.fail()

    def test_missing_structure(self):
        p=v2.profile(self.a,lambda:False)
        p.update(pages=3,tables=2,headings=4,text_hint=800)
        blocks=[]
        put(blocks,"paragraph","短文本",page=1)
        q=v2.quality(blocks,p,[])
        self.assertEqual(q["blank_pages"],2)
        self.assertGreaterEqual(len(q["issues"]),4)

if __name__=="__main__":
    unittest.main()
