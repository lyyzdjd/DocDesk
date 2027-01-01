"""Install only missing optional components. Local environments are never recreated."""
from pathlib import Path
import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import venv
from contextlib import contextmanager

from engines import ROOT, PACKAGES, SOURCES, exe, enabled, missing_model
import engine_health as health
from resources import engine_slot

BASE = ROOT / "engines"
LABEL = {"markitdown": "MarkItDown", "docling": "Docling", "mineru": "MinerU"}
CACHE_KEEP = {".gitignore", "CACHEDIR.TAG", ".lock"}
_LAST_INSTALL = {}


class CacheBusyError(OSError):
    """The uv cache lock is held by another installer/download process."""


@contextmanager
def _cache_lock(cache, stop):
    """Hold the same ``.lock`` uv uses so no installer touches entries we delete.

    uv's cache operations take an exclusive lock on ``<cache>/.lock``. Wait a
    short bounded time while checking stop, then report the cache as in use
    instead of deleting files underneath a running resolver.
    """
    lock = cache / ".lock"
    if lock.is_symlink() or lock.is_junction() or (lock.exists() and not lock.is_file()):
        raise ValueError("uv 缓存锁路径不是普通文件，已停止清理")
    try:
        handle = open(lock, "a+b")
    except OSError as exc:
        raise CacheBusyError("uv 缓存正被其他安装、下载或修复操作使用，已跳过清理") from exc
    locked = False
    try:
        try:
            timeout = max(0.0, float(os.getenv("DOCDESK_CACHE_LOCK_TIMEOUT", "2")))
        except ValueError:
            timeout = 2.0
        deadline = time.monotonic() + timeout
        while True:
            if stop():
                raise InterruptedError("已请求停止缓存清理")
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CacheBusyError(
                        "uv 缓存正被其他安装、下载或修复操作使用，已跳过清理；稍后可重试") from exc
                time.sleep(min(0.1, remaining))
        if stop():
            raise InterruptedError("已请求停止缓存清理")
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


class ResolveResult(str):
    """Installer message that carries whether the project cache was actually used."""

    def __new__(cls, message, *, project_cache=False):
        result = super().__new__(cls, message)
        result.project_cache = bool(project_cache)
        return result


def _remove_cache_entry(path, stop=None):
    """Remove one entry without following links and with cooperative stops."""
    stop = stop or health.stopped
    if stop():
        raise InterruptedError("已停止缓存清理")
    if path.is_junction():
        os.rmdir(path)
    elif path.is_symlink():
        os.unlink(path)
    elif path.is_dir():
        def retry(func, target):
            if stop():
                raise InterruptedError("已停止缓存清理")
            chmod_error = None
            try:
                os.chmod(target, stat.S_IWRITE)
            except OSError as exc:
                chmod_error = exc
            if stop():
                raise InterruptedError("已停止缓存清理")
            try:
                func(target)
            except OSError as exc:
                raise chmod_error or exc

        try:
            with os.scandir(path) as items:
                children = [Path(item.path) for item in items]
        except PermissionError:
            if stop():
                raise InterruptedError("已停止缓存清理")
            os.chmod(path, stat.S_IWRITE)
            with os.scandir(path) as items:
                children = [Path(item.path) for item in items]
        for child in children:
            if stop():
                raise InterruptedError("已停止缓存清理")
            _remove_cache_entry(child, stop)
        if stop():
            raise InterruptedError("已停止缓存清理")
        retry(os.rmdir, path)
    else:
        if stop():
            raise InterruptedError("已停止缓存清理")
        try:
            os.unlink(path)
        except PermissionError:
            if stop():
                raise InterruptedError("已停止缓存清理")
            os.chmod(path, stat.S_IWRITE)
            if stop():
                raise InterruptedError("已停止缓存清理")
            os.unlink(path)


