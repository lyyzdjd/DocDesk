import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from subprocess import CompletedProcess

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engines
import install


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.enterContext(patch.object(install, "BASE", self.base))
        self.enterContext(patch.object(engines, "ROOT", self.base))
        self.enterContext(patch.dict(os.environ, {name:str(self.base) for name in
            ("LOCALAPPDATA","USERPROFILE","HOME")}, clear=True))
        self.env = install.local_settings()
        self.ok = CompletedProcess([], 0, "ok")
        self.miss = CompletedProcess([], 1, "No solution found when resolving dependencies")

    def resolve(self, offline=False, uv="uv", constraints=None):
        return install.resolve("mineru", "python.exe", uv, self.env, offline, constraints)

    def test_offline_first_and_wheels(self):
        (self.base / "wheels").mkdir()
        with patch.object(install, "run", return_value=self.ok) as mock:
            self.resolve()
            self.assertEqual(mock.call_count, 1)
            cmd = mock.call_args.args[0]
            for flag in ("--offline","--no-python-downloads","hardlink","--find-links"):
                self.assertIn(flag,cmd)
            self.assertNotIn("--upgrade",cmd)

    def test_shared_versions_do_not_replace_existing_versions(self):
        for name, packages in (("mineru", ["typer-0.30.3"]), ("docling", ["numpy-2.0","typer-0.27.3"])):
            for pkg in packages:
                folder = self.base / name / "Lib/site-packages" / (pkg + ".dist-info")
                folder.mkdir(parents=True)
                (folder / "METADATA").touch()
            (self.base / name / "installed.ok").touch()
        self.assertEqual(install.shared_versions("mineru"), {"numpy":"2.0"})

    def test_constraints_can_be_relaxed_offline(self):
        with patch.object(install, "run", side_effect=[self.miss,self.ok]) as mock:
            self.resolve(constraints="shared.txt")
            calls = [call.args[0] for call in mock.call_args_list]
            self.assertTrue(all("--offline" in cmd for cmd in calls))
            self.assertIn("--constraint",calls[0])
            self.assertNotIn("--constraint",calls[1])

    def test_employ_user_cache_before_network(self):
        (self.base / "uv/cache").mkdir(parents=True)
        with patch.object(install,"run",side_effect=[self.miss,self.ok]) as mock:
            self.resolve()
            self.assertEqual(mock.call_args.args[1]["UV_CACHE_DIR"],str(self.base / "uv/cache"))
            self.assertIn("--offline",mock.call_args.args[0])

    def test_online_only_on_cache_miss(self):
        with patch.object(install,"run",side_effect=[self.miss,self.ok]) as mock:
            self.resolve()
            self.assertNotIn("--offline",mock.call_args.args[0])
        with patch.object(install,"run",return_value=self.miss) as mock:
            with self.assertRaises(RuntimeError):
                self.resolve(True)
            self.assertEqual(mock.call_count,1)
        with patch.object(install,"run",return_value=CompletedProcess([],1,"Access denied")) as mock:
            with self.assertRaises(RuntimeError):
                self.resolve()
            self.assertEqual(mock.call_count,1)

    def test_pip_fallback(self):
        with patch.object(install,"run",return_value=self.ok) as mock:
            self.resolve(uv=None)
            self.assertIn("--no-index",mock.call_args.args[0])

    def test_existing_runtime(self):
        exe = self.base / "runtime/cpython-3.12-windows-x86_64-none/python.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        with patch.object(install, "run", return_value=self.ok) as mock:
            install.interpreter("docling","uv",self.env,False)
            self.assertIn("--offline",mock.call_args.args[0])
            self.assertIn(str(exe),mock.call_args.args[0])

    def test_current_codex_python_is_reused_without_uv_discovery(self):
        bundled = str(self.base / "codex-runtimes" / "python.exe")
        with patch.object(sys, "version_info", (3,12,16)), patch.object(sys, "executable", bundled), \
                patch.object(install, "run", return_value=self.ok) as mock:
            install.interpreter("markitdown","uv",self.env,False)
            self.assertEqual(mock.call_count,1)
            args = mock.call_args.args[0]
            self.assertEqual(args[1], "venv")
            self.assertIn("--no-python-downloads",args)
            self.assertEqual(args[args.index("--python")+1],bundled)

    def test_find_bundled_when_started_by_other_python(self):
        self.env.pop("DOCDESK_NO_BUNDLED", None)
        bundled = self.base / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        with patch.object(sys, "version_info", (3,11,0)), \
                patch.object(install,"run",return_value=CompletedProcess([],0,"1\n")) as mock:
            self.assertEqual(install.python_source("uv",self.env,False),str(bundled))
            self.assertEqual(mock.call_args.args[0][0],bundled)

    def test_missing_python_offline_never_downloads(self):
        with patch.object(sys,"version_info",(3,11,0)), \
                patch.object(install,"run",return_value=CompletedProcess([],1,"No interpreter found")) as mock:
            with self.assertRaisesRegex(RuntimeError, "No interpreter found"):
                install.python_source("uv",self.env,True)
            self.assertEqual(mock.call_count,1)
            self.assertIn("--offline",mock.call_args.args[0])

    def engine(self,name,results):
        with patch.object(engines,"ready",return_value=True),patch.object(engines,"convert_once",side_effect=results) as mock:
            engines.enhanced(name,Path("file.pdf"),[],self.base,lambda:False)
        return [call.args[-1] for call in mock.call_args_list]

    def test_model_cache(self):
        os.environ["HF_HOME"]=str(self.base)
        envs=self.engine("docling",["cached"])
        self.assertEqual(len(envs),1)
        self.assertEqual(envs[0]["HF_HOME"],str(self.base))
        self.assertEqual(envs[0]["HF_HUB_OFFLINE"],"1")
        os.environ["MINERU_HOME"]=str(self.base)
        envs=self.engine("mineru",[RuntimeError("Model repo x is not ready under y"), "parsed"])
        self.assertEqual(envs[0]["MINERU_MODEL_SOURCE"],"local")
        self.assertNotIn("MINERU_MODEL_SOURCE",envs[1])
        self.assertEqual(envs[1]["MINERU_HOME"],str(self.base))

    def test_model_errors(self):
        with self.assertRaisesRegex(RuntimeError,"DLL"):
            self.engine("docling",[RuntimeError("DLL error"), "unexpected"])
        with self.assertRaisesRegex(RuntimeError,"password"):
            self.engine("mineru",[RuntimeError("password required"), "unexpected"])
        os.environ["DOCDESK_OFFLINE"]="1"
        with self.assertRaisesRegex(RuntimeError,"LocalEntryNotFoundError"):
            self.engine("docling",[RuntimeError("LocalEntryNotFoundError"),"unexpected"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
