<div align="center">

<img src="video_translate/desktop/build/icon.png" width="120" alt="Video Subtitle Translator" />

# Video Subtitle Translator · 视频字幕翻译

**一边播放视频，一边实时转录音频并生成双语（翻译）字幕。**
Play an online or local video while its audio is transcribed and translated into live bilingual subtitles.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

</div>

---

输入一个视频 URL（YouTube / Bilibili 等）或本地视频/音频文件，在网页里**播放视频**，后台同时**抽取音频 → 转录文字 → 翻译目标语言**，并以**内嵌式双语字幕**叠加在画面底部。视频下载/转码完成即可播放，字幕**边播边出**（流式 SSE 推送）。

## ✨ 功能特性

- **多种来源**：在线链接（yt-dlp 支持的站点）、本地文件路径、网页上传。
- **边播边出字幕**：先下载/转码本地可播放 mp4，立即播放；转录与翻译在后台**并行**进行，逐句通过 SSE 推送。
- **内嵌式双语字幕**：无背景、描边式字幕叠加在视频底部，支持**全屏同步显示**；可切换「仅原文 / 仅译文 / 双语」。
- **精准断句**：默认 VAD 分段 + 云端 STT；配置阿里云百炼后可自动启用 **fun-asr**（自带句级时间戳，断句更准）。
- **并行 + 断点续接**：转录/翻译结果分离增量落盘，重开同一视频可从断点继续、已完成内容秒回放。
- **智能缓存**：同一视频不同 URL 形态自动归并（YouTube/B站按视频 ID），命中即复用，免重复下载；缓存文件以「视频标题」可读命名。
- **观看体验**：字号滑条、播放倍速（0.5×–3.0×）、快捷键（空格播放/暂停、←/→ 快退快进、F 全屏）。
- **桌面应用**：内置 Electron 外壳，可打包成便携 `.exe` 一键启动。

## 🧩 工作原理

```
URL ─► yt-dlp 下载 + ffmpeg 转码 ─► 本地 playable.mp4 ─► <video> 立即播放
            │
            └─► ffmpeg 抽段(VAD/fun-asr) ─► 云端 STT(流式) ─► 源语言字幕 ─┐
                                                                          ├─► SSE 推前端
                                              LLM 批量翻译(流式) ─► 译文 ─┘
前端：<video>.currentTime 驱动 ─► 命中当前段 ─► 叠加在视频底部的双语字幕
```

> **为什么要先下载**：YouTube 等官方播放器是黑盒，拿不到音频流；要同时「界面播放」+「转录」，必须由后端用 yt-dlp 取到本地媒体。下载的 mp4 已开启 `+faststart`，可立即播放并支持拖动 seek。

## 📦 环境要求

