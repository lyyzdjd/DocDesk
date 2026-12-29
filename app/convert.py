"""Optional engine subprocess. Only local file paths are accepted."""
from pathlib import Path
import sys

engine, source, target = sys.argv[1:]
path = Path(source).resolve(strict=True)
if engine == "markitdown":
    from markitdown import MarkItDown
    text = MarkItDown(enable_plugins=False).convert_local(str(path)).text_content
elif engine == "docling":
    from docling.document_converter import DocumentConverter
    text = DocumentConverter().convert(path).document.export_to_markdown()
else:
    raise ValueError(engine)
Path(target).write_text(text, encoding="utf-8")
