# FreeDL 更新说明

本文件记录每个版本改了什么，按时间倒序。版本点与开发仓库的 git 标签一一对应；
公开仓库自 v1.0.5 起发布，更早版本的标签只在开发仓库中。

## v1.0.10 — 2026-12-11（重复启动误报与解析报错可读性）

起因：1.0.9 发布后做安装包实测，在干净环境变量下装真安装版，抓出两个用户可见问题。

- **重复启动不再弹「端口被占用」**：守卫 `free_dl_alive()` 原来探的是 `/api/config`，
  超时 2 秒；而这个接口冷启动首次调用要做内核版本联网检查，实测第 2 秒、第 4 秒都超时，
  第 6 秒才可用，于是启动后几秒内再点一次图标会误判"没有实例"，bind 失败后弹红框。
  新增 `/api/ping`（只回常量、不读配置不联网），守卫先探它，失败再退回 `/api/config`
  并把超时放到 8 秒，兼容没有 ping 的老版本。另外 bind 失败时再确认一次，是 FreeDL
  就直接开浏览器，不再报"端口被其它程序占用"。
- **解析失败给人话**：`/api/analyze` 原来把 `json.loads` 的异常直接抛给用户
  （「解析失败：Expecting value: line 1 column 1」）。现在从 yt-dlp 的 stderr 里提取
  ERROR 行并翻译成中文（地区限制/已删除/需要 Cookie/403/404/429/超时等），
  并对 yt-dlp 输出 `null` 的情况单独兜底。
- **错误弹窗不再挂死**：`_die()` 改用 `MessageBoxTimeoutW`，15 秒自动关闭；
  原来的 `MessageBoxW` 在无人值守场景会一直等点击。

## v1.0.9 — 2026-12-10（安装包补齐内核与升级镜像）

起因：1.0.8 装完才发现两件事。一是安装包的 `[Files]` 只带了 ffmpeg/ffprobe，漏了
`tools\yt-dlp.exe`，新机器上 `find_ytdlp()` 一路退到 exe 内嵌的 2026.11.23 旧内核；
二是静默卸载（`/VERYSILENT`）被 `(not UninstallSilent)` 守卫跳过备份，`freedl.db` 直接删掉。
另外 1.0.8 的安装包里装的还是改动前的 `index.html`/`job.py`。

- **安装包补齐 yt-dlp**：`[Files]` 增加 `tools\yt-dlp.exe`。这个文件 PyInstaller 不管，
  只能由 .iss 装；不带它，新装机器的网页解析就靠内嵌旧版兜底，站点适配一过期就 403。
- **静默卸载也留数据**：`CurUninstallStepChanged` 去掉 `UninstallSilent` 守卫。
  交互式卸载仍先问一句；静默卸载不问，但固定备份到 `文档\FreeDL-数据备份\静默卸载-<时间戳>`，
  带时间戳是为了不覆盖上一次的备份。
- **升级内核走国内镜像**：`do_update()` 先试 `gh-proxy.com` 镜像，失败再回 GitHub 直连。
  直连实测只有 ~70KB/s，`timeout` 是单次 socket 上限、慢速滴流不触发，因此新增 `deadline`
  作为总时限（600s），超时明确报错而不是无声挂住。
- **升级按钮有计时反馈**：内核下载可能几分钟，按钮改成 `升级中… Ns` 每秒刷新，
  不再让人以为界面卡死；异常路径用 `try/finally` 保证按钮一定恢复可点。
- **缩略图不再出破图**：`pvImg` 加 `error` 兜底，模型仓库页面和无缩略图链接显式隐藏该元素。
- **打包不再带开发脚本**：`app\make_icon.py` 从 `[Files]` 移除。

## v1.0.8 — 2026-12-10（直链类型判定与取消清理）

起因：用 FreeDL 下 GGUF 模型时漏传 `mode=file`，10.6 GB 被 yt-dlp 的 `[generic]` 下成
`bbe86bff….unknown_video.part` 落到 C 盘，模型归档规则整个失效；取消后该残件的句柄一直不释放，
只能等 FreeDL 整个退出才删得掉。

