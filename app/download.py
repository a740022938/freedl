# -*- coding: utf-8 -*-
"""FreeDL 下载模块。

职责：
  - parse_line（解析 yt-dlp 输出）
  - resolve_threads（智能线程数）
  - record_stats（站点记忆）
  - native_download（直链多连接下载）
  - _execute（执行 yt-dlp）
  - run_job（核心下载逻辑）
  - worker_loop（后台 Worker 线程）
  - fix_unknown_ext
  - restore_pending
  - maybe_after_all
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import db
import dlfile
import job

YDL = job.find_ytdlp()
FFMPEG_DIR = job.find_ffmpeg_dir()

UPDATE_LOCK = threading.Lock()
AFTER_ACTION_DONE = False
AFTER_LOCK = threading.Lock()


def reset_after_action():
    """新一批任务加入时复位“全部完成”标志，让关机/开文件夹能再次触发。"""
    global AFTER_ACTION_DONE
    with AFTER_LOCK:
        AFTER_ACTION_DONE = False

JOBS_LOCK = threading.Lock()
JOBS = []
JOB_QUEUE = []
QUEUE_COND = threading.Condition()

PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)%")
DEST_RE = re.compile(r"^\[download\] Destination: (.+)$")
MERGE_RE = re.compile(r"^\[Merger\] Merging formats into \"(.+)\"$")
AUDIO_RE = re.compile(r"^\[ExtractAudio\] Destination: (.+)$")
TITLE_RE = re.compile(r"^\[info\] (.+?): Downloading")
SPEED_RE = re.compile(r"([\d.]+)\s*([KMGT]?)i?B/s")


def parse_line(job_obj, line):
    """解析 yt-dlp 输出行。"""
    line = line.rstrip("\r\n")
    if not line:
        return
    job_obj.log.append(line)
    if len(job_obj.log) > 200:
        del job_obj.log[:100]

    # 自定义进度行 FDLP|percent|speed|eta|size|title
    if line.startswith("FDLP|"):
        parts = line.split("|", 5)
        if len(parts) >= 5:
            pct = PERCENT_RE.search(parts[1] or "")
            if pct:
                job_obj.percent = float(pct.group(1))
            job_obj.speed = (parts[2] or "").strip()
            job_obj.eta = (parts[3] or "").strip()
            job_obj.size = (parts[4] or "").strip()
            sp = _parse_speed(job_obj.speed)
            if sp > job_obj.peak:
                job_obj.peak = sp
            if sp > 0:
                job_obj.curve.append([round(time.time() - job_obj.created, 1), round(sp, 2)])
                if len(job_obj.curve) > 200:
                    del job_obj.curve[:100]
            now = time.time()
            if now - (job_obj.last_save or 0) > 5:
                job_obj.last_save = now
                db.upsert_job(job_obj)
            if len(parts) >= 6 and parts[5].strip():
                job_obj.title = parts[5].strip()
            job_obj.phase = "下载中"
        return

    m = DEST_RE.search(line)
    if m:
        # 已知落点时不用子进程回显的路径覆盖：yt-dlp.exe 是按本机代码页输出的，
        # 中文用户名会被解成乱码，反而把正确的 file 写坏（历史库里就变成找不到文件）。
        if not job_obj.file:
            job_obj.file = m.group(1).strip()
        job_obj.phase = "下载中"
        return

    m = MERGE_RE.search(line)
    if m:
        job_obj.file = m.group(1).strip()
        job_obj.percent = 100.0
        job_obj.phase = "合并中"
        return

    m = AUDIO_RE.search(line)
    if m:
        job_obj.file = m.group(1).strip()
        job_obj.percent = 100.0
        job_obj.phase = "转码中"
        return

    if (line.startswith("[ExtractAudio]") or line.startswith("[EmbedThumbnail]") or
            line.startswith("[Metadata]") or line.startswith("[FixupM3u8]")):
        job_obj.phase = "后处理"
        return

    m = TITLE_RE.search(line)
    if m and not job_obj.title:
        job_obj.title = m.group(1).strip()


def _parse_speed(text):
    """把 '3.97MiB/s' 解析成 MB/s。"""
    m = SPEED_RE.search(text or "")
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1, "K": 1 / 1024.0, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024}[unit]
    return val * mult


def fmt_bytes(n):
    """格式化字节数。"""
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%.0f %s" % (n, u)) if u == "B" else ("%.2f %s" % (n, u))
        n /= 1024.0


def resolve_threads(job_obj):
    """auto：测线路带宽，再结合该站点历史最快线程数决定。"""
    val = str(job_obj.opts.get("fragments") or job.load_cfg().get("fragments") or "8").strip()
    if val.lower() not in ("auto", "smart", "智能", "0"):
        try:
            n = max(1, min(16, int(val)))
            return min(n, 8) if job_obj.kind == "file" else n
        except ValueError:
            val = "8"

    if job_obj.kind == "file":
        # 直链文件的连接数已经实测封顶（8 条 > 12/16 条），没必要再跑线路测速：
        # quick_speedtest 要十几秒，只会在点下下载后留一段"0% 无反应"的空白。
        job_obj.auto_note = "8 线程（直链，跳过测速）"
        return 8

    job_obj.phase = "测速中…"
    mbps, cached = job.quick_speedtest()
    n = job.tier_threads(mbps)
    host = (urllib.parse.urlparse(job_obj.url).hostname or "").lower()
    rec = db.get_host(host) or {}
    learned = rec.get("threads")
    if learned and rec.get("updated_at") and (time.time() - float(rec["updated_at"])) > 120 * 86400:
        learned = None
    if learned:
        try:
            n = max(n, min(16, int(learned)))
        except Exception:
            pass
    job_obj.auto_note = "线路 %.0f Mbps → %d 线程%s" % (mbps, n, "（含站点记忆）" if learned else "")
    return n


def record_stats(job_obj):
    """记住这个站点跑得最快的线程数。"""
    try:
        mbps = max(job_obj.peak or 0.0, _parse_speed(job_obj.speed))
        if mbps <= 0:
            return
        host = (urllib.parse.urlparse(job_obj.url).hostname or "").lower()
        db.record_host(host, job_obj.threads, mbps)
    except Exception:
        pass


def parse_size(text):
    """把 '16M' / '1024K' 解析成字节数；空或格式不对返回 None（自动）。"""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)I?B?\s*$", str(text or ""), re.I)
    if not m:
        return None
    mult = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
    try:
        return int(float(m.group(1)) * mult[m.group(2).upper()])
    except Exception:
        return None


def resolve_dest(job_obj, cfg=None):
    """直链文件的目标路径：模型仓库链接按归档规则落，其余平铺进下载目录。

    归档以前只在 native_download 里算，回退 yt-dlp 时落点就丢回 download_dir，
    模型散在系统盘——和当初漏传 mode 是同一类问题。
    """
    cfg = cfg or job.load_cfg()
    opts = job_obj.opts or {}
    try:
        import hf
        hfi = hf.parse_url(job_obj.url, cfg.get("hf_mirror"), cfg.get("ms_mirror"))
    except Exception:
        hfi = None
    if hfi and hfi.get("path"):
        return hf.local_dest(cfg, hfi["repo"], hfi["path"], opts.get("dir"))
    name = job.direct_filename(job_obj.url)
    if not name:
        return ""
    return os.path.join(opts.get("dir") or cfg["download_dir"], name)


def native_download(job_obj):
    """直链文件走原生多连接下载。返回 'done' / 'stopped' / 'error' / 'unsupported'。"""
    cfg = job.load_cfg()
    hfi = None
    hub_note = ""
    try:
        import hf
        hfi = hf.parse_url(job_obj.url, cfg.get("hf_mirror"), cfg.get("ms_mirror"))
        if hfi:
            # 搜索页发起的任务带 opts["source"]：源是用户点选的，锁定不改投；
            # 粘贴链接的任务没有这个标记，仍走原来的「HF 优先改投 ModelScope」。
            if not (job_obj.opts or {}).get("source"):
                # HF 链接优先改投 ModelScope：同一文件实测速度差 7 倍（23 vs 166 MB/s）
                hfi, hub_note = hf.prefer_ms(hfi, cfg)
    except Exception:
        hfi = None
    url = job_obj.url
    if hfi and hfi.get("path"):
        # 模型仓库文件：换成 resolve 直链，落到 模型目录/作者__仓库/原路径。
        # 落点规则只写在 hf.local_dest 里，api 判断「已下载」用的是同一份。
        url = hf.resolve_url(hfi["repo"], hfi["revision"], hfi["path"], hfi["mirror"])
        dest = hf.local_dest(cfg, hfi["repo"], hfi["path"], job_obj.opts.get("dir"))
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
        except Exception:
            pass
        tag = "[MS]" if hfi.get("hub") == "modelscope" else "[HF]"
        job_obj.log.append("%s %s @ %s → %s" % (tag, hfi["repo"], hfi["revision"], url))
        if hub_note:
            job_obj.log.append("[源] %s" % hub_note)
        job_obj.title = os.path.basename(hfi["path"])
    else:
        dest = resolve_dest(job_obj, cfg)
        if not dest:
            return "unsupported"
    stop = threading.Event()
    job_obj.stop_event = stop
    job_obj.file = dest
    # hf_dir 为空时会静默回退到 download_dir（往往是系统盘），把落点显式写出来免得下完找不到
    job_obj.log.append("[落点] %s" % os.path.dirname(dest))
    job_obj.status = "running"
    job_obj.phase = "下载中"
    db.upsert_job(job_obj)

    def tick(done, total, speed, segs=None):
        job_obj.percent = (done * 100.0 / total) if total else 0
        job_obj.segs = list(segs or [])
        job_obj.speed = fmt_bytes(speed) + "/s"
        job_obj.size = fmt_bytes(total)
        if speed > 0 and total:
            left = max(0, total - done)
            secs = left / speed
            m, s = divmod(int(secs), 60)
            job_obj.eta = "%d:%02d" % (m, s) if m < 60 else "%d:%02d:%02d" % (secs // 3600, m % 60, s)
        if speed > job_obj.peak:
            job_obj.peak = speed
        mbps = speed / 1024.0 / 1024.0
        if mbps > 0:
            job_obj.curve.append([round(time.time() - job_obj.created, 1), round(mbps, 2)])
            if len(job_obj.curve) > 200:
                del job_obj.curve[:100]
        job_obj.phase = "下载中"
        now = time.time()
        if now - (job_obj.last_save or 0) > 5:
            job_obj.last_save = now
            db.upsert_job(job_obj)

    try:
        # 连接数与读块大小按源取参数（见 hf.HUB_PROFILE）：hf-mirror 对 Range 按文件限速，
        # 4 条就够；ModelScope 多连接叠加、请求块放大才跑得满。
        hf_cfg = hf.profile(hfi.get("hub")) if hfi else {"max_conn": 8, "read_size": 0,
                                                          "min_chunk": 0}
        cap = hf_cfg.get("max_conn") or 8
        nthreads = max(1, min(cap, int(job_obj.threads or cap)))
        job_obj.threads = nthreads
        chunk = parse_size(job.load_cfg().get("chunk_size"))
        kw = {}
        if hf_cfg.get("read_size"):
            kw["read_size"] = hf_cfg["read_size"]
            kw["max_read_size"] = hf_cfg["read_size"]
            # 块也要跟着放大，否则大请求会被小块的边界截断
            chunk = max(int(chunk or 0), hf_cfg["min_chunk"])
        d = dlfile.FileDownloader(url, dest, threads=nthreads,
                                  on_tick=tick, stop_event=stop,
                                  chunk_override=chunk, **kw)
        ok = d.run()
        streamed = True
    except dlfile.Unsupported as e:
        job_obj.log.append("[FreeDL] 原生多连接不可用：%s" % e)
        ok, streamed = False, False
        # 模型仓库里的小文件（README / config.json / tokenizer）常被 302 到 resolve-cache，
        # 拿不到 Content-Range。回退 yt-dlp 会把文件平铺到下载目录，跟模型归档规则对不上，
        # 所以这里改成单连接直写 dest，保持归档路径和 sha256 校验一致。
        if hfi and hfi.get("path"):
            try:
                job_obj.log.append("[FreeDL] 改单连接下载 → %s" % dest)
                ok = dlfile.download_stream(url, dest, on_tick=tick, stop_event=stop)
                streamed = True
            except Exception as e2:
                job_obj.log.append("[FreeDL] 单连接也失败：%s" % e2)
        if not streamed:
            # 预分配的 .part 会让 yt-dlp 误以为已下完（416）：挪到一边保留，
            # 下次再走原生下载还能接着续传。
            try:
                if os.path.exists(dest + ".part"):
                    os.replace(dest + ".part", dest + dlfile.KEEP_SUFFIX)
            except OSError:
                pass
            return "unsupported"
    except Exception as e:
        job_obj.log.append("[FreeDL] 原生下载异常：%s" % e)
        return "unsupported"
    if not ok:
        return "stopped"

    # 模型仓库文件下载完后按 sha256 校验（HF 只有 LFS 文件有，ModelScope 一般都给）
    if hfi:
        expect = ""
        entry = hfi.get("_entry") or {}
        expect = (entry.get("sha256") or "") if entry else ""
        if not expect:
            try:
                files = hf.list_tree(hfi["repo"], hfi["revision"], hfi["mirror"])
                entry = hf.find_entry(files, hfi["path"]) or {}
                expect = (entry or {}).get("sha256") or ""
            except Exception as ex:
                job_obj.log.append("[校验] 取校验值失败，跳过：%s" % ex)
        if expect:
            job_obj.phase = "校验中"
            verdict = hf.verify_file(dest, expect)
            if verdict is None:
                job_obj.log.append("[校验] 中止（文件读不到）")
            elif verdict:
                job_obj.log.append("[校验] sha256 通过")
            else:
                job_obj.log.append("[校验] sha256 失败：%s" % expect)
                job_obj.error = "sha256 校验失败，文件不完整，请重新下载"
                try:
                    bad = dest + ".bad"
                    if os.path.exists(bad):
                        os.remove(bad)
                    os.replace(dest, bad)
                except OSError:
                    pass
                return "error"
        else:
            job_obj.log.append("[校验] 该文件无 sha256，跳过")

    job_obj.percent = 100.0
    return "done"


def kill_tree(proc):
    """连子进程一起结束。

    yt-dlp 是 PyInstaller 打的 exe，外壳被 terminate() 后真正的下载子进程还在，
    会继续占着 .part 句柄，导致取消完的文件删不掉，只能等 FreeDL 整个退出。
    """
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           creationflags=job.CREATE_NO_WINDOW,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _execute(job_obj, threads, ua=None):
    """跑一次 yt-dlp，返回退出码。"""
    job_obj.threads = threads
    args = job.build_args(job_obj)
    cmd = YDL + args
    if ua:
        cmd += ["--user-agent", ua]
    job_obj.status = "running"
    job_obj.phase = "解析中"
    db.upsert_job(job_obj)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    job_obj.proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        creationflags=job.CREATE_NO_WINDOW,
    )
    try:
        for line in job_obj.proc.stdout:
            parse_line(job_obj, line)
            if job_obj.status in ("canceled", "paused"):
                kill_tree(job_obj.proc)
                break
        job_obj.proc.wait(timeout=600)
    except Exception as e:
        job_obj.error = str(e)
        try:
            kill_tree(job_obj.proc)
        except Exception:
            pass
    return job_obj.proc.returncode if job_obj.proc else -1


def fix_unknown_ext(job_obj):
    """直链下载时 yt-dlp 有时猜不出扩展名，用 URL 里的原始文件名补上。"""
    try:
        if not job_obj.file or not os.path.isfile(job_obj.file):
            return
        base, ext = os.path.splitext(job_obj.file)
        if ext.lower() not in (".unknown_video", ".unknown", ".bin", ""):
            return
        path = urllib.parse.unquote(urllib.parse.urlparse(job_obj.url).path)
        cand = os.path.basename(path)
        if "." not in cand:
            return
        new_ext = os.path.splitext(cand)[1]
        if not new_ext or len(new_ext) > 12:
            return
        target = base + new_ext
        if os.path.exists(target):
            return
        os.rename(job_obj.file, target)
        job_obj.file = target
    except Exception:
        pass


def run_job(job_obj):
    """执行单个任务（在 worker 线程中调用）。"""
    gen = job_obj.gen
    if not YDL:
        job_obj.status = "error"
        job_obj.error = "找不到 yt-dlp，请检查安装"
        job_obj.finished = time.time()
        return

    # 自动模式：逐条判断类型（视频 / 音频 / 普通文件）
    job_obj.opts = dict(job_obj.opts or {})
    raw_mode = str(job_obj.opts.get("mode") or "")
    if not raw_mode:
        # 没指定类型时先认直链文件名：.gguf/.zip/.iso 这类直接按文件走原生多连接。
        # 否则会被丢给 yt-dlp 的 [generic]，下成 URL 哈希命名的 .unknown_video.part，
        # 模型归档规则也整个失效。认不出文件名的仍按视频，不额外发探测请求。
        raw_mode = "file" if job.direct_filename(job_obj.url) else "video"
        job_obj.opts["mode"] = raw_mode
    if raw_mode == "auto":
        job_obj.phase = "识别类型…"
        job_obj.kind = job.detect_kind(job_obj)
        job_obj.opts["mode"] = job_obj.kind
    else:
        job_obj.kind = raw_mode if raw_mode in job.KIND_NAMES else "video"
    job_obj.kind_note = job.KIND_NAMES.get(job_obj.kind, "")

    job_obj.threads = resolve_threads(job_obj)
    # 直链文件先把落点定下来：原生多连接不可用、回退 yt-dlp 时沿用同一个路径；
    # 模型仓库链接也按归档规则落，不会散到下载目录。
    if job_obj.kind == "file" and not job_obj.file:
        job_obj.file = resolve_dest(job_obj)
    job_obj.auto_note = " · ".join(x for x in [
        ("续传" if job_obj.resumed else ""),
        job_obj.kind_note,
        job_obj.auto_note or ("%d 线程" % job_obj.threads)] if x)

    # 直链文件优先用原生多连接下载
    native_result = None
    if job_obj.kind == "file" and not job_obj.opts.get("no_native"):
        native_result = native_download(job_obj)
        if native_result == "done":
            job_obj.auto_note += "（多连接）"
        elif native_result == "unsupported":
            job_obj.log.append("[FreeDL] 原生多连接不可用，回退 yt-dlp")

    rc = 0 if native_result == "done" else -1

    ALT_UA = "FreeDL/1.0"

    if native_result is None or native_result == "unsupported":
        # 线程开太多被源站掐断时降一半再试；有的镜像站挡浏览器 UA，最后换个 UA 再试
        plan = [(job_obj.threads, None, "%d 线程" % job_obj.threads)]
        if job_obj.threads > 4:
            plan.append((max(4, job_obj.threads // 2), None, "降为 %d 线程重试" % max(4, job_obj.threads // 2)))
        plan.append((job_obj.threads, ALT_UA, "换 User-Agent 重试"))

        rc = -1
        idx = 0
        while idx < len(plan):
            n, ua, label = plan[idx]
            if idx > 0:
                job_obj.phase = label + "…"
                job_obj.auto_note += " → " + label
                job_obj.error = ""
                time.sleep(1.2)
            try:
                rc = _execute(job_obj, n, ua)
            except Exception as e:
                rc = -1
                job_obj.error = "启动失败: %s" % e
            if job_obj.status in ("canceled", "paused") or rc == 0:
                break
            tail = "\n".join(job_obj.log[-10:])
            if idx == 0 and ("403" in tail or "Forbidden" in tail):
                idx = len(plan) - 1
                continue
            idx += 1

    # 暂停/继续/取消后，旧实例只负责退出，不再改写状态
    if job_obj.gen != gen:
        return

    if job_obj.status in ("canceled", "paused"):
        pass
    elif rc == 0:
        job_obj.status = "done"
        job_obj.percent = 100.0
        job_obj.phase = "完成"
        fix_unknown_ext(job_obj)
        record_stats(job_obj)
    else:
        job_obj.status = "error"
        job_obj.phase = "失败"
        if not job_obj.error:
            tail = [l for l in job_obj.log if l.strip()][-6:]
            job_obj.error = ("yt-dlp 退出码 %s\n" % rc + "\n".join(tail))
    job_obj.finished = time.time()
    if job_obj.status == "done":
        try:
            nbytes = os.path.getsize(job_obj.file) if job_obj.file and os.path.isfile(job_obj.file) else 0
        except Exception:
            nbytes = 0
        db.add_history(job_obj, nbytes)
        if job.load_cfg().get("notify", True):
            job.notify("FreeDL 下载完成", job_obj.title or job_obj.url)
    # 任务可能刚被“清除已结束”从列表里删掉：这时别再写库，否则重启会又冒出来
    with JOBS_LOCK:
        still_listed = any(x is job_obj for x in JOBS)
    if still_listed:
        db.upsert_job(job_obj)
    maybe_after_all()


def maybe_after_all():
    """当一个任务结束、且队列已空时，执行通知/关机/打开文件夹。"""
    global AFTER_ACTION_DONE
    with JOBS_LOCK:
        active = any(j.status in ("queued", "running", "paused") for j in JOBS)
    if active:
        return
    with AFTER_LOCK:
        if AFTER_ACTION_DONE:
            return
        AFTER_ACTION_DONE = True
    cfg = job.load_cfg()
    if cfg.get("notify", True):
        with JOBS_LOCK:
            done = sum(1 for j in JOBS if j.status == "done")
            failed = sum(1 for j in JOBS if j.status == "error")
        job.notify("FreeDL 全部完成", "%d 成功%s" % (done, "，%d 失败" % failed if failed else ""))
    if cfg.get("open_folder"):
        try:
            d = job.load_cfg()["download_dir"]
            os.makedirs(d, exist_ok=True)
            if job.IS_WIN:
                os.startfile(d)
        except Exception:
            pass
    job.after_action_run()


def restore_pending():
    """启动时把上次未完成的任务重新排队。"""
    try:
        rows = db.pending_jobs()
    except Exception:
        return 0
    n = 0
    for r in rows:
        try:
            opts = json.loads(r.get("opts") or "{}") or {}
        except Exception:
            opts = {}
        job_obj = job.Job(r["url"], opts, job_id=r["id"])
        paused = r.get("status") == "paused"
        job_obj.status = "paused" if paused else "queued"
        job_obj.threads = int(r.get("threads") or 0)
        job_obj.title = r.get("title") or ""
        job_obj.percent = float(r.get("percent") or 0)
        job_obj.created = float(r.get("created_at") or time.time())
        job_obj.phase = "已暂停" if paused else "恢复续传"
        job_obj.auto_note = "从上次中断处继续"
        job_obj.resumed = not paused
        with JOBS_LOCK:
            JOBS.append(job_obj)
        if not paused:
            with QUEUE_COND:
                JOB_QUEUE.append(job_obj.id)
                QUEUE_COND.notify()
        n += 1
    return n


def worker_loop():
    """后台 Worker，从队列中取任务执行。"""
    while True:
        job_obj = None
        with QUEUE_COND:
            while not JOB_QUEUE:
                QUEUE_COND.wait()
            job_id = JOB_QUEUE.pop(0)
        job_obj = get_job(job_id)
        if not job_obj or job_obj.status in ("canceled", "paused"):
            continue
        # 暂停后旧实例可能还在收尾；同一任务绝不允许两个线程同时跑
        if not job_obj.run_lock.acquire(blocking=False):
            with QUEUE_COND:
                JOB_QUEUE.insert(0, job_id)
                QUEUE_COND.wait(timeout=1.0)
            continue
        try:
            if job_obj.status in ("canceled", "paused"):
                continue
            run_job(job_obj)
        finally:
            job_obj.run_lock.release()

        # 通知队列条件，唤醒其他 worker
        with QUEUE_COND:
            QUEUE_COND.notify()


def get_job(job_id):
    with JOBS_LOCK:
        for j in JOBS:
            if j.id == job_id:
                return j
    return None
