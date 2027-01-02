"""Reuse verified JSON files in this output folder. No second copy of the text."""
import hashlib
import json
from importlib import metadata
import os
from pathlib import Path
import threading
from engines import PACKAGES, installed_program
from engine_health import stamp
from readers import APP

FIELDS = ("engine","profile","attempts","quality","blocks","text","warnings","status","resource")


def ocr_environment():
    """Windows OCR prefers zh-CN and otherwise uses the user's language list."""
    result = {}
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\International\User Profile") as key:
                result["languages"] = winreg.QueryValueEx(key, "Languages")[0]
        except OSError:
            result["languages"] = None
        folder = Path(os.environ["SystemRoot"]) / "OCR"
        packs = result["packs"] = []
        for path in sorted(folder.glob("*/*.orp")):
            st = path.stat()
            packs.append((str(path), st.st_size, st.st_mtime_ns))
    return result


def fingerprint(options):
    # Keep the parsing policy. Concurrency and transient resource budgets
    # describe this run, not the content of the stored documents.
    settings = {key: options[key] for key in ("engine", "ocr", "device", "offline")}
    settings["code"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in APP.iterdir() if p.suffix in {".py", ".ps1"}}
    if options["engine"] in ("native", "auto"):
        versions = settings["readers"] = {}
        for name in ("pdfplumber", "pypdfium2", "Pillow", "python-docx", "python-pptx", "openpyxl"):
            try:
                versions[name] = metadata.version(name)
            except metadata.PackageNotFoundError:
                versions[name] = None
        if options["ocr"] != "off":
            settings["windows_ocr"] = ocr_environment()
    if options["engine"] != "native":
        settings["models"] = {k: os.getenv(k) for k in (
            "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "MINERU_HOME", "MINERU_CONFIG",
            "MINERU_MODEL_SOURCE", "DOCLING_ARTIFACTS_PATH", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")}
        for name in PACKAGES:
            if options["engine"] in ("auto", name) and installed_program(name):
                settings[name] = stamp(name)
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


class History:
    def __init__(self, out, options, warnings):
        self.folder = out.parent
        self.entries = {}
        self.lock = threading.Lock()
        self.pending = {}
        try:
            self.signature = fingerprint(options)
        except OSError:
            # A changing model or language pack must not break the whole batch.
            self.signature = None
            warnings.append("无法读取解析环境标识，本批禁用结果复用。")
        self.active = options["reuse"] and self.signature is not None
        if not self.active:
            return
        try:
            dirs = sorted((p for p in self.folder.iterdir() if p.name[:8].isdigit()
                           and p != out and not p.is_symlink() and not p.is_junction()
                           and (p/".docdesk-run").is_file()),reverse=True)
        except OSError:
            warnings.append("无法读取历史目录，本次直接解析。")
            return
        for folder in dirs[:64]:
            try:
                m = folder/"manifest.json"
                if not m.is_file() or m.stat().st_size>32*1024**2:
                    continue
                job = json.loads(m.read_text(encoding="utf8"))
                if job.get("signature") != self.signature:
                    continue
                for f in job["files"]:
                    self.add(f,folder,False)
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                continue

    def add(self, doc, folder, replace=True):
        if not self.active or doc.get("status")!="ok" or not doc.get("result_hash"):
            return
        key = (doc["sha256"],doc["format"])
        with self.lock:
            if replace or key not in self.entries:
                self.entries[key] = (folder,doc["json"],doc["result_hash"])

    def reserve(self, doc):
        """Wait for another in-flight copy of the same content so duplicates reuse it."""
        if not self.active:
            return
        key = (doc["sha256"],doc["format"])
        while True:
            with self.lock:
                event = self.pending.get(key)
                if event is None:
                    self.pending[key] = threading.Event()
                    return
            event.wait()

    def release(self, doc):
        if not self.active:
            return
        key = (doc["sha256"],doc["format"])
        with self.lock:
            event = self.pending.pop(key, None)
        if event:
            event.set()

    def get(self, doc):
        with self.lock:
            match = self.entries.get((doc["sha256"],doc["format"]))
        if not match:
            return False
        folder, rel, expected = match
        try:
            path = (folder/rel).resolve(strict=True)
            if path.parent!=folder/"docs" or path.suffix!=".json":
                return False
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=expected:
                return False
            old = json.loads(raw)
            if (old["sha256"]!=doc["sha256"] or old["format"]!=doc["format"]
                    or old["schema"]!=doc["schema"] or old["status"]!="ok" or not old["blocks"]):
                return False
            values = {k:old[k] for k in FIELDS}
            for key in ("image_notice", "image_count", "embedded_images", "body_chars"):
                if key in old:
                    values[key] = old[key]
            doc.update(values, reused=True, reused_from=folder.name)
            return True
        except (OSError,ValueError,TypeError,KeyError,RuntimeError):
            return False
