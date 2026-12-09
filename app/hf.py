# -*- coding: utf-8 -*-
"""模型仓库解析模块（HuggingFace + ModelScope）。

为什么需要它：
  HF / ModelScope 网页上的仓库首页、blob、file/view 链接都不是文件本体，
  直接丢给下载器只会拿到一段 HTML。真正的文件必须走 /resolve/<rev>/<path>。

  重要：同样一个文件，两个源的实测速度差很多（hf-mirror 对 Range 分段限速
  ~23 MB/s，与连接数无关；ModelScope 单连接 22 MB/s、8 连接可到 160 MB/s），
  所以支持双源并把 ModelScope 作为优先源。

本模块做五件事：
  1. parse_url()    解析 huggingface.co / hf-mirror.com / modelscope.cn 链接
  2. list_tree()    列出仓库文件，带大小和 sha256
  3. resolve_url()  生成可直连的下载地址
  4. prefer_ms()    HF 链接自动改投 ModelScope（同仓库同名文件存在时）
  5. verify_file()  下完后按 sha256 校验完整性

不改变 FreeDL 原有的任务/队列模型：解析结果由 download.native_download 使用。
"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HF_HOSTS = {
    "huggingface.co", "www.huggingface.co", "hf.co", "hf-mirror.com",
}
MS_HOSTS = {"modelscope.cn", "www.modelscope.cn"}
ALL_HOSTS = HF_HOSTS | MS_HOSTS

DEFAULT_MIRROR = "https://hf-mirror.com"
DEFAULT_MS = "https://modelscope.cn"
API_TIMEOUT = 25
UA = "FreeDL/1.0 (hub-adapter)"
FILE_KINDS = ("resolve", "blob", "raw", "tree")
MS_FILE_KINDS = ("resolve", "file")

# 两个源的脾气都写在上面那张表里，别再散在各处当魔数。
# 实测依据：hf-mirror 对 Range 按文件限速（4 条以上白占、块再大也只有 23MB/s）；
#           ModelScope 的连接数会叠加（8 条 160MB/s），且每次请求有固定开销，
#           请求块小会被拖慢（1MB→41MB/s，16MB→110MB/s）。
HUB_PROFILE = {
    "huggingface": {
        "branch": "main",           # 默认分支名
        "max_conn": 4,              # 多连接上限
        "read_size": 0,             # 0 = 用 dlfile 里的小读块
        "min_chunk": 0,             # 分块下限
        "url_prefix": "",           # 直链前缀：<base>/<repo>/resolve/...
        "download_query": True,     # 直链是否要带 ?download=true
    },
    "modelscope": {
        "branch": "master",
        "max_conn": 8,
        "read_size": 16 * 1024 * 1024,
        "min_chunk": 64 * 1024 * 1024,
        "url_prefix": "models/",    # 直链前缀：<base>/models/<repo>/resolve/...
        "download_query": False,
    },
}


def profile(hub_or_url="huggingface"):
    """按 hub 名（huggingface/modelscope/ms）或镜像地址取参数表。"""
    s = str(hub_or_url or "").lower()
    if s in ("ms", "modelscope") or is_modelscope(s):
        return HUB_PROFILE["modelscope"]
    return HUB_PROFILE["huggingface"]


def branch_for(hub_or_url="huggingface"):
    return profile(hub_or_url)["branch"]


def _cfg():
    try:
        import job
        return job.load_cfg()
    except Exception:
        return {}


def _cfg_mirror():
    m = (_cfg().get("hf_mirror") or "").strip()
    return (m.rstrip("/") if m else DEFAULT_MIRROR)


def _cfg_ms():
    m = (_cfg().get("ms_mirror") or "").strip()
    return (m.rstrip("/") if m else DEFAULT_MS)


def is_modelscope(base):
    return ".modelscope.cn" in ("." + str(base or "")) or "modelscope.cn" in str(base or "")


def _auth_header():
    """配了 hf_token 就带上（gated 仓库匿名访问会 401）。"""
    tok = (_cfg().get("hf_token") or "").strip()
    return {"Authorization": "Bearer %s" % tok} if tok else {}


def _http_json(url, timeout=API_TIMEOUT):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    headers.update(_auth_header())
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


_CACHE = {}
_CACHE_LOCK = threading.Lock()
CACHE_TTL = 300


def _cached(key, fn, ttl=CACHE_TTL):
    """5 分钟内同一请求直接复用，免得点几下就被上游 429 限流。"""
    now = time.time()
    with _CACHE_LOCK:
        ent = _CACHE.get(key)
        if ent and now - ent[0] <= ttl:
            return ent[1]
    val = fn()
    with _CACHE_LOCK:
        if len(_CACHE) > 300:
            _CACHE.clear()
        _CACHE[key] = (now, val)
    return val


def _cached_json(url, timeout=API_TIMEOUT):
    return _cached(("json", url), lambda: _http_json(url, timeout))


def parse_url(url, mirror=None, ms_mirror=None):
    """把 HF / ModelScope 链接解析成 dict；其它链接返回 None。

    返回 {repo, revision, path, mirror, hub, kind}
      path 为空表示粘的是仓库首页（需要 list_tree 再选文件）
    """
    try:
        p = urllib.parse.urlsplit((url or "").strip())
    except Exception:
        return None
    host = (p.hostname or "").lower()
    if host not in ALL_HOSTS:
        return None
    parts = [x for x in p.path.split("/") if x]

    if host in MS_HOSTS:
        return _parse_ms(host, parts, ms_mirror)

    if len(parts) < 2:
        return None
    repo = parts[0] + "/" + parts[1]
    revision, path = "main", ""
    kind = parts[2].lower() if len(parts) >= 3 else ""
    if kind in FILE_KINDS and len(parts) >= 3:
        revision = parts[3] if len(parts) >= 4 else "main"
        path = "/".join(parts[4:]) if len(parts) >= 5 else ""
    m = (mirror or "").strip().rstrip("/")
    if not m:
        # 粘的是镜像链接就沿用它的主机，否则用配置里的镜像
        m = ("https://" + host) if host == "hf-mirror.com" else _cfg_mirror()
    return {
        "repo": repo,
        "revision": revision or "main",
        "path": path,
        "mirror": m,
        "hub": "huggingface",
        "kind": kind or "repo",
    }


def _parse_ms(host, parts, ms_mirror=None):
    """ModelScope 链接：
       /models/{owner}/{name}
       /models/{owner}/{name}/resolve/{rev}/{path}
       /models/{owner}/{name}/file/view/{rev}/{path}?...
       /models/{owner}/{name}/tree/{rev}/{dir}
    默认分支是 master（ModelScope 的主分支名）。
    """
    if len(parts) < 3:
        return None
    if parts[0] not in ("models", "datasets", "studios"):
        return None
    repo = parts[1] + "/" + parts[2]
    revision, path, kind = "master", "", "repo"
    rest = parts[3:]
    if rest:
        k = rest[0].lower()
        if k == "resolve" and len(rest) >= 2:
            kind = "resolve"
            revision = rest[1]
            path = "/".join(rest[2:])
        elif k == "file" and len(rest) >= 3:
            # /file/view/{rev}/{path}
            kind = "file"
            revision = rest[2] if rest[1].lower() == "view" else rest[1]
            path = "/".join(rest[3:] if rest[1].lower() == "view" else rest[2:])
        elif k == "tree" and len(rest) >= 2:
            kind = "tree"
            revision = rest[1]
            path = "/".join(rest[2:])
    m = (ms_mirror or "").strip().rstrip("/") or _cfg_ms()
    return {
        "repo": repo,
        "revision": revision or "master",
        "path": path,
        "mirror": m,
        "hub": "modelscope",
        "kind": kind,
    }


def resolve_url(repo, revision, path, mirror=None):
    """拼出可直连的下载地址；path 里的斜杠保留，其余字符编码。"""
    base = (mirror or _cfg_mirror()).rstrip("/")
    prof = profile(base)
    rev = urllib.parse.quote(str(revision or prof["branch"]), safe="")
    p = urllib.parse.quote(str(path or "").lstrip("/"), safe="/")
    url = "%s/%s%s/resolve/%s/%s" % (base, prof["url_prefix"], repo, rev, p)
    return url + "?download=true" if prof["download_query"] else url


def sub_dir_name(repo):
    """与 LocModel 的模型目录命名保持一致：作者__仓库。"""
    return str(repo or "").replace("/", "__")


def _safe_rel(path):
    """仓库内路径转相对路径，挡住 ../ 之类的越界。"""
    return str(path or "").replace("..", "_").lstrip("/")


def local_dest(cfg, repo, path, override=None):
    """模型文件在本机的落点。

    download.native_download 决定写哪、api 判断「是否已下载」都调这里，
    规则只留一份，免得两边漂移成「下好了却显示未下载」。
    override 是任务级 opts["dir"]（界面上改了保存目录时用）。
    """
    cfg = cfg or {}
    rel = _safe_rel(path)
    if cfg.get("hf_auto_dir", True):
        # 开关打开：归档到模型目录，形状为 作者__仓库/原路径（LocModel 能直接扫到）
        root = override or cfg.get("hf_dir") or cfg.get("download_dir") or ""
        return os.path.join(root, sub_dir_name(repo), rel)
    # 开关关闭：按普通直链处理，平铺进下载目录
    return os.path.join(override or cfg.get("download_dir") or "", os.path.basename(rel))


def _sha_from_entry(entry):
    """HF 的 LFS 文件才有真 sha256；普通小文件的 oid 是 git sha1，不能用。"""
    lfs = entry.get("lfs") or {}
    oid = str(lfs.get("oid") or "")
    if oid.startswith("sha256:"):
        oid = oid.split(":", 1)[1]
    if len(oid) == 64:
        return oid.lower()
    return ""


def list_tree(repo, revision="main", mirror=None, timeout=API_TIMEOUT):
    """列仓库文件（带缓存）；返回 [{path, size, sha256}]，按体积降序。"""
    base = (mirror or _cfg_mirror()).rstrip("/")
    rev = str(revision or branch_for(base))
    return _cached(("tree", base, str(repo), rev),
                   lambda: _list_tree(repo, revision, mirror, timeout))


def _list_tree(repo, revision="main", mirror=None, timeout=API_TIMEOUT):
    """列出仓库文件，返回 [{path, size, sha256}]，按体积降序。"""
    base = (mirror or _cfg_mirror()).rstrip("/")
    if is_modelscope(base):
        rev = urllib.parse.quote(str(revision or "master"), safe="")
        url = "%s/api/v1/models/%s/repo/files?Revision=%s&Recursive=true" % (base, repo, rev)
        data = _http_json(url, timeout)
        if not isinstance(data, dict) or data.get("Code") not in (0, 200):
            raise ValueError("ModelScope API 返回异常: %s" % str(data)[:120])
        out = []
        for e in ((data.get("Data") or {}).get("Files") or []):
            # ModelScope 用 blob 表示文件、tree 表示目录
            if (e.get("Type") or "blob").lower() not in ("file", "blob"):
                continue
            out.append({
                "path": e.get("Path") or e.get("Name") or "",
                "size": int(e.get("Size") or 0),
                "sha256": (str(e.get("Sha256") or "").lower()
                           if len(str(e.get("Sha256") or "")) == 64 else ""),
            })
        out.sort(key=lambda x: -x["size"])
        return out

    rev = urllib.parse.quote(str(revision or "main"), safe="")
    url = "%s/api/models/%s/tree/%s?recursive=true" % (base, repo, rev)
    data = _http_json(url, timeout)
    if not isinstance(data, list):
        raise ValueError("tree API 返回格式异常")
    out = []
    for e in data:
        if (e.get("type") or "file") != "file":
            continue
        out.append({
            "path": e.get("path") or "",
            "size": int(e.get("size") or 0),
            "sha256": _sha_from_entry(e),
        })
    out.sort(key=lambda x: -x["size"])
    return out


def find_entry(files, path):
    for f in files or []:
        if f.get("path") == path:
            return f
    return None


def prefer_ms(hfi, cfg=None):
    """HF 链接自动改投 ModelScope：同仓库 + 同文件存在时返回新的解析结果。

    返回 (hfi, note)。note 是给日志用的说明；没换源时为空串。
    失败一律保留原解析结果，不影响下载。
    """
    if not hfi or hfi.get("hub") != "huggingface":
        return hfi, ""
    cfg = cfg or _cfg()
    if not cfg.get("ms_prefer", True):
        return hfi, ""
    rev = "master" if str(hfi.get("revision")).lower() in ("main", "master") else hfi["revision"]
    try:
        files = list_tree(hfi["repo"], rev, _cfg_ms(), timeout=18)
    except Exception as e:
        return hfi, "ModelScope 探测失败（%s），继续走 hf-mirror" % str(e)[:60]
    path = hfi.get("path") or ""
    entry = find_entry(files, path) if path else ({"size": 0, "sha256": ""} if files else None)
    if not entry:
        return hfi, "ModelScope 无此文件，继续走 hf-mirror"
    return {
        "repo": hfi["repo"],
        "revision": rev,
        "path": path,
        "mirror": _cfg_ms(),
        "hub": "modelscope",
        "kind": hfi.get("kind") or "resolve",
        "_entry": entry,
    }, "ModelScope 有同名文件，已切换源"


def sha256_of(path, chunk=4 * 1024 * 1024, progress=None):
    h = hashlib.sha256()
    total = os.path.getsize(path)
    done = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
            done += len(b)
            if progress:
                try:
                    progress(done, total)
                except Exception:
                    pass
    return h.hexdigest()


def verify_file(path, expect, progress=None):
    """比对 sha256；expect 为空或文件不存在返回 None（无法校验）。"""
    if not expect or not os.path.isfile(path):
        return None
    try:
        return sha256_of(path, progress=progress) == str(expect).lower()
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# 搜索与文件清单（「找模型」页使用）
# --------------------------------------------------------------------------- #

QUANT_FULL_RE = re.compile(r"^(bf16|fp16|f16|f32|fp32|fp8|f8|mxfp4|nvfp4)$", re.I)
QUANT_START_RE = re.compile(r"^(iq\d+|q\d+)$", re.I)
QUANT_TAIL = {"K", "M", "L", "S", "XS", "XXS", "XL", "XXL", "NL", "N", "0"}
SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})$", re.I)


def quant_of(path):
    """从 GGUF 文件名里抽量化档（Q4_K_M / IQ4_XS / BF16…），抽不到返回空串。

    文件名里的量化写法很杂，这里按 - _ . 切词后从后往前认：
      Q4_K_M → Q4 + K + M
      IQ2_M  → IQ2 + M
      BF16   → BF16
    """
    base = os.path.basename(str(path or ""))
    if base.lower().endswith(".gguf"):
        base = base[:-5]
    base = SHARD_RE.sub("", base)
    toks = [t for t in re.split(r"[-_.]", base) if t]
    found = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if QUANT_FULL_RE.match(t):
            found.append(t.upper())
            i += 1
            continue
        if QUANT_START_RE.match(t):
            parts = [t.upper()]
            j = i + 1
            while j < len(toks) and j <= i + 3 and toks[j].upper() in QUANT_TAIL:
                parts.append(toks[j].upper())
                j += 1
            found.append("_".join(parts))
            i = j
            continue
        i += 1
    return found[-1] if found else ""


def _int(v):
    try:
        return int(v or 0)
    except Exception:
        return 0


def search_models(query, hub="huggingface", limit=30, page=1, gguf_only=False,
                  timeout=API_TIMEOUT):
    """搜索模型仓库。

    HF 走 <镜像>/api/models（hf-mirror 可用，huggingface.co 国内超时）；
    ModelScope 走 <源>/openapi/v1/models（老的 /api/v1/dolphin/models 已 404）。

    返回 {items, total, page, page_size, hub, mirror, gguf}
    注意：HF 接口不支持 offset 与总数，翻页只能靠一次多给几条。
    """
    q = (query or "").strip()
    if not q:
        raise ValueError("搜索关键词是空的")
    try:
        limit = max(5, min(50, int(limit or 30)))
        page = max(1, int(page or 1))
    except Exception:
        limit, page = 30, 1

    if str(hub).lower() in ("ms", "modelscope"):
        base = _cfg_ms()
        url = "%s/openapi/v1/models?search=%s&page_size=%d&page_number=%d&sort_by=downloads" % (
            base, urllib.parse.quote(q), limit, page)
        data = _cached_json(url, timeout) or {}
        d = data.get("data") or {}
        items = []
        for m in d.get("models") or []:
            items.append({
                "repo": m.get("id") or "",
                "title": m.get("display_name") or m.get("id") or "",
                "downloads": _int(m.get("downloads")),
                "likes": _int(m.get("likes")),
                "updated": m.get("last_modified") or "",
                "size": _int(m.get("file_size")),
                "tags": [t for t in (m.get("tags") or [])
                         if not str(t).startswith("license:")][:5],
                "hub": "modelscope",
            })
        return {"items": items, "total": _int(d.get("total_count")), "page": page,
                "page_size": limit, "hub": "modelscope", "mirror": base,
                "gguf": bool(gguf_only)}

    base = _cfg_mirror()
    url = "%s/api/models?search=%s&sort=downloads&direction=-1&limit=%d%s" % (
        base, urllib.parse.quote(q), limit, "&filter=gguf" if gguf_only else "")
    data = _cached_json(url, timeout) or []
    items = []
    for m in data:
        items.append({
            "repo": m.get("id") or "",
            "title": m.get("modelId") or m.get("id") or "",
            "downloads": _int(m.get("downloads")),
            "likes": _int(m.get("likes")),
            "updated": m.get("lastModified") or "",
            "size": 0,
            "tags": [t for t in (m.get("tags") or []) if not str(t).startswith("license:")][:5],
            "hub": "huggingface",
        })
    return {"items": items, "total": 0, "page": 1, "page_size": limit,
            "hub": "huggingface", "mirror": base, "gguf": bool(gguf_only)}


def repo_files(repo, hub="huggingface", revision="", gguf_only=False,
               timeout=API_TIMEOUT):
    """列出仓库文件，并把多分片 GGUF 合并成一行。

    返回 {repo, hub, mirror, revision, files, count}
    files 每项：{path, name, size, sha256, parts, shards, quant}
      parts 分片路径列表（单文件时只有一个）；shards 是声明的总片数。
    """
    ms = str(hub).lower() in ("ms", "modelscope")
    mirror = _cfg_ms() if ms else _cfg_mirror()
    rev = revision or branch_for(mirror)
    raw = list_tree(repo, rev, mirror, timeout)

    out, by_shard = [], {}
    for f in raw:
        path = f.get("path") or ""
        if not path:
            continue
        if gguf_only and not path.lower().endswith(".gguf"):
            continue
        base = os.path.basename(path)
        stem = base[:-5] if base.lower().endswith(".gguf") else base
        m = SHARD_RE.search(stem)
        if m:
            dirp = path[: len(path) - len(base)]
            key = dirp + stem[:m.start()]
            ent = by_shard.get(key)
            if not ent:
                ent = {"path": key, "name": os.path.basename(key), "size": 0,
                       "sha256": "", "parts": [], "shards": _int(m.group(2)),
                       "quant": quant_of(key)}
                by_shard[key] = ent
                out.append(ent)
            ent["size"] += _int(f.get("size"))
            ent["parts"].append(path)
            continue
        out.append({"path": path, "name": os.path.basename(path),
                    "size": _int(f.get("size")), "sha256": f.get("sha256") or "",
                    "parts": [path], "shards": 1, "quant": quant_of(path)})

    # 直链在这里一次算好，前端不再自己拼（两边编码规则不同，会拼出不一样的字串）
    for f in out:
        f["urls"] = [resolve_url(repo, rev, p, mirror) for p in f["parts"]]
        f["url"] = f["urls"][0] if f["urls"] else ""

    # 小的（量化等级低的）排前面；0 字节的配置/说明文件丢到最后
    out.sort(key=lambda x: x["size"] or (1 << 62))
    return {"repo": repo, "hub": "modelscope" if ms else "huggingface",
            "mirror": mirror, "revision": rev, "files": out, "count": len(out)}