def _cache_exclusive_bytes(entries, stop=None):
    """Bytes referenced only by the entries being removed, not by installed venvs."""
    stop = stop or health.stopped
    files = {}

    def add(stat_result):
        row = files.setdefault((stat_result.st_dev, stat_result.st_ino),
                               [stat_result.st_size, 0, stat_result.st_nlink])
        row[1] += 1

    def walk(folder):
        if stop():
            raise InterruptedError("已停止缓存清理")
        with os.scandir(folder) as items:
            for item in items:
                if stop():
                    raise InterruptedError("已停止缓存清理")
                path = Path(item.path)
                if item.is_symlink() or path.is_junction():
                    continue
                if item.is_dir(follow_symlinks=False):
                    walk(path)
                else:
                    # Windows DirEntry.stat(follow_symlinks=False) 不带真实 inode 和链接数。
                    add(os.stat(item.path, follow_symlinks=False))

    for entry in entries:
        if stop():
            raise InterruptedError("已停止缓存清理")
        if entry.is_junction() or entry.is_symlink():
            continue
        if entry.is_dir():
            walk(entry)
        else:
            add(entry.stat(follow_symlinks=False))
    return sum(size for size, refs, links in files.values() if refs == links)


def clean_cache():
    """Remove the project's uv cache; installed engines keep their hard-linked files.

    The uv cache lock is held across statistics and deletion so installers,
    downloads and repairs never race with us. Stop requests abort before the
    next deletion; already removed entries remain resumable.
    """
    stop = health.stopped
    if stop():
        raise InterruptedError("已请求停止缓存清理")
    cache = BASE / "uv-cache"
    if not cache.exists() and not cache.is_symlink():
        return 0
    if (cache.is_symlink() or cache.is_junction() or not cache.is_dir()
            or not (cache / "CACHEDIR.TAG").is_file()
            or cache.resolve() != ROOT.resolve() / "engines" / "uv-cache"):
        raise ValueError("uv 缓存目录不是本项目的缓存或路径为链接，已停止清理")
    with _cache_lock(cache, stop):
        if stop():
            raise InterruptedError("已停止缓存清理")
        entries = [p for p in cache.iterdir() if p.name not in CACHE_KEEP]
        freed = _cache_exclusive_bytes(entries, stop)
        if stop():
            raise InterruptedError("已停止缓存清理")
        for entry in entries:
            if stop():
                raise InterruptedError("已停止缓存清理")
            _remove_cache_entry(entry)
        if stop():
            raise InterruptedError("已停止缓存清理")
        return freed


def _size_text(value):
    if value >= 1 << 30:
        return f"{value / (1 << 30):.2f} GiB"
    if value >= 1 << 20:
        return f"{value / (1 << 20):.1f} MiB"
    if value >= 1 << 10:
        return f"{value / (1 << 10):.1f} KiB"
    return f"{value} B"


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
    project_cache_dir = (BASE / "uv-cache").resolve()
    for cache in caches(uv, env):
        cache_dir = cache.get("UV_CACHE_DIR", "")
        try:
            used_project_cache = bool(uv) and Path(cache_dir).resolve() == project_cache_dir
        except OSError:
            used_project_cache = False
        for flags in ([pin, []] if pin else [[]]):
            proc = run(cmd + local + flags + [PACKAGES[name]], cache)
            if not proc.returncode:
                return ResolveResult("本地检查或缓存安装完成，无需下载",
                                      project_cache=used_project_cache)
            if not any(token in proc.stdout.lower() for token in miss):
                # Permission, interpreter and disk errors are not missing packages.
                require_ok(proc)
    if offline:
        require_ok(proc)
    print("本地无法满足全部依赖，允许安装器联网补齐缺项。", flush=True)
    keys = ("UV_INDEX", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_EXTRA_INDEX_URL") if uv else (
        "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL")
    indexes = [None] if any(env.get(k) for k in keys) else SOURCES["pypi"]
    for index in indexes:
        flags = ["--index-url", index] if index else []
        print("  依赖下载源 · " + (index or "自定义下载源"), flush=True)
        proc = run(cmd + flags + pin + [PACKAGES[name]], env)
        if proc.returncode and pin and any(token in proc.stdout.lower() for token in conflict):
            proc = run(cmd + flags + [PACKAGES[name]], env)
        if not proc.returncode:
            # Online uv installs use the project UV_CACHE_DIR (pip has its own
            # cache and must not authorize deleting the uv cache).
            return ResolveResult("已完成缺项安装", project_cache=bool(uv))
        if any(s in proc.stdout.lower() for s in ("permission denied", "access denied", "no space left",
                                                "disk full", "winerror 5", "winerror 112")):
            break
    require_ok(proc)


