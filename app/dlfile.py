# -*- coding: utf-8 -*-
"""FreeDL 原生多连接下载器（纯标准库）。

用途：yt-dlp 的 --http-chunk-size 只是"顺序分块"（为了断点续传），
直链文件实际仍是单连接。很多 CDN 单连接只有 200-300 KB/s，
本模块用多线程 + Range 请求把带宽吃满。

特性：
  - 自动探测 Content-Length / Accept-Ranges
  - N 个线程各自下载一段，写入同一文件的对应偏移
  - 断点续传：每个分块完成情况存在 .freedl-state.json
  - 暂停/取消：threading.Event，退出时保存状态
"""
import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

STATE_SUFFIX = ".freedl-state.json"
KEEP_SUFFIX = ".freedl-part"
READ_SIZE = 1024 * 1024          # 单次 Range 请求 1MB，减少重连/握手
MAX_READ_SIZE = 2 * 1024 * 1024
MIN_READ_SIZE = 128 * 1024
RETRIES = 6


class Unsupported(Exception):
    """服务器不支持 Range / 拿不到大小，调用方应回退到 yt-dlp。"""


HF_HOSTS = ("huggingface.co", "hf-mirror.com", "hf.co")


def _hub_auth(url):
    """HuggingFace / 镜像站才带 token；别的站点一律不发，避免泄露。"""
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except Exception:
        return {}
    if not host or not any(host == h or host.endswith("." + h) or host.endswith(h) for h in HF_HOSTS):
        return {}
    try:
        import job
        tok = (job.load_cfg().get("hf_token") or "").strip()
    except Exception:
        return {}
    if not tok:
        return {}
    return {"Authorization": "Bearer %s" % tok}


def _headers(extra=None, url=""):
    h = {"User-Agent": "FreeDL/1.0"}
    if extra:
        h.update(extra)
    h.update(_hub_auth(url))
    return h


def _proxy_active(url):
    """有系统/环境代理时继续走 urllib，保持原来的代理行为。"""
    try:
        proxies = urllib.request.getproxies()
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if not proxies.get(scheme):
            return False
        host = urllib.parse.urlsplit(url).hostname or ""
        return not urllib.request.proxy_bypass(host)
    except Exception:
        return False


class _RangeClient(object):
    """单个工作线程内复用的 HTTP(S) 连接。

    支持重定向缓存（只跟一次）和断线重连；遇到 403/404/410 会丢掉缓存的
    最终地址，重新从原始链接走一次（应对签名链接过期）。
    """

    def __init__(self, url, headers, timeout):
        self.url = url
        self.headers = headers
        self.timeout = timeout
        self.conn = None
        self.conn_url = ""
        self.path = ""
        self.final_url = ""

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None
        self.conn_url = ""

    def _connect(self, url):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("不支持的地址: %s" % url)
        port = u.port or (443 if u.scheme == "https" else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        if u.scheme == "https":
            ctx = ssl.create_default_context()
            self.conn = http.client.HTTPSConnection(u.hostname, port,
                                                    timeout=self.timeout, context=ctx)
        else:
            self.conn = http.client.HTTPConnection(u.hostname, port, timeout=self.timeout)
        self.conn_url = url
        self.path = path

    def get(self, pos, end):
        """返回状态为 206 的响应；连接坏了由调用方重试。"""
        url = self.final_url or self.url
        retried = False
        for _ in range(6):
            if self.conn is None or self.conn_url != url:
                self.close()
                self._connect(url)
            h = _headers(self.headers, self.url)
            h["Range"] = "bytes=%d-%d" % (pos, end)
            try:
                self.conn.request("GET", self.path, headers=h)
                r = self.conn.getresponse()
            except Exception:
                self.close()
                raise

            if r.status in (301, 302, 303, 307, 308):
                loc = r.getheader("Location") or ""
                try:
                    r.read()
                except Exception:
                    pass
                if r.will_close:
                    self.close()
                if not loc:
                    raise Exception("重定向缺少 Location")
                url = urllib.parse.urljoin(url, loc)
                self.final_url = url
                continue

            if r.status != 206:
                try:
                    r.read()
                except Exception:
                    pass
                if r.will_close:
                    self.close()
                if r.status in (403, 404, 410) and self.final_url and not retried:
                    # 签名地址过期：回到原始链接重新拿一次跳转
                    self.final_url = ""
                    url = self.url
                    retried = True
                    continue
                raise Exception("HTTP %d（未按 Range 返回）" % r.status)
            return r
        raise Exception("重定向过多")


def probe(url, headers=None, timeout=25):
    """返回 (size, ranges_ok)。

    优先用 bytes=0-0 的 Range GET：很多 CDN（Cloudflare、阿里云 OSS、
    ModelScope 的存储）在 HEAD 响应里不写 Accept-Ranges，只看那个头会误判成
    "不支持分段"，白白回退到单连接。真正发一次 0-0 请求最可靠。
    """
    hdr = _headers(headers, url)
    h2 = dict(hdr)
    h2["Range"] = "bytes=0-0"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h2), timeout=timeout) as r:
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)", cr)
            total = int(m.group(1)) if m else 0
            if getattr(r, "status", 200) == 206 and total > 1:
                return total, True
            cl = int(r.headers.get("Content-Length") or 0)
            # 服务器忽略了 Range、直接 200 返回整包：大小可能不准，交给 HEAD 复核
            if cl > 1 and not total:
                size = _probe_head(url, hdr, timeout)
                return (size or cl), False
            return (total or cl), False
    except Unsupported:
        raise
    except Exception:
        pass
    # 兜底：HEAD
    size = _probe_head(url, hdr, timeout)
    if size > 0:
        return size, False
    raise Unsupported("探测失败：拿不到文件大小")


