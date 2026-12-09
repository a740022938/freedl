# 第三方组件与许可（ATTRIBUTION）

FreeDL 自身代码按 `LICENSE`（MIT）授权。程序运行时依赖以下第三方组件，
它们的版权归各自作者所有，与本项目是"聚合"关系（各自独立、通过命令行或子进程协作），
不因打包分发而改变各自的许可。

---

## 1. yt-dlp

- 用途：视频站点解析与下载
- 版本：随 `FreeDL.exe` 内置（构建时 2026.11.23）
- 许可：**Unlicense**（公有领域）
- 源码：<https://github.com/yt-dlp/yt-dlp>
- 说明：Unlicense 允许任意使用、修改、再分发，无需署名。此处署名是出于尊重。

## 2. FFmpeg（ffmpeg.exe / ffprobe.exe）

- 用途：音视频合并、转码，字幕与封面嵌入
- 版本：**6.1.1 essentials**，gyan.dev 构建
- 许可：**GPL v3**（该构建包含 GPL 组件）
- 源码：<https://github.com/FFmpeg/FFmpeg>
- 构建脚本：<https://github.com/GyanD/codexffmpeg>
- GPL 义务说明：分发 GPL 程序的二进制时必须提供获取对应源码的途径。
  上述 FFmpeg 源码地址即为获取方式；如需完整可复现的构建，可用同版本
  gyan.dev 构建脚本自行编译。
- 注意：GPL 只约束 `ffmpeg.exe` / `ffprobe.exe` 这两个程序本身，
  不会传染调用它的 FreeDL 代码（两者是独立进程）。

## 3. Python 运行时

- 用途：`FreeDL.exe` 内的 Python 3.12 解释器
- 许可：**PSF License Agreement**
- 源码：<https://www.python.org/downloads/source/>

## 4. PyInstaller（打包工具）

- 用途：把 Python 程序打成 `FreeDL.exe`
- 许可：GPL 2.0 **附 bootloader 例外条款**
- 源码：<https://github.com/pyinstaller/pyinstaller>
- 说明：该例外条款明确允许用 PyInstaller 打包的程序以任意许可分发，
  FreeDL 因此可以保持 MIT。

---

## 分发注意

- 完整分发（含 `ffmpeg.exe`）：保留本文件与 `LICENSE`，不要删改 GPL 相关声明。
- 只分发 `FreeDL.exe` 且用户自行安装 FFmpeg：仍建议保留本文件，注明依赖来源。
- 本项目未使用任何需要付费授权的商业组件。

最后更新：2026-12-02（FreeDL 1.0.7）