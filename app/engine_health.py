"""Offline checks and cached outcomes for DocDesk's optional engines."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time

from engines import (ROOT, exe, installed_program, model_env, local_envs, model_offline,
                     download_envs, missing_model, source_error, cpu_device_env)
from resources import active_device_mode
from readers import APP, HIDDEN

NO_MODEL = "无需独立模型"
PASS = "通过"


def sample_pdf(path):
    """One text page using a standard PDF font. No extra installation or user input."""
    text = b"BT /F1 24 Tf 65 700 Td (DocDesk sample 4729) Tj 0 -50 Td (Document conversion test) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    data = bytearray(b"%PDF-1.4\n")
    xref = bytearray(b"xref\n0 6\n0000000000 65535 f \n")
    for i, obj in enumerate(objects, 1):
        xref.extend(b"%010d 00000 n \n" % len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (i, obj))
    path.write_bytes(data + xref + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(data))


def stopped():
    path = os.getenv("DOCDESK_INSTALL_STOP")
    return bool(path and Path(path).is_file())


def run_probe(name, action, env):
    if stopped():
        raise InterruptedError("已停止。")
    if active_device_mode() == "cpu":
        env = cpu_device_env(env)
    home = exe(name).parent.parent
    cfg = home / "pyvenv.cfg"
    compat = (sys.version_info[:2] == (3, 12) and cfg.is_file() and "3.12" in cfg.read_text(encoding="utf8"))
    commands = [[str(home / "Scripts/python.exe"), "-B", "-I"]]
    if compat:
        if "codex-runtimes" in sys.executable.lower():
            commands.clear()
        commands.append([sys.executable, "-B", "-I", "-S"])
    env = dict(env, CI="1", PYTHONUNBUFFERED="1")
    if name=="docling" and action=="download":
        env.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
        env.setdefault("HF_HUB_ETAG_TIMEOUT", "20")
    with tempfile.TemporaryDirectory() as folder:
        args = [str(APP / "engine_probe.py"), name, action]
        if action == "test":
            sample_pdf(Path(folder) / "sample.pdf")
            args.append(folder)
        for cmd in commands:
            with tempfile.TemporaryFile() as log:
                start = time.monotonic()
                report = 10
                with subprocess.Popen(cmd + args, cwd=folder, env=env, stdout=log,
                                      stderr=subprocess.STDOUT, creationflags=HIDDEN) as proc:
                    while True:
                        try:
                            code = proc.wait(timeout=1)
                            break
                        except subprocess.TimeoutExpired:
                            seconds = int(time.monotonic() - start)
                            if stopped():
                                proc.kill()
                                raise InterruptedError("已停止验证或模型下载。")
                            if seconds < report:
                                continue
                            report = seconds + 10
                            if action != "download" and seconds >= (600 if action == "test" else 300):
                                proc.kill()
                                raise TimeoutError(f"{name} 检查超时（{seconds} 秒）")
                            print(f"  {name} · {'正在补齐模型' if action=='download' else '正在验证'} · 已用 {seconds} 秒", flush=True)
                log.seek(max(0, log.tell() - 8000))
                detail = log.read().decode("utf8", "replace").replace("\r", "").strip()
            if (code & 0xffffffff) not in (0xC0000142, 0xC06D007E, 0xC0000135):
                break
    if action == "test" and not code and "DOCDESK_SAMPLE_OK" not in detail.splitlines():
        return 1, "引擎退出，但样例文字未通过校验。"
    return code, detail or (f"进程退出码 {code}" if code else "")


def probe(name, action, *, formulas=False):
    forced_cpu = active_device_mode() == "cpu"

    def run(env):
        if forced_cpu:
            env = cpu_device_env(env)
        if name == "docling":
            env = dict(env, DOCDESK_ENRICH_FORMULA="1" if formulas else "0")
        return run_probe(name, action, env)

    if action == "download":
        if model_offline(name):
            raise RuntimeError("已设置离线模式，未下载模型。")
        code, detail = 1, "未配置下载源"
        sources = list(download_envs(name))
        if name == "docling" and formulas:
            # Formula weights are a separate repository. Keep explicit endpoints.
            sources.sort(key=lambda source: source[0] != "huggingface.co")
        for label, env in sources:
            print(f"  {name} · 正在使用 {label} 下载模型", flush=True)
            code, detail = run(env)
            if not code or (code != 2 and not source_error(name, detail)):
                return code, detail
            print(f"  {label} 未能补齐模型。", flush=True)
        return code, detail
    for env in local_envs(name):
        code, detail = run(env)
        if not code or not missing_model(name, detail):
            break
    return code, detail


def model_roots(name):
    if name == "mineru":
        env = model_env(name, True)
        home = Path(env.get("MINERU_HOME") or Path.home() / ".mineru")
        yield home / "models"
        yield Path(env.get("MINERU_CONFIG") or home / "config.yaml")
    elif name == "docling":
        if os.getenv("DOCLING_ARTIFACTS_PATH"):
            yield Path(os.environ["DOCLING_ARTIFACTS_PATH"])
        else:
            for env in local_envs(name):
                hub = Path(env.get("HF_HUB_CACHE") or env.get("HUGGINGFACE_HUB_CACHE") or Path(env["HF_HOME"]) / "hub")
                yield from hub.glob("models--docling-project--*")
        yield exe(name).parent.parent / "Lib/site-packages/rapidocr/models"


def stamp(name):
    """Invalidate successful tests when the installation, model files or probe change."""
    home = exe(name).parent.parent
    packages = home / "Lib/site-packages"
    digest = hashlib.sha256()
    def record(path):
        try:
            st = path.stat()
            key = (str(path), st.st_size, st.st_mtime_ns)
        except OSError:
            key = (str(path), None)
        digest.update(repr(key).encode())
    for path in (exe(name), home/"Scripts/python.exe", home/"installed.ok", home/"pyvenv.cfg",
                 APP/"engine_probe.py", APP/"convert.py", APP/"engine_health.py", APP/"install.py",
                 APP/"engines.py", packages/name/"__init__.py"):
        record(path)
    for path in sorted(packages.glob("*.dist-info/METADATA")):
        record(path)
        record(path.with_name("RECORD"))
    # Local fixes to engine modules need not touch package metadata. Include
    # source contents even for an in-place edit preserving size and timestamp.
    for path in sorted((packages / name).rglob("*.py")):
        record(path)
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    for root in sorted(model_roots(name)):
        record(root)
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file() and path.suffix not in (".log", ".lock"):
                    record(path)
    return digest.hexdigest()


def summary(state):
    if state["deps"] != PASS:
        return "依赖异常" if state["deps"] == "失败" else state["deps"]
    if state["models"] not in (PASS, NO_MODEL):
        return "模型" + state["models"]
    if state.get("formulas", PASS) != PASS and state["test"] != "失败":
        return "公式模型" + state["formulas"]
    return {"成功":"引擎已就绪", "失败":"解析失败"}.get(state["test"], "待解析测试")


def current(name):
    state = dict(deps="待检查" if exe(name).exists() else "未安装",
                 models=NO_MODEL if name=="markitdown" else "待检查", test="未测试")
    if name == "docling":
        state["formulas"] = "待检查"
        state["sample_device"] = ""
    try:
        saved = json.loads((ROOT/".jobs"/(name+".health.json")).read_text(encoding="utf8"))
        if (saved["stamp"] == stamp(name) and (saved.get("models")==NO_MODEL) == (name=="markitdown")
                and (saved["deps"] != PASS or installed_program(name))
                and all(isinstance(saved.get(k, "" if k=="sample_device" else None), str) for k in state)):
            state.update({k:saved[k] for k in state if k in saved})
    except (KeyError, ValueError, TypeError, OSError):
        pass
    state["status"] = summary(state)
    return state


def save(name, state):
    dest = ROOT / ".jobs"
    dest.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=dest, delete=False, encoding="utf8") as f:
        json.dump(dict(state, status=summary(state), stamp=stamp(name)), f, ensure_ascii=False)
    os.replace(f.name, dest/(name+".health.json"))