def _probe_head(url, hdr, timeout):
    try:
        req = urllib.request.Request(url, method="HEAD", headers=dict(hdr))
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def _load_state(path, size, chunk):
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
        if int(st.get("size") or 0) == size and int(st.get("chunk") or 0) == chunk:
            return set(int(x) for x in (st.get("done") or []))
    except Exception:
        pass
    return set()


def _save_state(path, size, done, chunk):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"size": size, "chunk": chunk, "done": sorted(done)}, f)
        os.replace(tmp, path)
    except Exception:
        pass


def download_stream(url, dest, on_tick=None, stop_event=None, headers=None, timeout=30):
    """单连接顺序下载，直接写进 dest。

    给「服务器不支持 Range」的小文件用（HF 的 README / config.json 这类会
    302 到 resolve-cache，拿不到 Content-Range）。不支持断点续传。
    返回 True=完成 / False=被停止；失败抛 Unsupported。
    """
    hdr = _headers(headers, url)
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
    except Exception:
        pass
    tmp = dest + ".part"
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=timeout)
    except Exception as e:
        raise Unsupported("连接失败：%s" % str(e)[:80])
    total = int(r.headers.get("Content-Length") or 0)
    done, t0, last = 0, time.time(), 0.0
    try:
        with open(tmp, "wb") as f:
            while True:
                if stop_event is not None and stop_event.is_set():
                    return False
                b = r.read(256 * 1024)
                if not b:
                    break
                f.write(b)
                done += len(b)
                now = time.time()
                if on_tick and now - last >= 0.2:
                    last = now
                    on_tick(done, total, done / max(0.001, now - t0))
    except Exception as e:
        raise Unsupported("下载中断：%s" % str(e)[:80])
    finally:
        try:
            r.close()
        except Exception:
            pass
    try:
        os.replace(tmp, dest)
    except Exception as e:
        raise Unsupported("收尾失败：%s" % str(e)[:80])
    return True


