"""Adapters run in separate environments so their ML dependencies cannot collide."""
from pathlib import Path
import json
from urllib.parse import urlsplit
import os
import re
import subprocess
import sys
import tempfile
import time
from readers import APP, IMAGES, HIDDEN, markdown

ROOT = APP.parent
SOURCES = json.loads((APP / "downloads.json").read_text(encoding="utf-8-sig"))
PACKAGES = {
    "markitdown": "markitdown[docx,pptx,xlsx,pdf]>=0.1,<1",
    # The rapidocr extra installs onnxruntime; without it Docling falls back to
    # its PyTorch OCR backend, which cannot load older pickled checkpoints on
    # current PyTorch versions and drops whole pages from the result.
    "docling": "docling[rapidocr]>=2,<3",
    "mineru": "mineru>=4,<5",
}
CPU_DEVICE_ENV = {
    "CUDA_VISIBLE_DEVICES": "-1",
    "DOCLING_DEVICE": "cpu",
    "MINERU_DEVICE_MODE": "cpu",
    "MINERU_MODEL_ONNX_DEVICE": "cpu",
    "LLAMA_ARG_N_GPU_LAYERS": "0",
}


def cpu_device_env(env):
    """Return a copy of ``env`` that forces an engine subprocess onto CPU."""
    return dict(env, **CPU_DEVICE_ENV)


def exe(name):
    return ROOT / "engines" / name / "Scripts" / ("mineru-kit.exe" if name == "mineru" else "python.exe")


def installed_program(name):
    """Eligibility to start the program, including a first run with model downloads."""
    home = exe(name).parent.parent
    try:
        marker = (home / "installed.ok").read_text(encoding="utf8").strip()
        if name == "docling":
            # Accept both the new marker and environments installed before the
            # rapidocr extra existed, but only once onnxruntime is present.
            if marker not in (PACKAGES[name], "docling>=2,<3"):
                return False
            if not (home / "Lib/site-packages/onnxruntime/__init__.py").is_file():
                return False
        elif marker != PACKAGES[name]:
            return False
        return (exe(name).is_file() and (home / "Scripts/python.exe").is_file()
                and (home / "Lib/site-packages" / name / "__init__.py").is_file())
    except (OSError, UnicodeError):
        return False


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
    # httpx builds all proxy transports even for offline cache lookups. If HTTP
    # and HTTPS already use the same web proxy, keep it for the fallback too.
    proxy = env.get("HTTPS_PROXY", "")
    if (name in ("docling", "mineru") and proxy.lower().startswith(("http://", "https://"))
            and proxy == env.get("HTTP_PROXY") and env.get("ALL_PROXY", "").lower().startswith("socks")):
        env["ALL_PROXY"] = proxy
    base = ROOT / "engines/models"
    if name == "docling":
        # Use built-in PyTorch CUDA operators. Optional Transformers Hub
        # kernels may trigger a second download even with all weights present.
        if local:
            env["USE_HUB_KERNELS"] = "0"
        else:
            env.setdefault("USE_HUB_KERNELS", "0")
    # User settings (including HF_HUB_CACHE and DOCLING_ARTIFACTS_PATH) win.
    if name == "docling" and os.name == "nt":
        # CUDA 13 wheels install DLLs separately. The isolated host interpreter
        # cannot discover the venv's NVIDIA directories via sysconfig.
        nvidia = ROOT / "engines/docling/Lib/site-packages/nvidia"
        folders = [nvidia / p for p in ("cu13/bin/x86_64", "cudnn/bin", "cusparselt/bin")]
        paths = [str(p) for p in folders if p.is_dir()]
        if paths:
            env["PATH"] = os.pathsep.join(paths + ([env["PATH"]] if env.get("PATH") else []))
    if not env.get("HF_HOME"):
        env["HF_HOME"] = str(hub_roots()[0] if name == "docling" else base)
    if name == "mineru":
        env["MINERU_TELEMETRY_DISABLED"] = "1"
        if not (env.get("MINERU_HOME") or env.get("MINERU_CONFIG") or (Path.home() / ".mineru").exists()):
            env["MINERU_HOME"] = str(base / "mineru")
        if local:
            env["MINERU_MODEL_SOURCE"] = "local"
    if local:
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    return env


def local_envs(name):
    env = model_env(name, True)
    yield env
    if name == "docling" and not any(os.getenv(k) for k in (
            "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "DOCLING_ARTIFACTS_PATH")):
        for path in hub_roots()[1:]:
            yield dict(env, HF_HOME=str(path))


def model_offline(name):
    return (any(enabled(os.getenv(k)) for k in ("DOCDESK_OFFLINE", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"))
            or (name == "mineru" and os.getenv("MINERU_MODEL_SOURCE", "").lower() == "local"))


def download_envs(name):
    """Each attempt inherits the original settings, never a previous mirror's credentials."""
    if name not in ("mineru", "docling") or model_offline(name):
        return
    base = model_env(name, False)
    key = "MINERU_MODEL_SOURCE" if name == "mineru" else "HF_ENDPOINT"
    if base.get(key):
        yield "自定义下载源", base
        return
    for source in SOURCES[name]:
        env = dict(base)
        env[key] = source
        if name == "mineru":
            label = {"modelscope":"ModelScope", "huggingface":"Hugging Face"}[source]
        else:
            label = urlsplit(source).hostname
            if source.rstrip("/") != "https://huggingface.co":
                # Only public weights are requested from third-party mirrors.
                env.update(HF_HUB_DISABLE_IMPLICIT_TOKEN="1", HF_HUB_DISABLE_XET="1")
                for token in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
                    env.pop(token, None)
        yield label, env


def source_error(name, detail):
    text = detail.lower()
    if any(s in text for s in ("permissionerror", "access is denied", "no space left", "disk full",
                                "cuda out of memory", "password required", "dll load failed")):
        return False
    return missing_model(name, text) or any(s in text for s in (
        "http", "connection", "network", "timed out", "timeout", "requesterror", "proxyerror",
        "download", "modelscope", "snapshot", "repositorynotfound", "invalid model", "checksum",
        "failed to fetch", "name resolution", "unreachable", "连接失败", "下载失败", "超时"))


def missing_model(name, detail):
    indicators = {
        "docling": ("localentrynotfounderror", "incompletesnapshoterror", "cannot find an appropriate cached snapshot",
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


# DocDesk paper checks R2
def enhanced(name, source, blocks, scratch, stopped, *, offline=False, device='auto', progress=None, formulas=False):
    if not installed_program(name):
        raise RuntimeError(f"{name} 未安装。可选择本地基础版，或运行可选引擎安装工具。")
    local_only = offline or model_offline(name)
    attempts = [(None, env) for env in local_envs(name)]
    if not local_only:
        attempts.extend(download_envs(name))
    for i, (label, env) in enumerate(attempts):
        if label and progress:
            progress(stage=f"{name} · 补齐模型并解析 · {label}")
        if stopped():
            raise InterruptedError()
        if device=="cpu":
            env = cpu_device_env(env)
        try:
            if name == "docling":
                env = dict(env, DOCDESK_ENRICH_FORMULA="1" if formulas else "0")
            text = convert_once(name, source, scratch, stopped, env)
            break
        except (RuntimeError, TimeoutError) as exc:
            retry = source_error(name, str(exc)) if label else missing_model(name, str(exc))
            if i + 1 < len(attempts) and (retry or (label and isinstance(exc, TimeoutError))):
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