def check(name, py, uv, env):
    cmd = ([uv, "pip", "check", "--offline", "--no-python-downloads", "--python", py]
           if uv else [sys.executable, "-m", "pip", "--python", py, "check"])
    require_ok(run(cmd, env))
    if name not in installed(BASE / name) or not exe(name).is_file():
        raise RuntimeError("缺少引擎包或启动文件，请检查安装目录。")
    if name == "docling" and "onnxruntime" not in installed(BASE / name):
        raise RuntimeError("Docling 缺少 OCR 运行库 onnxruntime，请先运行依赖安装修复。")


def compatible(name, packages):
    version = packages.get(name, "")
    # Keep this in sync with the bounded major versions in PACKAGES.
    bounds = {"mineru": 4, "docling": 2, "markitdown": 0}
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)*(?:\.post\d+)?", version):
        return False
    major, minor = map(int, version.split(".")[:2])
    return major == bounds[name] and (name != "markitdown" or (minor >= 1 and
           all(k in packages for k in ("pdfplumber", "mammoth", "openpyxl", "pandas", "python-pptx"))))


def dependencies(name, repair, offline):
    env = local_settings()
    uv = find_uv()
    offline = offline or any(enabled(env.get(x)) for x in ("DOCDESK_OFFLINE","UV_OFFLINE","PIP_NO_INDEX"))
    home = BASE / name
    py = home / "Scripts/python.exe"
    marker = home / "installed.ok"
    packages = installed(home)
    valid = False
    project_cache = False
    if py.is_file() and exe(name).is_file() and compatible(name, packages):
        try:
            check(name, py, uv, env)
            valid = True
        except RuntimeError:
            if not repair:
                raise
    if not valid:
        if not repair:
            raise RuntimeError("缺少兼容的引擎、解释器或依赖，请先运行依赖安装。")
        py = interpreter(name, uv, env, offline)
        pins = shared_versions(name)
        with tempfile.TemporaryDirectory(dir=ROOT / ".jobs") as d:
            constraint = Path(d) / "reuse.txt"
            constraint.write_text("".join(f"{p}=={v}\n" for p,v in sorted(pins.items())), encoding="utf8")
            result = resolve(name, py, uv, env, offline, constraint if pins else None)
            print(result, flush=True)
            # A plain string from a test/legacy resolver has no source record:
            # treat it as unknown and keep the cache.
            project_cache = bool(getattr(result, "project_cache", False))
        check(name, py, uv, env)
        packages = installed(home)
        if not compatible(name, packages):
            raise RuntimeError("依赖版本或可选组件不匹配。")
    with engine_slot(name, health.stopped):
        code, detail = health.probe(name, "deps")
    if code:
        raise RuntimeError(detail[-650:])
    if not marker.is_file() or marker.read_bytes() != PACKAGES[name].encode():
        marker.write_text(PACKAGES[name], encoding="utf8")
    print(f"  程序依赖通过 · {packages[name]}" + (" · 已复用现有环境" if valid else ""), flush=True)
    # Only an actual dependency install/repair can produce new files in the
    # project uv cache. The health/probe-only runs never invoke the resolver.
    return {"repaired": not valid, "project_cache": bool(not valid and project_cache)}


def diagnostic(detail):
    if "IncompleteSnapshotError" in detail and "model.safetensors" in detail:
        return "Docling 的版面模型文件 model.safetensors 缺失或不完整。"
    if "missing or invalid: .mineru_complete" in detail:
        return "MinerU 视觉模型未完整下载或未通过验证。"
    if "缺失或损坏" in detail:
        return detail[-1000:]
    return next((line.strip()[:550] for line in reversed(detail.splitlines()) if line.strip()), "未提供错误详情")


