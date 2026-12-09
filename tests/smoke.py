#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FreeDL 冒烟测试 —— 改完代码先跑这个，再谈别的。

覆盖（全部在临时目录 + 临时端口里跑，不碰正式的 freedl.db 和下载目录）：
  1. 首页与 GET 接口（config/jobs/history/stats）
  2. 直链文件 → 原生多连接下载，SHA256 必须一致
  3. 强制视频模式 → yt-dlp 路径（进度行 FDLP| 能被解析）
  4. 取消：任务变 canceled，.part 保留
  5. 暂停 → 继续：完成后 SHA256 必须一致（防"半零文件"回归）
  6. POST 接口的空请求/未知 id 不应 500

用法：
  python tests\\smoke.py            # 全跑
  python tests\\smoke.py --keep     # 保留临时目录，便于排查
  python tests\\smoke.py -k pause   # 只跑名字里带 pause 的用例

退出码 0 = 全过；1 = 有失败。
"""
import argparse
import hashlib
import http.client
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app")
PAYLOAD_SIZE = 16 * 1024 * 1024
SLOW_DELAY = 0.15          # 慢速端点每个 64KB 的停顿
READ_CHUNK = 64 * 1024

# --------------------------------------------------------------------------- #
# 本地 Range 测试服务器
# --------------------------------------------------------------------------- #

PAYLOAD = b""


class RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    payload = b""
    active = 0
    max_active = 0
    max_range = 0
    connections = 0
    metric_lock = threading.Lock()

    @classmethod
    def reset_metrics(cls):
        with cls.metric_lock:
            cls.active = cls.max_active = cls.max_range = cls.connections = 0

    def setup(self):
        super().setup()
        with self.metric_lock:
            RangeHandler.connections += 1

    def log_message(self, *a):
        pass

    def _range(self):
        rng = self.headers.get("Range") or ""
        import re
        m = re.match(r"bytes=(\d+)-(\d*)", rng)
        size = len(self.payload)
        if not m:
            return 0, size - 1, False
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        return max(0, start), min(size - 1, end), True

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        start, end, partial = self._range()
        with self.metric_lock:
            RangeHandler.active += 1
            RangeHandler.max_active = max(RangeHandler.max_active, RangeHandler.active)
            RangeHandler.max_range = max(RangeHandler.max_range, end - start + 1)
        try:
            slow = "slow" in self.path
            self.send_response(206 if partial else 200)
            if partial:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, len(self.payload)))
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            pos = start
            try:
                while pos <= end:
                    n = min(READ_CHUNK, end - pos + 1)
                    self.wfile.write(self.payload[pos:pos + n])
                    pos += n
                    if slow:
                        time.sleep(SLOW_DELAY)
            except Exception:
                return
        finally:
            with self.metric_lock:
                RangeHandler.active -= 1


def start_range_server():
    RangeHandler.payload = PAYLOAD
    srv = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


# --------------------------------------------------------------------------- #
# FreeDL 实例
# --------------------------------------------------------------------------- #

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def api(base, path, body=None, timeout=10):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode("utf-8"))
            except Exception:
                return r.status, {}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return e.code, {}


class Instance(object):
    def __init__(self, workdir, dl_dir):
        self.workdir = workdir
        self.dl_dir = dl_dir
        self.port = free_port()
        self.base = "http://127.0.0.1:%d" % self.port
        self.proc = None
        self.app = os.path.join(workdir, "app")

    def prepare(self):
        os.makedirs(self.app, exist_ok=True)
        for name in os.listdir(APP):
            src = os.path.join(APP, name)
            if not os.path.isfile(src) or name in ("freedl.db", "screenshot.png"):
                continue
            shutil.copy2(src, os.path.join(self.app, name))
        cfg = {}
        path = os.path.join(self.app, "config.json")
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f) or {}
        cfg.update({"download_dir": self.dl_dir, "concurrency": 2,
                    "fragments": "auto", "chunk_size": "4M", "port": self.port,
                    "notify": False, "open_folder": False, "after_action": "none",
                    "cookies_browser": "", "proxy": "", "proxy_mode": "off"})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)

    def start(self, timeout=20):
        env = dict(os.environ, FREEDL_PORT=str(self.port), PYTHONIOENCODING="utf-8",
                   FREEDL_NO_OPEN="1")   # 测试时别真的弹资源管理器
        log = open(os.path.join(self.workdir, "server.log"), "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(self.app, "server.py"), "--no-browser"],
            cwd=self.app, env=env, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("服务启动失败，见 server.log")
            try:
                code, _ = api(self.base, "/api/config", timeout=2)
                if code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.3)
        raise RuntimeError("服务 %.1fs 内没起来" % timeout)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except Exception:
                self.proc.kill()

    def download(self, urls, opts):
        code, r = api(self.base, "/api/download", {"urls": urls, "opts": opts})
        if code != 200 or not r.get("ok"):
            raise RuntimeError("添加任务失败: %s %s" % (code, r))
        return r["ids"]

    def wait(self, job_id, timeout=120, statuses=("done", "error", "canceled")):
        deadline = time.time() + timeout
        job = None
        while time.time() < deadline:
            code, r = api(self.base, "/api/jobs")
            job = next((j for j in r.get("jobs") or [] if j["id"] == job_id), None)
            if job and job["status"] in statuses:
                return job
            time.sleep(0.4)
        raise RuntimeError("任务 %s 超时，最后状态: %s" % (job_id, (job or {}).get("status")))


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #

def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def test_routes(inst):
    checks = []
    for path in ("/", "/api/config", "/api/jobs", "/api/history", "/api/stats"):
        code, _ = api(inst.base, path)
        checks.append((path, code == 200, "HTTP %s" % code))
    code, r = api(inst.base, "/api/config")
    ok = code == 200 and "download_dir" in r
    checks.append(("/api/config 字段", ok, "download_dir=%s" % r.get("download_dir")))
    return checks


def test_post_endpoints_safe(inst):
    checks = []
    for path, body in (
        ("/api/download", {"urls": [], "opts": {}}),
        ("/api/cancel", {"id": "nope"}),
        ("/api/pause", {"id": "nope"}),
        ("/api/resume", {"id": "nope"}),
        ("/api/reorder", {"ids": []}),
        ("/api/clear", {}),
        ("/api/analyze", {"url": ""}),
        ("/api/open", {"path": inst.dl_dir}),
    ):
        try:
            code, _ = api(inst.base, path, body)
            checks.append((path, code < 500, "HTTP %s" % code))
        except Exception as e:
            checks.append((path, False, str(e)[:80]))
    code, r = api(inst.base, "/api/open", {"path": inst.dl_dir})
    checks.append(("打开文件夹返回路径", code == 200 and r.get("path") == inst.dl_dir,
                   str(r.get("path"))))
    return checks


def test_security_guards(inst):
    """本地 HTTP 边界：只有本机页面/扩展能调，file:// 和目录外路径要挡住。"""
    checks = []

    def raw(method, path, body=None, headers=None):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", inst.port, timeout=10)
        try:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            return r.status, dict(r.getheaders())
        finally:
            c.close()

    code, _ = raw("GET", "/api/config", headers={"Host": "evil.example"})
    checks.append(("拒绝伪造 Host", code == 403, "HTTP %s" % code))

    code, _ = raw("POST", "/api/config", {"port": inst.port},
                  headers={"Origin": "http://evil.example"})
    checks.append(("拒绝外来 Origin", code == 403, "HTTP %s" % code))

    code, _ = raw("POST", "/api/config", {"port": inst.port},
                  headers={"Origin": "chrome-extension://abcdef"})
    checks.append(("放行扩展 Origin", code == 200, "HTTP %s" % code))

    code, hdr = raw("GET", "/api/config",
                    headers={"Origin": "http://127.0.0.1:%d" % inst.port})
    acao = hdr.get("Access-Control-Allow-Origin", "")
    checks.append(("同源回显 CORS", code == 200 and acao == "http://127.0.0.1:%d" % inst.port,
                   acao or "无"))

    code, r = api(inst.base, "/api/download",
                  {"urls": ["file:///C:/Windows/win.ini"], "opts": {}})
    ok = code == 200 and r.get("invalid") == ["file:///C:/Windows/win.ini"] and not r.get("ids")
    checks.append(("拒绝 file:// 链接", ok, str(r.get("invalid"))))

    outside = os.path.join(inst.workdir, "outside")
    os.makedirs(outside, exist_ok=True)
    code, _ = api(inst.base, "/api/open", {"path": outside})
    checks.append(("打开目录外路径被拒", code == 403, "HTTP %s" % code))

    code, _ = api(inst.base, "/api/open", {"path": os.path.join(inst.dl_dir, "..", "escape")})
    checks.append(("拒绝目录穿越", code == 403, "HTTP %s" % code))
    return checks