- **默认类型判定**：`run_job` 里 `mode` 缺省不再一律当视频。能按 URL 认出文件名的直链
  （`.gguf/.safetensors/.zip/.iso…`）直接按文件走原生多连接；认不出的仍按视频，不额外发探测请求。
  界面提交本来就不带 `mode`，所以这条修的是所有直链的默认行为。
- **回退也保留真名**：`build_args` 对 `kind=file` 显式给 `-o 目标路径`，不再用
  `%(title)s.%(ext)s`（直链场景下 title 是 URL 的 sha1）。原生多连接不可用时也不会退化成哈希名。
- **取消/暂停杀进程树**：新增 `download.kill_tree()`，用 `taskkill /T /F` 连子进程一起结束。
  `tools\yt-dlp.exe` 是 PyInstaller 打的，`terminate()` 只杀外壳，真身子进程会继续占着 `.part` 句柄。
- **暂停中的任务可直接取消**：`/api/cancel` 接受 `paused`，不再要求先 `/api/resume`；
  同时把任务从队列里摘掉。
- **非法请求体报错**：`_body()` 不再把非法 JSON 吞成 `{}`，改为返回 400 并带原因。
  此前配置类 POST 写坏了会静默"成功"，改了个寂寞。
- **回退也落归档目录**：新增 `download.resolve_dest()`，模型仓库链接（HF/ModelScope）在原生
  多连接不可用、回退 yt-dlp 时同样落到 `模型目录/作者__仓库/原路径`，不再散进下载目录；
  普通直链行为不变。`native_download` 与 `run_job` 共用这一份规则。
- **落点写进日志**：原生下载启动时输出 `[落点] <目录>`，`hf_dir` 为空回退到系统盘时不再无声。
- **直链后缀补全**：`DIRECT_EXTS` 加入 `.tgz/.zstd/.lz4/.cab`，压缩档不再被当成视频丢给
  yt-dlp 下成哈希名（`.tar.gz/.tar.zst` 双后缀本来就按末段后缀识别，行为不变）。
- **测试**：`tests\smoke.py` 新增「默认类型与残件」用例（默认判定、回退真名、暂停中取消、
  取消后 `.part` 立即可删、非法 JSON 400、模型链接回退时的归档落点、压缩档后缀识别）。全套通过。

## v1.0.7 — 2026-12-10

- **主程序版本资源**：`FreeDL.exe` 自身此前没有版本信息（任务管理器、文件属性里都是空白），现写入文件版本 `1.0.7.0`、产品名、公司、版权、原始文件名，中英双语言版本表。
- **spec 挂载**：`FreeDL.spec` 增加 `version="version_info.txt"`，以后改版本号只需同步该文件。

## v1.0.6 — 2026-12-10

以安装包修订为主，另新增「退出」按钮与对应接口。

- **文件属性补全**：此前 Windows 属性里「文件版本」为空，现写入 `1.0.6.0`；补上版权与产品信息。
- **英文安装界面**：新增 English（原仅简体中文），安装时可选择语言。
- **仅限 64 位兼容系统**：新增 `ArchitecturesAllowed=x64compatible`，避免 32 位系统装完启动失败。
- **许可证页**：安装过程展示 MIT 许可证。
- **卸载项链接**：补充官网、问题反馈、版本更新三个地址。
- **升级清理**：安装/升级时自动清理 `app\__pycache__`、`*.bak*`、`screenshot.png` 等残留。
- **新增「⏻ 退出」按钮**：界面右上角，可正常关闭本地服务（此前只能去任务管理器强杀进程）。退出前会给活跃任务置停止信号，进度留在库里，重启可续传。对应接口 `POST /api/quit`。

## v1.0.5 — 2026-12-10

### 修复：打包版「升级内核」按钮真正可用