class FileDownloader(object):
    def __init__(self, url, dest, threads=8, headers=None, on_tick=None,
                 stop_event=None, timeout=30, chunk_override=None,
                 read_size=None, max_read_size=None):
        self.url = url
        self.dest = dest
        self.threads = max(1, min(32, int(threads or 8)))
        self.headers = headers or {}
        self.on_tick = on_tick or (lambda done, total, speed, segs=None: None)
        self.stop = stop_event or threading.Event()
        self.timeout = timeout
        self.chunk_override = chunk_override
        # 单次 Range 请求的大小：国内源每次请求有固定开销，1MB 太碎；
        # 实测 ModelScope 上 1MB→41 MB/s、16MB→110 MB/s（见 READ_SIZE 注释）
        self.read_size = int(read_size or READ_SIZE)
        self.max_read_size = max(self.read_size, int(max_read_size or MAX_READ_SIZE))
        self.total = 0
        self.chunk = 0
        self.done = 0
        self.part_path = dest + ".part"
        self._last_done = 0
        self._last_t = 0.0
        self._lock = threading.Lock()
        self._errors = []
        self.chunk_progress = {}
        self.state_path = dest + STATE_SUFFIX

    def _add(self, n):
        with self._lock:
            self.done += n

    def segment_fractions(self, done_set, nchunks):
        """按 n 段聚合每块完成度，返回每段 0..1（供前端画分片条）。"""
        n = max(1, min(8, self.threads))
        acc = [0.0] * n
        cnt = [0] * n
        with self._lock:
            for i in range(nchunks):
                if i in done_set:
                    f = 1.0
                else:
                    clen = min(self.chunk, self.total - i * self.chunk)
                    f = min(1.0, self.chunk_progress.get(i, 0) / clen) if clen else 1.0
                s = min(n - 1, int(i * n / nchunks))
                acc[s] += f
                cnt[s] += 1
        return [acc[k] / max(1, cnt[k]) for k in range(n)]

    def _fetch(self, client, pos, end):
        if client is None:
            h = _headers(self.headers, self.url)
            h["Range"] = "bytes=%d-%d" % (pos, end)
            with urllib.request.urlopen(
                    urllib.request.Request(self.url, headers=h),
                    timeout=self.timeout) as r:
                if getattr(r, "status", 200) != 206:
                    raise Exception("HTTP %d（未按 Range 返回）" % r.status)
                return r.read()
        r = client.get(pos, end)
        try:
            return r.read()
        finally:
            if r.will_close:
                client.close()

    def _chunk_worker(self, idx, start, end, done_set, client=None):
        """下载 [start, end) 这一段，写入文件对应偏移。"""
        pos = start
        f = None
        read_size = self.read_size
        good = 0
        try:
            f = open(self.part_path, "r+b")
            while pos <= end:
                if self.stop.is_set():
                    return
                e = min(pos + read_size - 1, end)
                data = None
                last = None
                for attempt in range(RETRIES):
                    if self.stop.is_set():
                        return
                    try:
                        data = self._fetch(client, pos, e)
                        break
                    except Exception as ex:
                        last = ex
                        if self.stop.is_set():
                            return
                        time.sleep(min(5.0, 0.6 * (attempt + 1)))
                        # 慢线路/服务器不认大请求时自动降块，避免一直超时
                        read_size = max(MIN_READ_SIZE, read_size // 2)
                        e = min(pos + read_size - 1, end)
                if data is None:
                    raise last or Exception("请求失败")
                data = data[:e - pos + 1]
                if not data:
                    raise Exception("连接提前结束")
                f.seek(pos)
                f.write(data)
                self._add(len(data))
                pos += len(data)
                with self._lock:
                    self.chunk_progress[idx] = pos - start
                good += 1
                if good >= 4 and read_size < self.max_read_size:
                    read_size = min(self.max_read_size, read_size * 2)
                    good = 0
        except Exception as ex:
            with self._lock:
                self._errors.append("chunk %d: %s" % (idx, ex))
            return
        finally:
            if f:
                try:
                    f.close()
                except Exception:
                    pass
        with self._lock:
            done_set.add(idx)
            _save_state(self.state_path, self.total, done_set, self.chunk)

    def run(self):
        """阻塞执行；返回 True 表示完成，False 表示被停止。失败抛异常。

        安全设计：数据始终写进 dest.part，成功后才改名为 dest。
        绝不根据"目标文件大小"推断已下载量——预分配会让文件先变成全尺寸，
        那样会把全零文件误判成已完成（踩过这个坑）。
        """
        size, ranges = probe(self.url, self.headers, self.timeout)
        if not ranges or size <= 0:
            raise Unsupported("服务器不支持 Range 或没有文件大小")
        self.total = size
        os.makedirs(os.path.dirname(os.path.abspath(self.dest)), exist_ok=True)

        part = self.dest + ".part"
        self.part_path = part
        keep = self.dest + KEEP_SUFFIX
        if not os.path.exists(part) and os.path.exists(keep):
            try:
                os.replace(keep, part)
            except OSError:
                pass

        # 目标文件已存在且大小正确、又没有进行中的分块状态 → 视为已完成
        if (os.path.exists(self.dest) and not os.path.exists(self.state_path)
                and os.path.getsize(self.dest) == size):
            return True

        # 分块大小：保证每线程至少 4 块，块大小限制在 2MB–64MB
        if self.chunk_override:
            chunk = int(self.chunk_override)
            # 用户填 16M 时，小文件仍保证每线程至少一块，别退化成单连接
            chunk = min(chunk, max(2 * 1024 * 1024, size // max(1, self.threads)))
        else:
            chunk = size // (self.threads * 4) or size
        chunk = max(2 * 1024 * 1024, min(64 * 1024 * 1024, chunk))
        self.chunk = chunk
        nchunks = (size + chunk - 1) // chunk

        def chunk_len(i):
            return min(chunk, size - i * chunk)

        # .part 是预分配的全尺寸文件，长度不能代表进度（这里曾经踩过坑：
        # 暂停后重启会把 .part 的 24MB 当成"已下完"，直接产出半零文件）。
        # 只认分块状态文件，且块大小必须一致；换了线程数导致块大小变化时整段重下。
        done_set = _load_state(self.state_path, size, chunk)

        # 预分配 .part 到目标大小（便于各线程按偏移写入）
        if not os.path.exists(part) or os.path.getsize(part) != size:
            with open(part, "r+b" if os.path.exists(part) else "w+b") as f:
                f.truncate(size)

        with self._lock:
            self.done = sum(chunk_len(i) for i in done_set if i < nchunks)

        self._last_done = self.done
        self._last_t = time.time()

        def run_round(missing, round_):
            # 固定线程池：开 self.threads 个工人从队列取块。
            # 以前是每个分块起一个线程，大文件会瞬间开出几百个连接。
            queue = list(missing)
            qlock = threading.Lock()

            def take():
                with qlock:
                    return queue.pop() if queue else None

            def worker():
                client = None if _proxy_active(self.url) else _RangeClient(
                    self.url, self.headers, self.timeout)
                try:
                    while not self.stop.is_set():
                        idx = take()
                        if idx is None:
                            return
                        start = idx * chunk
                        end = min(start + chunk, size) - 1
                        self._chunk_worker(idx, start, end, done_set, client)
                finally:
                    if client:
                        client.close()

            nworkers = max(1, min(self.threads, len(queue)))
            threads = [threading.Thread(target=worker, daemon=True)
                       for _ in range(nworkers)]
            for t in threads:
                t.start()
            while any(t.is_alive() for t in threads):
                time.sleep(0.35)
                now = time.time()
                with self._lock:
                    d = self.done
                dt = now - self._last_t
                speed = (d - self._last_done) / dt if dt > 0.15 else 0
                if dt > 0.3:
                    self._last_done, self._last_t = d, now
                try:
                    segs = self.segment_fractions(done_set, nchunks)
                    self.on_tick(d, size, speed, segs)
                except Exception:
                    pass
                if self.stop.is_set():
                    for t2 in threads:
                        t2.join(timeout=2)
                    break
            for t in threads:
                t.join(timeout=5)

        # 第一轮 + 最多两轮补跑失败的块
        for round_ in range(3):
            missing = [i for i in range(nchunks) if i not in done_set]
            if not missing or self.stop.is_set():
                break
            if round_ > 0:
                with self._lock:
                    del self._errors[:]
                time.sleep(1.5)
            run_round(missing, round_)

        _save_state(self.state_path, size, done_set, chunk)
        if self.stop.is_set():
            return False
        # 收尾校验
        with self._lock:
            d = self.done
            errs = list(self._errors)
        if errs:
            raise Unsupported("分块下载失败: %s" % errs[0])
        if d < size:
            raise Unsupported("未下完: %d/%d" % (d, size))
        try:
            if os.path.getsize(part) != size:
                raise Unsupported("文件大小校验失败")
            os.replace(part, self.dest)
            os.remove(self.state_path)
        except OSError as e:
            raise Unsupported("收尾失败: %s" % e)
        return True
