# -*- coding: utf-8 -*-
"""FreeDL HTTP API 模块。

职责：
  - Handler (BaseHTTPRequestHandler) — 所有 GET/POST 路由
  - analyze(url, playlist) — yt-dlp JSON 分析
"""
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import db
import dlfile
import hf
import job
import download

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
EXT_ORIGIN_PREFIXES = ("chrome-extension://", "moz-extension://", "edge-extension://")
MAX_BODY = 1 << 20


def is_supported_url(url):
    """只放行 http/https，避免把 file:// 等本地协议交给下载器。"""
    try:
        p = urlparse(url)
    except Exception:
        return False
    return p.scheme.lower() in ("http", "https") and bool(p.netloc)


def mask_cfg(cfg):
    """配置出网前把 Token 抹掉，只留「有没有设置」。

    GET /api/config 前端会整份拿去填表单，明文 token 会跟着出现在截图/日志里；
    前端本来也不需要旧值（留空即保持不变）。
    """
    out = dict(cfg or {})
    tok = str(out.get("hf_token") or "")
    out["_hf_token_set"] = bool(tok)
    out["hf_token"] = ""
    return out


# --------------------------------------------------------------------------- #
# 分析
# --------------------------------------------------------------------------- #

# yt-dlp 的报错是英文且常常很长，先按最常见的几类翻成人话；
# 对不上的再把原始 ERROR 行透出去，总之不要把 json 解析异常甩给用户。
_ERR_HINTS = (
    # 顺序有讲究：bilibili 那类"已删除或有地区限制"两个词会同时出现，
    # 这条要排在单独的 geo-restricted / may be deleted 前面，否则会被拆成半句
    ("deleted or geo-restricted", "视频可能已被删除，或有地区限制（需要挂代理）"),
    ("video unavailable", "视频不可用：可能已删除、设为私享，或对本地区不可见"),
    ("geo-restricted", "该视频有地区限制，需要挂代理才能解析"),
    ("may be deleted", "视频可能已被删除，或设为私享"),
    ("private video", "这是私享视频，无法解析"),
    ("sign in to confirm", "该站点要求登录验证，请在设置里配置 Cookie 来源"),
    ("confirm you're not a bot", "站点判定为机器人，请在设置里配置 Cookie 来源"),
    ("members-only", "这是会员专享内容，需要配置 Cookie"),
    ("unsupported url", "这个链接不是可解析的视频页"),
    ("http error 403", "站点拒绝访问（403），一般需要在设置里配置 Cookie"),
    ("http error 404", "链接不存在（404），检查一下地址"),
    ("http error 429", "被站点限流了（429），等一会儿再试"),
    ("unable to download webpage", "打不开这个网页，检查网络或代理设置"),
    ("timed out", "解析超时，检查网络或代理设置"),
    ("no video formats found", "没找到可下载的格式，这个视频可能已失效"),
)


def _parse_reason(out, exc):
    """把 yt-dlp 的失败原因整理成一句能看懂的话。"""
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if "error" not in low and "warning" not in low:
            continue
        for key, hint in _ERR_HINTS:
            if key in low:
                return hint
        if low.startswith("error:"):
            # 没命中词表就透原始行，但截断，免得把整条带参数的 URL 糊到界面上
            return line[6:].strip()[:200] or "解析失败"
    msg = str(exc)
    low = msg.lower()
    if "expecting value" in low:
        return "拿不到这个链接的视频信息，可能链接已失效或站点需要登录"
    if "timed out" in low or "timeout" in low:
        return "解析超时，检查网络或代理设置"
    if "unicode" in low or "codec" in low:
        return "解析结果读取失败，重试一次；仍不行请反馈这个链接"
    return msg[:200] or "解析失败"


