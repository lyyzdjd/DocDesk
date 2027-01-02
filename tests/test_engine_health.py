import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch, call
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine_health as health
import engines
import install
import resources


class EngineHealthTests(unittest.TestCase):
    LOCK_HOLDER = r'''
import os, sys, time
from pathlib import Path
lock, ready, release = map(Path, sys.argv[1:4])
f = open(lock, "a+b")
try:
    if os.name == "nt":
        import msvcrt
        f.write(b"0"); f.flush(); f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    ready.write_text("locked", encoding="ascii")
    deadline = time.time() + 20
    while not release.exists() and time.time() < deadline:
        time.sleep(0.02)
finally:
    f.close()
'''

    def wait_for(self, path, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists(), f"timed out waiting for {path}")

    def cache_fixture(self):
        cache = self.root / "engines/uv-cache"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "CACHEDIR.TAG").write_text(
            "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
        (cache / "a.bin").write_bytes(b"a" * 100)
        (cache / "b.bin").write_bytes(b"b" * 200)
        return cache

    def emulate_project_repair(self, name, *args, **kwargs):
        install._LAST_INSTALL[name] = {"repaired": True, "project_cache": True}
        return True

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"USERPROFILE":str(self.root), "HOME":str(self.root)}, clear=True))
        for module in (engines, install, health):
            self.enterContext(patch.object(module, "ROOT", self.root))
        self.enterContext(patch.object(install, "BASE", self.root / "engines"))
        self.enterContext(patch.object(install, "engine_slot", return_value=nullcontext()))
        self.home = self.root / "engines/mineru"
        for relative in ("Scripts/python.exe", "Scripts/mineru-kit.exe", "Lib/site-packages/mineru/__init__.py",
                         "Lib/site-packages/mineru-4.5.6.dist-info/METADATA"):
            file = self.home / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        (self.home / "installed.ok").write_text(engines.PACKAGES["mineru"], encoding="utf8")

    def test_marker_is_not_readiness(self):
        self.assertTrue(engines.installed_program("mineru"))
        self.assertEqual(health.current("mineru")["status"], "待检查")
        (self.home / "Scripts/python.exe").unlink()
        self.assertFalse(engines.installed_program("mineru"))

    def test_docling_legacy_marker_requires_onnxruntime(self):
        home = self.root / "engines/docling"
        for relative in ("Scripts/python.exe", "Lib/site-packages/docling/__init__.py"):
            file = home / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        (home / "installed.ok").write_text("docling>=2,<3", encoding="utf8")
        self.assertFalse(engines.installed_program("docling"))
        runtime = home / "Lib/site-packages/onnxruntime/__init__.py"
        runtime.parent.mkdir(parents=True)
        runtime.touch()
        self.assertTrue(engines.installed_program("docling"))
        (home / "installed.ok").write_text(engines.PACKAGES["docling"], encoding="utf8")
        self.assertTrue(engines.installed_program("docling"))
        runtime.unlink()
        self.assertFalse(engines.installed_program("docling"))

    def test_all_three_stages_required(self):
        state = dict(deps="通过", models="通过", test="成功")
        self.assertEqual(health.summary(state), "引擎已就绪")
        for key, bad in [("deps","失败"),("models","不完整"),("test","失败"),("test","未测试")]:
            self.assertNotEqual(health.summary(dict(state, **{key:bad})), "引擎已就绪")
        self.assertEqual(health.summary(dict(state, models=health.NO_MODEL)), "引擎已就绪")

    def test_cache_invalidates_model_changes(self):
        model = self.root / "engines/models/mineru/models/repo/model.onnx"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"sample")
        health.save("mineru",dict(deps="通过", models="通过",test="成功"))
        self.assertEqual(health.current("mineru")["status"],"引擎已就绪")
        model.unlink()
        self.assertEqual(health.current("mineru")["status"],"待检查")
        (self.root / ".jobs/mineru.health.json").write_text("{")
        self.assertEqual(health.current("mineru")["test"],"未测试")

    def test_healthy_program_skips_resolver_but_rechecks(self):
        with patch.object(install,"check") as check, patch.object(install,"resolve") as resolve, \
                patch.object(health,"probe", return_value=(0,"")) as probe:
            self.assertTrue(install.install("mineru",True))
            check.assert_called_once()
            resolve.assert_not_called()
            self.assertEqual(probe.call_args_list,[call("mineru","deps"),call("mineru","models")])
        self.assertEqual(health.current("mineru")["status"],"待解析测试")

    def test_missing_models_offline_still_test(self):
        with patch.object(install,"check"), patch.object(health,"probe",side_effect=[
                (0,""),(2,"missing"),(1,"failed")]) as probe:
            self.assertFalse(install.install("mineru",True,"setup"))
            self.assertEqual([c.args[1] for c in probe.call_args_list],["deps","models","test"])
        self.assertEqual(health.current("mineru")["models"],"不完整")
        self.assertEqual(health.current("mineru")["test"],"失败")

    def test_download_rechecks_and_verifies(self):
        with patch.object(install,"check"), patch.object(health,"probe",side_effect=[
                (0,""),(2,"missing"),(0,""),(0,""),(0,"")]) as probe:
            self.assertTrue(install.install("mineru",False,"setup"))
            self.assertEqual([c.args[1] for c in probe.call_args_list],["deps","models","download","models","test"])
        self.assertEqual(health.current("mineru")["status"],"引擎已就绪")

    def test_download_exit_code_alone_never_passes(self):
        with patch.object(health,"probe",side_effect=[(1,"IncompleteSnapshotError"),(0,""),(1,"IncompleteSnapshotError")]):
            self.assertEqual(install.inspect_models("docling",True,False),"缺失")

    def test_no_download_on_unknown_error_or_offline(self):
        with patch.object(health,"probe",return_value=(1,"DLL error")) as probe:
            self.assertEqual(install.inspect_models("docling",True,False),"检查失败")
            probe.assert_called_once()
        for key in ("DOCDESK_OFFLINE","HF_HUB_OFFLINE","TRANSFORMERS_OFFLINE","MINERU_MODEL_SOURCE"):
            with patch.dict(os.environ,{key:"local" if key=="MINERU_MODEL_SOURCE" else "1"}), \
                    patch.object(health,"probe",return_value=(2,"missing")) as probe:
                self.assertEqual(install.inspect_models("mineru",True,False),"不完整")
                probe.assert_called_once()

    def test_rechecking_unchanged_models_preserves_sample_test(self):
        health.save("mineru",dict(deps="通过", models="通过",test="成功"))
        with patch.object(install,"check"), patch.object(health,"probe",return_value=(0,"")) as probe:
            self.assertTrue(install.install("mineru",False,"download"))
            self.assertEqual([c.args[1] for c in probe.call_args_list],["deps","models"])
        self.assertEqual(health.current("mineru")["status"],"引擎已就绪")

    def test_failed_import_overrides_an_old_install_marker(self):
        health.save("mineru",dict(deps="通过", models="通过",test="成功"))
        with patch.object(install,"check"), patch.object(health,"probe",return_value=(1,"import failed")), \
                self.assertRaisesRegex(RuntimeError,"import failed"):
            install.install("mineru",True,"models")
        self.assertEqual(health.current("mineru")["status"],"依赖异常")

    def test_menu(self):
        for digit,action in zip("6789", ["models","download","test","setup"]):
            with patch.object(sys,"argv",["install.py"]),patch("builtins.input",return_value=digit), \
                    patch.object(install,"install",side_effect=self.emulate_project_repair) as run, \
                    patch.object(install,"clean_cache",return_value=0) as clean:
                self.assertEqual(install.main(),0)
                self.assertEqual(run.call_args_list,[call(n,False,action) for n in engines.PACKAGES])
                if action == "setup":
                    clean.assert_called_once_with()
                else:
                    clean.assert_not_called()

    def test_clean_cache_keeps_markers_and_counts_only_exclusive_bytes(self):
        cache = self.root / "engines/uv-cache"
        (cache / "archive").mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
        (cache / ".gitignore").write_text("*\n", encoding="ascii")
        (cache / "archive/owned.dll").write_bytes(b"a" * 1000)
        shared = cache / "archive/shared.dll"
        shared.write_bytes(b"b" * 500)
        installed = self.root / "engines/docling/Lib/site-packages/shared.dll"
        installed.parent.mkdir(parents=True)
        try:
            os.link(shared, installed)
        except OSError as exc:
            self.skipTest(str(exc))
        read_only = cache / "archive/readonly.dll"
        read_only.write_bytes(b"c" * 250)
        os.chmod(read_only, 0o444)
        self.assertEqual(install.clean_cache(), 1250)
        self.assertEqual(sorted(p.name for p in cache.iterdir()), [".gitignore", ".lock", "CACHEDIR.TAG"])
        self.assertEqual(installed.read_bytes(), b"b" * 500)
        self.assertEqual(install.clean_cache(), 0)

    def test_clean_cache_refuses_foreign_or_untagged_directory(self):
        cache = self.root / "engines/uv-cache"
        cache.mkdir(parents=True)
        (cache / "keep.txt").write_text("keep", encoding="utf8")
        with self.assertRaises(ValueError):
            install.clean_cache()
        self.assertTrue((cache / "keep.txt").is_file())
        (cache / "CACHEDIR.TAG").touch()
        with patch.object(install, "ROOT", self.root / "elsewhere"):
            with self.assertRaises(ValueError):
                install.clean_cache()
        self.assertTrue((cache / "keep.txt").is_file())

    def test_clean_cache_removes_symlinks_without_touching_targets(self):
        cache = self.root / "engines/uv-cache"
        cache.mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
        target = self.root / "external"
        target.mkdir()
        keep = target / "keep.txt"
        keep.write_text("keep", encoding="utf8")
        link = cache / "linked"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        self.assertEqual(install.clean_cache(), 0)
        self.assertFalse(os.path.lexists(link))
        self.assertEqual(keep.read_text(encoding="utf8"), "keep")

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_clean_cache_removes_junction_without_touching_target(self):
        cache = self.root / "engines/uv-cache"
        cache.mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
        target = self.root / "external"
        target.mkdir()
        keep = target / "keep.txt"
        keep.write_text("keep", encoding="utf8")
        junction = cache / "joined"
        result = subprocess.run(["cmd", "/u", "/c", "mklink", "/J", str(junction), str(target)],
                                capture_output=True, encoding="utf-16-le")
        if result.returncode != 0:
            self.skipTest(result.stdout + result.stderr)
        self.assertEqual(install.clean_cache(), 0)
        self.assertFalse(os.path.lexists(junction))
        self.assertEqual(keep.read_text(encoding="utf8"), "keep")

    def test_clean_cache_can_resume_after_partial_failure(self):
        cache = self.root / "engines/uv-cache"
        cache.mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
        (cache / "a.bin").write_bytes(b"a" * 100)
        (cache / "b.bin").write_bytes(b"b" * 200)
        original = install._remove_cache_entry
        calls = 0
        def flaky(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("locked")
            original(path)
        with patch.object(install, "_remove_cache_entry", side_effect=flaky):
            with self.assertRaises(OSError):
                install.clean_cache()
        remaining = 100 if (cache / "a.bin").exists() else 200
        self.assertEqual(len([p for p in cache.iterdir() if p.name in ("a.bin", "b.bin")]), 1)
        self.assertEqual(install.clean_cache(), remaining)
        self.assertEqual(sorted(p.name for p in cache.iterdir()), [".lock", "CACHEDIR.TAG"])
        self.assertEqual(install.clean_cache(), 0)

    def test_cleanup_only_after_success_unless_kept(self):
        with patch.object(sys, "argv", ["install.py", "markitdown"]), \
                patch.object(install, "install", side_effect=self.emulate_project_repair), \
                patch.object(install, "clean_cache", return_value=1024) as clean:
            self.assertEqual(install.main(), 0)
            clean.assert_called_once_with()
        with patch.object(sys, "argv", ["install.py", "markitdown"]), \
                patch.object(install, "install", return_value=False), \
                patch.object(install, "clean_cache") as clean:
            self.assertEqual(install.main(), 1)
            clean.assert_not_called()
        with patch.object(sys, "argv", ["install.py", "markitdown", "--keep-cache"]), \
                patch.object(install, "install", side_effect=self.emulate_project_repair), \
                patch.object(install, "clean_cache") as clean:
            self.assertEqual(install.main(), 0)
            clean.assert_not_called()
        with patch.object(sys, "argv", ["install.py", "markitdown"]), \
                patch.object(install, "install", side_effect=self.emulate_project_repair), \
                patch.object(install, "clean_cache", side_effect=OSError("locked")):
            self.assertEqual(install.main(), 0)

    def _add_engine_home(self, name, packages):
        home = self.root / "engines" / name
        (home / "Scripts").mkdir(parents=True, exist_ok=True)
        (home / "Scripts/python.exe").write_bytes(b"")
        if name == "mineru":
            (home / "Scripts/mineru-kit.exe").write_bytes(b"")
        (home / "installed.ok").write_text(engines.PACKAGES[name], encoding="utf8")
        site = home / "Lib/site-packages"
        site.mkdir(parents=True, exist_ok=True)
        for package, version in packages.items():
            info = site / f"{package.replace('-', '_')}-{version}.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(
                f"Name: {package}\nVersion: {version}\n", encoding="utf8")
        if name == "docling":
            runtime = site / "onnxruntime"
            runtime.mkdir(exist_ok=True)
            (runtime / "__init__.py").write_text("", encoding="utf8")

    def test_reused_dependencies_keep_cache_for_single_and_all(self):
        self._add_engine_home("docling", {"docling": "2.1.0", "onnxruntime": "1.16.0"})
        self._add_engine_home("markitdown", {
            "markitdown": "0.1.2", "pdfplumber": "0.11.0", "mammoth": "1.8.0",
            "openpyxl": "3.1.0", "pandas": "2.2.0", "python-pptx": "1.0.0"})
        cache = self.cache_fixture()
        for engine in ("mineru", "all"):
            for action in ("install", "setup"):
                with self.subTest(engine=engine, action=action), \
                        patch.object(sys, "argv", [
                            "install.py", engine, "--offline", "--action", action]), \
                        patch.object(install, "find_uv", return_value="uv"), \
                        patch.object(install, "check"), \
                        patch.object(install, "resolve") as resolve, \
                        patch.object(health, "probe", return_value=(0, "DOCDESK_SAMPLE_OK")), \
                        patch.object(install, "clean_cache") as clean, \
                        patch("builtins.print") as output:
                    self.assertEqual(install.main(), 0)
                    resolve.assert_not_called()
                    clean.assert_not_called()
                    self.assertTrue((cache / "a.bin").is_file())
                    self.assertTrue((cache / "b.bin").is_file())
                    text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
                    self.assertIn("未实际安装或修复依赖", text)

    def test_actual_dependency_repair_clears_cache(self):
        site = self.home / "Lib/site-packages"
        (site / "mineru-4.5.6.dist-info/METADATA").unlink()
        cache = self.cache_fixture()

        def resolve(name, *args):
            info = site / "mineru-4.5.6.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(
                "Name: mineru\nVersion: 4.5.6\n", encoding="utf8")
            return install.ResolveResult("已安装修复依赖", project_cache=True)

        with patch.object(sys, "argv", ["install.py", "mineru", "--offline", "--action", "install"]), \
                patch.object(install, "find_uv", return_value="uv"), \
                patch.object(install, "check"), \
                patch.object(install, "resolve", side_effect=resolve) as resolve_mock, \
                patch.object(health, "probe", return_value=(0, "")), \
                patch("builtins.print") as output:
            self.assertEqual(install.main(), 0)
            resolve_mock.assert_called_once()
        self.assertFalse((cache / "a.bin").exists())
        self.assertFalse((cache / "b.bin").exists())
        self.assertTrue((cache / ".lock").is_file())
        text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
        self.assertIn("已清理", text)

    def test_all_cleans_when_one_engine_repairs_dependencies(self):
        self._add_engine_home("docling", {"docling": "2.1.0", "onnxruntime": "1.16.0"})
        self._add_engine_home("markitdown", {
            "markitdown": "0.1.2", "pdfplumber": "0.11.0", "mammoth": "1.8.0",
            "openpyxl": "3.1.0", "pandas": "2.2.0", "python-pptx": "1.0.0"})
        site = self.root / "engines/markitdown/Lib/site-packages"
        (site / "markitdown-0.1.2.dist-info/METADATA").unlink()
        self.cache_fixture()

        def resolve(name, *args):
            info = site / "markitdown-0.1.2.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(
                "Name: markitdown\nVersion: 0.1.2\n", encoding="utf8")
            return install.ResolveResult("已安装修复依赖", project_cache=True)

        with patch.object(sys, "argv", ["install.py", "all", "--offline", "--action", "install"]), \
                patch.object(install, "find_uv", return_value="uv"), \
                patch.object(install, "check"), \
                patch.object(install, "resolve", side_effect=resolve) as resolve_mock, \
                patch.object(health, "probe", return_value=(0, "")), \
                patch.object(install, "clean_cache", return_value=300) as clean:
            self.assertEqual(install.main(), 0)
            self.assertEqual([c.args[0] for c in resolve_mock.call_args_list], ["markitdown"])
            clean.assert_called_once_with()

    def test_cache_rmdir_permission_error_preserves_original_oserror(self):
        cache = self.root / "engines/uv-cache"
        nested = cache / "archive" / "nested"
        nested.mkdir(parents=True)
        (nested / "file.bin").write_bytes(b"x")
        with patch.object(install.os, "rmdir", side_effect=PermissionError("locked by test")):
            with self.assertRaises(PermissionError) as caught:
                install._remove_cache_entry(cache / "archive", lambda: False)
        self.assertIn("locked by test", str(caught.exception))

    def test_nested_cache_stop_is_checked_before_parent_removal(self):
        cache = self.root / "engines/uv-cache"
        archive = cache / "archive"
        deeper = archive / "deeper"
        deeper.mkdir(parents=True)
        only = deeper / "only.bin"
        only.write_bytes(b"x")
        state = {"stop": False}
        original = os.unlink

        def remove_then_stop(path):
            original(path)
            state["stop"] = True

        with patch.object(install.os, "unlink", side_effect=remove_then_stop):
            with self.assertRaises(InterruptedError):
                install._remove_cache_entry(archive, lambda: state["stop"])
        self.assertFalse(only.exists())
        self.assertTrue(deeper.is_dir(), "停止后不应继续删除上层目录")
        self.assertTrue(archive.is_dir())

    def test_unlink_permission_error_rechecks_stop_before_chmod_retry(self):
        target = self.root / "locked.bin"
        target.write_bytes(b"x")
        state = {"stop": False}

        def fail(path):
            state["stop"] = True
            raise PermissionError("denied")

        with patch.object(install.os, "unlink", side_effect=fail), \
                patch.object(install.os, "chmod") as chmod:
            with self.assertRaises(InterruptedError):
                install._remove_cache_entry(target, lambda: state["stop"])
        chmod.assert_not_called()

    def test_cache_busy_waits_and_reports_without_deleting(self):
        cache = self.cache_fixture()
        marker = cache / "a.bin"
        ready = self.root / "lock-ready"
        release = self.root / "lock-release"
        proc = subprocess.Popen(
            [sys.executable, "-c", self.LOCK_HOLDER, str(cache / ".lock"), str(ready), str(release)],
            env=dict(os.environ, PYTHONUTF8="1"))
        try:
            self.wait_for(ready)
            with patch.dict(os.environ, {"DOCDESK_CACHE_LOCK_TIMEOUT": "0.2"}):
                with self.assertRaises(install.CacheBusyError) as busy:
                    install.clean_cache()
            self.assertIn("正被其他安装、下载或修复操作使用", str(busy.exception))
            self.assertTrue(marker.is_file())
            self.assertTrue((cache / "b.bin").is_file())
            # A stop request while waiting for the busy lock aborts promptly.
            state = {"stop": False}
            timer = threading.Timer(0.1, lambda: state.update(stop=True))
            timer.start()
            started = time.monotonic()
            self.enterContext(patch.dict(os.environ, {"DOCDESK_CACHE_LOCK_TIMEOUT": "10"}))
            self.enterContext(patch.object(health, "stopped", side_effect=lambda: state["stop"]))
            with self.assertRaises(InterruptedError):
                install.clean_cache()
            self.assertLess(time.monotonic() - started, 3)
            timer.join()
            self.assertTrue(marker.is_file())
            release.write_text("go", encoding="ascii")
            proc.wait(timeout=10)
        finally:
            release.write_text("go", encoding="ascii")
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        with patch.object(health, "stopped", return_value=False):
            self.assertEqual(install.clean_cache(), 300)
        self.assertFalse(marker.exists())
        self.assertTrue((cache / ".lock").is_file())

    def test_clean_cache_checks_stop_before_statistics_and_during_deletion(self):
        cache = self.cache_fixture()
        state = {"stop": True}
        with patch.object(health, "stopped", side_effect=lambda: state["stop"]):
            with self.assertRaises(InterruptedError):
                install.clean_cache()
        self.assertTrue((cache / "a.bin").is_file())
        self.assertTrue((cache / "b.bin").is_file())
        state["stop"] = False
        original_stats = install._cache_exclusive_bytes

        def stop_after_statistics(entries, stop=None):
            value = original_stats(entries, stop)
            state["stop"] = True
            return value

        with patch.object(health, "stopped", side_effect=lambda: state["stop"]), patch.object(install, "_cache_exclusive_bytes", side_effect=stop_after_statistics):
            with self.assertRaises(InterruptedError):
                install.clean_cache()
        self.assertTrue((cache / "a.bin").is_file())
        self.assertTrue((cache / "b.bin").is_file())
        state["stop"] = False
        original_remove = install._remove_cache_entry
        removed = []

        def stop_after_first_deletion(path, stop=None):
            original_remove(path, stop)
            removed.append(path.name)
            state["stop"] = True

        with patch.object(health, "stopped", side_effect=lambda: state["stop"]), patch.object(install, "_remove_cache_entry", side_effect=stop_after_first_deletion):
            with self.assertRaises(InterruptedError):
                install.clean_cache()
        self.assertEqual(len(removed), 1)
        remaining = "b.bin" if removed[0] == "a.bin" else "a.bin"
        self.assertTrue((cache / remaining).is_file())
        state["stop"] = False
        with patch.object(health, "stopped", side_effect=lambda: state["stop"]):
            self.assertEqual(install.clean_cache(), 200 if remaining == "b.bin" else 100)
        self.assertFalse((cache / remaining).exists())

    def test_cache_statistics_honours_stop_mid_walk(self):
        cache = self.cache_fixture()
        nested = cache / "archive" / "nested"
        nested.mkdir(parents=True)
        (nested / "one.bin").write_bytes(b"1")
        (nested / "two.bin").write_bytes(b"2")
        entries = [p for p in cache.iterdir() if p.name not in install.CACHE_KEEP]
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] >= 4

        with self.assertRaises(InterruptedError):
            install._cache_exclusive_bytes(entries, stop)
        self.assertTrue((nested / "one.bin").is_file())
        self.assertTrue((nested / "two.bin").is_file())

    def test_cleanup_policy_for_actions(self):
        for action, expected in (("install", True), ("setup", True), ("models", False), ("download", False), ("test", False)):
            with self.subTest(action=action), patch.object(sys, "argv", ["install.py", "markitdown", "--action", action]), patch.object(install, "install", side_effect=self.emulate_project_repair), patch.object(install, "clean_cache", return_value=1024) as clean, patch("builtins.print") as output:
                self.assertEqual(install.main(), 0)
                self.assertEqual(clean.call_count, 1 if expected else 0)
                if not expected:
                    text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
                    self.assertIn("保留项目 uv 缓存", text)

    def test_manage_ui_and_docs_expose_cache_retention_policy(self):
        repo = Path(__file__).resolve().parents[1]
        ui = (repo / "app/Manager.cs").read_text(encoding="utf8")
        self.assertIn('Text="保留 uv 缓存"', ui)
        self.assertIn('(keep?" --keep-cache":"")', ui)
        self.assertIn("离线修复或重装", ui)
        for name in ("README.md", "README.en.md", "使用说明.md", "CHANGELOG.md"):
            with self.subTest(name=name):
                text = (repo / name).read_text(encoding="utf8")
                self.assertIn("--keep-cache", text)
                self.assertIn("保留 uv 缓存", text)
        guide = (repo / "使用说明.md").read_text(encoding="utf8")
        self.assertNotIn("安装、下载、检查或修复成功结束后", guide)
        self.assertNotIn("使用独立的并发池", (repo / "CHANGELOG.md").read_text(encoding="utf8"))
        self.assertIn("不提供停止按钮", guide)
        self.assertIn("手动清理不显示停止按钮", ui)

    def test_manager_action_controls_have_non_overlapping_hit_areas(self):
        ui = (Path(__file__).resolve().parents[1] / "app/Manager.cs").read_text(encoding="utf8")
        patterns = {
            "selection": r"var selection=Add\(actions,[^\n]*?,(\d+),(\d+),(\d+),(\d+)\);",
            "operation": r"var operation=Add\(actions,[^\n]*?,(\d+),(\d+),(\d+),(\d+)\);",
            "onlyLocal": r"var onlyLocal=Add\(actions,new CheckBox\{[^}]+\},(\d+),(\d+),(\d+),(\d+)\);",
            "keepCache": r"var keepCache=Add\(actions,new CheckBox\{[^}]+\},(\d+),(\d+),(\d+),(\d+)\);",
            "execute": r'Btn\(actions,"执行",(\d+),(\d+),(\d+),',
            "refresh": r'Btn\(actions,"刷新",(\d+),(\d+),(\d+),',
        }
        rects = {}
        for name, pattern in patterns.items():
            match = re.search(pattern, ui)
            self.assertIsNotNone(match, name)
            values = list(map(int, match.groups()))
            x, y, width = values[:3]
            height = values[3] if len(values) > 3 else 35
            self.assertGreaterEqual(x, 0, name)
            self.assertGreaterEqual(y, 0, name)
            self.assertLessEqual(x + width, 696, f"{name} 超出面板右侧")
            self.assertLessEqual(y + height, 49, f"{name} 与提示文字重叠")
            rects[name] = (x, y, width, height)
        for name, (x, y, width, height) in rects.items():
            for other_name, (ox, oy, ow, oh) in rects.items():
                if name >= other_name:
                    continue
                overlap = not (x + width <= ox or ox + ow <= x or y + height <= oy or oy + oh <= y)
                self.assertFalse(overlap, f"{name} 与 {other_name} 点击区域重叠")

    def test_clean_cache_stop_returns_interrupted_status(self):
        with patch.object(sys, "argv", ["install.py", "markitdown"]), patch.object(install, "install", side_effect=self.emulate_project_repair), patch.object(install, "clean_cache", side_effect=InterruptedError), patch("builtins.print") as output:
            self.assertEqual(install.main(), 2)
            text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
            self.assertIn("剩余 uv 缓存已保留", text)
        with patch.object(sys, "argv", ["install.py", "markitdown"]), patch.object(install, "install", side_effect=self.emulate_project_repair), patch.object(install, "clean_cache", side_effect=install.CacheBusyError("正被其他安装操作使用")), patch("builtins.print") as output:
            self.assertEqual(install.main(), 0)
            text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
            self.assertIn("uv 缓存未清理", text)

    def test_health_checks_use_gpu_resource_gate(self):
        from contextlib import contextmanager
        observed = []

        @contextmanager
        def gate(name, stopped):
            observed.append(("enter", name))
            try:
                yield
            finally:
                observed.append(("exit", name))

        def probe(name, action, **kw):
            self.assertEqual(observed[-1], ("enter", name))
            return 0, "DOCDESK_SAMPLE_OK"

        for action in ("install", "models", "download", "test", "setup"):
            with self.subTest(action=action), patch.object(install, "dependencies"), patch.object(install, "engine_slot", side_effect=gate), patch.object(health, "probe", side_effect=probe):
                install.install("mineru", False, action)
            self.assertTrue(observed)
            self.assertEqual(observed[-1], ("exit", "mineru"))
            self.assertEqual(len(observed) % 2, 0)

    def test_health_probe_forces_cpu_env_when_cuda_gate_not_acquired(self):
        captured = []

        class FakePopen:
            def __init__(self, args, **kwargs):
                self.args = list(args)
                self.env = dict(kwargs["env"])
                self.out = kwargs.get("stdout")
                if self.out:
                    self.out.write(b"DOCDESK_SAMPLE_OK\n")
                    self.out.flush()
                captured.append((self.args, self.env))

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait(self, timeout=None):
                return 0

        with patch.object(install, "engine_slot", resources.engine_slot), \
                patch.object(install, "check"), \
                patch.object(install, "find_uv", return_value=None), \
                patch.object(resources, "available_ram", return_value=8000), \
                patch.object(resources, "free_vram", return_value=1000), \
                patch.object(resources, "cuda_pool_available", return_value=True), \
                patch.object(health.subprocess, "Popen", FakePopen):
            self.assertTrue(install.install("mineru", True, "test"))
        self.assertIsNone(resources.active_device_mode(), "CPU 决策不得泄漏到后续任务")
        actions = {next((a for a in args if a in ("deps", "models", "test", "download")), None)
                   for args, _ in captured}
        self.assertTrue({"deps", "models", "test"} <= actions, actions)
        self.assertGreaterEqual(len(captured), 3)
        for _, env in captured:
            self.assertEqual(env.get("CUDA_VISIBLE_DEVICES"), "-1")
            self.assertEqual(env.get("MINERU_DEVICE_MODE"), "cpu")
            self.assertEqual(env.get("MINERU_MODEL_ONNX_DEVICE"), "cpu")
            self.assertEqual(env.get("LLAMA_ARG_N_GPU_LAYERS"), "0")

    def test_engine_slot_rechecks_device_after_waiting_for_gpu_gate(self):
        jobs = self.root / ".jobs"
        jobs.mkdir()
        lock = jobs / "model-cuda.lock"
        ready = self.root / "gpu-lock-ready"
        release = self.root / "gpu-lock-release"
        proc = subprocess.Popen(
            [sys.executable, "-c", self.LOCK_HOLDER, str(lock), str(ready), str(release)],
            env=dict(os.environ, PYTHONUTF8="1"))
        readings = []
        contended = threading.Event()
        entered = threading.Event()
        observed = {}
        captured = []

        def free_vram():
            value = 1000 if contended.is_set() else 7000
            readings.append(value)
            return value

        class FakePopen:
            def __init__(self, args, **kwargs):
                self.args = list(args)
                self.env = dict(kwargs["env"])
                log = kwargs.get("stdout")
                if log:
                    log.write(b"DOCDESK_SAMPLE_OK\n")
                    log.flush()
                captured.append((self.args, self.env))

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait(self, timeout=None):
                return 0

        def run_slot():
            try:
                with resources.engine_slot("mineru", lambda: False, workers=1, device="auto"):
                    entered.set()
                    observed["mode"] = resources.active_device_mode()
                    health.run_probe("mineru", "test",
                                     {"CUDA_VISIBLE_DEVICES": "0",
                                      "MINERU_DEVICE_MODE": "auto",
                                      "MINERU_MODEL_ONNX_DEVICE": "auto",
                                      "LLAMA_ARG_N_GPU_LAYERS": "99"})
                observed["after"] = resources.active_device_mode()
            except BaseException as exc:
                observed["error"] = exc

        try:
            self.wait_for(ready)
            if os.name == "nt":
                import msvcrt
                original_lock = msvcrt.locking

                def fail_lock(fd, mode, nbytes):
                    try:
                        return original_lock(fd, mode, nbytes)
                    except OSError:
                        contended.set()
                        raise
                lock_patch = patch.object(msvcrt, "locking", side_effect=fail_lock)
            else:
                import fcntl
                original_lock = fcntl.flock

                def fail_lock(fd, op):
                    try:
                        return original_lock(fd, op)
                    except OSError:
                        contended.set()
                        raise
                lock_patch = patch.object(fcntl, "flock", side_effect=fail_lock)
            with lock_patch, \
                    patch.object(resources, "APP", self.root / "app"), \
                    patch.object(resources, "available_ram", return_value=8000), \
                    patch.object(resources, "free_vram", side_effect=free_vram), \
                    patch.object(resources, "cuda_pool_available", return_value=True), \
                    patch.object(health.subprocess, "Popen", FakePopen):
                thread = threading.Thread(target=run_slot, daemon=True)
                thread.start()
                self.assertTrue(contended.wait(5), "等待方必须实际竞争过 cuda 锁")
                self.assertEqual(readings, [7000],
                                 "首次竞争失败前只允许探测一次显存")
                self.assertFalse(entered.wait(0.2), "cuda 槽位被占用时必须排队")
                release.write_text("go", encoding="ascii")
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())
        finally:
            release.write_text("go", encoding="ascii")
            proc.wait(timeout=10)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        self.assertNotIn("error", observed)
        self.assertEqual(readings, [7000, 1000])
        self.assertEqual(observed["mode"], "cpu",
                         "拿到锁后显存降到 1000 MiB，必须按最新读数强制 CPU")
        self.assertIsNone(observed["after"], "退出 engine_slot 后必须恢复原设备上下文")
        self.assertIsNone(resources.active_device_mode())
        self.assertEqual(len(captured), 1)
        _, env = captured[0]
        self.assertEqual(env.get("CUDA_VISIBLE_DEVICES"), "-1")
        self.assertEqual(env.get("MINERU_DEVICE_MODE"), "cpu")
        self.assertEqual(env.get("MINERU_MODEL_ONNX_DEVICE"), "cpu")
        self.assertEqual(env.get("LLAMA_ARG_N_GPU_LAYERS"), "0")

    def test_resolve_reports_project_cache_and_external_fallback(self):
        env = install.local_settings()
        project = install.BASE / "uv-cache"
        external = self.root / "localappdata/uv/cache"
        for folder in (project, external):
            folder.mkdir(parents=True, exist_ok=True)
        (project / "CACHEDIR.TAG").write_text(
            "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="ascii")
        calls = []

        def fail_project(cmd, run_env):
            calls.append(run_env.get("UV_CACHE_DIR"))
            if Path(run_env["UV_CACHE_DIR"]).resolve() == project.resolve():
                return types.SimpleNamespace(returncode=2, stdout="not found in the cache")
            return types.SimpleNamespace(returncode=0, stdout="installed")

        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "localappdata")}), \
                patch.object(install, "run", side_effect=fail_project):
            result = install.resolve("mineru", "python.exe", "uv", env, True, None)
        self.assertFalse(result.project_cache)
        self.assertEqual(len(calls), 2)
        self.assertEqual(Path(calls[0]).resolve(), project.resolve())
        self.assertEqual(Path(calls[1]).resolve(), external.resolve())

        def succeed(cmd, run_env):
            calls.append(run_env.get("UV_CACHE_DIR"))
            return types.SimpleNamespace(returncode=0, stdout="installed")

        with patch.object(install, "run", side_effect=succeed):
            result = install.resolve("mineru", "python.exe", "uv", env, True, None)
        self.assertTrue(result.project_cache)

    def test_external_cache_repair_preserves_existing_project_cache(self):
        cache = self.cache_fixture()
        external = self.root / "localappdata/uv/cache"
        external.mkdir(parents=True)
        calls = {"check": 0}

        def check(name, *args):
            calls["check"] += 1
            if calls["check"] == 1:
                raise RuntimeError("dependency check failed")

        def run(cmd, run_env):
            if Path(run_env["UV_CACHE_DIR"]).resolve() == (install.BASE / "uv-cache").resolve():
                return types.SimpleNamespace(returncode=2, stdout="not found in the cache")
            return types.SimpleNamespace(returncode=0, stdout="installed")

        with patch.object(sys, "argv", ["install.py", "mineru", "--offline", "--action", "install"]), \
                patch.object(install, "find_uv", return_value="uv"), \
                patch.object(install, "check", side_effect=check), \
                patch.object(install, "run", side_effect=run), \
                patch.object(health, "probe", return_value=(0, "")), \
                patch.object(install, "clean_cache") as clean, \
                patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "localappdata")}), \
                patch("builtins.print") as output:
            self.assertEqual(install.main(), 0)
        clean.assert_not_called()
        self.assertEqual(calls["check"], 2)
        self.assertTrue((cache / "a.bin").is_file())
        self.assertTrue((cache / "b.bin").is_file())
        text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
        self.assertIn("外部缓存或来源未知", text)

    def test_unknown_resolver_source_preserves_cache(self):
        cache = self.cache_fixture()
        (self.home / "Lib/site-packages/mineru-4.5.6.dist-info/METADATA").unlink()

        def resolve(name, *args):
            info = self.home / "Lib/site-packages/mineru-4.5.6.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text("Name: mineru\nVersion: 4.5.6\n", encoding="utf8")
            return "旧解析器未报告缓存来源"

        with patch.object(sys, "argv", ["install.py", "mineru", "--offline", "--action", "install"]), \
                patch.object(install, "find_uv", return_value="uv"), \
                patch.object(install, "check"), \
                patch.object(install, "resolve", side_effect=resolve), \
                patch.object(health, "probe", return_value=(0, "")), \
                patch.object(install, "clean_cache") as clean, \
                patch("builtins.print") as output:
            self.assertEqual(install.main(), 0)
        clean.assert_not_called()
        self.assertTrue((cache / "a.bin").is_file())
        self.assertTrue((cache / "b.bin").is_file())
        text = " ".join(str(c.args[0]) for c in output.call_args_list if c.args)
        self.assertIn("外部缓存或来源未知", text)

    def test_sample_pdf_has_expected_text(self):
        import pdfplumber
        sample = self.root / "sample.pdf"
        health.sample_pdf(sample)
        with pdfplumber.open(sample) as pdf:
            self.assertIn("DocDesk sample 4729", pdf.pages[0].extract_text())

    def test_offline_docling_uses_builtin_operators(self):
        os.environ["USE_HUB_KERNELS"] = "YES"
        self.assertEqual(engines.model_env("docling", True)["USE_HUB_KERNELS"], "0")
        self.assertEqual(engines.model_env("docling", False)["USE_HUB_KERNELS"], "YES")
        self.assertEqual(engines.model_env("mineru", True)["USE_HUB_KERNELS"], "YES")
        self.assertEqual(os.environ["USE_HUB_KERNELS"], "YES")

    @unittest.skipUnless(os.name == "nt", "Windows DLL search path")
    def test_cuda_dll_search_is_private_to_docling(self):
        nvidia = self.root / "engines/docling/Lib/site-packages/nvidia"
        for part in ("cu13/bin/x86_64", "cudnn/bin"):
            (nvidia / part).mkdir(parents=True)
        os.environ["PATH"] = "original"
        self.assertEqual(engines.model_env("docling", True)["PATH"].split(os.pathsep),
                         [str(nvidia / "cu13/bin/x86_64"), str(nvidia / "cudnn/bin"), "original"])
        self.assertEqual(engines.model_env("mineru", True)["PATH"], "original")
        self.assertEqual(os.environ["PATH"], "original")

    def test_docling_test_runs_with_verified_formula_model(self):
        with patch.object(install, "dependencies"), \
                patch.object(health, "installed_program", return_value=True), \
                patch.object(health, "probe", return_value=(0, "DOCDESK_SAMPLE_DEVICE=CUDA\nDOCDESK_SAMPLE_OK")) as probe:
            self.assertTrue(install.install("docling", True, "test"))
            self.assertEqual(probe.call_args_list, [
                call("docling", "models"), call("docling", "models", formulas=True),
                call("docling", "test", formulas=True)])
            self.assertEqual(health.current("docling")["formulas"], "通过")
            self.assertEqual(health.current("docling")["sample_device"], "CUDA")

    def test_formula_source_and_offline_override(self):
        with patch.object(health, "run_probe", return_value=(0, "")) as run:
            health.probe("docling", "download", formulas=True)
            env = run.call_args.args[2]
            self.assertEqual(env["HF_ENDPOINT"], "https://huggingface.co")
            self.assertEqual(env["DOCDESK_ENRICH_FORMULA"], "1")
            os.environ["HF_ENDPOINT"] = "https://example.invalid"
            health.probe("docling", "download", formulas=True)
            self.assertEqual(run.call_args.args[2]["HF_ENDPOINT"], os.environ["HF_ENDPOINT"])
            os.environ["DOCDESK_OFFLINE"] = "1"
            with self.assertRaises(RuntimeError):
                health.probe("docling", "download", formulas=True)
            self.assertEqual(run.call_count, 2)

    def test_docling_formula_model_is_independent(self):
        with patch.object(install,"dependencies"), \
                patch.object(health,"installed_program",return_value=True), \
                patch.object(health,"probe",side_effect=[(0,""),(1,"LocalEntryNotFoundError"),(0,"")]) as probe:
            self.assertFalse(install.install("docling",True,"test"))
            self.assertEqual(probe.call_args_list[1],call("docling","models",formulas=True))
            state = health.current("docling")
            self.assertEqual(state["models"], "通过")
            self.assertEqual(state["test"], "成功")
            self.assertEqual(state["status"], "公式模型缺失")
