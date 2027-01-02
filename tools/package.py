"""Build a small Windows source release from reviewed files only."""
import argparse
import hashlib
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
VERSION = (ROOT / "VERSION").read_text(encoding="ascii").strip()
FILES = """
.gitattributes .gitignore .github/workflows/windows.yml
README.md README.en.md 使用说明.md CHANGELOG.md THIRD_PARTY_NOTICES.md LICENSE
VERSION requirements.txt requirements-dev.txt
Setup.cmd Manage.cmd 启动文档解析.cmd 安装可选引擎.cmd 解析.cmd
app/analysis_v2.py app/figures.py app/paper.py app/paper_flow.py app/pdf_cleanup.py app/pdf_source.py app/convert.py app/Desktop.cs app/dispatch.py app/downloads.json app/engines.py app/engine_probe.py app/engine_health.py app/host.py
app/install.py app/isolated.py app/launch.ps1 app/manage.py app/Manager.cs app/ocr.ps1
app/parse.py app/preview.html app/readers.py app/resources.py app/reuse.py app/runtime.ps1 app/start.ps1
assets/DocDesk.ico assets/mark.png assets/desktop.png
tests/test_downloads.py tests/test_engine_health.py tests/test_pipeline.py tests/test_paper_fix.py tests/test_v2.py tests/test_release.py
tests/test_221.py
tools/package.py tools/benchmark.py
""".split()


def build(output, repository="", tag=""):
    if not re.fullmatch(r"\d+\.\d+\.\d+", VERSION) or (tag and tag != "v"+VERSION):
        raise ValueError("Git tag must match v" + VERSION)
    if repository and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}",repository):
        raise ValueError("Use owner/repo")
    contents = {}
    for name in FILES:
        path = ROOT / name
        if path.resolve(strict=True) != path:
            raise ValueError("Unexpected path redirection: " + name)
        contents[name] = path.read_bytes()
    if b"{{APP_VERSION}}" not in contents["app/preview.html"]:
        raise ValueError("Preview must use the batch app_version")
    if not contents["CHANGELOG.md"].decode("utf8").startswith(f"# DocDesk {VERSION} · "):
        raise ValueError("First CHANGELOG entry must match VERSION")
    if not contents["使用说明.md"].decode("utf8").startswith(f"# DocDesk {VERSION} · "):
        raise ValueError("User guide must match VERSION")
    if repository:
        contents["REPOSITORY"] = (repository+"\n").encode("ascii")
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"DocDesk-v{VERSION}-Windows.zip"
    with ZipFile(target, "w") as archive:
        for name, data in sorted(contents.items()):
            item = ZipInfo("DocDesk/" + name)
            item.create_system = 0
            item.external_attr = 32
            archive.writestr(item, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_bytes(f"{digest}  {target.name}\n".encode("ascii"))
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", default="")
    parser.add_argument("--tag", default="")
    args = parser.parse_args()
    print(build(ROOT / "dist", args.repository, args.tag))