def analyze(url, playlist=False, source=""):
    # 模型仓库链接：仓库首页列出文件供选择，单个文件给出大小和 sha256
    hfi = None
    try:
        cfg = job.load_cfg()
        hfi = hf.parse_url(url, cfg.get("hf_mirror"), cfg.get("ms_mirror"))
        # 带了 source（搜索页那一侧）就锁定源，和下载端保持同一套规则
        if hfi and not source:
            hfi, _ = hf.prefer_ms(hfi, cfg)
    except Exception:
        hfi = None
    if hfi:
        files, tree_err = [], ""
        try:
            files = hf.list_tree(hfi["repo"], hfi["revision"], hfi["mirror"])
        except Exception as e:
            tree_err = str(e)[:200]
        base = {
            "uploader": hfi["repo"],
            "duration": 0, "thumbnail": "", "webpage_url": url,
            "extractor": "ModelScope" if hfi.get("hub") == "modelscope" else "HuggingFace",
            "heights": [], "formats": [],
            "is_playlist": False, "count": 1, "is_file": True,
            "hf_repo": hfi["repo"], "hf_revision": hfi["revision"],
            "hf_mirror": hfi["mirror"], "hf_source": hfi.get("hub") or "huggingface",
        }
        if hfi.get("path"):
            entry = hf.find_entry(files, hfi["path"]) or {}
            base.update({
                "title": os.path.basename(hfi["path"]),
                "filesize": int(entry.get("size") or 0),
                "hf_path": hfi["path"],
                "hf_sha256": entry.get("sha256") or "",
                "hf_url": hf.resolve_url(hfi["repo"], hfi["revision"], hfi["path"],
                                         hfi["mirror"]),
            })
            return base
        # 直链由后端算好（前端不再自己拼，避免编码规则不一致）
        hf_files = []
        for f in files[:200]:
            f = dict(f)
            f["url"] = hf.resolve_url(hfi["repo"], hfi["revision"], f.get("path") or "",
                                      hfi["mirror"])
            hf_files.append(f)
        base.update({
            "title": hfi["repo"],
            "filesize": 0,
            "hf_files": hf_files,
            "hf_count": len(files),
            "hf_error": tree_err,
        })
        return base

    # 直链文件（.iso/.zip/.gguf…）不需要 yt-dlp：不少镜像站对浏览器 UA 返回 403，
    # 交给 yt-dlp 只会报「解析失败」。这里直接按文件名 + 探测大小返回。
    direct = job.direct_filename(url)
    if direct:
        size = 0
        try:
            size, _ = dlfile.probe(url)
        except Exception:
            pass
        return {
            "title": direct,
            "uploader": "",
            "duration": 0,
            "thumbnail": "",
            "webpage_url": url,
            "extractor": "直链文件",
            "heights": [],
            "formats": [],
            "is_playlist": False,
            "count": 1,
            "is_file": True,
            "filesize": size,
        }
    if not download.YDL:
        return {"error": "找不到 yt-dlp"}
    cmd = download.YDL + ["-J", "--no-warnings", "--ignore-config", "--socket-timeout", "20"]
    if playlist:
        cmd += ["--flat-playlist"]
    else:
        cmd += ["--no-playlist"]
    cfg = job.load_cfg()
    px = job.proxy_for(url)
    if px:
        cmd += ["--proxy", px]
    if cfg.get("cookies_browser"):
        cmd += ["--cookies-from-browser", cfg["cookies_browser"]]
    if download.FFMPEG_DIR:
        cmd += ["--ffmpeg-location", download.FFMPEG_DIR]
    cmd.append(url)
    rc, out = 0, ""
    try:
        rc, out = job.run_capture(cmd, timeout=150)
        body = out[out.find("{"):] if "{" in out else out
        data = json.loads(body)
    except Exception as e:
        return {"error": "解析失败：%s" % _parse_reason(out, e)}
    if not isinstance(data, dict):
        # yt-dlp 对"解析不出来"会直接输出 null，json.loads 能过但后面全崩
        return {"error": "解析失败：%s" % _parse_reason(out, "拿不到视频信息")}

    formats = []
    for f in data.get("formats") or []:
        if f.get("vcodec") == "none" and f.get("acodec") == "none":
            continue
        formats.append({
            "id": f.get("format_id"),
            "ext": f.get("ext"),
            "height": f.get("height"),
            "fps": f.get("fps"),
            "vcodec": f.get("vcodec"),
            "acodec": f.get("acodec"),
            "tbr": f.get("tbr"),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
        })
    formats.sort(key=lambda x: (-(x["height"] or 0), -(x["tbr"] or 0)))
    heights = sorted({f["height"] for f in formats if f["height"]}, reverse=True)
    return {
        "title": data.get("title"),
        "uploader": data.get("uploader") or data.get("channel"),
        "duration": data.get("duration"),
        "thumbnail": data.get("thumbnail"),
        "webpage_url": data.get("webpage_url"),
        "extractor": data.get("extractor_key"),
        "heights": heights,
        "formats": formats[:40],
        "is_playlist": data.get("_type") == "playlist",
        "count": data.get("playlist_count") or 1,
    }