- **现象**：v1.0.3 里打包版「升级内核」按钮直接弹「打包版不带 pip，无法在线升级」——因为 `job.do_update()` 对 frozen 版硬编码拦截。但内核确实会过时（内嵌 2026.11.23 vs 官方 2026.12.6），用户只能手动下载 `yt-dlp.exe` 丢进 `tools\`。
- **修复**：新增 `_download_ytdlp_exe()`：从 GitHub latest release 下载 `yt-dlp.exe` 到 `tools\yt-dlp-new.exe`，校验 MZ 头 + 大小（>5MB）后 `os.replace` 覆盖 `tools\yt-dlp.exe`。`do_update()` 的 frozen 分支改走此路径，返回格式 `ok/old/new/changed/log/error` 保持不变，前端无需改动。`find_ytdlp()` 本就优先用 `tools\`，覆盖即生效，不用重打包。
- **即时刷新**：替换 exe 后进程持有旧句柄，`local_version()` 会暂时读空；升级成功后用 `latest_version()` 写进 `VERSION_CACHE` 兜底，界面立即显示新版本，重启后自然正确。
- **实测**：force 升级 `ok=true`、版本立即刷新、非 force 走 `up_to_date` 分支、实际文件版本 `2026.12.06`，全通过。
- 顺带把用户机器上的内核从 2026.11.23 升到 2026.12.06。

## v1.0.3 — 2026-12-02

### 修复：打包版 exe 调不到 yt-dlp（核心功能失效）

- **现象**：`FreeDL.exe` 里 yt-dlp 的命令行是 `FreeDL.exe -m yt_dlp`。打包后 `sys.executable` 就是 exe 本身，没有 `-m` 语义，子进程等于又启动一次服务器，打印「端口被占用」就退出——所有视频/音频任务解析为空，只有直链和模型文件能下。
- **修复**：`job.find_ytdlp()` 在 frozen 下改走 `[exe, "--ytdlp"]`；`server.py` 顶部新增 `--ytdlp` 分支，把剩余参数原样交给内嵌的 `yt_dlp.main()`。实测 `--ytdlp --version` → `2026.11.23`，打包版真实下载 B 站视频 14.1 MB 成功（含 ffmpeg 合并）。
- **新增 `FreeDL.spec`**：固定打包配方（入口 `app/server.py`、`yt_dlp` 走 hiddenimports、业务模块全部 exclude）。业务模块不打包进去，运行时从 exe 旁边的 `app\` 读，所以改 `api/job/download/dlfile/db/hf` 和 `index.html` 都不用重打包。

### 其它修复

- `api.py` 补 `import urllib.request`：原来只 import 了 `urllib.parse`，靠 `job.py` 的副作用导入才没报 AttributeError
- `server.py` 去掉重复的 `job.load_cfg()` 与重复的 coding 声明；端口被占用时改为弹窗提示（打包版无控制台，原来表现为「双击没反应」）
- 打包版「升级内核」直接说明不支持（没有 pip），不再返回一堆 pip 报错
- `download.resolve_threads()` 删掉 `file` 分支之后的不可达代码
- `find_ytdlp()` 支持 `tools\yt-dlp.exe` 优先：想换内核直接把文件丢进去

### 新增：Windows 安装包

- `FreeDL.iss`（Inno Setup 6 配置），编译产物 `installer_out\FreeDL-Setup-1.0.3.exe`，约 55 MB，装完约 188 MB
- 装到 `{localappdata}\Programs\FreeDL`，**不需要管理员权限**；装到 Program Files 会写不进 `app\config.json`
- 内含 `ffmpeg.exe` / `ffprobe.exe`（158 MB），装完即可合并视频；不含 `tools\python`（4.7 GB，exe 版用不上）
- 不打包 `app\config.json` 与 `app\freedl.db`：首次运行按默认值生成，升级不覆盖用户设置和历史
- 卸载时询问是否保留下载历史，选「是」备份到「文档\FreeDL-数据备份」；静默卸载不问
- `DEFAULT_CFG["hf_dir"]` 默认值由 `E:\AI\AI-Models` 改为空（回退到下载目录），避免装到没 E 盘的机器上时模型落到不存在的路径

## v1.0.2 — 2026-12-01

封板提交 `ab08707`（在 `v1.0.1` 之后，只含一处界面修复）

### 修复：查看版本后文件清单被遮挡

提交 `ee9a03a`

- 点「查看版本」时收起搜索结果，文件清单在原位显示并自动滚到顶部（原来是排在 30 条搜索结果下面，得手动往下滚，看起来像“点了没反应”）
- 「← 返回结果」恢复搜索列表；重新搜索会清掉旧的文件清单
- 补失败兜底：服务刚重启导致接口无响应时给出提示，不再渲染出一堆 `undefined`

## v1.0.1 — 2026-12-01

提交 `5b5fa52`（上一个版本点 `v1.0.0-stable-20261130` 之后）

### 新增：找模型页

- 界面新增第三个 tab「找模型」，可搜索 HuggingFace / ModelScope 上的模型仓库，**两个源分开选**，自己决定走哪个下载源
- 搜索结果行显示：仓库名、下载数、点赞、体积、更新日期；「查看版本」进入文件清单
- 文件清单按量化档打黄色徽标（`Q4_K_M` / `IQ2_M` / `Q2_K_XL` / `BF16` / `MXFP4` 等），多分片 GGUF 合并成一行（显示“共 N 片”，一次下全部片）
- 每行可单文件下载，也可整仓下载；「刷新本地状态」重新查磁盘，已下载的标 ✓ 并变「重新下载」
- ModelScope 支持真翻页（上一页/下一页）；HF 接口不支持 offset，只能一次多给
- 新增配置项 **HF Token**（gated 仓库用，只存本地）

### 修复：三处一致性隐患

- **落点只算一次**：模型文件落点统一到 `hf.local_dest()`，下载写文件与「是否已下载」判断共用同一份规则（形状 `模型目录/作者__仓库/仓库内路径`），不会再出现“下好了却显示未下载”
- **直链只由后端产**：`/api/models/files` 与解析预览都会在每个文件项里带 `url` / `urls`，前端不再自己拼。此前 JS 的 `encodeURIComponent` 与 Python 的 `quote` 对 `(1)`、`!` 编码不同，曾拼出对不上的地址
- **`analyze()` 尊重锁源**：带 `source` 时不再被 `prefer_ms` 自动改投，和下载端规则一致

### 其他改动

- **源锁定**：搜索页发起的任务带 `source`，不再被自动改投；粘贴链接的老任务行为不变
- **小文件兜底**：仓库里的 README / config.json 等小文件被 302 到 resolve-cache、拿不到 Content-Range 时，改单连接直写目标路径，保持归档结构和 sha256 校验一致
- **参数集中**：连接数、读块大小、默认分支、直链前缀收进 `hf.HUB_PROFILE`（HF 4 连接；ModelScope 8 连接 / 16MB 读块 / 64MB 分块），不再散在各处当魔数
- **安全**：`GET /api/config` 不再回明文 `hf_token`，只回 `_hf_token_set`；表单留空 = 保持原值，点「清除」发 `__CLEAR__`
- **测试**：新增 `tests/hub_offline.py`（37 项，不联网，覆盖量化档识别、分片合并、落点计算、直链生成、参数表、配置脱敏）；`tests/smoke.py` 26 项全过
- **文档**：`项目说明.md` 补「8.1 找模型」一节（接口、直链规则、落点规则、缓存与 429 处理）

### 已知限制

- HF 搜索接口不支持分页，一次最多给 50 条
- 两个源的搜索/文件清单都有 5 分钟内存缓存，被上游 429 时限流要等半分钟
- 整仓下载会受磁盘剩余空间限制（本机 `E:\AI\AI-Models` 当时约剩 41 GB）

## v1.0.0-stable — 2026-11-30

提交 `bd64ba2`

- 多连接下载引擎提速与稳定性优化
- 加固本地接口安全（只放行本机与浏览器扩展来源）
- 冒烟测试全过
