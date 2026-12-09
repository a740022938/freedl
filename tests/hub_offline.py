#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FreeDL 模型仓库模块的离线测试 —— 不联网，纯逻辑。

为什么要单独一份：
  「找模型」页依赖的东西全是纯函数（量化档识别、分片合并、落点计算、直链生成），
  一旦被改坏，页面不会报错、只会悄悄少文件或落到错误目录。这里把它们钉住。

覆盖：
  1. quant_of()      从文件名认量化档
  2. repo_files()    多分片合并成一行（mock 掉网络层）
  3. local_dest()    落点规则：自动归档 / 平铺 / 任务级覆盖 / ../ 越界
  4. resolve_url()   直链生成与特殊字符编码（前后端曾经在这里对不上）
  5. HUB_PROFILE     两个源的连接数、分支名、直链前缀
  6. mask_cfg()      配置出网时抹掉 token

用法：
  python tests\\hub_offline.py

退出码 0 = 全过；1 = 有失败。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "app"))

import hf  # noqa: E402

FAILS = []
PASSES = 0


def check(name, got, want, note=""):
    global PASSES
    if got == want:
        PASSES += 1
        print("   PASS %-28s %s" % (name, note or repr(got)))
    else:
        FAILS.append(name)
        print("   FAIL %-28s got=%r want=%r %s" % (name, got, want, note))


def check_true(name, cond, note=""):
    check(name, bool(cond), True, note)


def fake_tree(files):
    """替掉网络层：list_tree 直接返回给定的文件表。"""
    hf._list_tree = lambda repo, revision="main", mirror=None, timeout=0: list(files)


# --------------------------------------------------------------------------- #
print("\n== 量化档识别 ==")
cases = [
    ("Qwen3.6-35B-A3B-UD-Q4_K_M.gguf", "Q4_K_M"),
    ("BF16/Qwen3.6-35B-A3B-BF16-00001-of-00002.gguf", "BF16"),
    ("mmproj-F16.gguf", "F16"),
    ("DeepSeek-R1-Q2_K_XL.gguf", "Q2_K_XL"),
    ("x-IQ4_XS.gguf", "IQ4_XS"),
    ("y-IQ2_M.gguf", "IQ2_M"),
    ("z-MXFP4.gguf", "MXFP4"),
    ("Qwen3-8B-Q8_0.gguf", "Q8_0"),
    ("README.md", ""),
    ("config.json", ""),
]
for path, want in cases:
    check(path[:26], hf.quant_of(path), want)

# --------------------------------------------------------------------------- #
print("\n== 分片合并 ==")
fake_tree([
    {"path": "README.md", "size": 65, "sha256": ""},
    {"path": "BF16/m-00001-of-00002.gguf", "size": 100, "sha256": "a" * 64},
    {"path": "BF16/m-00002-of-00002.gguf", "size": 200, "sha256": ""},
    {"path": "Q8_0/m.gguf", "size": 300, "sha256": "b" * 64},
])
res = hf.repo_files("acme/demo", "huggingface")
files = res["files"]
check("文件条数", len(files), 3, "README + 分片组 + 单文件")
shards = [f for f in files if f["shards"] > 1]
check("分片组数量", len(shards), 1)
grp = shards[0]
check("分片总体积", grp["size"], 300, "100 + 200")
check("分片 parts 数", len(grp["parts"]), 2)
check("分片 urls 数", len(grp["urls"]), 2)
check("分片组名不带片号", grp["name"], "m", "方便按一组显示")
check("单文件 url 存在", bool(files[-1]["url"]), True)

check("gguf_only 过滤", len(hf.repo_files("acme/demo", "huggingface", gguf_only=True)["files"]), 2)

# --------------------------------------------------------------------------- #
print("\n== 落点计算 ==")
cfg = {"hf_auto_dir": True, "hf_dir": r"E:\AI\AI-Models",
       "download_dir": r"C:\Users\x\Downloads\FreeDL"}
