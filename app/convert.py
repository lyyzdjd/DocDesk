"""Optional engine subprocess. Only local file paths are accepted."""
from pathlib import Path
import sys

# DocDesk paper checks R2

def _cpu_formula_precision(opts):
    """Avoid emulated BF16 on AVX2 machines using the CPU fallback."""
    options = getattr(opts, "code_formula_options", None)
    spec = getattr(options, "model_spec", None)
    if getattr(spec, "name", None) != "CodeFormulaV2":
        return
    import torch
    caps = getattr(torch.cpu, "get_capabilities", lambda: {})()
    if ((torch.version.cuda and torch.cuda.is_available()) or not caps.get("avx2")
            or caps.get("avx512_bf16") or caps.get("amx_bf16")):
        return
    # Pipeline presets may be shared. Keep the change local to this conversion.
    local = options.model_copy(deep=True)
    for engine, config in local.model_spec.engine_overrides.items():
        if (engine.value == "transformers" and not config.torch_dtype
                and config.extra_config.get("torch_dtype") == "bfloat16"):
            config.extra_config["torch_dtype"] = "float32"
            opts.code_formula_options = local


def _paper_converter(factory):
    import os
    if os.environ.get("DOCDESK_ENRICH_FORMULA") != "1":
        return factory()
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import PdfFormatOption
    opts = PdfPipelineOptions()
    opts.do_formula_enrichment = True
    _cpu_formula_precision(opts)
    return factory(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})


engine, source, target = sys.argv[1:]
path = Path(source).resolve(strict=True)
if engine == "markitdown":
    from markitdown import MarkItDown
    text = MarkItDown(enable_plugins=False).convert_local(str(path)).text_content
elif engine == "docling":
    from docling.datamodel.base_models import ConversionStatus
    from docling.document_converter import DocumentConverter
    result = _paper_converter(DocumentConverter).convert(path, raises_on_error=False)
    status = getattr(result, "status", None)
    errors = list(getattr(result, "errors", []) or [])
    # A PARTIAL_SUCCESS result used to be exported as if it were complete: the
    # failed pages were simply absent from the markdown. Report it as an engine
    # failure so DocDesk can fall back instead of keeping a plausible fragment.
    if (status is not None and status != ConversionStatus.SUCCESS) or errors:
        details = []
        if status is not None and status != ConversionStatus.SUCCESS:
            details.append("状态 " + str(getattr(status, "value", status)))
        for item in errors[:3]:
            page = getattr(item, "page_no", None)
            message = " ".join(str(item).split())[:160]
            details.append((f"第 {page} 页: " if page else "") + message)
        raise RuntimeError(f"Docling 转换不完整（{len(errors)} 个错误）: " + " | ".join(details))
    text = result.document.export_to_markdown()
    if not text.strip():
        raise RuntimeError("Docling 未提取到文本。")
else:
    raise ValueError(engine)
Path(target).write_text(text, encoding="utf-8")
