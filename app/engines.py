"""Adapters run in separate environments so their ML dependencies cannot collide."""
from pathlib import Path
import os
import re
import subprocess
import sys
import tempfile
import time
from readers import APP, IMAGES, HIDDEN, markdown

ROOT = APP.parent
PACKAGES = {
    "markitdown": "markitdown[docx,pptx,xlsx,pdf]>=0.1,<1",
    "docling": "docling>=2,<3",
    "mineru": "mineru>=4,<5",
}


def exe(name):
    return ROOT / "engines" / name / "Scripts" / ("mineru-kit.exe" if name == "mineru" else "python.exe")


def ready(name):
    return exe(name).is_file() and (exe(name).parent.parent / "installed.ok").is_file()


def enabled(value):
    return str(value).strip().lower() in {"1", "on", "true", "yes"}


def hub_roots():
    base = ROOT / "engines/models"
    default = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "huggingface"
    found = []
    for folder in (base, default):
        try:
            if any((folder / "hub").glob("models--*docling*")) and folder not in found:
                found.append(folder)
        except OSError:
            continue
    return found or [base]


def model_env(name, local):
    env = dict(os.environ, PYTHONUTF8="1", HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
    base = ROOT / "engines/models"
    # User settings (including HF_HUB_CACHE and DOCLING_ARTIFACTS_PATH) win.
    if not env.get("HF_HOME"):
        env["HF_HOME"] = str(hub_roots()[0] if name == "docling" else base)
    if name == "mineru":
        if not (env.get("MINERU_HOME") or env.get("MINERU_CONFIG") or (Path.home() / ".mineru").exists()):
            env["MINERU_HOME"] = str(base / "mineru")
        if local:
            env["MINERU_MODEL_SOURCE"] = "local"
    if local:
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    return env


def missing_model(name, detail):
    indicators = {
        "docling": ("localentrynotfounderror", "cannot find an appropriate cached snapshot",
                    "couldn't find them in the cached files", "outgoing traffic has been disabled"),
        "mineru": ("is not ready under", "mineru-kit models download", "requires model files that are not ready"),
    }
    return any(key in detail.lower() for key in indicators.get(name, ()))


_compat = set()


def convert_once(name, source, scratch, stopped, env):
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        out = Path(tmp) / "content.md"
        if name == "mineru":
            args = ["parse", str(source), "-o", str(out)]
            cmd = [str(exe(name)), *args]
        else:
            args = [str(source), str(out)]
            cmd = [str(exe(name)), "-B", "-I", str(APP / "convert.py"), name, *args]
        cfg = exe(name).parent.parent / "pyvenv.cfg"
        compat = (os.name=="nt" and sys.version_info[:2]==(3,12) and cfg.is_file()
                  and "3.12" in cfg.read_text(encoding="utf8"))
        # The bundled Windows launcher can hang waiting for a DLL error dialog.
        use_host = compat and (name in _compat or "codex-runtimes" in sys.executable.lower())
        commands = [] if use_host else [cmd]
        if compat:
            commands.append([sys.executable,"-B","-I","-S",str(APP/"isolated.py"),name,*args])
        with (Path(tmp) / "engine.log").open("w+b") as log:
            start = time.monotonic()
            for command in commands:
                p = subprocess.Popen(command, cwd=tmp, env=env, stdout=log, stderr=log, creationflags=HIDDEN)
                while p.poll() is None:
                    if stopped() or time.monotonic() - start > 1800:
                        p.kill()
                        p.wait()
                        if stopped():
                            raise InterruptedError()
                        raise TimeoutError(f"{name} 运行超过 30 分钟")
                    time.sleep(.25)
                if command is cmd and compat and (p.returncode & 0xffffffff) in (0xC0000142,0xC06D007E,0xC0000135):
                    _compat.add(name)
                    continue
                break
            if p.returncode or not out.is_file():
                log.seek(max(0, log.tell()-12000))
                detail = log.read().decode("utf8", "replace")
                raise RuntimeError(detail or f"退出码 {p.returncode}")
        return out.read_text(encoding="utf-8-sig")


def enhanced(name, source, blocks, scratch, stopped, *, offline=False, device="auto"):
    if not ready(name):
        raise RuntimeError(f"{name} 未安装。可选择本地基础版，或运行可选引擎安装工具。")
    local_only = offline or any(enabled(os.getenv(k)) for k in ("DOCDESK_OFFLINE", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"))
    if name == "mineru" and os.getenv("MINERU_MODEL_SOURCE", "").lower() == "local":
        local_only = True
    attempts = [model_env(name, True)]
    if name == "docling" and not any(os.getenv(k) for k in
            ("HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "DOCLING_ARTIFACTS_PATH")):
        attempts.extend(dict(attempts[0], HF_HOME=str(path)) for path in hub_roots()[1:])
    if not local_only and name in ("docling", "mineru"):
        attempts.append(model_env(name, False))
    for i, env in enumerate(attempts):
        if stopped():
            raise InterruptedError()
        if device=="cpu":
            env.update(CUDA_VISIBLE_DEVICES="-1", DOCLING_DEVICE="cpu", MINERU_DEVICE_MODE="cpu",
                       MINERU_MODEL_ONNX_DEVICE="cpu", LLAMA_ARG_N_GPU_LAYERS="0")
        try:
            text = convert_once(name, source, scratch, stopped, env)
            break
        except RuntimeError as exc:
            if i + 1 < len(attempts) and missing_model(name, str(exc)):
                continue
            if local_only and missing_model(name, str(exc)):
                raise RuntimeError(f"{name} 本地模型不完整，未允许联网补齐。"
                                   + (" (LocalEntryNotFoundError)" if "LocalEntryNotFoundError" in str(exc) else "")) from exc
            raise RuntimeError(f"{name} 转换失败。{str(exc)[-650:]}") from exc
    if name == "markitdown" and source.suffix.lower()==".pptx":
        parts = re.split(r"(?m)^<!-- Slide number: (\d+) -->\s*$",text)
        markdown(parts[0],blocks)
        for num, chunk in zip(parts[1::2],parts[2::2]):
            first = len(blocks)
            markdown(chunk,blocks)
            for block in blocks[first:]:
                block["page"]=int(num)
    else:
        markdown(text, blocks)
    if not blocks:
        raise ValueError(f"{name} 没有返回文本。")
