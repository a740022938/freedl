# -*- coding: utf-8 -*-
"""FreeDL 工具模块：Job 类 + 所有工具函数。

职责：
  - Job 数据类
  - 版本检测 / 升级
  - 测速 / 智能线程
  - 站点分流 / 代理
  - 分析 / 类型识别
  - 通知 / 关机
  - 构建 yt-dlp 参数
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
CONFIG_PATH = os.path.join(BASE, "config.json")
IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0

# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #

DEFAULT_CFG = {
    "download_dir": os.path.join(os.path.expanduser("~"), "Downloads", "FreeDL"),
    "concurrency": 2,
    "fragments": 8,
    "chunk_size": "10M",
    "cookies_browser": "",
    "cookies_file": "",
    "proxy": "",
    "proxy_mode": "auto",
    "direct_hosts": "",
    "notify": True,
    "after_action": "none",
    "open_folder": False,
    "limit_rate": "",
    "sub_langs": "zh-Hans,zh-CN,zh,en",
    "ffmpeg_dir": "",
    "port": 8765,
    # HF 模型下载：镜像前缀 + 落盘根目录（空则用 download_dir）。
    # 落点固定为 <hf_dir>/<作者>__<仓库>/<原路径>，与 LocModel 的模型目录一致。
    "hf_mirror": "https://hf-mirror.com",
    # 模型落盘根目录；留空则回退到 download_dir（换机器/装机时不写死盘符）
    "hf_dir": "",
    # gated 仓库（部分 abliterated / 商用模型）要登录才能拉，填 hf_ 开头的 token；只存本地
    "hf_token": "",
    # ModelScope 源：实测比 hf-mirror 快约 7 倍（单文件 22.9 → 160+ MB/s）
    "ms_mirror": "https://modelscope.cn",
    # 打开时 HF 链接会先探测 ModelScope 同仓库同名文件，命中就改投 MS
    "ms_prefer": True,
    # 打开时 HF 文件自动归档到 hf_dir（LocModel 能直接扫描到）；关闭则当普通直链处理
    "hf_auto_dir": True,
}

PIP_INDEX = "https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple"
CFG_LOCK = threading.RLock()


def load_cfg():
    with CFG_LOCK:
        cfg = dict(DEFAULT_CFG)
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
        except Exception:
            pass
        d = cfg.get("download_dir") or ""
        parent = os.path.dirname(d) if d else ""
        if not d or not parent or not os.path.isdir(parent):
            cfg["download_dir"] = DEFAULT_CFG["download_dir"]
        fd = cfg.get("ffmpeg_dir") or ""
        if fd and not os.path.isfile(os.path.join(fd, "ffmpeg.exe" if IS_WIN else "ffmpeg")):
            cfg["ffmpeg_dir"] = ""
        return cfg


def save_cfg(cfg):
    with CFG_LOCK:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------- #
# 工具定位
# --------------------------------------------------------------------------- #

def find_ytdlp():
    """找一个能跑的 yt-dlp。返回拼好的命令行前缀（不含参数）。

    顺序：PATH 里的 yt-dlp → 自带的 tools\\yt-dlp.exe → 打包版内嵌模块 → 便携 Python 的 -m
    """
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    local = os.path.join(ROOT, "tools", "yt-dlp.exe")
    if os.path.isfile(local):
        return [local]
    try:
        import yt_dlp  # noqa: F401
    except Exception:
        return None
    if getattr(sys, "frozen", False):
        # 打包后 sys.executable 就是 FreeDL.exe，它没有 -m 语义：
        # 用 server.py 里的 --ytdlp 分支当入口，参数原样转给内嵌的 yt_dlp.main()
        return [sys.executable, "--ytdlp"]
    return [sys.executable, "-m", "yt_dlp"]


def find_ffmpeg_dir():
    cfg = load_cfg()
    cands = [
        os.path.join(ROOT, "tools", "ffmpeg", "bin"),
        os.path.join(ROOT, "tools", "ffmpeg"),
    ]
    if cfg.get("ffmpeg_dir"):
        cands.append(cfg["ffmpeg_dir"])
    exe = shutil.which("ffmpeg")
    if exe:
        cands.append(os.path.dirname(exe))
    for d in cands:
        if d and os.path.isfile(os.path.join(d, "ffmpeg.exe" if IS_WIN else "ffmpeg")):
            return d
    return ""


# --------------------------------------------------------------------------- #
# 版本
# --------------------------------------------------------------------------- #

VERSION_CACHE = {"local": "", "latest": "", "checked": 0.0}
UPDATE_LOCK = threading.Lock()


def local_version():
    if VERSION_CACHE["local"]:
        return VERSION_CACHE["local"]
    v = ""
    try:
        rc, out = run_capture((find_ytdlp() or []) + ["--version"], timeout=30)
        lines = [x.strip() for x in (out or "").splitlines() if x.strip()]
        if lines:
            v = lines[-1]
    except Exception:
        pass
    VERSION_CACHE["local"] = v
    return v


def version_key(v):
    v = (v or "").strip()
    if not v or re.search(r"(dev|a|b|rc|post)\d*", v):
        return None
    nums = re.findall(r"\d+", v)
    if not nums:
        return None
    return tuple(int(x) for x in nums[:4])


def _latest_from_pypi():
    try:
        with urllib.request.urlopen("https://pypi.org/pypi/yt-dlp/json", timeout=6) as r:
            info = (json.loads(r.read().decode("utf-8")) or {}).get("info") or {}
        return info.get("version", "") or ""
    except Exception:
        return ""


def _latest_from_mirror():
    try:
        with urllib.request.urlopen(PIP_INDEX + "/yt-dlp/", timeout=8) as r:
            html = r.read().decode("utf-8", "replace")
        best, best_key = "", None
        for m in re.finditer(r"yt_dlp-([0-9][0-9A-Za-z.]*)-py3", html):
            cand = m.group(1)
            k = version_key(cand)
            if k and (best_key is None or k > best_key):
                best, best_key = cand, k
        return best
    except Exception:
        return ""


def latest_version(force=False):
    now = time.time()
    if not force and VERSION_CACHE["latest"] and now - VERSION_CACHE["checked"] < 1800:
        return VERSION_CACHE["latest"]
    best, best_key = "", None
    for v in (_latest_from_mirror(), _latest_from_pypi()):
        k = version_key(v)
        if k and (best_key is None or k > best_key):
            best, best_key = v, k
    if not best:
        best = VERSION_CACHE["latest"]
    VERSION_CACHE["latest"] = best
    VERSION_CACHE["checked"] = now
    return best


def has_update():
    cur, new = local_version(), latest_version()
    kc, kn = version_key(cur), version_key(new)
    return bool(kc and kn and kn > kc)


YTDLP_EXE_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
# 国内直连 GitHub release 实测仅 ~70KB/s 且无进度反馈时极像卡死，镜像优先、直连兜底
YTDLP_EXE_MIRROR = "https://gh-proxy.com/" + YTDLP_EXE_URL


def _download_ytdlp_exe(dest, timeout=180, url=YTDLP_EXE_URL, deadline=600):
    """打包版升级：下载最新 yt-dlp.exe 到 dest。返回 (ok, 说明)。

    timeout 是单次 socket 操作上限，慢速滴流不会触发；deadline 才是总时限。
    """
    tmp = dest[:-4] + "-new.exe" if dest.lower().endswith(".exe") else dest + ".new"
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "FreeDL-Updater"})
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
            while True:
                if time.time() - t0 > deadline:
                    raise TimeoutError("超过总时限 %ds" % deadline)
                chunk = r.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
        size = os.path.getsize(tmp)
        # 基础校验：PE 可执行文件 + 合理大小（yt-dlp.exe 通常 > 10MB）
        with open(tmp, "rb") as f:
            magic = f.read(2)
        if size < 5 * 1024 * 1024 or magic != b"MZ":
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, "下载文件不是有效的 exe(size=%d, magic=%r)" % (size, magic)
        os.replace(tmp, dest)
        return True, "已下载 %d 字节" % size
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return False, "下载异常: " + str(e)[:300]


def do_update():
    if not UPDATE_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "已经有一个更新在进行中"}
    try:
        old = local_version()
        if getattr(sys, "frozen", False):
            # 打包版没有 pip：下载最新独立 exe 覆盖 tools\yt-dlp.exe。
            # find_ytdlp() 优先用 tools\ 里的 exe，低于它时才会回退内嵌内核。
            exe = os.path.join(ROOT, "tools", "yt-dlp.exe")
            ok, detail = _download_ytdlp_exe(exe, url=YTDLP_EXE_MIRROR)
            if not ok:
                ok, detail = _download_ytdlp_exe(exe, url=YTDLP_EXE_URL)
            # 替换 exe 后本进程持有的是旧句柄，local_version() 可能暂时读不到。
            # 从 GitHub URL 取不到版本时用最新版探测值兜底，保证界面立即刷新。
            new = ""
            if ok:
                try:
                    new = latest_version(force=True) or ""
                except Exception:
                    new = ""
                VERSION_CACHE["local"] = new
            else:
                VERSION_CACHE["local"] = ""
            return {
                "ok": ok,
                "old": old,
                "new": new,
                "changed": version_key(new) != version_key(old),
                "log": [detail],
                "error": "" if ok else detail,
            }
        cmd = [sys.executable, "-m", "pip", "install", "-U", "yt-dlp", "-i", PIP_INDEX,
               "--disable-pip-version-check", "--no-input"]
        rc, out = run_capture(cmd, timeout=900)
        VERSION_CACHE["local"] = ""
        new = local_version()

        if rc == 0 and new and version_key(new) and version_key(old) == version_key(new):
            official = _latest_from_pypi()
            if version_key(official) and version_key(official) > version_key(new):
                rc2, out2 = run_capture(
                    [sys.executable, "-m", "pip", "install", "-U", "yt-dlp",
                     "-i", "https://pypi.org/simple", "--disable-pip-version-check", "--no-input"],
                    timeout=900)
                VERSION_CACHE["local"] = ""
                if rc2 == 0:
                    new = local_version()
                    out = (out or "") + "\n" + (out2 or "")

        lines = [x for x in (out or "").splitlines() if x.strip()]
        ok = rc == 0
        return {
            "ok": ok,
            "old": old,
            "new": new,
            "changed": version_key(new) != version_key(old),
            "log": lines[-14:],
            "error": "" if ok else "\n".join(lines[-6:]),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)[:400]}
    finally:
        UPDATE_LOCK.release()


def run_capture(cmd, timeout=120):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    p = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    return p.returncode, p.stdout or ""


# --------------------------------------------------------------------------- #
# 测速 & 线程
# --------------------------------------------------------------------------- #

SPEED_URLS = [
    "https://mirrors.tuna.tsinghua.edu.cn/speedtest/1000mb.bin",
    "https://registry.npmmirror.com/-/binary/ffmpeg-builds/v8.1.3/ffmpeg-8.1.3-linux-x64-gpl.tar.xz",
]
SPEED_CACHE = {"mbps": 0.0, "ts": 0.0}
SPEED_LOCK = threading.Lock()


def _probe(url, start, seconds, acc):
    total = 0
    t0 = time.time()
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Range": "bytes=%d-%d" % (start, start + 32 * 1024 * 1024 - 1),
                "User-Agent": "FreeDL/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as r:
            while time.time() - t0 < seconds:
                buf = r.read(262144)
                if not buf:
                    break
                total += len(buf)
    except Exception:
        pass
    acc.append((total, max(0.1, time.time() - t0)))


def quick_speedtest(seconds=4, conns=3, force=False):
    with SPEED_LOCK:
        now = time.time()
        if not force and SPEED_CACHE["mbps"] and now - SPEED_CACHE["ts"] < 1800:
            return SPEED_CACHE["mbps"], True
        mbps = 0.0
        for url in SPEED_URLS:
            acc = []
            t0 = time.time()
            ths = []
            for i in range(max(1, conns)):
                t = threading.Thread(target=_probe, args=(url, i * 40 * 1024 * 1024, seconds, acc))
                t.daemon = True
                ths.append(t)
                t.start()
            for t in ths:
                t.join(seconds + 12)
            elapsed = max(0.5, time.time() - t0)
            total = sum(a[0] for a in acc)
            mbps = total * 8 / elapsed / 1e6
            if mbps > 0.5:
                break
        if mbps > 0:
            SPEED_CACHE["mbps"] = mbps
            SPEED_CACHE["ts"] = time.time()
        return round(SPEED_CACHE["mbps"], 1), False


def tier_threads(mbps):
    if mbps < 30:
        return 3
    if mbps < 80:
        return 4
    if mbps < 200:
        return 6
    if mbps < 400:
        return 10
    if mbps < 700:
        return 12
    return 16


# --------------------------------------------------------------------------- #
# 站点分流
# --------------------------------------------------------------------------- #

DOMESTIC_TLDS = {"cn"}

DOMESTIC_HOSTS = {
    "bilibili.com", "b23.tv", "bilivideo.com", "hdslb.com",
    "douyin.com", "iesdouyin.com", "iqiyi.com", "youku.com", "alicdn.com",
    "qq.com", "gtimg.com", "weixin.qq.com", "163.com", "126.com",
    "weibo.com", "weibo.cn", "zhihu.com", "zhimg.com",
    "taobao.com", "tmall.com", "jd.com", "baidu.com", "baidustatic.com", "bdimg.com",
    "huawei.com", "aliyun.com", "aliyuncs.com", "tencent.com", "csdn.net",
    "cctv.com", "mgtv.com", "sohu.com", "sina.com.cn", "sinaimg.cn",
    "t.cn", "kuaishou.com", "ksyuncs.com", "xiaohongshu.com", "xhscdn.com", "acfun.cn",
    "mirrors.tuna.tsinghua.edu.cn", "tuna.tsinghua.edu.cn", "hf-mirror.com",
    "npmmirror.com", "registry.npmmirror.com", "ustc.edu.cn", "mirrors.ustc.edu.cn",
}


def is_domestic(host):
    host = (host or "").lower()
    if not host:
        return True
    if host in ("localhost", "127.0.0.1") or re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host):
        return True
    tld = host.rsplit(".", 1)[-1]
    if tld in DOMESTIC_TLDS or host.endswith(".cn"):
        return True
    return any(host == d or host.endswith("." + d) for d in DOMESTIC_HOSTS)


def proxy_for(url):
    cfg = load_cfg()
    proxy = (cfg.get("proxy") or "").strip()
    if not proxy:
        return None
    mode = (cfg.get("proxy_mode") or "auto").strip().lower()
    if mode in ("off", "none", "direct", "直连"):
        return None
    if mode in ("all", "proxy", "global", "全局", "代理"):
        return proxy
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    extra_raw = cfg.get("direct_hosts") or ""
    extra = {s.strip().lower() for s in extra_raw.replace("，", ",").split(",") if s.strip()}
    if any(host == s or host.endswith("." + s) for s in extra):
        return None
    return None if is_domestic(host) else proxy


# --------------------------------------------------------------------------- #
# 通知 & 关机
# --------------------------------------------------------------------------- #

def notify(title, message):
    try:
        script = os.path.join(BASE, "notify.ps1")
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", script, str(title), str(message)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def after_action_run():
    cfg = load_cfg()
    action = (cfg.get("after_action") or "none").strip().lower()
    if action not in ("shutdown", "sleep", "hibernate", "关机", "睡眠", "休眠"):
        return
    try:
        if action in ("shutdown", "关机"):
            subprocess.Popen(["shutdown", "/s", "/t", "60", "/c", "FreeDL：下载全部完成，60 秒后关机"],
                             creationflags=CREATE_NO_WINDOW)
        elif action in ("sleep", "睡眠"):
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                             creationflags=CREATE_NO_WINDOW)
        else:
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "1,1,0"],
                             creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #

PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


class Job(object):
    def __init__(self, url, opts, job_id=None):
        self.id = job_id or uuid.uuid4().hex[:10]
        self.url = url
        self.opts = opts or {}
        self.status = "queued"
        self.percent = 0.0
        self.speed = ""
        self.eta = ""
        self.size = ""
        self.title = ""
        self.file = ""
        self.error = ""
        self.phase = "排队中"
        self.log = []
        self.proc = None
        self.stop_event = None
        self.last_save = 0.0
        self.threads = 8
        self.peak = 0.0
        self.curve = []
        self.resumed = False
        self.kind = ""
        self.kind_note = ""
        self.auto_note = ""
        self.segs = []
        self.created = time.time()
        self.finished = 0.0
        self.gen = 0               # 暂停/继续时 +1，旧实例不许再写最终状态
        self.run_lock = threading.Lock()

    def dict(self):
        return {
            "id": self.id,
            "url": self.url,
            "status": self.status,
            "percent": round(self.percent, 1),
            "speed": self.speed,
            "eta": self.eta,
            "size": self.size,
            "title": self.title,
            "file": self.file,
            "error": self.error,
            "phase": self.phase,
            "threads": self.threads,
            "kind": self.kind,
            "kind_note": self.kind_note,
            "auto_note": self.auto_note,
            "segs": self.segs,
            "curve": self.curve[-120:],
            "log": self.log[-40:],
        }


DIRECT_EXTS = {
    ".iso", ".img", ".exe", ".msi", ".msix", ".appx", ".zip", ".7z", ".rar",
    ".tar", ".gz", ".xz", ".bz2", ".zst", ".tgz", ".zstd", ".lz4", ".cab",
    ".json", ".safetensors", ".gguf",
    ".bin", ".onnx", ".pt", ".pth", ".ckpt", ".pdf", ".docx", ".xlsx", ".pptx",
    ".apk", ".dmg", ".deb", ".rpm", ".mp4", ".mkv", ".mp3", ".flac", ".wav",
    ".torrent", ".parquet", ".whl", ".jar",
}


def direct_filename(url):
    try:
        p = urllib.parse.urlparse(url)
        name = urllib.parse.unquote(os.path.basename(p.path or ""))
        if not name or "." not in name:
            return None
        ext = os.path.splitext(name)[1].lower()
        if ext not in DIRECT_EXTS:
            return None
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
        if not name:
            return None
        base, e = os.path.splitext(name)
        return base[:120] + e
    except Exception:
        return None


KIND_NAMES = {"video": "视频", "audio": "音频", "file": "文件"}


def detect_kind(job):
    if direct_filename(job.url):
        return "file"
    try:
        # 解析逻辑在 api 里（依赖 download.YDL），这里就近导入避免循环依赖
        import api
        info = api.analyze(job.url, False)
    except Exception:
        return "video"
    if not info or info.get("error"):
        return "video"
    fmts = info.get("formats") or []
    has_video = any((f.get("vcodec") or "none") != "none" for f in fmts)
    has_audio = any((f.get("acodec") or "none") != "none" for f in fmts)
    if has_video:
        return "video"
    if has_audio:
        return "audio"
    return "file"


def build_args(job_obj):
    """按任务配置拼 yt-dlp 参数（视频 / 音频 / 直链文件共用）。

    download.parse_line 依赖这里的 --progress-template 输出 FDLP| 进度行。
    """
    cfg = load_cfg()
    opts = job_obj.opts or {}
    kind = job_obj.kind or str(opts.get("mode") or "video")
    args = ["--no-warnings", "--ignore-config", "--newline",
            "--progress-template",
            "download:FDLP|%(progress._percent_str)s|%(progress._speed_str)s|"
            "%(progress._eta_str)s|%(progress._total_bytes_str)s|%(info.title)s"]

    # 输出位置与命名：播放列表自动建子文件夹并按序号排
    out_dir = opts.get("dir") or cfg["download_dir"]
    if opts.get("playlist"):
        args += ["--yes-playlist", "-o",
                 os.path.join(out_dir, "%(playlist_title)s", "%(playlist_index)s - %(title)s.%(ext)s")]
    elif kind == "file":
        # 直链文件必须给死文件名：%(title)s 在 [generic] 提取器里是 URL 的 sha1，
        # 原生多连接不可用回退到 yt-dlp 时会下成 bbe86bff….unknown_video 这种没人认得的残件。
        dest = getattr(job_obj, "file", "") or ""
        if not dest:
            name = direct_filename(job_obj.url)
            dest = os.path.join(out_dir, name) if name else ""
        if dest:
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
            except Exception:
                pass
            args += ["--no-playlist", "-o", dest]
        else:
            args += ["--no-playlist", "-o", os.path.join(out_dir, "%(title)s.%(ext)s")]
    else:
        args += ["--no-playlist", "-o", os.path.join(out_dir, "%(title)s.%(ext)s")]

    quality = str(opts.get("quality") or "best")
    compat = bool(opts.get("compat", True))
    if kind == "audio":
        fmt = str(opts.get("audio_format") or "mp3").lower()
        args += ["-f", "bestaudio/best", "-x", "--audio-format", fmt, "--audio-quality", "0"]
    elif kind == "file":
        pass  # 直链文件原样保存，不挑轨道
    else:
        if quality == "best":
            sel = ("bestvideo*[vcodec^=avc1]+bestaudio[acodec^=aac]/"
                   "bestvideo*[vcodec^=avc]+bestaudio/bestvideo*+bestaudio/best") if compat \
                else "bestvideo*+bestaudio/best"
        else:
            h = re.sub(r"\D", "", quality) or "1080"
            if compat:
                sel = ("bestvideo*[height<=%s][vcodec^=avc1]+bestaudio[acodec^=aac]/"
                       "bestvideo*[height<=%s][vcodec^=avc]+bestaudio/"
                       "bestvideo*[height<=%s]+bestaudio/best[height<=%s]" % (h, h, h, h))
            else:
                sel = "bestvideo*[height<=%s]+bestaudio/best[height<=%s]" % (h, h)
        args += ["-f", sel, "--merge-output-format", "mp4"]

    # 并发分片 + 分块大小（直链的多连接由 dlfile 接管，这里只影响分片流）
    n = max(1, int(getattr(job_obj, "threads", 0) or cfg.get("fragments") or 8))
    args += ["-N", str(n), "--retries", "15", "--fragment-retries", "15"]
    chunk = str(cfg.get("chunk_size") or "").strip()
    if chunk:
        args += ["--http-chunk-size", chunk]

    if opts.get("subs"):
        args += ["--write-subs", "--embed-subs",
                 "--sub-langs", str(cfg.get("sub_langs") or "zh-Hans,zh-CN,zh,en")]
    if opts.get("thumb"):
        args += ["--embed-thumbnail"]
    if opts.get("meta"):
        args += ["--embed-metadata"]

    px = proxy_for(job_obj.url)
    if px:
        args += ["--proxy", px]

    browser = opts.get("cookies_browser") or cfg.get("cookies_browser") or ""
    if browser:
        args += ["--cookies-from-browser", browser]
    if cfg.get("cookies_file"):
        args += ["--cookies", cfg["cookies_file"]]

    rate = str(opts.get("limit_rate") or cfg.get("limit_rate") or "").strip()
    if rate:
        args += ["--limit-rate", rate]

    ff = find_ffmpeg_dir()
    if ff:
        args += ["--ffmpeg-location", ff]

    args.append(job_obj.url)
    return args
