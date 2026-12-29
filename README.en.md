# DocDesk

[中文](README.md) · [User guide in Chinese](使用说明.md) · [Release instructions](PUBLISH.md)

Batch-convert PDFs, Office documents, images and text into Markdown, JSON and JSONL on Windows 10 or 11 x64. The desktop interface is in Simplified Chinese. The built-in parser runs locally without an Office installation or account.

![DocDesk on Windows](assets/desktop.png)

## Quick start

1. Extract the Windows ZIP from Releases into a writable directory, or clone the repository.
2. Open **启动文档解析.cmd**. Follow the setup prompt or run **Setup.cmd** first. Setup reuses a working CPython 3.12 x64 installation. If Python is missing, it tries uv or WinGet. You can also [install Python manually](https://www.python.org/downloads/windows/).
3. Drag in files or folders. Select **开始解析** to parse and **浏览结果** to inspect the batch.

~~~powershell
.\解析.cmd "C:\Input" --out "C:\Output" --engine auto
.\解析.cmd "C:\Input\scan.pdf" --engine native --ocr always
.\Manage.cmd status
.\Manage.cmd storage
~~~

Each batch contains a searchable offline HTML index, per-document Markdown and JSON in docs, one document per line in documents.jsonl, a CSV inventory and manifest.json. Check the results before sharing. They include source paths and extracted content.

## Engines and downloads

Windows OCR needs the relevant language pack. Install optional engines in **环境与存储** as needed. MarkItDown handles common documents, Docling extracts layout and tables, and MinerU processes complex PDFs and scans. Automatic routing uses available engines and logs quality checks. Review uncertain results, especially tables and equations.

Setup tries local packages first. Missing model downloads require opt-in. The manual update check requests GitHub release metadata. To block installer downloads, model retries and update checks, set DOCDESK_OFFLINE=1. For isolated setup with a local Python and cached dependencies or wheels in engines\wheels, run the following in PowerShell.

~~~powershell
$env:DOCDESK_OFFLINE = "1"
.\Setup.cmd --local-env --offline
~~~

The storage scan counts hard-linked files once in its deduplicated total. Cache-only bytes are an estimate. Confirming cleanup runs uv cache prune on the project cache.

## Development

~~~powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe tools\package.py
~~~

Full OCR testing needs Microsoft YaHei and Simplified Chinese Windows OCR. Set DOCDESK_TEST_NO_OCR=1 to simulate OCR in tests, as Windows CI does. Tagged builds create a draft release with a ZIP and SHA-256 checksum.

DocDesk is [MIT licensed](LICENSE). See [third-party terms](THIRD_PARTY_NOTICES.md) for external libraries, engines and models.
