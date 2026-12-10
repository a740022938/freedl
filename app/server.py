# -*- coding: utf-8 -*-
"""FreeDL 入口：初始化配置、启动 Worker、启动 HTTP 服务。

打包版（PyInstaller）里同一个 FreeDL.exe 还兼任 yt-dlp 的子进程入口：
软件里没有外部 Python，下载器用 [FreeDL.exe, "--ytdlp", ...] 调回自己，
这里把剩余参数原样交给内嵌的 yt_dlp.main()。
"""
import os
import sys

# ---- 0. 先判断是不是在替 yt-dlp 干活（必须在任何 FreeDL 模块导入之前）----
if len(sys.argv) > 1 and sys.argv[1] == "--ytdlp":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass
    from yt_dlp import main as _ytdlp_main
    _ytdlp_main(sys.argv[2:])
    sys.exit(0)

# ---- 1. 打包版：把 exe 旁边的 app 目录接进来 ----
if getattr(sys, "frozen", False):
    _exe_dir = os.path.dirname(sys.executable)
    _app_dir = os.path.join(_exe_dir, "app")
    if os.path.isdir(_app_dir):
        sys.path.insert(0, _app_dir)
        os.chdir(_exe_dir)
        import job
        job.BASE = _app_dir

import threading
import webbrowser

import api
import db
import download
import job

PORT_ENV = "FREEDL_PORT"
NO_BROWSER_FLAG = "--no-browser"


def _die(msg):
    """打包版没有控制台，光 print 用户看不见，补一个系统弹窗。

    用 MessageBoxTimeoutW：15 秒自动关。脚本化/无人值守场景下，普通 MessageBox
    会一直挂在那里等点击，把调用方卡死。
    """
    print(msg, file=sys.stderr)
    if getattr(sys, "frozen", False):
        try:
            import ctypes
            u32 = ctypes.windll.user32
            try:
                u32.MessageBoxTimeoutW(None, msg, "FreeDL", 0x10, 0, 15000)
            except Exception:
                u32.MessageBoxW(None, msg, "FreeDL", 0x10)
        except Exception:
            pass
    sys.exit(1)


def main():
    # 1. 加载配置
    cfg = job.load_cfg()

    # 2. 初始化数据库
    db.init()

    # 3. 创建下载目录
    os.makedirs(cfg["download_dir"], exist_ok=True)

    # 4. 警告：找不到 yt-dlp
    if not download.YDL:
        print("警告：找不到 yt-dlp，请检查安装", file=sys.stderr)

    # 5. 启动后台 Worker 线程
    for _ in range(max(1, int(cfg.get("concurrency") or 2))):
        threading.Thread(target=download.worker_loop, daemon=True).start()

    # 6. 确定端口
    port = int(os.environ.get(PORT_ENV) or cfg.get("port") or 8765)
    url = "http://127.0.0.1:%d/" % port

    # 7. 检查是否已有实例
    if api.free_dl_alive(port):
        print("FreeDL 已在运行: %s" % url, flush=True)
        if NO_BROWSER_FLAG not in sys.argv:
            webbrowser.open(url)
        return

    # 8. 启动 HTTP 服务
    try:
        srv = api.LocalServer(("127.0.0.1", port), api.Handler)
    except OSError:
        # 上面第 7 步的探针可能因为对端正在冷启动而没探到；bind 失败时再确认一次，
        # 是 FreeDL 就直接打开浏览器，不要甩一个"端口被占用"的吓人红框。
        if api.free_dl_alive(port):
            print("FreeDL 已在运行: %s" % url, flush=True)
            if NO_BROWSER_FLAG not in sys.argv:
                webbrowser.open(url)
            return
        _die("端口 %d 被其它程序占用。\n\n请关掉占用它的程序，或改 app\\config.json 里的 port。" % port)

    # 9. 恢复上次未完成的任务
    restored = download.restore_pending()
    if restored:
        print("已恢复 %d 个未完成任务" % restored, flush=True)

    # 10. 启动并打开浏览器
    print("FreeDL 已启动: %s" % url, flush=True)
    if NO_BROWSER_FLAG not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()