def inspect_models(name, download, offline, *, formulas=False):
    if name == "markitdown":
        return health.NO_MODEL
    extra = {"formulas": True} if formulas else {}
    code, detail = health.probe(name, "models", **extra)
    if not code:
        return health.PASS
    missing = (name == "mineru" and code == 2) or missing_model(name, detail) or any(
        token in detail.lower() for token in ("filenotfounderror", "artifacts not found", "missing model"))
    if not missing:
        print("  模型检查异常 · " + diagnostic(detail), flush=True)
        return "检查失败"
    print("  本地模型缺项 · " + diagnostic(detail), flush=True)
    if download and not offline and not health.model_offline(name):
        print("  开始补齐缺失模型，首次下载可能需要数 GB。", flush=True)
        code, detail = health.probe(name, "download", **extra)
        if code:
            print("  下载失败 · " + diagnostic(detail), flush=True)
        # A successful downloader exit alone is never proof that offline parsing works.
        return inspect_models(name, False, True, **extra)
    if download:
        print("  离线设置生效，已跳过下载。", flush=True)
    return "不完整" if name == "mineru" else "缺失"


def install(name, offline=False, action="install"):
    _LAST_INSTALL.pop(name, None)
    (ROOT / ".jobs").mkdir(exist_ok=True)
    print(f"\n{LABEL[name]} · 检查程序依赖", flush=True)
    dep_info = {"repaired": False, "project_cache": False}
    try:
        dep_info = dependencies(name, action in ("install", "setup"), offline) or dep_info
    except InterruptedError:
        raise
    except Exception as exc:
        state = dict(deps="失败" if exe(name).exists() else "未安装", test="未测试",
                     models=health.NO_MODEL if name=="markitdown" else "待检查")
        if name == "docling":
            state["formulas"] = "待检查"
        health.save(name, state)
        raise RuntimeError(f"程序依赖失败 · {exc}") from exc
    # A changed environment invalidates any earlier sample conversion.
    state = health.current(name)
    state["deps"] = health.PASS
    try:
        with engine_slot(name, health.stopped):
            print("  检查模型完整性…", flush=True)
            previous = state["models"]
            old_formulas = state.get("formulas")
            state["models"] = "检查失败"
            state["models"] = inspect_models(name, action in ("download", "setup"), offline)
            print("  模型完整性 · " + state["models"], flush=True)
            if name == "docling":
                state["formulas"] = "待检查"
                if state["models"] == health.PASS:
                    print("  单独验证 Docling 公式增强模型…", flush=True)
                    state["formulas"] = inspect_models(name, action in ("download", "setup"),
                                                       offline, formulas=True)
                print("  公式增强 · " + state["formulas"], flush=True)
            if state["models"] != previous or state.get("formulas") != old_formulas:
                state["test"] = "未测试"
                if name == "docling":
                    state["sample_device"] = ""
            if action in ("test", "setup"):
                print("  使用样例 PDF 离线测试实际解析…", flush=True)
                state["test"] = "失败"
                if name == "docling":
                    state["sample_device"] = ""
                if name == "docling" and state["formulas"] == health.PASS:
                    print("  样例测试已启用公式增强。", flush=True)
                    code, detail = health.probe(name, "test", formulas=True)
                else:
                    code, detail = health.probe(name, "test")
                if not code:
                    state["test"] = "成功"
                    if name == "docling":
                        state["sample_device"] = next((v for v in ("CUDA", "CPU")
                            if "DOCDESK_SAMPLE_DEVICE=" + v in detail.splitlines()), "")
                        if state["sample_device"]:
                            print("  Docling 样例实际设备 · " + state["sample_device"], flush=True)
                else:
                    print("  解析失败 · " + diagnostic(detail), flush=True)
    except InterruptedError:
        state.update(models="待检查" if name!="markitdown" else health.NO_MODEL, test="未测试")
        raise
    finally:
        health.save(name, state)
        print(f"  {LABEL[name]} · 程序依赖 {state['deps']} | 模型完整性 {state['models']} | "
              f"实际解析 {state['test']} | {health.summary(state)}", flush=True)
    if action in ("test", "setup"):
        success = health.summary(state) == "引擎已就绪"
    else:
        success = action == "install" or (state["models"] in (health.PASS, health.NO_MODEL)
                                           and state.get("formulas", health.PASS) == health.PASS)
    if success:
        _LAST_INSTALL[name] = {"action": action, "repaired": bool(dep_info.get("repaired")),
                               "project_cache": bool(dep_info.get("project_cache"))}
    return success


