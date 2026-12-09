# -*- mode: python ; coding: utf-8 -*-
"""FreeDL 打包配置（PyInstaller 6.x）

    tools\\python\\python.exe -m PyInstaller FreeDL.spec --noconfirm

两条关键约定：
1. 入口是 app/server.py；同一个 exe 兼任 yt-dlp 子进程入口（--ytdlp），
   所以 yt_dlp 必须以 hiddenimports 打进来，不能 exclude。
2. api/job/download/dlfile/db/hf 一律 exclude：运行时从 exe 旁边的 app 目录加载。
   这样改这几份 Python 代码不需要重新打包（界面 index.html 同理）。
   但改了 app/server.py（入口脚本）必须重新打包。
"""

APP_MODULES = ["api", "job", "download", "dlfile", "db", "hf"]

a = Analysis(
    ["app/server.py"],
    pathex=["app"],
    binaries=[],
    datas=[],
    hiddenimports=["yt_dlp"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=APP_MODULES + ["tkinter", "unittest", "test", "pydoc_data", "pydoc"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FreeDL",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon="app/freedl.ico",
    version="version_info.txt",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="FreeDL",
)