def test_analyze_direct(inst, port):
    url = "http://127.0.0.1:%d/payload.bin" % port
    code, r = api(inst.base, "/api/analyze", {"url": url}, timeout=30)
    return [("解析直链不走 yt-dlp", code == 200 and r.get("is_file") is True,
             "title=%s" % r.get("title")),
            ("探测到文件大小", (r.get("filesize") or 0) == PAYLOAD_SIZE,
             "%s bytes" % r.get("filesize"))]


def test_clear_finished(inst, port):
    url = "http://127.0.0.1:%d/payload.bin" % port
    out = os.path.join(inst.workdir, "dl_clear")
    os.makedirs(out, exist_ok=True)
    jid = inst.download([url], {"mode": "auto", "dir": out, "skip_done": False})[0]
    inst.wait(jid)
    code, r = api(inst.base, "/api/clear", {})
    jobs = api(inst.base, "/api/jobs")[1].get("jobs") or []
    gone = all(j["id"] != jid for j in jobs)
    time.sleep(0.8)   # 等 run_job 的收尾写库跑完，抓“清完又被写回”的竞态
    import sqlite3
    left = sqlite3.connect(os.path.join(inst.app, "freedl.db")).execute(
        "SELECT COUNT(*) FROM jobs WHERE id=?", (jid,)).fetchone()[0]
    return [("清除返回 ok", code == 200 and bool(r.get("ok")), str(r)),
            ("内存里被移除", gone, "剩余 %d 个任务" % len(jobs)),
            ("数据库里也删了", left == 0, "残留 %d 行（否则重启会恢复）" % left)]