# --------------------------------------------------------------------------- #
# HTTP Handler
# --------------------------------------------------------------------------- #


def _delayed_exit(delay=0.8):
    """给响应一点时间发出去，再结束进程（SQLite 为 WAL，数据不会丢）。"""
    time.sleep(delay)
    os._exit(0)

class Handler(BaseHTTPRequestHandler):
    server_version = "FreeDL/1.0.0V"

    def log_message(self, fmt, *args):
        pass

    def _local_host_ok(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host[1:host.find("]")] if "]" in host else host
        elif ":" in host:
            host = host.rsplit(":", 1)[0]
        return host in LOCAL_HOSTS

    def _origin_allowed(self):
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not origin:
            return True
        if origin.startswith(EXT_ORIGIN_PREFIXES):
            return True
        port = self.server.server_address[1]
        return origin in ("http://127.0.0.1:%d" % port,
                          "http://localhost:%d" % port)

    def _allowed_origin(self):
        origin = self.headers.get("Origin")
        return origin if origin and self._origin_allowed() else None

    def _request_ok(self):
        return self._local_host_ok() and self._origin_allowed()

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        origin = self._allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_OPTIONS(self):
        if not self._request_ok():
            self._send(403, "forbidden", "text/plain; charset=utf-8")
            return
        self.send_response(204)
        origin = self._allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            self._json({"error": "Content-Length 非法"}, 400)
            return None
        if n < 0 or n > MAX_BODY:
            self._json({"error": "请求体过大"}, 413)
            return None
        try:
            raw = self.rfile.read(n) if n else b"{}"
        except Exception:
            self._json({"error": "请求体读取失败"}, 400)
            return None
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:
            # 以前非法 JSON 会被吞成 {}，POST 看起来成功但什么都没改（配置项静默失效）
            self._json({"error": "请求体不是合法 JSON：%s" % e}, 400)
            return None

    # ------------------------------------------------------------------------- #
    # GET
    # ------------------------------------------------------------------------- #

    def do_GET(self):
        if not self._local_host_ok():
            self._json({"error": "forbidden"}, 403)
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path == "/api/ping":
            # 存活探针：只回一个常量，不读配置、不联网，冷启动也是毫秒级。
            # 别的实例靠它判断"端口上已经有一个 FreeDL"，别在这里挂任何 I/O。
            self._json({"ok": True, "app": "FreeDL", "pid": os.getpid()})
            return
        if path == "/api/jobs":
            self._handle_get_jobs()
            return
        if path == "/api/config":
            self._handle_get_config()
            return
        if path == "/api/history":
            self._handle_get_history()
            return
        if path == "/api/stats":
            self._handle_get_stats()
            return
        if path == "/api/models/search":
            self._handle_get_model_search()
            return
        if path == "/api/models/files":
            self._handle_get_model_files()
            return
        self._json({"error": "not found"}, 404)

    def _serve_index(self):
        try:
            with open(os.path.join(job.BASE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        except Exception as e:
            self._send(500, "index.html 读取失败: %s" % e, "text/plain; charset=utf-8")

    def _handle_get_jobs(self):
        with download.JOBS_LOCK:
            self._json({"jobs": [j.dict() for j in download.JOBS]})

    def _handle_get_config(self):
        cfg = job.load_cfg()
        cfg["_ffmpeg"] = download.FFMPEG_DIR
        cfg["_ytdlp"] = " ".join(download.YDL) if download.YDL else ""
        cfg["_version"] = job.local_version()
        cfg["_latest"] = job.latest_version()
        cfg["_has_update"] = job.has_update()
        self._json(mask_cfg(cfg))

    def _handle_get_history(self):
        q = ""
        try:
            q = urllib.parse.parse_qs(urlparse(self.path).query).get("q", [""])[0]
        except Exception:
            pass
        self._json({"history": db.search_history(q, limit=200)})

    def _handle_get_stats(self):
        self._json(db.stats_summary())

    # ---- 找模型 ---------------------------------------------------------- #

    def _handle_get_model_search(self):
        """关键词搜仓库。hub=huggingface|modelscope，gguf=1 只看 GGUF 仓库。"""
        qs = urllib.parse.parse_qs(urlparse(self.path).query)
        hub = (qs.get("hub") or ["huggingface"])[0]
        q = (qs.get("q") or [""])[0]
        gguf = (qs.get("gguf") or ["0"])[0] in ("1", "true")
        try:
            page = int((qs.get("page") or ["1"])[0] or 1)
            size = int((qs.get("page_size") or ["30"])[0] or 30)
        except Exception:
            page, size = 1, 30
        try:
            self._json(hf.search_models(q, hub, limit=size, page=page, gguf_only=gguf))
        except Exception as e:
            msg = str(e)
            if "429" in msg:
                msg = "被上游限流了（429），等半分钟再搜，或先换个关键词"
            else:
                msg = "搜索失败：%s" % msg[:160]
            self._json({"error": msg, "items": [], "hub": hub})

    def _handle_get_model_files(self):
        """列仓库文件（按分片合并），并标出本地是否已有这份文件。"""
        qs = urllib.parse.parse_qs(urlparse(self.path).query)
        hub = (qs.get("hub") or ["huggingface"])[0]
        repo = (qs.get("repo") or [""])[0]
        rev = (qs.get("revision") or [""])[0]
        fmt = (qs.get("fmt") or ["gguf"])[0]
        if not repo:
            self._json({"error": "缺少仓库名"}, 400)
            return
        try:
            res = hf.repo_files(repo, hub, rev, gguf_only=(fmt != "all"))
        except Exception as e:
            msg = str(e)
            if "429" in msg:
                msg = "被上游限流了（429），等半分钟再点一次"
            else:
                msg = "读取仓库失败：%s" % msg[:160]
            self._json({"error": msg, "files": []})
            return

        # 本地是否已有：落点由 hf.local_dest 统一算，和 native_download 同一份规则
        cfg = job.load_cfg()
        auto = cfg.get("hf_auto_dir", True)
        dl_dir = cfg.get("download_dir") or ""
        for f in res.get("files") or []:
            dest = hf.local_dest(cfg, repo, f["path"])
            try:
                has = os.path.isfile(dest)
                got = os.path.getsize(dest) if has else 0
            except Exception:
                has, got = False, 0
            if not has and auto:
                # 老版本回退 yt-dlp 时会把小文件平铺在下载目录，这里认一下
                flat = os.path.join(dl_dir, f["name"])
                try:
                    if os.path.isfile(flat):
                        dest, has, got = flat, True, os.path.getsize(flat)
                except Exception:
                    pass
            f["local"] = {"exists": has, "size": got,
                          "done": bool(has and f["size"] and got >= f["size"]),
                          "path": dest}
        self._json(res)

    # ------------------------------------------------------------------------- #
    # POST
    # ------------------------------------------------------------------------- #

    def do_POST(self):
        if not self._request_ok():
            self._json({"error": "forbidden"}, 403)
            return
        path = urlparse(self.path).path
        body = self._body()
        if body is None:
            return

        if path == "/api/download":
            self._handle_post_download(body)
            return
        if path == "/api/cancel":
            self._handle_post_cancel(body)
            return
        if path == "/api/pause":
            self._handle_post_pause(body)
            return
        if path == "/api/resume":
            self._handle_post_resume(body)
            return
        if path == "/api/reorder":
            self._handle_post_reorder(body)
            return
        if path == "/api/clear":
            self._handle_post_clear()
            return
        if path == "/api/speedtest":
            self._handle_post_speedtest(body)
            return
        if path == "/api/update":
            self._handle_post_update(body)
            return
        if path == "/api/config":
            self._handle_post_config(body)
            return
        if path == "/api/analyze":
            self._handle_post_analyze(body)
            return
        if path == "/api/open":
            self._handle_post_open(body)
            return
        if path == "/api/quit":
            self._handle_post_quit()
            return

        self._json({"error": "not found"}, 404)

    def _handle_post_quit(self):
        """关闭 FreeDL 本地服务。

        FreeDL 是没有窗口的后台进程，没有这个接口时用户只能去任务管理器强杀。
        退出前先给活跃任务置停止信号，进度留在库里，重启可续传。
        """
        try:
            with download.JOBS_LOCK:
                for j in list(download.JOBS):
                    if j.status in ("queued", "running") and j.stop_event:
                        j.stop_event.set()
        except Exception:
            pass
        self._json({"ok": True})
        threading.Thread(target=_delayed_exit, daemon=True).start()

    def _handle_post_download(self, body):
        urls = body.get("urls") or []
        if isinstance(urls, str):
            urls = re.split(r"[\r\n]+", urls)
        opts = body.get("opts") or {}
        added, skipped, invalid = [], [], []
        skip_done = opts.get("skip_done", True)
        if urls:
            download.reset_after_action()
        for u in urls:
            u = (u or "").strip()
            if not u:
                continue
            if not is_supported_url(u):
                invalid.append(u)
                continue
            if skip_done:
                done = db.find_done(u)
                if done:
                    skipped.append({"url": u, "file": done["file"], "title": done["title"]})
                    continue
            j = job.Job(u, opts)
            with download.JOBS_LOCK:
                download.JOBS.append(j)
            db.upsert_job(j)
            with download.QUEUE_COND:
                download.JOB_QUEUE.append(j.id)
                download.QUEUE_COND.notify()
            added.append(j.id)
        self._json({"ok": True, "ids": added, "skipped": skipped, "invalid": invalid})

    def _handle_post_cancel(self, body):
        j = download.get_job(body.get("id") or "")
        # 暂停中的任务也要能直接取消，以前得先 resume 再 cancel，反而会把残件再下一截
        if j and j.status in ("queued", "running", "paused"):
            j.status = "canceled"
            j.phase = "已取消"
            if j.stop_event:
                j.stop_event.set()
            if j.proc:
                download.kill_tree(j.proc)
            with download.QUEUE_COND:
                if j.id in download.JOB_QUEUE:
                    download.JOB_QUEUE.remove(j.id)
            db.upsert_job(j)
            self._json({"ok": True})
        else:
            self._json({"ok": False, "error": "任务不存在或已结束"})

    def _handle_post_pause(self, body):
        j = download.get_job(body.get("id") or "")
        if not j or j.status not in ("queued", "running"):
            self._json({"ok": False, "error": "任务不存在或不可暂停"})
            return
        j.gen += 1
        j.status = "paused"
        j.phase = "已暂停"
        if j.stop_event:
            j.stop_event.set()
        if j.proc:
            download.kill_tree(j.proc)
        with download.QUEUE_COND:
            if j.id in download.JOB_QUEUE:
                download.JOB_QUEUE.remove(j.id)
        db.upsert_job(j)
        self._json({"ok": True})

    def _handle_post_resume(self, body):
        j = download.get_job(body.get("id") or "")
        if not j or j.status != "paused":
            self._json({"ok": False, "error": "任务不存在或不在暂停状态"})
            return
        j.gen += 1
        j.status = "queued"
        j.phase = "等待继续"
        j.resumed = True
        with download.QUEUE_COND:
            if j.id not in download.JOB_QUEUE:
                download.JOB_QUEUE.append(j.id)
                download.QUEUE_COND.notify()
        db.upsert_job(j)
        self._json({"ok": True})

    def _handle_post_reorder(self, body):
        ids = body.get("ids") or []
        order = {i: idx for idx, i in enumerate(ids)}
        with download.JOBS_LOCK:
            download.JOBS.sort(key=lambda j: order.get(j.id, 1e9))
        with download.QUEUE_COND:
            pending = [i for i in ids if i in download.JOB_QUEUE]
            for i in list(download.JOB_QUEUE):
                if i in order:
                    download.JOB_QUEUE.remove(i)
            download.JOB_QUEUE[:0] = pending
        self._json({"ok": True})

    def _handle_post_clear(self):
        removed = []
        with download.JOBS_LOCK:
            for j in list(download.JOBS):
                if j.status in ("done", "error", "canceled", "paused"):
                    download.JOBS.remove(j)
                    removed.append(j.id)
        try:
            db.delete_jobs(removed)   # 同步删库，否则重启会被 restore_pending 又捡回来
        except Exception:
            pass
        self._json({"ok": True, "removed": len(removed)})

    def _handle_post_speedtest(self, body):
        mbps, cached = job.quick_speedtest(force=bool(body.get("force")))
        self._json({
            "mbps": mbps,
            "cached": cached,
            "threads": job.tier_threads(mbps),
            "chunk": "16M" if mbps > 300 else ("10M" if mbps > 100 else "4M"),
            "hosts": len(db.stats_summary().get("hosts") or []),
        })

    def _handle_post_update(self, body):
        force = bool(body.get("force"))
        cur = job.local_version()
        new = job.latest_version(force=True)
        kc, kn = job.version_key(cur), job.version_key(new)
        if not force and kc and kn and kn <= kc:
            self._json({"ok": True, "up_to_date": True, "old": cur, "new": cur})
            return
        self._json(job.do_update())

    def _handle_post_config(self, body):
        cfg = job.load_cfg()
        for k in job.DEFAULT_CFG:
            if k in body and k != "hf_token":
                cfg[k] = body[k]
        # Token 不在 GET 里回明文，前端拿不到旧值，所以：
        # 空串 = 保持不变，__CLEAR__ = 清掉，其它值 = 覆盖
        if "hf_token" in body:
            v = str(body.get("hf_token") or "").strip()
            if v == "__CLEAR__":
                cfg["hf_token"] = ""
            elif v:
                cfg["hf_token"] = v
        cfg["concurrency"] = max(1, min(8, int(cfg.get("concurrency") or 2)))
        fv = str(cfg.get("fragments") or "8").strip().lower()
        if fv in ("auto", "smart", "智能", "0"):
            cfg["fragments"] = "auto"
        else:
            try:
                cfg["fragments"] = max(1, min(16, int(fv)))
            except Exception:
                cfg["fragments"] = 8
        job.save_cfg(cfg)
        self._json({"ok": True, "config": mask_cfg(cfg)})

    def _handle_post_analyze(self, body):
        url = (body.get("url") or "").strip()
        if not url:
            self._json({"error": "缺少链接"}, 400)
            return
        if not is_supported_url(url):
            self._json({"error": "只支持 http/https 链接"}, 400)
            return
        info = analyze(url, bool(body.get("playlist")), str(body.get("source") or ""))
        self._json(info)

    def _handle_post_open(self, body):
        cfg_dir = os.path.realpath(job.load_cfg()["download_dir"])
        raw = (body.get("path") or "").strip()
        is_file = bool(raw) and os.path.isfile(raw)
        # 传进来的可能是文件（历史记录/任务里的“打开”），统一打开它所在的文件夹
        target = os.path.dirname(raw) if is_file else (raw or cfg_dir)
        real = os.path.realpath(target)
        try:
            inside = (os.path.commonpath([os.path.normcase(real), os.path.normcase(cfg_dir)])
                      == os.path.normcase(cfg_dir))
        except ValueError:
            inside = False
        # 允许下载目录内，以及数据库里记录过的旧下载文件（防止改过目录后打不开历史）
        if not (inside or (is_file and db.is_known_file(raw))):
            self._json({"ok": False, "error": "只能打开下载目录内的文件夹"}, 403)
            return
        try:
            os.makedirs(target, exist_ok=True)
        except Exception:
            pass
        if os.path.isdir(target) and job.IS_WIN and not os.environ.get("FREEDL_NO_OPEN"):
            try:
                os.startfile(target)
            except Exception:
                pass
        self._json({"ok": True, "path": target})


# --------------------------------------------------------------------------- #
# Server wrapper
# --------------------------------------------------------------------------- #

def free_dl_alive(port):
    """端口上是否已经跑着一个 FreeDL。

    先打 /api/ping：它不触发任何网络请求，冷启动也是毫秒级。
    老版本没有这个端点，退回 /api/config —— 但它冷启动首次调用要做内核版本联网检查，
    实测要 4~6 秒才返回。超时给 8 秒，否则守卫会误判成"端口被其它程序占用"。
    """
    base = "http://127.0.0.1:%d" % port
    try:
        with urllib.request.urlopen(base + "/api/ping", timeout=2) as r:
            if json.loads(r.read().decode("utf-8")).get("app") == "FreeDL":
                return True
    except Exception:
        pass
    try:
        with urllib.request.urlopen(base + "/api/config", timeout=8) as r:
            return "download_dir" in json.loads(r.read().decode("utf-8"))
    except Exception:
        return False


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
