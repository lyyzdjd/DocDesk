"""Run a named DocDesk entry point using checked, project-local packages."""
import runpy
import site
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
if sys.flags.no_site:
    prefix = here.parent / ".venv"
    sys.prefix = sys.exec_prefix = str(prefix)
    site.addsitedir(str(prefix / "Lib/site-packages"))
sys.path.insert(0, str(here))
entry = sys.argv.pop(1)
if entry == "check":
    import docx, openpyxl, pptx, PIL.Image, pdfplumber, pypdfium2
    if not hasattr(docx.document.Document, "iter_inner_content"):
        raise RuntimeError("python-docx >= 1.2 required")
elif entry in {"manage","parse","install"}:
    sys.argv[0] = str(here / (entry+".py"))
    runpy.run_path(sys.argv[0], run_name="__main__")
else:
    raise SystemExit("Unknown command")
