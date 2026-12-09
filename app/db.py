# -*- coding: utf-8 -*-
"""FreeDL 数据层：SQLite（Python 标准库自带，公有领域，零第三方依赖）。

三张表：
  jobs     任务明细（含线程数、耗时、失败原因）
  history  下载历史（搜索、去重都靠它）
  hosts    站点战绩（智能线程的记忆）

旧的 history.json / stats.json 会在第一次启动时自动迁移，旧数据不丢。
"""
import json
import os
import sqlite3
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "freedl.db")
HISTORY_JSON = os.path.join(BASE, "history.json")
STATS_JSON = os.path.join(BASE, "stats.json")

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    title       TEXT,
    status      TEXT,
    mode        TEXT,
    quality     TEXT,
    threads     INTEGER,
    opts        TEXT,
    percent     REAL DEFAULT 0,
    file        TEXT,
    host        TEXT,
    created_at  REAL,
    finished_at REAL,
    error       TEXT
);
CREATE TABLE IF NOT EXISTS history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     TEXT,
    url        TEXT NOT NULL,
    title      TEXT,
    file       TEXT,
    host       TEXT,
    bytes      INTEGER DEFAULT 0,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_hist_time ON history(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hist_host ON history(host);
CREATE INDEX IF NOT EXISTS idx_hist_url  ON history(url);
CREATE TABLE IF NOT EXISTS hosts (
    host       TEXT PRIMARY KEY,
    threads    INTEGER DEFAULT 8,
    peak       REAL DEFAULT 0,
    eff        REAL DEFAULT 0,
    samples    INTEGER DEFAULT 1,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def conn():
    c = sqlite3.connect(DB_PATH, timeout=20)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return c


def host_of(url):
    try:
        from urllib.parse import urlparse
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def init():
    """建表 + 迁移旧 JSON 数据（只迁一次）。"""
    with _LOCK:
        c = conn()
        try:
            c.executescript(SCHEMA)
            c.commit()
            # 老库补列（断点续传需要）
            cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
            if "opts" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN opts TEXT")
            if "percent" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN percent REAL DEFAULT 0")
            c.commit()
            row = c.execute("SELECT v FROM meta WHERE k='migrated'").fetchone()
            if not row:
                _migrate_json(c)
                c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('migrated',?)",
                          (str(int(time.time())),))
                c.commit()
        finally:
            c.close()


def _migrate_json(c):
    if os.path.isfile(HISTORY_JSON):
        try:
            with open(HISTORY_JSON, "r", encoding="utf-8") as f:
                rows = json.load(f) or []
            for r in rows:
                url = r.get("url") or ""
                c.execute(
                    "INSERT INTO history(job_id,url,title,file,host,bytes,created_at) "
                    "VALUES(NULL,?,?,?,?,0,?)",
                    (url, r.get("title"), r.get("file"), host_of(url),
                     time.time()),
                )
        except Exception:
            pass
    if os.path.isfile(STATS_JSON):
        try:
            with open(STATS_JSON, "r", encoding="utf-8") as f:
                stats = json.load(f) or {}
            for h, v in stats.items():
                c.execute(
                    "INSERT OR REPLACE INTO hosts(host,threads,peak,eff,samples,updated_at) "
                    "VALUES(?,?,?,?,1,?)",
                    (h, int(v.get("threads") or 8), float(v.get("peak") or v.get("speed") or 0),
                     float(v.get("eff") or 0), float(v.get("ts") or time.time())),
                )
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #
def upsert_job(job):
    with _LOCK:
        c = conn()
        try:
            c.execute(
                "INSERT INTO jobs(id,url,title,status,mode,quality,threads,opts,percent,file,"
                "host,created_at,finished_at,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, title=excluded.title,"
                "threads=excluded.threads, opts=excluded.opts, percent=excluded.percent,"
                "file=excluded.file, finished_at=excluded.finished_at, error=excluded.error",
                (job.id, job.url, job.title, job.status,
                 (job.opts or {}).get("mode"), str((job.opts or {}).get("quality")),
                 int(job.threads or 0),
                 json.dumps(job.opts or {}, ensure_ascii=False),
                 float(job.percent or 0), job.file, host_of(job.url),
                 job.created, job.finished or None, job.error),
            )
            c.commit()
        finally:
            c.close()


def pending_jobs(limit=50):
    """上次没跑完的任务（用于重启后恢复；paused 恢复为暂停态）。"""
    with _LOCK:
        c = conn()
        try:
            rows = [dict(r) for r in c.execute(
                "SELECT id,url,title,status,threads,opts,percent,created_at FROM jobs "
                "WHERE status IN ('queued','running','paused') ORDER BY created_at ASC LIMIT ?",
                (int(limit),)).fetchall()]
        finally:
            c.close()
    return rows


def delete_jobs(ids):
    """从 jobs 表删除记录（界面“清除已结束”用，避免重启后又被恢复出来）。"""
    ids = [i for i in (ids or []) if i]
    if not ids:
        return 0
    with _LOCK:
        c = conn()
        try:
            q = ",".join("?" * len(ids))
            cur = c.execute("DELETE FROM jobs WHERE id IN (%s)" % q, tuple(ids))
            c.commit()
            return cur.rowcount
        finally:
            c.close()


def add_history(job, nbytes=0):
    with _LOCK:
        c = conn()
        try:
            c.execute(
                "INSERT INTO history(job_id,url,title,file,host,bytes,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (job.id, job.url, job.title or job.url, job.file,
                 host_of(job.url), int(nbytes or 0), time.time()),
            )
            c.commit()
        finally:
            c.close()


