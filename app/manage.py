"""Local maintenance, metadata only. No document paths are sent to GitHub."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from engines import PACKAGES, ROOT, enabled
from engine_health import current
from install import BASE, installed, find_uv, local_settings

VERSION = (ROOT / "VERSION").read_text(encoding="ascii").strip()
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")


def detect_repo():
    slug=os.getenv("DOCDESK_REPO","").strip()
    meta=ROOT / "REPOSITORY"
    if not slug and meta.is_file():
        slug=meta.read_text(encoding="utf8").strip()
    if not slug and (ROOT/".git").is_dir():
        config=(ROOT/".git/config").read_text(encoding="utf8",errors="replace")
        match=re.search(r'(?im)^\[remote "origin"\]\s+url\s*=\s*(?:https://github\.com/|git@github\.com:)([^\s]+)',config)
        if match:
            slug=match[1].removesuffix(".git")
    if not REPO.fullmatch(slug):
        raise ValueError("未指定有效 GitHub 仓库。请在 REPOSITORY 文件写入 owner/repo。")
    return slug


def update():
    if enabled(os.getenv("DOCDESK_OFFLINE")):
        raise ValueError("离线模式已开启。")
    slug=detect_repo()
    req=Request("https://api.github.com/repos/"+slug+"/releases/latest",
                headers={"User-Agent":"DocDesk/"+VERSION,"Accept":"application/vnd.github+json"})
    try:
        with urlopen(req,timeout=10) as resp:
            tag=json.loads(resp.read(1024*1024))["tag_name"]
    except HTTPError as exc:
        if exc.code==404:
            raise ValueError("未找到公开稳定版本，请检查仓库名或稍后再试。") from exc
        raise
    if not re.fullmatch(r"v?\d+\.\d+\.\d+",tag):
        raise ValueError("无法识别发布版本号。")
    def ver(v):
        return tuple(map(int,v.lstrip("v").split(".")))
    return {"version":VERSION,"latest":tag,"newer":ver(tag)>ver(VERSION),
            "url":"https://github.com/"+slug+"/releases/latest"}


def storage(root):
    # NTFS file IDs count each hard-linked file once, irrespective of the path.
    totals=Counter()
    seen={}
    errors=0
    stack=[root] if root.is_dir() and not root.is_symlink() and not root.is_junction() else []
    while stack:
        folder=stack.pop()
        try:
            with os.scandir(folder) as items:
                for e in items:
                    if e.is_symlink() or e.is_junction():
                        continue
                    path=Path(e.path)
                    if e.is_dir(follow_symlinks=False):
                        stack.append(path)
                        continue
                    stat=e.stat(follow_symlinks=False)
                    key=e.inode() or e.path
                    name=path.relative_to(root).parts[0]
                    totals[name]+=stat.st_size
                    row=seen.setdefault(key,[stat.st_size,0,False,path])
                    if name=="uv-cache":
                        row[1]+=1
                    else:
                        row[2]=True
        except OSError:
            errors+=1
    exclusive=0
    for size,refs,other,p in seen.values():
        if refs and not other:
            try:
                if p.stat().st_nlink==refs:
                    exclusive+=size
            except OSError:
                errors+=1
    return {"logical":sum(totals.values()),"unique":sum(r[0] for r in seen.values()),
            "cache_only":exclusive,"errors":errors,"folders":dict(totals)}


def prune():
    cache=BASE/"uv-cache"
    if (not (cache/"CACHEDIR.TAG").is_file() or cache.resolve()!=ROOT.resolve()/"engines"/"uv-cache"
            or cache.is_junction() or cache.is_symlink()):
        raise ValueError("缓存目录不存在、不是本项目的缓存或路径为链接，已停止。")
    uv=find_uv()
    if not uv:
        raise ValueError("没有检测到 uv，不能执行清理。")
    p=subprocess.run([uv,"cache","prune","--offline","--cache-dir",str(cache)],
                     env=local_settings(),capture_output=True,encoding="utf8",errors="replace",timeout=180)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout)[-400:])
    return {"message":"已清理项目中 uv 判定为无用的缓存。请重新扫描查看变化。"}


def health():
    details = {name:dict(current(name), version=installed(BASE/name).get(name,"")) for name in PACKAGES}
    return {"version":VERSION,"python":sys.version.split()[0],"path":sys.executable,
            "uv":bool(find_uv()),"engines":{name:v["status"] for name,v in details.items()}, "details":details}


if __name__=="__main__":
    sys.stdout.reconfigure(encoding="utf8")
    parser=argparse.ArgumentParser()
    parser.add_argument("action",nargs="?",choices=["status","storage","prune","update"],default="status")
    parser.add_argument("--confirm",action="store_true")
    args=parser.parse_args()
    try:
        if args.action=="prune" and not args.confirm:
            raise ValueError("清理会删除未使用的缓存，确认后请追加 --confirm。")
        result={"status":health,"storage":lambda:storage(BASE),"prune":prune,"update":update}[args.action]()
        print(json.dumps(result,ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error":str(e)},ensure_ascii=False))
        sys.exit(1)