- **Python ≥ 3.11**（推荐 3.13），建议用 [uv](https://docs.astral.sh/uv/) 管理。
- **ffmpeg / ffprobe** 在 PATH 中（用于转码、抽段、VAD）。
- **yt-dlp**（已作为 Python 依赖安装；在线下载时使用）。
- 一组 **OpenAI 兼容**的 STT 与 LLM API 凭据（见下文配置）。

## 🚀 快速开始

```bash
git clone https://github.com/archoor/video-subtitle-translator.git
cd video-subtitle-translator

# 1) 配置密钥
cp .env.example .env   # Windows: copy .env.example .env
#   编辑 .env，填入 BASE_URL / API_KEY（STT 与翻译）

# 2) 安装依赖并启动（uv 会自动创建虚拟环境）
uv run python video_translate/run.py
```

浏览器会自动打开 `http://127.0.0.1:8810`。

| 启动参数 | 默认 | 说明 |
|---|---|---|
| `--host` | `127.0.0.1` | 绑定地址 |
| `--port` | `8810` | 端口 |
| `--no-open` | 关 | 不自动打开浏览器 |

> 未使用 uv？也可 `pip install -e .` 后 `python video_translate/run.py`。

### 使用

- **在线视频**：粘贴链接（或本地文件绝对路径）→ 点「加载」。
- **本地文件**：点「选择文件」上传，或在输入框填本地路径。
- 支持格式：`mp4/mkv/mov/webm/avi/flv/m4v/ts/wmv` 与 `mp3/m4a/wav/flac/ogg/aac/opus`。

**快捷键**：`空格`/`K` 播放暂停 · `←`/`→` 快退/快进 5s · `F` 全屏。

## ⚙️ 配置

均为 **OpenAI 兼容**接口，最简只需 `BASE_URL` + `API_KEY`：

- **云端 STT（默认）**：`STT_BASE_URL` / `STT_API_KEY`（缺省回退 `BASE_URL` / `API_KEY`），模型 `STT_MODEL`（默认 `FunAudioLLM/SenseVoiceSmall`）。
- **翻译 LLM**：网页「⚙ 设置」面板填写 Base URL / API Key / 模型（本地保存、立即生效），或在 `.env` 配置，缺省回退 `BASE_URL` / `API_KEY`。
- **fun-asr（可选，更准断句）**：配齐 `DASHSCOPE_API_KEY` + `OSS_*` 即自动启用。
- **代理（可选）**：`ALL_PROXY=socks5://...`，需 `uv sync --extra proxy`。

详见 [`.env.example`](.env.example)。

## 🖥️ 桌面应用（Electron）

```bash
cd video_translate/desktop
npm install
npm start        # 开发运行（用本机 uv 跑源码后端）
npm run dist     # 打包便携 exe → release/VideoTranslate.exe
```

便携 exe 是「启动器」：双击后自动用本机 `uv` 启动后端并打开窗口（需本机已装 uv + ffmpeg + 本仓库源码）。

## 🔌 HTTP 接口

| 接口 | 说明 |
|---|---|
| `POST /api/job` | 提交视频 URL 或本地路径（`{source}`） |
| `POST /api/job/upload` | 上传本地视频/音频（multipart） |
| `GET /api/job/{id}` | 读取任务状态与已得字幕 |
| `GET /api/job/{id}/events` | SSE：阶段 / 进度 / 视频就绪 / 转录段 / 译文 / 完成 |
| `GET /api/video/{id}` | 以 HTTP Range 服务本地 mp4 |
| `GET/PUT /api/translate-config` | 翻译参数读写 |

## 🗂️ 数据与缓存

下载的视频与字幕缓存默认存放在用户数据目录：

- Windows：`%APPDATA%\VideoTranslate\media\`
- macOS/Linux：`~/.config/VideoTranslate/media/`

文件按 `<视频标题>.<jobid>.*` 命名（`.mp4` / `.segments.jsonl` / `.trans.jsonl` / `.vtjob.json` / `.vtprogress.json`），并由 `index.json` 维护索引。

## 📁 项目结构

```
video_translate/        单一顶层包
  backend/              app(路由) · pipeline(编排) · live_transcribe(STT) · jobs · store · paths
  core/                 媒体处理：transcript_common · video_download · audio_to_transcript · audio_to_funasr
  translate/            翻译：translator · translate_config · parser · models · paths
  frontend/             index.html · app.js · style.css · i18n.js
  desktop/              Electron main/preload/loading + 图标 + 打包配置
```

## ⚠️ 已知限制

- 首次处理需等待下载 + 转码（长视频较久）；之后同一来源秒开。
- VAD 路径的字幕时间轴为**段级**（非词级强制对齐）；fun-asr 路径为句级。
- 在线下载需要能访问目标站点的网络（支持 SOCKS5 代理回退）。

## 🙏 致谢

基于 [FastAPI](https://fastapi.tiangolo.com/)、[yt-dlp](https://github.com/yt-dlp/yt-dlp)、[ffmpeg](https://ffmpeg.org/)、[Silero VAD](https://github.com/snakers4/silero-vad)、[Electron](https://www.electronjs.org/) 构建。

## 📄 License

[MIT](LICENSE) © 2026 archoor