def test_native_download(inst, port):
    url = "http://127.0.0.1:%d/payload.bin" % port
    jid = inst.download([url], {"mode": "auto", "quality": "best", "skip_done": False})[0]
    job = inst.wait(jid)
    got = os.path.join(inst.dl_dir, "payload.bin")
    checks = [("状态 done", job["status"] == "done", "status=%s err=%s" % (job["status"], job.get("error")))]
    if os.path.isfile(got):
        checks.append(("SHA256 一致", sha256(got) == sha256_file_ref(),
                       "%d bytes" % os.path.getsize(got)))
        checks.append(("多连接", (job.get("threads") or 0) > 1, "threads=%s" % job.get("threads")))
        checks.append(("线程不超过 8", (job.get("threads") or 0) <= 8, "threads=%s" % job.get("threads")))
    else:
        checks.append(("文件存在", False, got))
    return checks


def test_downloader_engine(inst, port):
    """直接测原生下载引擎：线程池、块大小、连接复用。"""
    if APP not in sys.path:
        sys.path.insert(0, APP)
    import dlfile

    out = os.path.join(inst.workdir, "dl_engine")
    os.makedirs(out, exist_ok=True)
    dest = os.path.join(out, "payload.bin")
    RangeHandler.reset_metrics()
    d = dlfile.FileDownloader("http://127.0.0.1:%d/payload.bin" % port, dest,
                              threads=4, timeout=20, chunk_override=2 * 1024 * 1024)
    ok = d.run()
    good = os.path.isfile(dest) and sha256(dest) == sha256_file_ref()
    return [
        ("引擎完成且 SHA256 一致", ok and good, "ok=%s" % ok),
        ("并发不超过线程数", RangeHandler.max_active <= 4,
         "max_active=%d" % RangeHandler.max_active),
        ("单次请求不超过 2MB", RangeHandler.max_range <= dlfile.MAX_READ_SIZE,
         "max_range=%d" % RangeHandler.max_range),
        ("连接被复用", RangeHandler.connections <= 8,
         "connections=%d" % RangeHandler.connections),
    ]


def sha256_file_ref():
    return hashlib.sha256(PAYLOAD).hexdigest()


def test_ytdlp_path(inst, port):
    url = "http://127.0.0.1:%d/payload.bin" % port
    out = os.path.join(inst.workdir, "dl_yd")
    os.makedirs(out, exist_ok=True)
    jid = inst.download([url], {"mode": "video", "quality": "best", "dir": out,
                                "skip_done": False})[0]
    job = inst.wait(jid)
    files = [f for f in os.listdir(out) if os.path.isfile(os.path.join(out, f))]
    checks = [("状态 done", job["status"] == "done", "status=%s err=%s" % (job["status"], job.get("error"))),
              ("产出文件", len(files) >= 1, str(files[:3]))]
    if files:
        checks.append(("SHA256 一致", sha256(os.path.join(out, files[0])) == sha256_file_ref(), files[0]))
    logs = job.get("log") or []
    checks.append(("进度行可解析", any(l.startswith("FDLP|") for l in logs), "%d 行日志" % len(logs)))
    return checks


