"""Install only missing optional components. Local environments are never recreated."""
from pathlib import Path
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import venv

from engines import ROOT, PACKAGES, exe, enabled, model_env

BASE = ROOT / "engines"
LABEL = {"markitdown": "MarkItDown", "docling": "Docling", "mineru": "MinerU"}


def installed(home):
    result = {}
    for info in (home / "Lib/site-packages").glob("*.dist-info"):
        if not (info / "METADATA").is_file():
            continue
        name, _, version = info.name[:-10].partition("-")
        if re.fullmatch(r"[A-Za-z0-9_.]+", name) and re.fullmatch(r"[A-Za-z0-9.+!_]+", version):
            result[re.sub(r"[-_.]+", "-", name.lower())] = version
    return result


def shared_versions(target):
    """Soft constraints for missing packages only. Never force a downgrade in place."""
    current = installed(BASE / target)
    versions = {}
    for other in ("docling", "markitdown", "mineru"):
        home = BASE / other
        if other != target and (home / "installed.ok").is_file():
            for key, version in installed(home).items():
                if key not in current and key not in PACKAGES:
                    versions.setdefault(key, version)
    return versions


def local_settings():
    env = dict(os.environ, PYTHONUTF8="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
               UV_CACHE_DIR=str(BASE / "uv-cache"), UV_PYTHON_INSTALL_DIR=str(BASE / "runtime"),
               PIP_CACHE_DIR=str(BASE / "pip-cache"))
    # Never turn an ordinary check into a full refresh or upgrade.
    for k in ("UV_UPGRADE", "UV_UPGRADE_PACKAGE", "UV_REINSTALL", "UV_REINSTALL_PACKAGE",
              "UV_REFRESH", "UV_REFRESH_PACKAGE", "UV_NO_CACHE", "PIP_UPGRADE",
              "PIP_NO_CACHE_DIR", "PIP_FORCE_REINSTALL", "PIP_IGNORE_INSTALLED"):
        env.pop(k, None)
    return env


def run(args, env):
    return subprocess.run([str(s) for s in args], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")


def require_ok(proc):
    if proc.returncode:
        raise RuntimeError(proc.stdout.strip()[-1400:] or f"命令退出码 {proc.returncode}")


def find_uv():
    path = shutil.which("uv") or Path.home() / ".local/bin/uv.exe"
    return str(path) if Path(path).is_file() else None


def python_source(uv, env, offline):
    known = BASE / "runtime/cpython-3.12-windows-x86_64-none/python.exe"
    if known.is_file():
        return str(known)
    # ChatGPT can run the installer with an interpreter unknown to PATH or the registry.
    if (sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 12)
            and sys.maxsize > 2**32):
        return sys.executable

    bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe"
    if env.get("DOCDESK_NO_BUNDLED") != "1" and bundled.is_file():
        probe = run([bundled, "-I", "-B", "-c",
                     "import sys; print(int(sys.version_info[:2] == (3,12) and sys.maxsize > 2**32))"], env)
        if not probe.returncode and probe.stdout.strip() == "1":
            return str(bundled)

    result = run([uv, "python", "find", "--offline", "--no-python-downloads",
                  "--no-project", "3.12"], env)
    if not result.returncode:
        return result.stdout.strip().splitlines()[-1]
    if offline or "no interpreter found" not in result.stdout.lower():
        require_ok(result)
    print("项目、当前解释器、ChatGPT 和系统均未找到适用的 Python 3.12，下载共享运行环境。", flush=True)
    require_ok(run([uv, "python", "install", "3.12", "--no-bin"], env))
    return "3.12"


def interpreter(name, uv, env, offline):
    home = BASE / name
    py = home / "Scripts/python.exe"
    if py.is_file():
        return py
    if home.exists() and any(home.iterdir()):
        raise RuntimeError(f"{home} 已有内容但缺少解释器，已保留原目录，请检查安装。")
    if uv:
        source = python_source(uv, env, offline)
        print(f"创建独立环境，使用 Python：{source}", flush=True)
        require_ok(run([uv, "venv", "--offline", "--no-python-downloads", "--python", source, home], env))
    else:
        venv.EnvBuilder(with_pip=True).create(home)
    return py


def caches(uv, env):
    yield env
    if not uv:
        return
    seen = {Path(env["UV_CACHE_DIR"]).absolute()}
    for raw in (os.getenv("UV_CACHE_DIR"), Path(os.getenv("LOCALAPPDATA", Path.home())) / "uv/cache"):
        if not raw:
            continue
        path = Path(raw).absolute()
        try:
            if path in seen or not path.is_dir() or not os.access(path, os.R_OK | os.W_OK):
                continue
        except OSError:
            continue
        seen.add(path)
        yield dict(env, UV_CACHE_DIR=str(path))


