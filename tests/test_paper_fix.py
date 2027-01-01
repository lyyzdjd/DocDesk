"""Regression checks without downloading models or sending documents."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))


class Launcher(unittest.TestCase):
    def test_spawn(self):
        # Real spawn and interpreter isolation. Only the MinerU CLI is a stub.
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = tmp / "app"
        app.mkdir()
        script = app / "isolated.py"
        shutil.copyfile(ROOT / "app/isolated.py", script)
        home = tmp / "engines/mineru"
        pkg = home / "Lib/site-packages/mineru/kit"
        pkg.mkdir(parents=True)
        (home / "installed.ok").touch()
        (pkg / "main.py").write_text("""
import multiprocessing as mp
from pathlib import Path
import sys
def render(path):
    Path(path).write_text("rendered")
def main():
    assert sys.argv[1] == "parse"
    p = mp.get_context("spawn").Process(target=render, args=(sys.argv[2],))
    p.start()
    p.join(12)
    assert p.exitcode == 0, "PDF render worker exited: %s" % p.exitcode
if __name__ == "__main__":
    main()
""", encoding="utf8")
        target = tmp / "子进程 结果.txt"
        cmd = [sys.executable, "-B", "-I", "-S", str(script), "mineru", "parse", str(target)]
        result = subprocess.run(cmd, capture_output=True, timeout=25, cwd=tmp)
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        self.assertEqual(target.read_text(), "rendered")
        for bad in (cmd[:3]+cmd[4:], cmd[:5]+["unknown"]):
            self.assertNotEqual(subprocess.run(bad, capture_output=True, timeout=10).returncode, 0)

import analysis_v2
import runpy
import dispatch
import paper_flow
import engines
import paper
import pdf_cleanup
import readers


def settings(**updates):
    p = dict(kind="pdf", pages=1, sample=[1], tables=0, text_hint=0, math=0, scans=0, headings=0)
    p.update(updates)
    return p


def blocks_of(text):
    blocks = []
    readers.markdown(text, blocks)
    return blocks


class PaperTests(unittest.TestCase):
    def test_gaps_and_references(self):
        b = blocks_of("### ２\ue010１\ue010２ 测试\n\n［３－６］、[8, 10]\n\n"
                      "### 2.2 结果\n### 2.2.1 正文\n### 2.2.2 补充\n"
                      "### 参考文献：\n- ［３］ 数据\n- [5] 测试\n- [8] 文献")
        q = analysis_v2.quality(b, settings(), [])
        self.assertEqual(q["section_gaps"], ["2.1.2"])
        self.assertEqual(q["missing_citations"], [4,6,10])
        self.assertEqual(q["citation_max"], 10)
        self.assertEqual(q["reference_count"], 3)
        self.assertFalse(paper.reference_stats("see [1-3]\nReferences\n1. A\n2. B\n3. C")["missing_citations"])
        self.assertTrue(paper.reference_stats("see [2–6]")["missing_bibliography"])
        self.assertFalse(paper.reference_stats("values [1] [2] [3](url) [4]")["missing_bibliography"])

    def test_formula_loss(self):
        marker = "<!-- formula-not-decoded -->"
        q = analysis_v2.quality(blocks_of("见式（３）\n\n"+(marker+"\n\n")*23), settings(), [])
        self.assertEqual(q["formula_placeholders"], 23)
        self.assertEqual(q["formula_mentions"], 1)
        self.assertEqual(q["duplicate_ratio"], 0)
        self.assertEqual(q["chars"], 5)
        self.assertEqual(analysis_v2.quality(blocks_of(marker), settings(), [])["chars"], 0)
        q = analysis_v2.quality(blocks_of("见式（３）\n\n$$a=b$$"), settings(), [])
        self.assertEqual(q["score"], 100)
        self.assertTrue(paper.math_page("如 式 （ ４ ）"))
        self.assertTrue(paper.math_page("ａ＝ｂ，α＝β，ｘ＝ｙ"))
        self.assertFalse(paper.math_page("图（4） 电话 2026-09-11"))

    def test_pdf_gap_despite_padding(self):
        from reportlab.pdfgen.canvas import Canvas
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = home / "demo.pdf"
        pdf = Canvas(str(path))
        parts = []
        for i in range(3):
            lines = [f"Section {i} line {k} with value {1234*i+k*5} and row {k}." for k in range(20)]
            parts.append("\n".join(lines))
            for n, line in enumerate(lines):
                pdf.drawString(35, 700-n*22, line)
            pdf.showPage()
        pdf.save()
        p = analysis_v2.profile(path, lambda: False)
        q = analysis_v2.quality(blocks_of("\n".join(parts)), p, [])
        self.assertFalse(q["suspect_pages"])
        q = analysis_v2.quality(blocks_of(parts[0]*3+parts[-1]), p, [])
        self.assertEqual(q["suspect_pages"], [2], q)
        self.assertEqual(q["sample_coverage"], 1)

    def test_cleanup_reversible(self):
        b = blocks_of("### Ａｓｔｕｄｙｏｆｍｅａｓｕｒｅｍｅｎｔｍｅｔｈｏｄｓ\n\n"
                      "中 文 测 试 ｘｙｚ \ue012\n\n$$Ａ＝Ｂ$$\n\n"
                      "| 名 称 | Count |\n| --- | --- |\n| １\ue010２ | ３\ue010４ |")
        old = [x["text"] for x in b]
        pdf_cleanup.cleanup(b)
        self.assertEqual(b[0]["text"], "A study of measurement methods")
        self.assertEqual(b[1]["text"], "中文测试 xyz \ue012")
        self.assertEqual(b[2]["text"], "$$Ａ＝Ｂ$$")
        self.assertEqual(b[-1]["rows"][1], ["1.2","3.4"])
        self.assertEqual(b[-1]["text"], readers.table_text(b[-1]["rows"]))
        self.assertEqual([x.get("raw_text",x["text"]) for x in b], old)
        self.assertEqual(pdf_cleanup.split_run("unknownwordthatcannotbesplit"),"unknownwordthatcannotbesplit")

    def test_tied_scores_choose_coverage(self):
        a = analysis_v2.quality(blocks_of("a"*300), settings(), [])
        b = dict(a, chars=200, page_coverage={1:.95})
        a.update(page_coverage={1:.5})
        self.assertGreater(dispatch.rank(b), dispatch.rank(a))
        self.assertGreater(dispatch.rank(dict(b, chars=300)), dispatch.rank(b))
        self.assertGreater(dispatch.rank(b), dispatch.rank(dict(b, formula_placeholders=5)))
        self.assertGreater(dispatch.rank(b), dispatch.rank(dict(b, missing_citations=[4])))

    def test_docling_options(self):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock
        converter = Mock()
        modules = {"docling.document_converter": NS(DocumentConverter=converter, PdfFormatOption=NS),
                   "docling.datamodel.base_models": NS(InputFormat=NS(PDF="pdf"), ConversionStatus=NS(SUCCESS="success")),
                   "docling.datamodel.pipeline_options": NS(PdfPipelineOptions=NS)}
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = ROOT / "app/convert.py"
        src, out = home/"paper.pdf", home/"a.md"
        src.touch()
        result = converter.return_value.convert.return_value
        result.document.export_to_markdown.return_value = "$$ok$$"
        with patch.dict(sys.modules, modules), patch.object(sys, "argv", [str(script),"docling",str(src),str(out)]), patch.dict(os.environ, DOCDESK_ENRICH_FORMULA="1"):
            for result.status, result.errors in [("partial_success", []), ("success", ["ocr failed"])]:
                with self.assertRaises(RuntimeError):
                    runpy.run_path(str(script),run_name="__main__")
                self.assertFalse(out.exists())
            result.status, result.errors = "success", []
            module = runpy.run_path(str(script),run_name="__main__")
            self.assertTrue(converter.call_args.kwargs["format_options"]["pdf"].pipeline_options.do_formula_enrichment)
            self.assertEqual(out.read_text(),"$$ok$$")
            from copy import deepcopy
            from enum import Enum
            backend = Enum("Engine", {"TRANSFORMERS": "transformers"}).TRANSFORMERS
            config = NS(torch_dtype=None, extra_config={"torch_dtype": "bfloat16"})
            preset = NS(model_spec=NS(name="CodeFormulaV2", engine_overrides={backend: config}))
            preset.model_copy = lambda deep: deepcopy(preset)
            for cuda, bf16, expected in [(None, False, "float32"), ("12", False, "bfloat16"),
                                         (None, True, "bfloat16")]:
                opts = NS(code_formula_options=preset)
                torch = NS(version=NS(cuda=cuda), cuda=NS(is_available=lambda: bool(cuda)),
                           cpu=NS(get_capabilities=lambda: {"avx2": True, "amx_bf16": bf16}))
                with patch.dict(sys.modules, torch=torch):
                    module["_cpu_formula_precision"](opts)
                actual = opts.code_formula_options.model_spec.engine_overrides[backend]
                self.assertEqual(actual.extra_config["torch_dtype"], expected)
                self.assertEqual(config.extra_config["torch_dtype"], "bfloat16")
            os.environ["DOCDESK_ENRICH_FORMULA"]="0"
            runpy.run_path(str(script),run_name="__main__")
            converter.assert_called_with()

    def test_docling_retry_is_local(self):
        with patch.object(engines, "installed_program", return_value=True), \
             patch.object(engines, "convert_once", return_value="$$x=y$$") as run:
            engines.enhanced("docling", Path("paper.pdf"), [], ROOT, lambda: False, offline=True, formulas=True)
            env = run.call_args.args[-1]
            self.assertEqual(env["DOCDESK_ENRICH_FORMULA"], "1")
            self.assertEqual(env["HF_HUB_OFFLINE"], "1")
            self.assertEqual(env["TRANSFORMERS_OFFLINE"], "1")

    def test_enrichment_fallback_and_abort(self):
        def simulate(result):
            def fake(engine, source, b, *args, **kwargs):
                self.assertTrue(kwargs["offline"])
                if kwargs.get("formulas"):
                    if isinstance(result, Exception):
                        raise result
                    readers.markdown(result,b)
                else:
                    readers.markdown("正文如式（１）\n\n<!-- formula-not-decoded -->",b)
            doc = {"attempts":[]}
            with patch("dispatch.profile",return_value=settings()), patch("dispatch.enhanced",side_effect=fake):
                dispatch.parse_document(doc, Path("file.pdf"), dict(engine="docling", device="cpu",
                                        offline=True, ocr="auto"), ROOT, lambda:False, lambda **k:None)
            return doc
        a = simulate("正文如式（１）\n\n$$a=b$$")
        self.assertEqual(a["quality"]["display_formulas"],1)
        self.assertEqual(a["status"],"ok")
        for failure in [RuntimeError("no model"),"正文如式（１）"]:
            d = simulate(failure)
            self.assertEqual(d["status"],"warning")
            self.assertIn("formula-not-decoded",d["text"])
        with self.assertRaises(InterruptedError):
            simulate(InterruptedError())

    def test_actual_dispatch_tie_and_no_sample_leaks(self):
        doc = dict(attempts=[])
        def fake(name, src, blocks, *args, **kwargs):
            readers.put(blocks, "paragraph", name*10+"\ufffd"*5)
        with patch("dispatch.route",return_value=["docling","markitdown"]), \
             patch("dispatch.profile",return_value=settings(_samples={1:[]})), \
             patch("dispatch.enhanced",side_effect=fake):
            dispatch.parse_document(doc, Path("test.pdf"), dict(engine="auto",device="cpu",
                                    offline=True,ocr="auto"), ROOT, lambda: False, lambda **k:None)
        self.assertEqual(doc["engine"],"markitdown")
        self.assertIn("selection",doc["profile"])
        self.assertNotIn("_samples",doc["profile"])

    def test_citations_across_columns(self):
        q=paper.reference_stats("结果［1-4，9］\n分析结束 参考文献：\n[1] A\n左 [2]B\n左 [3]C\n左 [4]D")
        self.assertEqual(q["reference_count"],4)
        self.assertTrue(q["mixed_references"])
        self.assertEqual(q["missing_citations"], [9])

    def test_equation_tags_and_reversed_order(self):
        q=analysis_v2.quality(blocks_of("根据式（3）\n\n$$x=y\\tag{1}$$"),settings(),[])
        self.assertEqual(q["missing_formulas"],[3])
        self.assertLess(q["score"],100)
        u=analysis_v2.quality(blocks_of("a=b (1)\na=c (5)\na=d (2)\nx=y (4)\nz=w (3)"),settings(),[])
        self.assertEqual(u["equation_order_breaks"],2)
        self.assertLess(u["score"],100)

    def test_ignore_code_and_image_padding(self):
        q=analysis_v2.quality(blocks_of("~~~\n式(3) [2-9] $$z=y$$\n~~~\n\n![](x.png)"), settings(), [])
        self.assertEqual((q["formula_mentions"], q["display_formulas"], q["citation_max"]),(0,0,0))
        self.assertEqual(analysis_v2.quality(blocks_of("![](x.png)"),settings(),[])["chars"],0)

    def test_no_prose_loss_behind_math(self):
        base=blocks_of("原始数据和实验方法必须保留。"*30+"\n\n<!-- formula-not-decoded -->")
        def run(dst):
            dst.extend(blocks_of("$$"+"x+y"*300+"$$"))
        chosen=paper_flow.retry_formulas(base, {}, lambda b:analysis_v2.quality(b,settings(),[]),
                                        run,lambda:False,lambda **kw:None,1)
        self.assertIs(chosen,base)

    def test_concurrent_options_are_private(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        gate = Barrier(3, timeout=5)
        def run(name, path, scratch, stopped, env):
            gate.wait()
            self.assertEqual(env["DOCDESK_ENRICH_FORMULA"], path.stem[-1])
            self.assertEqual(env["HF_HUB_OFFLINE"],"1")
            return "ok"
        def task(i):
            b=[]
            engines.enhanced("docling", Path(f"{i}_{i%2}.pdf"),b,ROOT,
                             lambda:False,offline=True,formulas=bool(i%2))
            return b[0]["text"]
        before=os.environ.get("DOCDESK_ENRICH_FORMULA")
        with patch.object(engines,"installed_program",return_value=True),patch.object(engines,"convert_once",side_effect=run),ThreadPoolExecutor(3) as pool:
            self.assertEqual(list(pool.map(task,range(3))),["ok"]*3)
        self.assertEqual(os.environ.get("DOCDESK_ENRICH_FORMULA"),before)

    def test_shortened_long_document(self):
        p=settings(sample=[1,20,39,58,77],pages=77,text_hint=4000)
        self.assertLess(analysis_v2.quality(blocks_of("x"*11329),p,[])["score"],100)
        self.assertEqual(analysis_v2.quality(blocks_of("x"*61569),p,[])["score"],100)

    def test_protect_link_math_code(self):
        for text in ["![图](images/Ａ１.png)", "https://example.org/ＡＢ",
                     "10.1234/ＭＳ", "$$Ａ＝Ｂ$$", "~~~\nＡＢ\n~~~"]:
            b=blocks_of(text)
            pdf_cleanup.cleanup(b)
            self.assertEqual(b[0]["text"], text)

    def test_mixed_prose_without_failures(self):
        # Imported code and links must not look like human references.
        for text in ["基于采样的测量\n\n$$x=y\\tag{1}$$\n\n如式（1）所示。", "A [1](local.md) [2](a) [3](b) [4](c)"]:
            self.assertFalse(analysis_v2.quality(blocks_of(text),settings(),[])["issues"])

    def test_three_pdfs_end_to_end(self):
        from reportlab.pdfgen.canvas import Canvas
        from concurrent.futures import ThreadPoolExecutor
        import parse
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths=[]
        for i in range(3):
            path=root/f"论文 {i}.pdf"
            c=Canvas(str(path))
            for k in range(3):
                for line in range(8):
                    c.drawString(25,700-line*30, f"File-{i} Unique-{k}-{line} marker {i*3000+k*300+line}")
                c.showPage()
            c.save()
            paths.append(path)
        def task(path):
            d={"attempts":[],"name":path.name}
            dispatch.parse_document(d,path,dict(engine="native",device="cpu",ocr="auto",offline=True),
                                    root,lambda:False,lambda *args,**kw:None)
            self.assertNotIn("_samples",d["profile"])
            self.assertFalse(d["quality"]["suspect_pages"])
            return parse.render(d)
        with ThreadPoolExecutor(3) as pool:
            for i,text in enumerate(pool.map(task,paths)):
                self.assertIn(f"File-{i}",text)
                self.assertNotIn(f"File-{(i+1)%3}",text)


class PaperSourceTests(unittest.TestCase):
    def test_dash_join_requires_printed_dash(self):
        from pdf_cleanup import cleanup
        from pdf_source import WRAPPED_DASH
        self.assertEqual(WRAPPED_DASH.findall("phase–\nshifted spec-\ntrum"), [("phase", "shifted")])
        b = dict(type="paragraph", text="phaseshifted phase– shifted $phaseshifted$ PhaseShifted")
        cleanup([b], dashes={"phaseshifted":"phase–shifted"})
        self.assertEqual(b["text"], "phase–shifted phase–shifted $phaseshifted$ PhaseShifted")

    def test_private_period_needs_decimal_evidence(self):
        from pdf_cleanup import cleanup
        text = "Fig\ue0101. Diagram\ue010Next （1\ue010School $J\ue010Morle$"
        block = dict(type="paragraph", text=text)
        cleanup([block])
        self.assertEqual(block["text"], text)
        cleanup([block, dict(type="paragraph", text="2\ue0103 4\ue0105")])
        self.assertEqual(block["text"], "Fig. 1. Diagram. Next （1. School $J\ue010Morle$")

    def test_glyph_spacing_and_line_end(self):
        from pdf_source import spacing_spans
        chars = []
        for line, text in enumerate(("ａａａａａ ａａａａ-", "ａａａ-ａａａ")):
            x = 0
            for glyph in text:
                if glyph != " ":
                    chars.append(dict(fontname="Sample", size=10, top=line*14, x0=x, text=glyph))
                x += 3 if glyph == " " else 5
        self.assertEqual(spacing_spans(chars), ["aaaaa aaaaaaa-aaa"])

    def test_spacing_requires_unique_letters_and_preserves_protected_text(self):
        from pdf_cleanup import cleanup
        key = "GrahamSmith"
        index = {key[:5]: {(key, "Graham Smith", 0)}}
        protected = "$GrahamSmith$ https://example.invalid/GrahamSmith"
        block = dict(type="paragraph", text=key + "。" + protected)
        stats = cleanup([block], index)
        self.assertEqual(block["text"], "Graham Smith。" + protected)
        self.assertEqual(block["raw_text"], key + "。" + protected)
        self.assertEqual(stats["layout_spacing"], 1)
        index[key[:5]] = {(key, "Gra ham Smith", 0), (key, "Graham Smith", 0)}
        for evidence in (index, {}, None):
            block = dict(type="paragraph", text=key)
            cleanup([block], evidence)
            self.assertEqual(block["text"], key)
        block = dict(type="paragraph", text="SmithJD")
        cleanup([block], {"Smith": {("SmithJD", "Smith J D", 0), ("SmithJD", "Smith JD", 0)}})
        self.assertEqual(block["text"], "Smith JD")

    def test_cross_page_widths_and_compound_hyphen(self):
        from pdf_source import glyph_widths, spacing_spans
        def sample(line, top=0):
            x = 0
            for glyph in line:
                if glyph != " ":
                    yield dict(fontname="Serif", size=10, top=top, x0=x, text=glyph)
                x += 3 if glyph == " " else 5
        first = list(sample("ｐｅａｋ ａｄｄｒｅｓｓｉｎｇ"))
        other = list(sample("ｓｋｉｌｌ"))
        self.assertEqual(spacing_spans(first, glyph_widths([first, other])), ["peak addressing"])
        wrapped = list(sample("ｗｈｉｔｅ-")) + list(sample("ｌｉｇｈｔ", 14))
        self.assertEqual(spacing_spans(wrapped), ["white-light"])

    def test_compound_numbers_respect_source(self):
        text = r"如式（3-13）和式（3-18）" + "\n" + r"$$a=b\tag{3-16}$$" + "\n" + r"$$x=y\tag{3-18}$$"
        q = analysis_v2.quality(blocks_of(text), settings(equation_pages={
            "3-13":33, "3-16":34, "3-18":35}), [])
        self.assertEqual(q["formula_numbers"], ["3-16", "3-18"])
        self.assertEqual(q["missing_formulas"], ["3-13"])
        self.assertEqual(paper.formula_stats(r"$$x\tag{3.2}$$ $$y\tag{1}$$")["formula_numbers"], [1, "3.2"])

    def test_image_only_formula(self):
        for text in ["(2-8)\n\n![](figure.png)", "![](figure.png)\n(2-8)"]:
            q = analysis_v2.quality(blocks_of(text), settings(), [])
            self.assertEqual(q["image_formulas"], ["2-8"])
            self.assertLess(q["score"], 100)
        self.assertFalse(paper.formula_stats("![x](figure.png)\n图（2-8）")["image_formulas"])

    def test_table_glyphs_and_originals(self):
        html = "<table><tr><td>𝐴 ଷ</td><td>-6.91×10ି<sup>ହ</sup></td></tr></table>"
        blocks = blocks_of(html + "\n\nA ଵ")
        self.assertEqual(pdf_cleanup.cleanup(blocks)["math_cells"], 2)
        self.assertIn("𝐴₃", blocks[0]["text"])
        self.assertIn("-6.91×10⁻⁵", blocks[0]["text"])
        self.assertEqual(blocks[0]["raw_text"], html)
        self.assertEqual(blocks[1]["text"], "A ଵ")
        self.assertGreater(analysis_v2.quality(blocks, settings(), [])["bad_chars"], 0)
        rows = blocks_of("| X | Y |\n| --- | --- |\n| A ଵ | 7×10ିହ |")
        pdf_cleanup.cleanup(rows)
        self.assertEqual(rows[0]["rows"][1], ["A₁", "7×10⁻⁵"])
        self.assertEqual(rows[0]["raw_rows"][1][0], "A ଵ")

    def test_annotations_only_on_copy(self):
        from reportlab.pdfgen.canvas import Canvas
        from pdf_source import engine_input
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
        from contextlib import closing
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = home / "paper.pdf"
        pdf = Canvas(str(path))
        pdf.drawString(20, 600, "Body text")
        pdf.textAnnotation("Editor note", Rect=(10,10,50,50))
        pdf.linkURL("https://example.org", (100,100,200,200))
        pdf.save()
        original = path.read_bytes()
        with engine_input(path, home, lambda:False) as (target, evidence):
            self.assertNotEqual(path, target)
            self.assertEqual(evidence["annotations_filtered"], 1)
            with closing(pdfium.PdfDocument(str(target))) as parsed, closing(parsed[0]) as page:
                self.assertEqual(raw.FPDFPage_GetAnnotCount(page), 1)
        self.assertFalse(target.exists())
        self.assertEqual(path.read_bytes(), original)
        with self.assertRaises(InterruptedError):
            with engine_input(path, home, lambda:True):
                self.fail("cancel ignored")

    def test_citations_with_source_and_ambiguity(self):
        from pdf_source import index_citations, repair_citations
        evidence = {"cites":{}, "entries":{}}
        index_citations("高精度测量技术[1-\n4]。Kiyono 等[6]在文中。", evidence)
        b = blocks_of("高精度测量技术［14］。Kiyono 等［6在文中。")
        self.assertEqual(repair_citations(b,evidence)["fixed_citations"],2)
        self.assertEqual(b[0]["text"],"高精度测量技术[1-4]。Kiyono 等[6]在文中。")
        index_citations("高精度测量技术[14]",evidence)
        b = blocks_of("高精度测量技术[14]")
        self.assertFalse(repair_citations(b,evidence))
        self.assertEqual(b[0]["text"],"高精度测量技术[14]")

    def test_reference_boundary(self):
        from pdf_source import index_citations, repair_citations
        evidence = {"cites":{}, "entries":{}}
        index_citations("[1] Journal of Optics, 2020, 1: 4-8.\n[2] Smith J. Data.",evidence)
        b = blocks_of("## References\n\n[1] Journal of Optics [2] Smith J. Data.")
        stats = repair_citations(b,evidence)
        self.assertEqual(stats, {"split_references":1, "reference_tails":1})
        self.assertIn("2020, 1: 4-8.\n\n[2]",b[-1]["text"])
        self.assertFalse(repair_citations(b,evidence))
        self.assertEqual(paper.reference_stats("References\n[1] A\n[3] C\n[4] D")["reference_gaps"],[2])

    def test_dictionary_and_embedded_images(self):
        text = "Whitelightinterferometryisaspecialtechnique microelectromechanical"
        b = blocks_of(text)
        pdf_cleanup.cleanup(b)
        self.assertEqual(b[0]["text"], "White light interferometry is a special technique microelectromechanical")
        self.assertEqual(b[0]["raw_text"], text)
        data = "![caption](data:image/webp;base64,SGVsbG8=)"
        self.assertEqual(paper.reading_text(data+" ![](plot.png)"), "caption ![](plot.png)")
        self.assertEqual(pdf_cleanup.split_run("twowavelength"), "two wavelength")

    def test_repeated_reference_needs_unambiguous_evidence(self):
        from pdf_source import index_citations, repair_citations
        evidence = {"cites": {}, "entries": {}}
        fragment = "式(2-4)所描述模型以下简称模型"
        repeated = "正文。中" + fragment + "由" + fragment + " I。"
        b = blocks_of(repeated)
        self.assertFalse(repair_citations(b,evidence))
        index_citations("由" + fragment + " I。", evidence)
        self.assertEqual(repair_citations(b,evidence)["duplicate_mentions"], 1)
        self.assertEqual(b[0]["text"],"正文。由" + fragment + " I。")
        self.assertEqual(b[0]["raw_text"],repeated)
        index_citations("中" + fragment,evidence)
        self.assertFalse(repair_citations(blocks_of(repeated), evidence))

    def test_batch_keeps_images_out_of_search_and_counts(self):
        from reportlab.pdfgen.canvas import Canvas
        import parse
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "image.pdf"
        c = Canvas(str(path))
        c.drawString(35, 700, "Test")
        c.save()
        payload = "![](data:image/png;base64,SGVsbG8=)"
        def fake(engine, source, blocks, *args, **kwargs):
            readers.markdown("Test\n\n" + payload + "\n\nEnd", blocks)
        with patch("dispatch.enhanced", side_effect=fake):
            summary = parse.run([path],folder,engine="markitdown",reuse=False,notify=lambda **kw:None)
        item = summary["files"][0]
        out = Path(summary["output"])
        self.assertEqual(item["embedded_images"],1)
        self.assertEqual(item["chars"],len("Test\n\n\n\nEnd"))
        self.assertIn(payload,(out/item["markdown"]).read_text("utf8"))
        self.assertNotIn("base64,",(out/"浏览结果.html").read_text("utf8"))
        self.assertNotIn("_citations", item["profile"])
