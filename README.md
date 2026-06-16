<div align="center">

<img src="video_translate/desktop/build/icon.png" width="120" alt="Video Subtitle Translator" />

# Video Subtitle Translator

**Play an online or local video while its audio is transcribed and translated into live bilingual subtitles.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

**English** | [中文](README.zh-CN.md)

</div>

---

Paste a video URL (YouTube / Bilibili / …) or pick a local video/audio file. The video **plays in the browser** while the backend **extracts audio → transcribes it → translates it** and overlays **embedded bilingual subtitles** at the bottom of the frame. Playback starts as soon as the download/transcode finishes, and subtitles **appear as you watch** (streamed over SSE).

## ✨ Features

- **Multiple sources** — online links (any site `yt-dlp` supports), local file paths, or browser upload.
- **Subtitles as you watch** — the video is downloaded/transcoded to a playable mp4 first, then transcription and translation run **in parallel** in the background and stream out sentence by sentence over SSE.
- **Embedded bilingual subtitles** — backgroundless, outlined captions overlaid on the video, **kept in sync in fullscreen**; toggle between *source only / target only / bilingual*.
- **Accurate segmentation** — VAD + cloud STT by default; configure Aliyun DashScope to automatically use **fun-asr** (native sentence-level timestamps).
- **Parallel + resumable** — transcription/translation results are persisted incrementally, so reopening a video resumes from the checkpoint and instantly replays finished parts.
- **Smart cache** — different URL forms of the same video are unified (by video ID for YouTube/Bilibili) so nothing is re-downloaded; cache files are named after the video title.
- **Watch controls** — font-size slider, playback speed (0.5×–3.0×), keyboard shortcuts (Space play/pause, ←/→ seek, F fullscreen).
- **Desktop app** — a built-in Electron shell that can be packaged into a portable `.exe`.

## 🧩 How it works

```
URL ─► yt-dlp download + ffmpeg transcode ─► local playable.mp4 ─► <video> plays immediately
            │
            └─► ffmpeg segmenting (VAD/fun-asr) ─► cloud STT (stream) ─► source subtitles ─┐
                                                                                           ├─► SSE ─► frontend
                                              LLM batch translation (stream) ─► target ────┘
frontend: <video>.currentTime drives ─► current segment ─► bilingual captions over the video
```

> **Why download first?** Official embeds (YouTube etc.) are black boxes with no accessible audio stream. To both *play in the UI* and *transcribe*, the backend must fetch the media locally with yt-dlp. The resulting mp4 has `+faststart` enabled, so it plays instantly and supports seeking.

## 📦 Requirements

- **Python ≥ 3.11** (3.13 recommended), managed with [uv](https://docs.astral.sh/uv/).
- **ffmpeg / ffprobe** on `PATH` (used for transcode, segmenting, VAD).
- **yt-dlp** (installed as a Python dependency; used for online downloads).
- A set of **OpenAI-compatible** STT and LLM API credentials (see Configuration).

## 🚀 Quick start

```bash
git clone https://github.com/archoor/video-subtitle-translator.git
cd video-subtitle-translator

# 1) Configure keys
cp .env.example .env   # Windows: copy .env.example .env
#   edit .env and fill in BASE_URL / API_KEY (for STT and translation)

# 2) Install deps and run (uv creates the virtualenv automatically)
uv run python video_translate/run.py
```

Your browser opens `http://127.0.0.1:8810` automatically.

| Flag | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Bind address |
| `--port` | `8810` | Port |
| `--no-open` | off | Do not open the browser automatically |

> Not using uv? `pip install -e .` then `python video_translate/run.py`.

### Usage

- **Online video** — paste a link (or an absolute local path) → click *Load*.
- **Local file** — click *Choose file* to upload, or type a local path in the box.
- Supported formats: `mp4/mkv/mov/webm/avi/flv/m4v/ts/wmv` and `mp3/m4a/wav/flac/ogg/aac/opus`.

**Shortcuts:** `Space`/`K` play-pause · `←`/`→` seek 5s · `F` fullscreen.

## ⚙️ Configuration

All endpoints are **OpenAI-compatible**; the minimum is `BASE_URL` + `API_KEY`:

- **Cloud STT (default)** — `STT_BASE_URL` / `STT_API_KEY` (falls back to `BASE_URL` / `API_KEY`), model `STT_MODEL` (default `FunAudioLLM/SenseVoiceSmall`).
- **Translation LLM** — fill Base URL / API Key / model in the in-app **⚙ Settings** panel (saved locally, applied immediately), or via `.env`; falls back to `BASE_URL` / `API_KEY`.
- **fun-asr (optional, better segmentation)** — set `DASHSCOPE_API_KEY` + `OSS_*` to enable it automatically.
- **Proxy (optional)** — `ALL_PROXY=socks5://...`; install extras with `uv sync --extra proxy`.

See [`.env.example`](.env.example) for the full list.

## 🖥️ Desktop app (Electron)

```bash
cd video_translate/desktop
npm install
npm start        # dev run (launches the source backend via your local uv)
npm run dist     # build a portable exe → release/VideoTranslate.exe
```

The portable exe is a *launcher*: double-click and it starts the backend with your local `uv` and opens the window (requires uv + ffmpeg + this repo's source on the machine).

## 🔌 HTTP API

| Endpoint | Description |
|---|---|
| `POST /api/job` | Submit a video URL or local path (`{source}`) |
| `POST /api/job/upload` | Upload a local video/audio file (multipart) |
| `GET /api/job/{id}` | Read job status and subtitles so far |
| `GET /api/job/{id}/events` | SSE: stage / progress / video-ready / segment / translation / done |
| `GET /api/video/{id}` | Serve the local mp4 with HTTP Range |
| `GET/PUT /api/translate-config` | Read/write translation parameters |

## 🗂️ Data & cache

Downloaded videos and subtitle caches live in the user data directory:

- Windows: `%APPDATA%\VideoTranslate\media\`
- macOS/Linux: `~/.config/VideoTranslate/media/`

Files are named `<title>.<jobid>.*` (`.mp4` / `.segments.jsonl` / `.trans.jsonl` / `.vtjob.json` / `.vtprogress.json`) and indexed by `index.json`.

## 📁 Project structure

```
video_translate/        single top-level package
  backend/              app (routes) · pipeline (orchestration) · live_transcribe (STT) · jobs · store · paths
  core/                 media: transcript_common · video_download · audio_to_transcript · audio_to_funasr
  translate/            translation: translator · translate_config · parser · models · paths
  frontend/             index.html · app.js · style.css · i18n.js
  desktop/              Electron main/preload/loading + icon + packaging config
```

## ⚠️ Known limitations

- The first run waits for download + transcode (slow for long videos); the same source opens instantly afterwards.
- On the VAD path, subtitle timing is **segment-level** (not word-level forced alignment); the fun-asr path is sentence-level.
- Online downloads need network access to the target site (SOCKS5 proxy fallback supported).

## 🙏 Acknowledgements

Built with [FastAPI](https://fastapi.tiangolo.com/), [yt-dlp](https://github.com/yt-dlp/yt-dlp), [ffmpeg](https://ffmpeg.org/), [Silero VAD](https://github.com/snakers4/silero-vad), and [Electron](https://www.electronjs.org/).

## 📄 License

[MIT](LICENSE) © 2026 archoor
