"""Run under one engine's Python, never in the GUI process."""
from pathlib import Path
import os
import re
import runpy
import site
import sys


def block_remote(event, args):
    # Third-party OCR and version checks may ignore Hugging Face offline flags.
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise PermissionError("离线验证禁止联网")


def dependencies(name):
    if name == "mineru":
        from mineru.kit.main import main
    elif name == "docling":
        import onnxruntime
        from docling.document_converter import DocumentConverter
    else:
        from markitdown import MarkItDown
        import mammoth, pdfplumber, pptx, openpyxl, pandas


def models(name, download):
    if name == "mineru":
        from mineru.model.download import verify_model_repo, download_model_repo
        from mineru.model.registry import model_repos_for_tier
        missing = []
        for repo in model_repos_for_tier("standard"):
            result = verify_model_repo(repo, verify_hash=True)
            if not result.ready and download:
                print("补齐 " + repo.name, flush=True)
                download_model_repo(repo)
                result = verify_model_repo(repo, verify_hash=True)
            if not result.ready:
                missing.append(repo.name + " 缺失或损坏 " + ", ".join(result.missing_paths))
        if missing:
            print(" | ".join(missing), flush=True)
            return 2
    elif name == "docling":
        from docling.document_converter import DocumentConverter
        from docling.datamodel.base_models import InputFormat
        if os.environ.get("DOCDESK_ENRICH_FORMULA") == "1":
            from docling.datamodel.pipeline_options import PdfPipelineOptions
            from docling.document_converter import PdfFormatOption
            options = PdfPipelineOptions()
            options.do_formula_enrichment = True
            converter = DocumentConverter(format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
        else:
            converter = DocumentConverter()
        converter.initialize_pipeline(InputFormat.PDF)
    return 0


def smoke(name, folder):
    pdf, output = folder / "sample.pdf", folder / "sample.md"
    if name == "mineru":
        from mineru.kit.main import main
        sys.argv = ["mineru-kit", "parse", str(pdf), "-o", str(output)]
        try:
            main()
        except SystemExit as exc:
            if exc.code:
                raise
    else:
        script = Path(__file__).with_name("convert.py")
        sys.argv = [str(script), name, str(pdf), str(output)]
        runpy.run_path(str(script), run_name="__main__")
    text = output.read_text(encoding="utf-8-sig")
    if "docdesk" not in re.sub("[^a-z0-9]", "", text.lower()) or "4729" not in re.sub(r"\D", "", text):
        raise ValueError("样例 PDF 未提取到预期文字及数字")
    if name == "docling":
        import torch
        used_cuda = torch.cuda.is_initialized() and torch.cuda.max_memory_allocated() > 0
        print("DOCDESK_SAMPLE_DEVICE=" + ("CUDA" if used_cuda else "CPU"), flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8", line_buffering=True)
    sys.stderr.reconfigure(encoding="utf8")
    name, action, *args = sys.argv[1:]
    if name not in ("docling", "mineru", "markitdown") or not sys.flags.isolated:
        raise ValueError("需要独立引擎环境")
    if sys.flags.no_site:
        home = Path(__file__).resolve().parents[1] / "engines" / name
        sys.prefix = sys.exec_prefix = str(home)
        site.addsitedir(str(home / "Lib/site-packages"))
    if action != "download":
        sys.addaudithook(block_remote)
    if action == "deps":
        dependencies(name)
    elif action in ("models", "download"):
        sys.exit(models(name, action == "download"))
    elif action == "test":
        smoke(name, Path(args[0]))
        print("DOCDESK_SAMPLE_OK", flush=True)
    else:
        raise ValueError(action)
