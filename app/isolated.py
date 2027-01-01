"""Windows venv launcher fallback. Run only under isolated CPython 3.12 with -S."""
import runpy
import site
import sys
from pathlib import Path


def main():
    if not sys.flags.isolated or not sys.flags.no_site or len(sys.argv) < 2:
        raise RuntimeError("需要独立解释器环境")
    name, *args = sys.argv[1:]
    if name not in {"docling", "mineru", "markitdown"}:
        raise RuntimeError("未知引擎")
    app = Path(__file__).resolve().parent
    home = app.parent / "engines" / name
    if not (home / "installed.ok").is_file():
        raise RuntimeError("未找到安装标记")
    sys.prefix = sys.exec_prefix = str(home)
    site.addsitedir(str(home / "Lib/site-packages"))
    if name == "mineru":
        # Run MinerU's CLI as a module so its spawn-based PDF render workers can
        # re-import mineru.kit.main instead of executing this bootstrap again.
        sys.argv = ["mineru-kit", *args]
        runpy.run_module("mineru.kit.main", run_name="__main__", alter_sys=True)
        return 0
    sys.argv = [str(app / "convert.py"), name, *args]
    runpy.run_path(sys.argv[0], run_name="__main__")


# A spawned worker may load this bootstrap as __mp_main__ with engine arguments.
if __name__ == "__main__":
    sys.exit(main())