def test_cancel(inst, port):
    url = "http://127.0.0.1:%d/payload.bin?slow=1" % port
    out = os.path.join(inst.workdir, "dl_cancel")
    os.makedirs(out, exist_ok=True)
    jid = inst.download([url], {"mode": "auto", "skip_done": False, "dir": out})[0]
    time.sleep(3)
    api(inst.base, "/api/cancel", {"id": jid})
    job = inst.wait(jid, timeout=30)
    parts = [f for f in os.listdir(out) if f.endswith(".part")]
    return [("状态 canceled", job["status"] == "canceled", "status=%s" % job["status"]),
            (".part 保留", bool(parts), str(parts))]


def test_pause_resume(inst, port):
    url = "http://127.0.0.1:%d/payload.bin?slow=1" % port
    out = os.path.join(inst.workdir, "dl_pause")
    os.makedirs(out, exist_ok=True)
    jid = inst.download([url], {"mode": "auto", "skip_done": False, "dir": out})[0]
    time.sleep(3)
    code, r = api(inst.base, "/api/pause", {"id": jid})
    if not r.get("ok"):
        return [("暂停被接受", False, str(r))]
    time.sleep(1.5)
    code, r = api(inst.base, "/api/resume", {"id": jid})
    job = inst.wait(jid, timeout=180)
    got = os.path.join(out, "payload.bin")
    ok_hash = os.path.isfile(got) and sha256(got) == sha256_file_ref()
    return [("暂停被接受", True, "HTTP %s" % code),
            ("继续后完成", job["status"] == "done", "status=%s" % job["status"]),
            ("续传后 SHA256 一致", ok_hash, "防「半零文件」回归的关键用例")]


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    ap.add_argument("-k", metavar="KW", help="只跑名字包含 KW 的用例")
    args = ap.parse_args()

    global PAYLOAD
    rng = random.Random(42)
    PAYLOAD = rng.randbytes(PAYLOAD_SIZE)

    workdir = tempfile.mkdtemp(prefix="freedl_smoke_")
    dl_dir = os.path.join(workdir, "dl")
    os.makedirs(dl_dir, exist_ok=True)
    inst = Instance(workdir, dl_dir)
    inst.prepare()
    srv, port = start_range_server()

    cases = [
        ("基础接口", lambda: test_routes(inst)),
        ("POST 容错", lambda: test_post_endpoints_safe(inst)),
        ("本地接口边界", lambda: test_security_guards(inst)),
        ("解析直链", lambda: test_analyze_direct(inst, port)),
        ("直链多连接", lambda: test_native_download(inst, port)),
        ("下载引擎", lambda: test_downloader_engine(inst, port)),
        ("yt-dlp 路径", lambda: test_ytdlp_path(inst, port)),
        ("取消", lambda: test_cancel(inst, port)),
        ("清除已结束", lambda: test_clear_finished(inst, port)),
        ("暂停续传", lambda: test_pause_resume(inst, port)),
    ]
    if args.k:
        cases = [c for c in cases if args.k.lower() in c[0].lower()]

    failed = []
    t0 = time.time()
    try:
        inst.start()
        print("FreeDL 实例: %s   (工作目录 %s)\n" % (inst.base, workdir))
        for name, fn in cases:
            print("== %s ==" % name)
            try:
                checks = fn()
            except Exception as e:
                checks = [("异常", False, str(e)[:160])]
            for label, ok, detail in checks:
                print("   %s %-22s %s" % ("PASS" if ok else "FAIL", label, detail))
                if not ok:
                    failed.append("%s / %s" % (name, label))
            print()
    finally:
        inst.stop()
        srv.shutdown()
        if args.keep:
            print("临时目录保留: %s" % workdir)
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    took = time.time() - t0
    if failed:
        print("结果: %d 项失败（%.1fs）" % (len(failed), took))
        for f in failed:
            print("   - %s" % f)
        return 1
    print("结果: 全部通过（%.1fs）" % took)
    return 0


if __name__ == "__main__":
    sys.exit(main())