def search_history(q="", limit=200):
    sql = ("SELECT id,url,title,file,host,bytes,created_at FROM history ")
    args = []
    if q:
        sql += "WHERE title LIKE ? OR url LIKE ? OR host LIKE ? "
        like = "%" + q + "%"
        args = [like, like, like]
    sql += "ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with _LOCK:
        c = conn()
        try:
            rows = [dict(r) for r in c.execute(sql, args).fetchall()]
        finally:
            c.close()
    for r in rows:
        r["time"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"] or 0))
        r["exists"] = bool(r.get("file")) and os.path.isfile(r["file"])
    return rows


def find_done(url):
    """这个链接是否已经成功下过（且文件还在）。"""
    with _LOCK:
        c = conn()
        try:
            r = c.execute(
                "SELECT file, title FROM history WHERE url=? AND file<>'' "
                "ORDER BY id DESC LIMIT 1", (url,),
            ).fetchone()
        finally:
            c.close()
    if not r:
        return None
    f = r["file"]
    if f and os.path.isfile(f):
        return {"file": f, "title": r["title"]}
    return None


def is_known_file(path):
    """这个路径是否是 FreeDL 记录过的下载文件（历史或任务）。"""
    if not path:
        return False
    with _LOCK:
        c = conn()
        try:
            if c.execute("SELECT 1 FROM history WHERE file=? LIMIT 1", (path,)).fetchone():
                return True
            return bool(c.execute("SELECT 1 FROM jobs WHERE file=? LIMIT 1", (path,)).fetchone())
        finally:
            c.close()


# --------------------------------------------------------------------------- #
# 站点战绩
# --------------------------------------------------------------------------- #
def get_host(host):
    if not host:
        return None
    with _LOCK:
        c = conn()
        try:
            r = c.execute("SELECT * FROM hosts WHERE host=?", (host,)).fetchone()
        finally:
            c.close()
    return dict(r) if r else None


def record_host(host, threads, mbps):
    if not host or mbps <= 0:
        return
    with _LOCK:
        c = conn()
        try:
            r = c.execute("SELECT eff, updated_at, samples FROM hosts WHERE host=?", (host,)).fetchone()
            eff = mbps / max(1, int(threads))
            # 旧记录按 45 天半衰期降权，避免被某次网络好的瞬间锁死
            old_eff = float(r["eff"] or 0) if r else 0.0
            if r and r["updated_at"]:
                age = (time.time() - float(r["updated_at"])) / 86400.0
                old_eff *= 0.5 ** (age / 45.0)
            if not r or eff > old_eff:
                c.execute(
                    "INSERT INTO hosts(host,threads,peak,eff,samples,updated_at) "
                    "VALUES(?,?,?,?,COALESCE((SELECT samples+1 FROM hosts WHERE host=?),1),?) "
                    "ON CONFLICT(host) DO UPDATE SET threads=excluded.threads,"
                    "peak=excluded.peak, eff=excluded.eff, samples=excluded.samples,"
                    "updated_at=excluded.updated_at",
                    (host, int(threads), float(mbps), eff, host, time.time()),
                )
            else:
                c.execute("UPDATE hosts SET samples=samples+1, updated_at=? WHERE host=?",
                          (time.time(), host))
            c.commit()
        finally:
            c.close()


def stats_summary(limit=20):
    with _LOCK:
        c = conn()
        try:
            hosts = [dict(r) for r in c.execute(
                "SELECT host,threads,peak,eff,samples,updated_at FROM hosts "
                "ORDER BY peak DESC LIMIT ?", (limit,)).fetchall()]
            total = c.execute("SELECT COUNT(*) n, COALESCE(SUM(bytes),0) b FROM history").fetchone()
            today = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(bytes),0) b FROM history WHERE created_at>=?",
                (time.time() - 86400,)).fetchone()
        finally:
            c.close()
    return {
        "hosts": hosts,
        "total_count": total["n"], "total_bytes": total["b"],
        "day_count": today["n"], "day_bytes": today["b"],
    }
