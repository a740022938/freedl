#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 FreeDL 打包成绿色便携包（含 tools\\python 与 ffmpeg）。

用法（用便携 Python 跑）：
  python make_portable.py                      # 输出到桌面 FreeDL-portable.zip
  python make_portable.py --out D:\\FreeDL.zip  # 指定输出路径
  python make_portable.py --include-db         # 连 freedl.db（历史记录）一起打包

打包时自动排除：.git、_backups*、__pycache__、installer_out、build、dist、_test、_dl、
所有 *.bak* 文件、*.pyc、*.log、freedl.db*、screenshot.png。
目标文件已存在时，先备份成 *.bak-YYYYMMDD-HHMM.zip 再覆盖。
"""
import argparse
import hashlib
import os
import shutil
import sys
import time
import zipfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
# 这些目录不是便携版的运行内容：版本库、备份、构建产物、测试残留。
# 漏掉 installer_out 会把四个历史安装包（>200MB）打进便携版，曾经踩过。
SKIP_DIRS = {".git", "_backups", "__pycache__", "_dl", "installer_out",
             "build", "dist", "_test"}
SKIP_FILES = {"screenshot.png", "make_icon.py"}
SKIP_DB = {"freedl.db", "freedl.db-wal", "freedl.db-shm"}
CHUNK = 1 << 20

# 这个便携 Python 环境被其它 AI 项目共用，site-packages 里塞了 4.3GB 的
# torch/CUDA。FreeDL 运行时只用 yt_dlp 等轻量依赖，重型包一律不进便携包。
SKIP_PACKAGES = {"torch", "torchvision", "torchaudio", "torchgen", "nvidia",
                 "triton", "sympy", "networkx", "mpmath", "fsspec",
                 "pymupdf", "reportlab", "numpy", "numpy.libs", "torio",
                 "cupy", "tensorflow", "jax", "transformers", "keras"}


def skip_package(rel):
    """排除与 FreeDL 无关的重型 Python 包（torch/CUDA 等）。"""
    prefix = "tools/python/Lib/site-packages/"
    if not rel.startswith(prefix):
        return False
    pkg = rel[len(prefix):].split("/", 1)[0]
    return (pkg in SKIP_PACKAGES or pkg.startswith("torch")
            or pkg.startswith("nvidia"))


def skip_dir(name):
    """备份目录（_backups*）和构建快照（*.bak-*）一律不进包。"""
    return name in SKIP_DIRS or name.startswith("_backups") or ".bak-" in name


def skip_file(name):
    """临时/备份/日志/编译缓存不进包。"""
    return (name in SKIP_FILES or ".bak" in name or name.endswith(".pyc")
            or name.endswith(".log"))


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def collect(include_db):
    files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if not skip_dir(d)]
        for fn in filenames:
            if skip_file(fn):
                continue
            if fn in SKIP_DB or fn.startswith("freedl.db-"):
                if not include_db:
                    continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
            if skip_package(rel):
                continue
            files.append(full)
    return sorted(files)


def build(out_path, include_db):
    files = collect(include_db)
    tmp = out_path + ".tmp"
    t0 = time.time()
    print("打包 %d 个文件 -> %s" % (len(files), out_path))
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for i, full in enumerate(files, 1):
            rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
            z.write(full, "FreeDL/" + rel)
            if i % 500 == 0:
                print("  ... %d/%d" % (i, len(files)), flush=True)
    os.replace(tmp, out_path)
    return files


def verify(out_path, files):
    """抽查关键文件的 SHA256，确认压缩包里和磁盘上一致。"""
    key = [f for f in files if f.endswith((".py", ".html", ".json", ".bat", ".md"))]
    sample = key[:6] + key[-6:] if len(key) > 12 else key
    bad = []
    with zipfile.ZipFile(out_path) as z:
        names = set(z.namelist())
        for full in sample:
            rel = "FreeDL/" + os.path.relpath(full, ROOT).replace(os.sep, "/")
            if rel not in names:
                bad.append((rel, "缺失"))
                continue
            disk = sha(full)
            with z.open(rel) as f:
                h = hashlib.sha256()
                for b in iter(lambda: f.read(CHUNK), b""):
                    h.update(b)
            if h.hexdigest() != disk:
                bad.append((rel, "内容不一致"))
        count = len(z.namelist())
    return count, bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(os.path.expanduser("~"), "Desktop",
                                                  "FreeDL-portable.zip"))
    ap.add_argument("--include-db", action="store_true", help="连 freedl.db 一起打包")
    args = ap.parse_args()

    out_path = os.path.abspath(args.out)
    if os.path.exists(out_path):
        bak = out_path[:-4] + time.strftime(".bak-%Y%m%d-%H%M.zip")
        os.replace(out_path, bak)
        print("已备份旧包 -> %s" % bak)

    t0 = time.time()
    files = build(out_path, args.include_db)
    size_mb = os.path.getsize(out_path) / 1048576.0
    count, bad = verify(out_path, files)
    print("\n完成：%d 个条目，%.1f MB，耗时 %.1fs" % (count, size_mb, time.time() - t0))
    if bad:
        print("校验失败：")
        for rel, why in bad:
            print("   %s  %s" % (rel, why))
        return 1
    print("抽查 %d 个关键文件 SHA256：一致" % (min(12, len(files))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
