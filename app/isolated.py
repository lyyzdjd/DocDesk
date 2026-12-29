"""Windows venv launcher fallback. Run only under isolated CPython 3.12 with -S."""
import runpy
import site
import sys
from pathlib import Path

name, *args = sys.argv[1:]
if not sys.flags.isolated or not sys.flags.no_site or name not in {"docling","mineru","markitdown"}:
    raise RuntimeError("需要独立解释器环境")
app = Path(__file__).resolve().parent
home = app.parent / "engines" / name
if not (home / "installed.ok").is_file():
    raise RuntimeError("未找到安装标记")
sys.prefix = sys.exec_prefix = str(home)
site.addsitedir(str(home / "Lib/site-packages"))
if name == "mineru":
    sys.argv = ["mineru-kit", *args]
    from mineru.kit.main import main
    sys.exit(main())
sys.argv = [str(app / "convert.py"), name, *args]
runpy.run_path(sys.argv[0], run_name="__main__")