check("自动归档", hf.local_dest(cfg, "acme/demo", "Q4/m.gguf"),
      r"E:\AI\AI-Models\acme__demo\Q4/m.gguf", "作者__仓库/原路径")
check("任务级覆盖", hf.local_dest(cfg, "acme/demo", "m.gguf", override=r"D:\tmp"),
      r"D:\tmp\acme__demo\m.gguf")
flat = dict(cfg, hf_auto_dir=False)
check("关掉归档则平铺", hf.local_dest(flat, "acme/demo", "Q4/m.gguf"),
      r"C:\Users\x\Downloads\FreeDL\m.gguf")
check("hf_dir 为空回落", hf.local_dest(dict(cfg, hf_dir=""), "a/b", "m.gguf"),
      r"C:\Users\x\Downloads\FreeDL\a__b\m.gguf")
check("越界被压平", hf.local_dest(cfg, "a/b", "../../etc/passwd"),
      r"E:\AI\AI-Models\a__b\_/_/etc/passwd")

# --------------------------------------------------------------------------- #
print("\n== 直链生成（前后端曾在此处分叉）==")
check("空格与括号", hf.resolve_url("a/b", "main", "Q4_K_M (1).gguf", "https://hf-mirror.com"),
      "https://hf-mirror.com/a/b/resolve/main/Q4_K_M%20%281%29.gguf?download=true")
check("感叹号", hf.resolve_url("a/b", "main", "a!b.gguf", "https://hf-mirror.com"),
      "https://hf-mirror.com/a/b/resolve/main/a%21b.gguf?download=true")
check("斜杠保留", hf.resolve_url("a/b", "main", "Q4/m.gguf", "https://hf-mirror.com"),
      "https://hf-mirror.com/a/b/resolve/main/Q4/m.gguf?download=true")
check("MS 前缀与分支", hf.resolve_url("a/b", "", "m.gguf", "https://modelscope.cn"),
      "https://modelscope.cn/models/a/b/resolve/master/m.gguf", "无 ?download=true")
fake_tree([{"path": "Q4_K_M (1).gguf", "size": 1, "sha256": ""}])
f = hf.repo_files("a/b", "huggingface")["files"][0]
check("后端 url 与 resolve_url 一致", f["url"],
      hf.resolve_url("a/b", "main", f["path"], "https://hf-mirror.com"))

# --------------------------------------------------------------------------- #
print("\n== HUB_PROFILE ==")
check("HF 连接数", hf.profile("huggingface")["max_conn"], 4)
check("MS 连接数", hf.profile("modelscope")["max_conn"], 8)
check("按镜像地址认源", hf.profile("https://modelscope.cn")["branch"], "master")
check("HF 默认分支", hf.branch_for("https://hf-mirror.com"), "main")
check("MS 读块 16MB", hf.profile("ms")["read_size"], 16 * 1024 * 1024)

# --------------------------------------------------------------------------- #
print("\n== 配置脱敏 ==")
try:
    import api
    masked = api.mask_cfg({"hf_token": "hf_secret123", "port": 8765})
    check("token 不回明文", masked["hf_token"], "")
    check("只告诉是否设置", masked["_hf_token_set"], True)
    check("其它键原样", masked["port"], 8765)
    check("空 token", api.mask_cfg({"hf_token": ""})["_hf_token_set"], False)
except Exception as e:  # api 依赖 yt-dlp 环境，缺东西就跳过这一段
    print("   SKIP 配置脱敏：%s" % str(e)[:80])

# --------------------------------------------------------------------------- #
print("\n结果: %s（%d 项通过%s）" % (
    "全部通过" if not FAILS else "失败 %d 项: %s" % (len(FAILS), ", ".join(FAILS)),
    PASSES, "" if not FAILS else "，%d 项失败" % len(FAILS)))
sys.exit(1 if FAILS else 0)