def main():
    cli = argparse.ArgumentParser(description="DocDesk 优先本地安装")
    cli.add_argument("engine", nargs="?", choices=[*PACKAGES, "all"])
    cli.add_argument("--offline", action="store_true", help="只使用本地环境、缓存和 wheels")
    cli.add_argument("--action", choices=["install","models","download","test","setup"], default="install")
    cli.add_argument("--keep-cache", action="store_true",
                     help="成功后保留 engines\\uv-cache，便于之后离线重装或修复")
    args = cli.parse_args()
    names = list(PACKAGES)
    if not args.engine:
        print("1. MarkItDown   2. Docling   3. MinerU   4. 全部   5. 全部（仅本地）")
        print("1–5 安装或复用依赖，并离线检查模型。不会主动下载模型。")
        print("6. 检查所有引擎模型完整性\n7. 下载并补齐缺失模型\n8. 执行实际解析测试\n9. 一键安装依赖、补齐模型并验证")
        print("7 和 9 允许联网下载，模型可能需要数 GB。离线设置始终优先。")
        print("仅安装或修复依赖成功后自动清理项目 uv 缓存；纯检查、下载模型和样例测试保留缓存。")
        choice = input("请选择编号，其他键退出 > ").strip()
        if choice not in tuple("123456789"):
            return 0
        args.offline |= choice == "5"
        args.engine = names[int(choice)-1] if choice in "123" else "all"
        args.action = {"6":"models","7":"download","8":"test","9":"setup"}.get(choice, "install")
    errors = []
    completed = []
    for name in names if args.engine == "all" else [args.engine]:
        try:
            if health.stopped():
                raise InterruptedError()
            _LAST_INSTALL.pop(name, None)
            if not install(name, args.offline, args.action):
                errors.append(name)
            else:
                # A real installer records whether it repaired dependencies.
                # Tests/embedders that replace install() keep the historical
                # cleanup-on-success behavior.
                completed.append(_LAST_INSTALL.get(name, {"repaired": False, "project_cache": False}))
        except InterruptedError:
            print("操作已停止。已完成的安装和模型文件保留。")
            return 2
        except Exception as error:
            print(LABEL[name], error, flush=True)
            errors.append(name)
    if errors:
        print("未通过所选检查，请查看上方提示。", ", ".join(errors))
        return 1
    if args.action not in ("install", "setup"):
        print("本次仅检查、补齐模型或执行样例测试，已保留项目 uv 缓存。")
    elif args.keep_cache:
        print("已保留项目 uv 缓存（--keep-cache）。", flush=True)
    elif any(info.get("repaired") and info.get("project_cache") for info in completed):
        try:
            freed = clean_cache()
        except InterruptedError:
            print("操作已停止。剩余 uv 缓存已保留，稍后可重试清理。", flush=True)
            return 2
        except CacheBusyError as exc:
            print(f"uv 缓存未清理 · {exc}", flush=True)
        except (OSError, ValueError) as exc:
            print(f"uv 缓存未清理 · {exc}", flush=True)
        else:
            if freed:
                print(f"已清理项目 uv 缓存，新增可用约 {_size_text(freed)}；"
                      "之后修复或升级依赖需要时可重新下载。", flush=True)
            else:
                print("项目 uv 缓存已清理，没有可释放的独立文件。", flush=True)
    elif any(info.get("repaired") for info in completed):
        print("本次依赖来自外部缓存或来源未知（未写入项目 uv 缓存），已保留项目 uv 缓存。", flush=True)
    else:
        print("本次未实际安装或修复依赖（未生成新的项目 uv 缓存），已保留项目 uv 缓存。", flush=True)
    print("所选操作完成。")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8", line_buffering=True)
    sys.stderr.reconfigure(encoding="utf8")
    sys.exit(main())