def resolve(name, py, uv, env, offline, constraint):
    if uv:
        cmd = [uv, "pip", "install", "--python", py, "--no-python-downloads", "--link-mode", "hardlink"]
        local = ["--offline"]
    else:
        cmd = [sys.executable, "-m", "pip", "--python", py, "install"]
        local = ["--no-index"]
    wheels = BASE / "wheels"
    if wheels.is_dir():
        cmd += ["--find-links", str(wheels)]
    pin = ["--constraint", constraint] if constraint else []
    # Try the project cache first. Only probe another cache if it already exists.
    conflict = ("no solution found", "resolutionimpossible", "conflicting dependencies",
                "could not find a version", "no matching distribution")
    miss = conflict + ("not found in the cache", "not available in the cache", "network connectivity is disabled",
                       "network is disabled", "offline mode", "not in cache", "not cached")
    for cache in caches(uv, env):
        for flags in ([pin, []] if pin else [[]]):
            proc = run(cmd + local + flags + [PACKAGES[name]], cache)
            if not proc.returncode:
                return "本地检查或缓存安装完成，无需下载"
            if not any(token in proc.stdout.lower() for token in miss):
                # Permission, interpreter and disk errors are not missing packages.
                require_ok(proc)
    if offline:
        require_ok(proc)
    print("本地无法满足全部依赖，允许安装器联网补齐缺项。", flush=True)
    proc = run(cmd + pin + [PACKAGES[name]], env)
    if proc.returncode and pin and any(token in proc.stdout.lower() for token in conflict):
        proc = run(cmd + [PACKAGES[name]], env)
    require_ok(proc)
    return "已完成缺项安装"


def check(name, py, uv, env):
    cmd = ([uv, "pip", "check", "--offline", "--no-python-downloads", "--python", py]
           if uv else [sys.executable, "-m", "pip", "--python", py, "check"])
    require_ok(run(cmd, env))
    if name not in installed(BASE / name) or not exe(name).is_file():
        raise RuntimeError("缺少引擎包或启动文件，请检查安装目录。")


def install(name, offline=False):
    env = local_settings()
    uv = find_uv()
    offline = offline or any(enabled(env.get(x)) for x in ("DOCDESK_OFFLINE","UV_OFFLINE","PIP_NO_INDEX"))
    print(f"\n{LABEL[name]} · 检查已安装版本、共用依赖和本地缓存", flush=True)
    py = interpreter(name, uv, env, offline)
    marker = BASE / name / "installed.ok"
    before = installed(BASE / name)
    pins = shared_versions(name)
    (ROOT / ".jobs").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / ".jobs") as d:
        constraint = Path(d) / "reuse.txt"
        constraint.write_text("".join(f"{p}=={v}\n" for p,v in sorted(pins.items())), encoding="utf8")
        status = resolve(name, py, uv, env, offline, constraint if pins else None)
    check(name, py, uv, env)
    after = installed(BASE / name)
    if before != after or not marker.is_file() or marker.read_text(encoding="utf8") != PACKAGES[name]:
        probe = {
            "docling": [py, "-B", "-I", "-c", "from docling.document_converter import DocumentConverter"],
            "markitdown": [py, "-B", "-I", "-c", "from markitdown import MarkItDown"],
            "mineru": [exe(name), "parse", "--help"],
        }[name]
        require_ok(run(probe, model_env(name, True)))
        marker.write_text(PACKAGES[name], encoding="utf8")
    print(f"{LABEL[name]} {after[name]} · {status}，依赖检查通过。", flush=True)


def main():
    cli = argparse.ArgumentParser(description="DocDesk 优先本地安装")
    cli.add_argument("engine", nargs="?", choices=[*PACKAGES, "all"])
    cli.add_argument("--offline", action="store_true", help="只使用本地环境、缓存和 wheels")
    args = cli.parse_args()
    names = list(PACKAGES)
    if not args.engine:
        print("优先复用本机环境和缓存，仅缺少依赖时联网。不会主动升级。")
        print("1. MarkItDown   2. Docling   3. MinerU   4. 全部   5. 全部（仅本地）")
        choice = input("请选择编号，其他键退出 > ").strip()
        if choice not in ("1","2","3","4","5"):
            return 0
        args.offline |= choice == "5"
        args.engine = "all" if choice in ("4","5") else names[int(choice)-1]
    errors = []
    for name in names if args.engine == "all" else [args.engine]:
        try:
            install(name, args.offline)
        except Exception as error:
            print(name, error)
            errors.append(name)
    if errors:
        print("未完成，请查看上方提示。", ", ".join(errors))
        return 1
    print("检查完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
