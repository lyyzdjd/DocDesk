import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
import parse
import analysis_v2 as v2
import resources
from readers import put
from test_pipeline import fixtures


class V2(unittest.TestCase):
    GATE_WORKER = r'''
import json, sys, time
from pathlib import Path
cfg = json.loads(sys.argv[1])
root = Path(cfg["root"])
sys.path.insert(0, cfg["app"])
import resources
resources.APP = root / "app"
resources.available_ram = lambda: cfg["ram"]
resources.free_vram = lambda: cfg["free"]
resources.cuda_pool_available = lambda: cfg["cuda"]
slots, group, gpu_slots = resources.batch_plan(cfg["workers"], cfg["device"])
options = {"device": cfg["device"], "engine_slots": slots,
           "engine_group": group, "gpu_slots": gpu_slots}
gates = resources.engine_gates(cfg["engine"], options)
(root / (cfg["name"] + ".started")).write_text("1", encoding="ascii")
if cfg.get("slot"):
    gate_context = resources.engine_slot(cfg["engine"], lambda: False,
                                           workers=cfg["workers"], device=cfg["device"])
else:
    gate_context = resources.model_slots(lambda: False, gates)
with gate_context:
    info = {"gates": gates, "slots": slots, "group": group, "gpu_slots": gpu_slots}
    (root / (cfg["name"] + ".entered")).write_text(json.dumps(info), encoding="utf8")
    deadline = time.time() + 15
    while not (root / (cfg["name"] + ".release")).exists() and time.time() < deadline:
        time.sleep(0.02)
'''

    def worker_env(self):
        env = {k: v for k, v in os.environ.items() if k != "DOCDESK_HEAVY_WORKERS"}
        env["PYTHONUTF8"] = "1"
        return env

    def spawn_gate_worker(self, root, name, **cfg):
        root.mkdir(parents=True, exist_ok=True)
        payload = dict(cfg, root=str(root), name=name,
                       app=str(Path(__file__).resolve().parents[1] / "app"))
        proc = subprocess.Popen([sys.executable, "-c", self.GATE_WORKER, json.dumps(payload)],
                                env=self.worker_env())
        self.addCleanup(self.finish_gate_worker, proc, root, name)
        return proc

    def finish_gate_worker(self, proc, root, name):
        (root / (name + ".release")).write_text("1", encoding="ascii")
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

    def wait_gate_file(self, path, timeout=8):
        deadline = time.monotonic() + timeout
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists(), f"等待超时：{path.name}")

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

    def test_engine_slots_are_memory_aware(self):
        env={k:v for k,v in os.environ.items() if k!="DOCDESK_HEAVY_WORKERS"}
        with patch.dict(os.environ,env,clear=True), \
             patch("resources.cuda_pool_available",return_value=False), \
             patch("resources.available_ram",return_value=8000), \
             patch("resources.free_vram",return_value=7000):
            # 8 GiB RAM: Docling and MinerU pools jointly fit the same budget.
            self.assertEqual(resources.engine_slots(3,"auto"),{"docling":2,"mineru":1})
            self.assertEqual(resources.engine_slots(2,"cpu"),{"docling":1,"mineru":1})
        with patch.dict(os.environ,env,clear=True), \
             patch("resources.cuda_pool_available",return_value=False), \
             patch("resources.available_ram",return_value=8000), \
             patch("resources.free_vram",return_value=16000):
            self.assertEqual(resources.engine_slots(4,"auto"),{"docling":2,"mineru":1})
        with patch.dict(os.environ,dict(env,DOCDESK_HEAVY_WORKERS="2"),clear=True), \
             patch("resources.cuda_pool_available",return_value=False), \
             patch("resources.available_ram",return_value=8000), \
             patch("resources.free_vram",return_value=7000):
            self.assertEqual(resources.engine_slots(4,"auto"),{"docling":2,"mineru":1})

    def test_engine_slots_fit_one_ram_budget(self):
        env={k:v for k,v in os.environ.items() if k!="DOCDESK_HEAVY_WORKERS"}
        cases=[
            (8, 6150, 16000, "auto", 0),
            (8, 4096, 0, "cpu", 0),
            (4, 8000, 7000, "auto", 0),
            (8, 16000, 16000, "auto", 0),
            (8, 32000, 16000, "auto", 0),
            (8, 32000, 16000, "cpu", 0),
            (3, 6150, 7000, "cpu", 0),
            (1, 8000, 7000, "auto", 0),
            (8, 4096, 0, "cpu", 8),
            (2, None, 7000, "auto", 0),
            (2, None, 0, "cpu", 0),
            (4, 3000, 0, "cpu", 0),
            (4, 3500, 7000, "auto", 0),
            (4, 4699, 0, "cpu", 0),
            (4, 4700, 0, "cpu", 0),
        ]
        for workers,ram,free,device,override in cases:
            with self.subTest(workers=workers,ram=ram,free=free,device=device,override=override), \
                 patch.dict(os.environ,dict(env,DOCDESK_HEAVY_WORKERS=str(override)) if override else env,clear=True), \
                 patch("resources.cuda_pool_available",return_value=False), \
                 patch("resources.available_ram",return_value=ram), \
                 patch("resources.free_vram",return_value=free):
                slots,group,gpu_slots=resources.batch_plan(workers,device)
                self.assertGreaterEqual(slots["docling"],1)
                self.assertGreaterEqual(slots["mineru"],1)
                budget=resources._ram_budget(ram)
                if group=="heavy":
                    self.assertEqual(slots,{"docling":1,"mineru":1})
                    self.assertLessEqual(1,workers)
                    if budget>=resources.RAM_MIN_SINGLE_MIB:
                        self.assertLessEqual(resources.RAM_MIN_SINGLE_MIB,budget)
                elif group=="cuda":
                    self.assertGreater(gpu_slots,0)
                else:
                    self.assertGreaterEqual(workers,2)
                    self.assertGreaterEqual(budget,resources.RAM_MIN_JOINT_MIB)
                    self.assertLessEqual(slots["docling"]+slots["mineru"],workers)
                    used=slots["docling"]*resources.RAM_DOCLING_MIB+slots["mineru"]*resources.RAM_MINERU_MIB
                    self.assertLessEqual(used,budget)

    def test_ram_budget_reserves_memory_without_floor_above_available(self):
        for ram in (None,512,1024,2048,3000,3500,4699,4700,8000):
            with self.subTest(ram=ram):
                budget=resources._ram_budget(ram)
                if ram is None:
                    self.assertEqual(budget,resources.RAM_FALLBACK_MIB)
                else:
                    self.assertEqual(budget,max(0,ram-resources.RAM_RESERVE_MIB))
                    self.assertLessEqual(budget,ram)
                    self.assertGreaterEqual(budget,0)

    def test_low_memory_and_single_worker_share_one_heavy_pool(self):
        env={k:v for k,v in os.environ.items() if k!="DOCDESK_HEAVY_WORKERS"}
        cases=[
            (4,4096,0,"cpu",0),
            (4,4699,0,"cpu",0),
            (4,3000,0,"cpu",0),
            (1,8000,7000,"auto",0),
            (1,8000,16000,"auto",0),
        ]
        for workers,ram,free,device,override in cases:
            for cuda in (False,True):
                with self.subTest(workers=workers,ram=ram,free=free,device=device,override=override,cuda=cuda), \
                     patch.dict(os.environ,dict(env,DOCDESK_HEAVY_WORKERS=str(override)) if override else env,clear=True), \
                     patch("resources.cuda_pool_available",return_value=cuda), \
                     patch("resources.available_ram",return_value=ram), \
                     patch("resources.free_vram",return_value=free):
                    slots,group=resources.engine_plan(workers,device)
                    self.assertEqual(slots,{"docling":1,"mineru":1})
                    self.assertEqual(group,"heavy")
                    options=dict(device=device,engine_slots=slots,engine_group=group)
                    self.assertEqual(resources.engine_pool("docling",options),("heavy",1))
                    self.assertEqual(resources.engine_pool("mineru",options),("heavy",1))
                    self.assertLessEqual(resources.RAM_MIN_SINGLE_MIB,resources._ram_budget(ram))

    def test_heavy_pool_runs_one_engine_at_a_time(self):
        env={k:v for k,v in os.environ.items() if k!="DOCDESK_HEAVY_WORKERS"}
        with patch.dict(os.environ,env,clear=True), \
             patch("resources.cuda_pool_available",return_value=False), \
             patch("resources.available_ram",return_value=8000), \
             patch("resources.free_vram",return_value=7000):
            slots,group=resources.engine_plan(1,"auto")
            self.assertEqual(group,"heavy")
            options=dict(device="auto",engine_slots=slots,engine_group=group)
            first_pool,first_slots=resources.engine_pool("docling",options)
            second_pool,second_slots=resources.engine_pool("mineru",options)
        self.assertEqual((first_pool,first_slots,second_pool,second_slots),("heavy",1,"heavy",1))
        held,release,other,cancel=threading.Event(),threading.Event(),threading.Event(),threading.Event()
        def first():
            with resources.model_slot(lambda:False,slots=first_slots,group=first_pool):
                held.set()
                release.wait(5)
        def second():
            try:
                with resources.model_slot(cancel.is_set,slots=second_slots,group=second_pool):
                    other.set()
            except InterruptedError:
                pass
        one,two=threading.Thread(target=first),threading.Thread(target=second)
        one.start()
        try:
            self.assertTrue(held.wait(2))
            two.start()
            self.assertFalse(other.wait(0.3),"单槽位重型池不应同时放行第二个引擎")
            release.set()
            self.assertTrue(other.wait(2),"释放重型槽位后第二个引擎应继续")
        finally:
            release.set()
            cancel.set()
            one.join(5)
            two.join(5)
            if two.is_alive():
                self.fail("模型池线程未退出")

    def test_engine_plan_invariants_across_ranges(self):
        env={k:v for k,v in os.environ.items() if k!="DOCDESK_HEAVY_WORKERS"}
        for workers in (1,2,4,8):
            for ram in (None,1024,2048,3000,3500,3899,3900,4096,4699,4700,6150,8000,16000):
                for free in (0,16000):
                    for device in ("auto","cpu"):
                        for cuda in (False,True):
                            with self.subTest(workers=workers,ram=ram,free=free,device=device,cuda=cuda), \
                                 patch.dict(os.environ,env,clear=True), \
                                 patch("resources.cuda_pool_available",return_value=cuda), \
                                 patch("resources.available_ram",return_value=ram), \
                                 patch("resources.free_vram",return_value=free):
                                slots,group,gpu_slots=resources.batch_plan(workers,device)
                                budget=resources._ram_budget(ram)
                                if ram is not None:
                                    self.assertLessEqual(budget,ram)
                                options=dict(device=device,engine_slots=slots,engine_group=group,
                                             gpu_slots=gpu_slots)
                                self.assertGreaterEqual(slots["docling"],1)
                                self.assertGreaterEqual(slots["mineru"],1)
                                if group=="heavy":
                                    self.assertEqual(slots,{"docling":1,"mineru":1})
                                    self.assertLessEqual(1,workers)
                                    if budget>=resources.RAM_MIN_SINGLE_MIB:
                                        self.assertLessEqual(resources.RAM_MIN_SINGLE_MIB,budget)
                                elif group=="cuda":
                                    self.assertGreater(gpu_slots,0)
                                else:
                                    self.assertGreaterEqual(workers,2)
                                    self.assertGreaterEqual(budget,resources.RAM_MIN_JOINT_MIB)
                                    self.assertLessEqual(slots["docling"]+slots["mineru"],workers)
                                    used=slots["docling"]*resources.RAM_DOCLING_MIB+slots["mineru"]*resources.RAM_MINERU_MIB
                                    self.assertLessEqual(used,budget)
                                for name in ("docling","mineru"):
                                    gates=resources.engine_gates(name,options)
                                    names=[gate[0] for gate in gates]
                                    self.assertEqual(len(names),len(set(names)))
                                    if group=="heavy":
                                        self.assertIn(("heavy",1),gates)
                                        if device=="auto" and gpu_slots>0 and (name=="mineru" or cuda):
                                            self.assertIn(("cuda",gpu_slots),gates)
                                        else:
                                            self.assertNotIn("cuda",names)
                                    elif group=="cuda":
                                        self.assertEqual(gates,(("cuda",gpu_slots),))
                                    else:
                                        self.assertIn((name,slots[name]),gates)
                                        self.assertNotIn("heavy",names)
                                        if device=="auto" and gpu_slots>0 and name=="mineru":
                                            self.assertIn(("cuda",gpu_slots),gates)
                                        else:
                                            self.assertNotIn("cuda",names)

    def test_shared_cuda_pool_uses_combined_limit(self):
        env={k:v for k,v in os.environ.items() if k!="DOCDESK_HEAVY_WORKERS"}
        with patch.dict(os.environ,env,clear=True), \
             patch("resources.cuda_pool_available",return_value=True), \
             patch("resources.available_ram",return_value=8000), \
             patch("resources.free_vram",return_value=16000):
            slots,group=resources.engine_plan(4,"auto")
            self.assertEqual(slots,{"docling":3,"mineru":3})
            self.assertEqual(group,"cuda")
            options=dict(device="auto",engine_slots=slots,engine_group=group)
            for name in ("docling","mineru"):
                self.assertEqual(resources.engine_pool(name,options),("cuda",3))

    def test_cuda_reservations_are_shared_only_in_auto_mode(self):
        options = dict(device="auto", engine_slots={"mineru":1, "docling":3})
        with patch("resources.Path.is_file", return_value=True):
            for name in ("docling", "mineru"):
                self.assertEqual(resources.engine_pool(name, options), ("cuda", 1))
            self.assertEqual(resources.engine_pool("docling", dict(options, device="cpu")), ("docling", 3))
        with patch("resources.Path.is_file", return_value=False):
            self.assertEqual(resources.engine_pool("docling", options), ("docling", 3))

    def test_engine_pools_overlap(self):
        held,release,other,cancel=threading.Event(),threading.Event(),threading.Event(),threading.Event()
        def first():
            with resources.model_slot(lambda:False,slots=1,group="docling"):
                held.set()
                release.wait(5)
        def second():
            try:
                with resources.model_slot(cancel.is_set,slots=1,group="mineru"):
                    other.set()
            except InterruptedError:
                pass
        one,two=threading.Thread(target=first),threading.Thread(target=second)
        one.start()
        try:
            self.assertTrue(held.wait(2))
            two.start()
            self.assertTrue(other.wait(2),"另一个引擎的模型池被阻塞")
        finally:
            release.set()
            cancel.set()
            one.join(5)
            two.join(5)
            if two.is_alive():
                self.fail("模型池线程未退出")

    def test_cross_process_gpu_gates_serialize_mixed_batches(self):
        scenarios = [
            ("a3", dict(workers=3, ram=8000, free=7000, device="auto", cuda=True, engine="docling"),
             "b1", dict(workers=1, ram=8000, free=7000, device="auto", cuda=True, engine="mineru")),
            ("c1", dict(workers=1, ram=8000, free=7000, device="auto", cuda=True, engine="docling"),
             "d3", dict(workers=3, ram=8000, free=7000, device="auto", cuda=True, engine="mineru")),
            ("e2", dict(workers=2, ram=8000, free=7000, device="auto", cuda=True, engine="docling"),
             "f2", dict(workers=2, ram=8000, free=7000, device="auto", cuda=True, engine="mineru")),
            ("g4", dict(workers=4, ram=4096, free=7000, device="auto", cuda=True, engine="docling"),
             "h3", dict(workers=3, ram=8000, free=7000, device="auto", cuda=True, engine="mineru")),
            ("i4", dict(workers=4, ram=4096, free=7000, device="auto", cuda=True, engine="docling"),
             "j1", dict(workers=1, ram=4096, free=7000, device="auto", cuda=True, engine="mineru")),
        ]
        for index, (a_name, a_cfg, b_name, b_cfg) in enumerate(scenarios):
            with self.subTest(holder=a_cfg, waiter=b_cfg):
                root = self.base / f"gpu{index}"
                first = self.spawn_gate_worker(root, a_name, **a_cfg)
                self.wait_gate_file(root / (a_name + ".entered"))
                holder = json.loads((root / (a_name + ".entered")).read_text(encoding="utf8"))
                self.assertIn("cuda", [gate[0] for gate in holder["gates"]])
                second = self.spawn_gate_worker(root, b_name, **b_cfg)
                self.wait_gate_file(root / (b_name + ".started"))
                self.assertFalse((root / (b_name + ".entered")).exists(),
                                 "持有共享 GPU 槽位时，另一进程的重型批次不应进入")
                time.sleep(0.45)
                self.assertFalse((root / (b_name + ".entered")).exists(),
                                 "共享 GPU 锁未跨进程、跨批次生效")
                (root / (a_name + ".release")).write_text("1", encoding="ascii")
                first.wait(timeout=8)
                self.wait_gate_file(root / (b_name + ".entered"))
                waiter = json.loads((root / (b_name + ".entered")).read_text(encoding="utf8"))
                self.assertIn("cuda", [gate[0] for gate in waiter["gates"]])
                (root / (b_name + ".release")).write_text("1", encoding="ascii")
                second.wait(timeout=8)

    def test_cross_process_mineru_auto_uses_cuda_lock_without_docling_dll(self):
        """MinerU can use CUDA even when Docling's torch_cuda.dll is absent."""
        scenarios = [
            ("m3", dict(workers=3, ram=8000, free=7000, device="auto", cuda=False, engine="mineru"),
             "m1", dict(workers=1, ram=8000, free=7000, device="auto", cuda=False, engine="mineru")),
            ("low4", dict(workers=4, ram=4096, free=7000, device="auto", cuda=False, engine="mineru"),
             "low1", dict(workers=1, ram=4096, free=7000, device="auto", cuda=False, engine="mineru")),
            ("m2", dict(workers=2, ram=6150, free=7000, device="auto", cuda=False, engine="mineru"),
             "m2w", dict(workers=2, ram=6150, free=7000, device="auto", cuda=False, engine="mineru")),
        ]
        for index, (a_name, a_cfg, b_name, b_cfg) in enumerate(scenarios):
            with self.subTest(holder=a_cfg, waiter=b_cfg):
                root = self.base / f"mineru_gpu{index}"
                first = self.spawn_gate_worker(root, a_name, **a_cfg)
                self.wait_gate_file(root / (a_name + ".entered"))
                holder = json.loads((root / (a_name + ".entered")).read_text(encoding="utf8"))
                self.assertIn("cuda", [gate[0] for gate in holder["gates"]])
                if "low" in a_name:
                    self.assertIn("heavy", [gate[0] for gate in holder["gates"]])
                second = self.spawn_gate_worker(root, b_name, **b_cfg)
                self.wait_gate_file(root / (b_name + ".started"))
                time.sleep(0.45)
                self.assertFalse((root / (b_name + ".entered")).exists(),
                                 "MinerU 自动模式必须与其它批次共享显存锁，不依赖 Docling CUDA DLL")
                (root / (a_name + ".release")).write_text("1", encoding="ascii")
                first.wait(timeout=8)
                self.wait_gate_file(root / (b_name + ".entered"))
                waiter = json.loads((root / (b_name + ".entered")).read_text(encoding="utf8"))
                self.assertIn("cuda", [gate[0] for gate in waiter["gates"]])
                (root / (b_name + ".release")).write_text("1", encoding="ascii")
                second.wait(timeout=8)

    def test_cross_process_sample_and_health_gates_respect_mineru_cuda(self):
        root = self.base / "mineru_gpu_sample"
        holder = self.spawn_gate_worker(root, "batch", workers=3, ram=8000, free=7000,
                                        device="auto", cuda=False, engine="mineru")
        self.wait_gate_file(root / "batch.entered")
        sample = self.spawn_gate_worker(root, "sample", workers=1, ram=8000, free=7000,
                                        device="auto", cuda=False, engine="mineru", slot=True)
        self.wait_gate_file(root / "sample.started")
        time.sleep(0.45)
        self.assertFalse((root / "sample.entered").exists(),
                         "健康检查/样例解析不能绕过 MinerU 的显存锁")
        (root / "batch.release").write_text("1", encoding="ascii")
        holder.wait(timeout=8)
        self.wait_gate_file(root / "sample.entered")
        info = json.loads((root / "sample.entered").read_text(encoding="utf8"))
        self.assertIn(("cuda", 1), [tuple(gate) for gate in info["gates"]])
        (root / "sample.release").write_text("1", encoding="ascii")
        sample.wait(timeout=8)

    def test_cpu_only_docling_auto_does_not_take_gpu_gate(self):
        root = self.base / "cpu_docling_auto"
        holder = self.spawn_gate_worker(root, "gpu", workers=3, ram=8000, free=7000,
                                        device="auto", cuda=False, engine="mineru")
        self.wait_gate_file(root / "gpu.entered")
        cpu = self.spawn_gate_worker(root, "cpu", workers=3, ram=8000, free=7000,
                                     device="auto", cuda=False, engine="docling")
        self.wait_gate_file(root / "cpu.entered", timeout=5)
        info = json.loads((root / "cpu.entered").read_text(encoding="utf8"))
        self.assertNotIn("cuda", [gate[0] for gate in info["gates"]])
        self.assertNotIn("heavy", [gate[0] for gate in info["gates"]])
        (root / "gpu.release").write_text("1", encoding="ascii")
        holder.wait(timeout=8)
        (root / "cpu.release").write_text("1", encoding="ascii")
        cpu.wait(timeout=8)

    def test_low_vram_cpu_policy_with_cuda_dll_keeps_cpu_pools(self):
        env = {k: v for k, v in os.environ.items() if k != "DOCDESK_HEAVY_WORKERS"}
        with patch.dict(os.environ, env, clear=True), \
             patch("resources.cuda_pool_available", return_value=True), \
             patch("resources.available_ram", return_value=16000), \
             patch("resources.free_vram", return_value=1000):
            slots, group, gpu_slots = resources.batch_plan(4, "auto")
            self.assertIsNone(group)
            self.assertEqual(gpu_slots, 0)
            options = {"device": "auto", "engine_slots": slots,
                       "engine_group": group, "gpu_slots": gpu_slots}
            for engine in ("docling", "mineru"):
                gates = resources.engine_gates(engine, options)
                self.assertEqual(gates, ((engine, slots[engine]),))
            # An explicitly CPU-selected batch does not resurrect a GPU gate
            # even if an older caller still carries engine_group="cuda".
            legacy = dict(options, engine_group="cuda")
            self.assertEqual(resources.engine_gates("mineru", legacy),
                             (("mineru", slots["mineru"]),))

    def test_cross_process_cuda_capacity_is_shared_across_batch_shapes(self):
        root = self.base / "cap3"
        holders = [
            ("cap_a", dict(workers=3, ram=8000, free=16000, device="auto", cuda=True, engine="docling")),
            ("cap_b", dict(workers=1, ram=8000, free=16000, device="auto", cuda=True, engine="mineru")),
            ("cap_c", dict(workers=2, ram=8000, free=16000, device="auto", cuda=True, engine="mineru")),
        ]
        processes = []
        for name, cfg in holders:
            processes.append(self.spawn_gate_worker(root, name, **cfg))
        for name, _ in holders:
            self.wait_gate_file(root / (name + ".entered"))
            info = json.loads((root / (name + ".entered")).read_text(encoding="utf8"))
            self.assertIn(["cuda", 3], [list(gate) for gate in info["gates"]])
        waiter = self.spawn_gate_worker(root, "cap_wait", workers=3, ram=8000, free=16000, device="auto", cuda=True, engine="mineru")
        self.wait_gate_file(root / "cap_wait.started")
        time.sleep(0.45)
        self.assertFalse((root / "cap_wait.entered").exists(), "3 个显存槽位已占满时不应放行第 4 个批次")
        (root / "cap_a.release").write_text("1", encoding="ascii")
        processes[0].wait(timeout=8)
        self.wait_gate_file(root / "cap_wait.entered")
        (root / "cap_wait.release").write_text("1", encoding="ascii")
        waiter.wait(timeout=8)
        for name, _ in holders[1:]:
            (root / (name + ".release")).write_text("1", encoding="ascii")
            processes[[n for n, _ in holders].index(name)].wait(timeout=8)

    def test_cross_process_cpu_batches_keep_parallelism_and_low_memory_protection(self):
        root = self.base / "cpu_parallel"
        first = self.spawn_gate_worker(root, "p1", workers=4, ram=16000, free=0, device="cpu",
                                       cuda=False, engine="docling")
        self.wait_gate_file(root / "p1.entered")
        first_info = json.loads((root / "p1.entered").read_text(encoding="utf8"))
        self.assertNotIn("heavy", [gate[0] for gate in first_info["gates"]])
        second = self.spawn_gate_worker(root, "p2", workers=4, ram=16000, free=0, device="cpu",
                                        cuda=False, engine="mineru")
        self.wait_gate_file(root / "p2.entered", timeout=5)
        self.assertTrue((root / "p1.entered").exists())
        (root / "p1.release").write_text("1", encoding="ascii")
        first.wait(timeout=8)
        (root / "p2.release").write_text("1", encoding="ascii")
        second.wait(timeout=8)

        low = self.base / "cpu_low"
        holder = self.spawn_gate_worker(low, "l1", workers=4, ram=4096, free=0, device="cpu",
                                        cuda=False, engine="docling")
        self.wait_gate_file(low / "l1.entered")
        low_info = json.loads((low / "l1.entered").read_text(encoding="utf8"))
        self.assertEqual(low_info["group"], "heavy")
        waiter = self.spawn_gate_worker(low, "l2", workers=1, ram=4096, free=0, device="cpu",
                                        cuda=False, engine="mineru")
        self.wait_gate_file(low / "l2.started")
        time.sleep(0.45)
        self.assertFalse((low / "l2.entered").exists(), "低内存 CPU 批次不应同时运行两个重型引擎")
        (low / "l1.release").write_text("1", encoding="ascii")
        holder.wait(timeout=8)
        self.wait_gate_file(low / "l2.entered")
        (low / "l2.release").write_text("1", encoding="ascii")
        waiter.wait(timeout=8)

    def test_batch_local_engine_cap_does_not_bypass_physical_gpu_gate(self):
        files = []
        for index in range(4):
            path = self.base / f"batch{index}.txt"
            path.write_text(f"批内并发测试 {index}", encoding="utf8")
            files.append(path)
        state = {"active": 0, "peak": 0}
        lock = threading.Lock()

        def fake(engine, source, blocks, out, stopped, **kw):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.15)
            put(blocks, "paragraph", "批内并发上限验证文本内容。" * 4)
            with lock:
                state["active"] -= 1

        env = {k: v for k, v in os.environ.items() if k != "DOCDESK_HEAVY_WORKERS"}
        with patch.dict(os.environ, env, clear=True), patch("resources.available_ram", return_value=5200), patch("resources.free_vram", return_value=16000), patch("resources.cuda_pool_available", return_value=True), patch("dispatch.route", return_value=["docling"]), patch("dispatch.enhanced", side_effect=fake):
            result = self.job(*files, workers=3)
        self.assertEqual(state["peak"], 2, "当前批次应遵守 docling=2 的本地并发上限")
        self.assertEqual(result["counts"]["ok"], 4)
        self.assertNotIn("_local_limits", result["options"])
        self.assertEqual(result["options"]["engine_group"], "cuda")
        self.assertEqual(result["options"]["gpu_slots"], 3)

    def test_low_vram_auto_does_not_upgrade_to_gpu_without_cuda_gate(self):
        import dispatch
        import readers
        from test_paper_fix import settings

        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(resources, "available_ram", return_value=8000), \
                patch.object(resources, "free_vram", side_effect=[1000, 7000]) as free, \
                patch.object(resources, "cuda_pool_available", return_value=True):
            slots, group, gpu_slots = resources.batch_plan(3, "auto")
            self.assertEqual(gpu_slots, 0)
            seen = []

            def fake(engine, source, blocks, *args, **kwargs):
                seen.append(kwargs["device"])
                readers.put(blocks, "paragraph", "低显存自动模式保持 CPU 的解析结果。")

            options = {"engine": "auto", "device": "auto", "ocr": "auto", "offline": True,
                       "engine_slots": slots, "engine_group": group, "gpu_slots": gpu_slots}
            with patch("dispatch.route", return_value=["mineru"]), \
                    patch("dispatch.profile", return_value=settings()), \
                    patch("dispatch.enhanced", side_effect=fake):
                doc = {"attempts": []}
                dispatch.parse_document(doc, out / "low.txt", options, out,
                                        lambda: False, lambda **kw: None)
            self.assertEqual(seen, ["cpu"])
            self.assertEqual(doc["resource"]["mode"], "cpu")
            self.assertEqual(free.call_count, 1,
                             "未拿到 cuda 槽位的任务不得再次探测显存后切回 GPU")

    def test_low_vram_auto_stays_cpu_when_probe_fails(self):
        import dispatch
        import readers
        from test_paper_fix import settings

        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(resources, "available_ram", return_value=8000), \
                patch.object(resources, "free_vram",
                             side_effect=[1000, RuntimeError("probe failed")]) as free, \
                patch.object(resources, "cuda_pool_available", return_value=True):
            slots, group, gpu_slots = resources.batch_plan(3, "auto")
            seen = []

            def fake(engine, source, blocks, *args, **kwargs):
                seen.append(kwargs["device"])
                readers.put(blocks, "paragraph", "显存探测异常时仍保持 CPU 的解析结果。")

            options = {"engine": "auto", "device": "auto", "ocr": "auto", "offline": True,
                       "engine_slots": slots, "engine_group": group, "gpu_slots": gpu_slots}
            with patch("dispatch.route", return_value=["mineru"]), \
                    patch("dispatch.profile", return_value=settings()), \
                    patch("dispatch.enhanced", side_effect=fake):
                doc = {"attempts": []}
                dispatch.parse_document(doc, out / "low-fail.txt", options, out,
                                        lambda: False, lambda **kw: None)
            self.assertEqual(seen, ["cpu"])
            self.assertEqual(doc["resource"]["mode"], "cpu")
            self.assertEqual(free.call_count, 1)

    def test_missing_structure(self):
        p=v2.profile(self.a,lambda:False)
        p.update(pages=3,tables=2,headings=4,text_hint=800)
        blocks=[]
        put(blocks,"paragraph","短文本",page=1)
        q=v2.quality(blocks,p,[])
        self.assertEqual(q["blank_pages"],2)
        self.assertGreaterEqual(len(q["issues"]),4)

    def test_coverage_compares_output_with_estimated_full_length(self):
        p=dict(pages=77,sample=[1,20,39,58,77],text_hint=2991,kind="layout",
               tables=0,headings=0,math=0,scans=0,columns=0,figures=0)
        fragment=[]
        put(fragment,"paragraph","a"*11329)
        q=v2.quality(fragment,p,[])
        self.assertAlmostEqual(q["sample_coverage"],0.246,places=3)
        self.assertIn("提取量明显少于抽样估算的全文文字量",q["issues"])
        self.assertLess(q["score"],100)
        complete=[]
        put(complete,"paragraph","a"*46100)
        q=v2.quality(complete,p,[])
        self.assertEqual(q["sample_coverage"],1)
        self.assertNotIn("提取量明显少于抽样估算的全文文字量",q["issues"])

    def test_docling_partial_conversion_is_reported(self):
        fake=self.base/"fake_docling"
        (fake/"docling/datamodel").mkdir(parents=True)
        (fake/"docling/__init__.py").write_text("",encoding="utf8")
        (fake/"docling/datamodel/__init__.py").write_text("",encoding="utf8")
        (fake/"docling/datamodel/base_models.py").write_text(
            "from enum import Enum\n"
            "class ConversionStatus(Enum):\n"
            "    SUCCESS='success'\n"
            "    PARTIAL_SUCCESS='partial_success'\n",encoding="utf8")
        (fake/"docling/document_converter.py").write_text(
            "import os\n"
            "from docling.datamodel.base_models import ConversionStatus\n"
            "class Doc:\n"
            "    def export_to_markdown(self): return os.environ.get('FAKE_TEXT','')\n"
            "class Result:\n"
            "    def __init__(self):\n"
            "        self.status=ConversionStatus(os.environ['FAKE_STATUS'])\n"
            "        self.errors=[]\n"
            "        if os.environ.get('FAKE_ERROR'):\n"
            "            e=RuntimeError(os.environ['FAKE_ERROR']); e.page_no=12; self.errors=[e]\n"
            "        self.document=Doc()\n"
            "class DocumentConverter:\n"
            "    def convert(self,path,raises_on_error=False): return Result()\n",encoding="utf8")
        pdf=self.base/"doc.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        out=self.base/"out.md"
        script=Path(parse.__file__).with_name("convert.py")
        env=dict(os.environ,PYTHONPATH=str(fake),PYTHONUTF8="1",FAKE_STATUS="partial_success",
                 FAKE_ERROR="ocr failed on page")
        bad=subprocess.run([sys.executable,"-B",str(script),"docling",str(pdf),str(out)],
                           env=env,capture_output=True)
        self.assertNotEqual(bad.returncode,0)
        self.assertFalse(out.exists())
        self.assertIn("转换不完整",bad.stderr.decode("utf8","replace"))
        self.assertIn("ocr failed on page",bad.stderr.decode("utf8","replace"))
        env.update(FAKE_STATUS="success",FAKE_TEXT="# 标题\n正文")
        env.pop("FAKE_ERROR")
        good=subprocess.run([sys.executable,"-B",str(script),"docling",str(pdf),str(out)],
                            env=env,capture_output=True)
        self.assertEqual(good.returncode,0,good.stderr.decode("utf8","replace"))
        self.assertEqual(out.read_text(encoding="utf8"),"# 标题\n正文")

if __name__=="__main__":
    unittest.main()
