"""
音频转文字稿脚本：将音频/视频文件转为带时间戳的文字稿并写入文件。
默认使用云端 STT API（BASE_URL + /v1/audio/transcriptions），可通过 --local 切换为本地 SenseVoice。
支持直接传入视频网站 URL，自动用 yt-dlp 下载后转录，已下载文件自动复用（不重复下载）。
支持传入目录，自动并发处理目录下所有未处理的音频文件（已有 .txt 文件的跳过）。

用法：
  # 本地音频文件（默认云端 API）
  uv run python scripts/audio_to_transcript.py <音频路径> [文字稿路径]

  # 强制使用本地 SenseVoice（句级时间戳）
  uv run python scripts/audio_to_transcript.py <音频路径> [文字稿路径] --local

  # 视频 URL
  uv run python scripts/audio_to_transcript.py <URL> [文字稿路径] [--download-dir=<路径>]

  # 目录批量模式（并发处理，跳过已有 .txt 的文件）
  uv run python scripts/audio_to_transcript.py <目录路径> [--workers=4]

参数：
  audio_path       音频/视频文件路径、视频网站 URL（自动识别 http/https），或目录路径
                   支持格式：wav / mp3 / flac / ogg / m4a / mp4 / webm / aac / opus 等
  transcript_path  文字稿输出路径（可选；默认与音频同目录，扩展名替换为 .txt）
                   目录模式下此参数无效
  --local          使用本地 SenseVoice-Small（sherpa-onnx）进行转写，提供句级时间戳
                   默认（不加此参数）为云端 API，精度更高、无需本地模型
  --model=<name>   云端 STT 使用的模型名（默认 FunAudioLLM/SenseVoiceSmall 或 STT_MODEL 环境变量）
  --language=<code> 指定语言（如 zh / en），省略则 API 自动检测
  --chunk-minutes=N 云端模式切段粒度（分钟，默认 2）；越小时间戳越密但 API 调用越多
                   本地模式忽略此参数（本地始终按 30 分钟切段）
  --download-dir=  视频下载目录（仅 URL 模式，默认 workspace/downloads/）
  --no-summary     跳过 AI 总结（默认：转写完成后自动生成总结）
  --workers=N      目录批量模式并发数（默认 4）

时间戳说明：
  云端模式（默认）：混合模式 — RMS 能量法 VAD 负责断句定时，云端 API 负责文字识别
                   每个自然语音段（句子/短段落）一个时间戳，精度与本地模式相当
                   ffmpeg 不可用时自动降级为固定切段（每 N 分钟一个时间戳）
  本地模式（--local）：句级时间戳（每句一个时间标记），由 RMS VAD + SenseVoice 驱动

依赖：
  云端模式（默认）：配置 .env 中的 BASE_URL / API_KEY（或 STT_BASE_URL / STT_API_KEY）
  本地模式（--local）：
    uv sync --extra hearing --extra hearing-sherpa
    模型文件：stt/model/model.int8.onnx + stt/model/tokens.txt
  URL 下载：pip install yt-dlp
  长音频切分：winget install Gyan.FFmpeg
"""

from __future__ import annotations

import math
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

# ── 路径注入：让脚本可从任意工作目录运行 ──────────────────────────────────────
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_LIB = _ROOT / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

# 共用模块（与本脚本同级 scripts/lib/）
from scripts.lib import transcript_common as tc

# ── 常量 ──────────────────────────────────────────────────────────────────────
CHUNK_MINUTES: int = tc.CHUNK_MINUTES
CLOUD_CHUNK_MINUTES: int = tc.CLOUD_CHUNK_MINUTES
BATCH_WORKERS: int = tc.BATCH_WORKERS

STT_CLOUD_MODEL: str = os.getenv("STT_MODEL", "FunAudioLLM/SenseVoiceSmall")


# ── 云端 STT 配置 ─────────────────────────────────────────────────────────────

def _get_cloud_stt_config(override_model: str | None = None) -> tuple[str, str, str] | None:
    """
    获取云端 STT 配置：(model, base_url, api_key)。
    base_url 优先级：STT_BASE_URL → BASE_URL。
    api_key 优先级：STT_API_KEY → API_KEY。
    model 优先级：override_model 参数 → STT_MODEL 环境变量 → STT_CLOUD_MODEL 常量。
    返回 None 表示配置不足。
    """
    try:
        from dotenv import load_dotenv
        load_dotenv(override=False)
    except ImportError:
        pass

    base_url = (
        os.getenv("STT_BASE_URL", "").strip()
        or os.getenv("BASE_URL", "").strip()
    )
    api_key = (
        os.getenv("STT_API_KEY", "").strip()
        or os.getenv("API_KEY", "").strip()
    )
    if not base_url or not api_key:
        return None
    model = override_model or os.getenv("STT_MODEL", "").strip() or STT_CLOUD_MODEL
    return model, base_url, api_key


def _transcribe_single_cloud(
    file_path: str,
    base_url: str,
    api_key: str,
    model: str,
    language: str | None = None,
) -> str:
    """
    调用云端 STT API 转写单个音频文件，返回识别文本。

    接口：POST {base_url}/audio/transcriptions
    失败时抛出 RuntimeError，携带具体原因。
    """
    import mimetypes
    try:
        import requests as _requests
    except ImportError:
        raise RuntimeError("未安装 requests，请执行：uv add requests")

    _AUDIO_MIME_MAP: dict[str, str] = {
        ".mp3":  "audio/mpeg",
        ".wav":  "audio/wav",
        ".flac": "audio/flac",
        ".m4a":  "audio/mp4",
        ".ogg":  "audio/ogg",
        ".webm": "audio/webm",
        ".aac":  "audio/aac",
        ".opus": "audio/opus",
        ".mp4":  "video/mp4",
    }

    url = f"{base_url.rstrip('/')}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {api_key}"}

    form_data: dict[str, str] = {"model": model, "response_format": "text"}
    if language:
        form_data["language"] = language

    file_name = os.path.basename(file_path)
    suffix = Path(file_path).suffix.lower()
    mime = _AUDIO_MIME_MAP.get(suffix) or mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    try:
        with open(file_path, "rb") as f:
            resp = _requests.post(
                url,
                headers=headers,
                data=form_data,
                files={"file": (file_name, f, mime)},
                timeout=300,
            )
    except Exception as e:
        raise RuntimeError(f"网络请求异常：{e}") from e

    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}：{resp.text[:300]}")

    ct = resp.headers.get("Content-Type", "")
    if "application/json" in ct:
        text = str(resp.json().get("text", "")).strip()
    else:
        text = resp.text.strip()

    # 空文本不是错误，静音片段正常返回空字符串
    return text


_STT_MAX_RETRIES: int = 3
_STT_RETRY_DELAY: float = 2.0


def _transcribe_with_retry(
    file_path: str,
    base_url: str,
    api_key: str,
    model: str,
    language: str | None = None,
    label: str = "",
) -> str:
    """带重试机制的云端 STT 调用（最多 _STT_MAX_RETRIES 次）。"""
    tag = f"[{label}] " if label else ""
    last_error = ""
    for attempt in range(1, _STT_MAX_RETRIES + 1):
        try:
            result = _transcribe_single_cloud(file_path, base_url, api_key, model, language)
            if result == "":
                return ""
            return result
        except Exception as e:
            last_error = str(e)
            if attempt < _STT_MAX_RETRIES:
                print(
                    f"       {tag}[重试 {attempt}/{_STT_MAX_RETRIES}] "
                    f"转写失败（{last_error}），{_STT_RETRY_DELAY:.0f}s 后重试…"
                )
                time.sleep(_STT_RETRY_DELAY)
            else:
                raise RuntimeError(
                    f"{tag}连续 {_STT_MAX_RETRIES} 次转写失败。\n"
                    f"       最后一次错误：{last_error}\n"
                    f"       请检查 BASE_URL / API_KEY 配置或网络连接，也可使用 --local 切换本地模式。"
                )


# ── 云端 STT 主流程（OpenAI 兼容） ────────────────────────────────────────────

def _make_cloud_backend(
    cloud_model: str | None,
    language: str | None,
    cloud_chunk_minutes: int,
) -> tc.TranscribeBackend:
    """构造云端 STT backend 回调（OpenAI 兼容模式，含 VAD 引导切段 + 流水线）。"""

    def _backend(audio: Path, out_path: Path, part_path: Path) -> tuple[str, int]:
        cfg = _get_cloud_stt_config(cloud_model)
        if cfg is None:
            raise RuntimeError(
                "未找到云端 STT 配置（BASE_URL 或 API_KEY 为空）。\n"
                "请在 .env 中配置 BASE_URL 和 API_KEY，或使用 --local 切换为本地模式。"
            )
        model, base_url, api_key = cfg

        print(f"[1/3] 检测音频时长：{audio.name}")
        duration = tc.get_duration(str(audio))
        chunk_seconds = cloud_chunk_minutes * 60
        total_seconds = duration if duration > 0 else 0.0
        if total_seconds > 0:
            print(f"       时长：{total_seconds:.1f}s（{total_seconds / 60:.1f} 分钟）")
        else:
            print("       [警告] ffprobe 探测时长失败，以单段方式处理")

        lang_label = f"语言={language}" if language else "语言=自动"
        sep = "─" * 60
        text_parts: list[str] = []
        t_start = time.perf_counter()

        print(f"[2/3] RMS VAD 分段中（用于精准时间戳）…")
        vad_segments = tc.get_vad_segments(str(audio))

        out_path.parent.mkdir(parents=True, exist_ok=True)

        with open(part_path, "w", encoding="utf-8") as f:
            print(sep)

            if vad_segments:
                mode_label = f"VAD引导/{len(vad_segments)}段"
                print(f"       模式：{mode_label}  模型：{model}  {lang_label}")

                with tempfile.TemporaryDirectory(prefix="hima_hybrid_") as tmp_dir:
                    suffix = Path(str(audio)).suffix.lower()
                    out_ext = suffix if suffix in (".mp3", ".wav", ".flac", ".ogg") else ".mp3"

                    seg_queue: queue.Queue = queue.Queue(maxsize=4)
                    stop_event = threading.Event()

                    def _producer() -> None:
                        for idx, (s_start, s_end) in enumerate(vad_segments):
                            if stop_event.is_set():
                                break
                            s_path = os.path.join(tmp_dir, f"seg_{idx:05d}{out_ext}")
                            ok = tc.extract_segment_ffmpeg(str(audio), s_start, s_end, s_path)
                            try:
                                seg_queue.put(
                                    (idx, s_start, s_path if ok else None),
                                    timeout=30,
                                )
                            except queue.Full:
                                if stop_event.is_set():
                                    break
                        try:
                            seg_queue.put(None, timeout=30)
                        except queue.Full:
                            pass

                    prod_thread = threading.Thread(target=_producer, daemon=True)
                    prod_thread.start()

                    try:
                        while True:
                            item = seg_queue.get()
                            if item is None:
                                break
                            i, seg_start, seg_path = item
                            if seg_path is None:
                                msg = f"{tc.fmt_ts(seg_start)} （第 {i+1} 段提取失败）"
                                print(msg); f.write(msg + "\n"); f.flush()
                                continue

                            result = _transcribe_with_retry(
                                seg_path, base_url, api_key, model, language,
                                label=f"第 {i+1}/{len(vad_segments)} 段",
                            )
                            if not result:
                                continue
                            line = f"{tc.fmt_ts(seg_start)} {result}"
                            print(line)
                            f.write(line + "\n")
                            f.flush()
                            text_parts.append(result)

                    except Exception:
                        stop_event.set()
                        try:
                            while True:
                                seg_queue.get_nowait()
                        except queue.Empty:
                            pass
                        prod_thread.join(timeout=15)
                        raise

                    prod_thread.join()

            else:
                mode_label = f"固定切段/{cloud_chunk_minutes}min"
                print(f"       [降级] RMS VAD 不可用（ffmpeg 缺失），改用{mode_label}  模型：{model}  {lang_label}")

                need_split = total_seconds > chunk_seconds

                if not need_split:
                    result = _transcribe_with_retry(
                        str(audio), base_url, api_key, model, language,
                        label="单段（无需切分）",
                    )
                    if result:
                        line = f"{tc.fmt_ts(0.0)} {result}"
                        print(line); f.write(line + "\n")
                        text_parts.append(result)
                else:
                    num_fixed = math.ceil(total_seconds / chunk_seconds)
                    print(f"       按 {cloud_chunk_minutes} 分钟切分为 {num_fixed} 段 …")

                    with tempfile.TemporaryDirectory(prefix="hima_transcript_") as tmp_dir:
                        chunk_paths = tc.split_ffmpeg(str(audio), chunk_seconds, tmp_dir)
                        if chunk_paths is None:
                            result = _transcribe_with_retry(
                                str(audio), base_url, api_key, model, language,
                                label="整段（ffmpeg 不可用）",
                            )
                            if result:
                                line = f"{tc.fmt_ts(0.0)} {result}"
                                print(line); f.write(line + "\n")
                                text_parts.append(result)
                        else:
                            for i, chunk_path in enumerate(chunk_paths):
                                time_offset = i * chunk_seconds
                                result = _transcribe_with_retry(
                                    chunk_path, base_url, api_key, model, language,
                                    label=f"第 {i+1}/{len(chunk_paths)} 段",
                                )
                                if not result:
                                    continue
                                line = f"{tc.fmt_ts(time_offset)} {result}"
                                print(line); f.write(line + "\n"); f.flush()
                                text_parts.append(result)

            elapsed = time.perf_counter() - t_start
            num_done = len(text_parts)

            if not text_parts:
                no_speech = "（未获得有效转写结果，请检查 API 配置或改用 --local）"
                print(no_speech); f.write(no_speech + "\n")

            full_text, total_chars = tc.write_transcript_footer(
                f,
                text_parts=text_parts,
                num_units=num_done,
                unit_name="段",
                elapsed=elapsed,
                total_seconds=total_seconds,
                extra_lines=[
                    f"STT：云端API/{model}",
                    f"分段：{mode_label}",
                ],
                out_path=out_path,
            )

        part_path.replace(out_path)

        print(sep)
        print(f"\n文字稿已写入：{out_path}")
        print(f"共 {num_done} 段，约 {total_chars} 字，耗时 {elapsed:.1f}s")

        return full_text, total_chars

    return _backend


# ── 本地 SenseVoice 主流程 ────────────────────────────────────────────────────

def _stream_chunk(stt: object, audio_path: str, time_offset: float = 0.0):
    """对单个音频文件流式转写（RMS 能量法断句），每句 yield (absolute_sec, text)。"""
    base_stream = stt.stream_with_vad(
        audio_path,
        min_silence_ms=tc.MIN_SILENCE_MS,
        silence_threshold=tc.SILENCE_THRESHOLD,
        min_speech_ms=tc.MIN_SPEECH_MS,
    )
    for rel_sec, text in base_stream:
        yield time_offset + rel_sec, text


def _make_local_backend() -> tc.TranscribeBackend:
    """构造本地 SenseVoice backend 回调。"""

    def _backend(audio: Path, out_path: Path, part_path: Path) -> tuple[str, int]:
        print("[1/3] 加载 SenseVoice (sherpa-onnx) 模型 …")
        t0 = time.perf_counter()
        try:
            from core.stt_sensevoice import get_sensevoice_stt
        except ImportError:
            from stt_sensevoice import get_sensevoice_stt  # lib/ 目录
        stt = get_sensevoice_stt()
        if not stt.load_model():
            raise RuntimeError(
                "模型加载失败，请确认：\n"
                "  1. 已安装依赖：uv sync --extra hearing --extra hearing-sherpa\n"
                "  2. 模型文件存在：stt/model/model.int8.onnx + stt/model/tokens.txt\n"
                "  3. 或设置环境变量 HEARING_STT_MODEL_PATH 指向模型目录"
            )
        print(f"       模型就绪（{time.perf_counter() - t0:.1f}s）")

        print(f"[2/3] 检测音频时长：{audio.name}")
        duration = tc.get_duration(str(audio))
        chunk_seconds = CHUNK_MINUTES * 60

        if duration > 0:
            total_seconds = duration
            print(f"       时长：{duration:.1f}s（{duration / 60:.1f} 分钟）")
        else:
            try:
                from core.stt_sensevoice import _load_audio
            except ImportError:
                from stt_sensevoice import _load_audio  # lib/ 目录
            _samples, _sr = _load_audio(str(audio))
            total_seconds = len(_samples) / _sr
            print(f"       时长（soundfile 估算）：{total_seconds:.1f}s（{total_seconds / 60:.1f} 分钟）")
            del _samples

        use_split = duration > 0 and total_seconds > chunk_seconds

        print("[3/3] 开始转写（VAD: rms 能量法）…")

        import re as _re
        _SENSE_VOICE_TOKEN_RE = _re.compile(r'(<\|[^|>]*\|>)+')

        def _clean_transcript(text: str) -> str:
            return _SENSE_VOICE_TOKEN_RE.sub("", text).strip()

        sep = "─" * 60
        cleaned_segments: list[tuple[float, str]] = []
        t_start = time.perf_counter()
        num_chunks: int = 1

        out_path.parent.mkdir(parents=True, exist_ok=True)

        with open(part_path, "w", encoding="utf-8") as f:
            print(sep)

            if not use_split:
                for abs_sec, raw_text in _stream_chunk(stt, str(audio), 0.0):
                    text = _clean_transcript(raw_text)
                    if not text:
                        continue
                    cleaned_segments.append((abs_sec, text))
                    line = f"{tc.fmt_ts(abs_sec)} {text}"
                    print(line)
                    f.write(line + "\n")
                    f.flush()
            else:
                num_chunks = math.ceil(total_seconds / chunk_seconds)
                print(
                    f"       音频较长（{total_seconds / 60:.1f} 分钟），"
                    f"按 {CHUNK_MINUTES} 分钟切分为 {num_chunks} 段 …"
                )

                with tempfile.TemporaryDirectory(prefix="hima_transcript_") as tmp_dir:
                    chunk_paths = tc.split_ffmpeg(str(audio), chunk_seconds, tmp_dir)

                    if chunk_paths is None:
                        print("       [警告] ffmpeg 不可用，以整段方式处理 …")
                        for abs_sec, raw_text in _stream_chunk(stt, str(audio), 0.0):
                            text = _clean_transcript(raw_text)
                            if not text:
                                continue
                            cleaned_segments.append((abs_sec, text))
                            line = f"{tc.fmt_ts(abs_sec)} {text}"
                            print(line)
                            f.write(line + "\n")
                            f.flush()
                    else:
                        for i, chunk_path in enumerate(chunk_paths):
                            time_offset = i * chunk_seconds
                            end_offset = min((i + 1) * chunk_seconds, total_seconds)

                            seg_header = (
                                f"\n── 第 {i + 1}/{len(chunk_paths)} 段"
                                f"（{tc.fmt_ts(time_offset)[1:-1]} ~ {tc.fmt_ts(end_offset)[1:-1]}）──"
                            )
                            print(seg_header)
                            f.write(seg_header + "\n")
                            f.flush()

                            seg_has_text = False
                            for abs_sec, raw_text in _stream_chunk(stt, chunk_path, time_offset):
                                text = _clean_transcript(raw_text)
                                if not text:
                                    continue
                                cleaned_segments.append((abs_sec, text))
                                line = f"{tc.fmt_ts(abs_sec)} {text}"
                                print(line)
                                f.write(line + "\n")
                                f.flush()
                                seg_has_text = True

                            if not seg_has_text:
                                msg = "（本段未检测到有效语音）"
                                print(msg)
                                f.write(msg + "\n")
                                f.flush()

            elapsed = time.perf_counter() - t_start
            rtf = elapsed / total_seconds if total_seconds > 0 else 0.0

            if not cleaned_segments:
                no_speech = "（未检测到有效语音，音频可能为静音或 VAD 阈值过高）"
                print(no_speech)
                f.write(no_speech + "\n")

            text_parts = [t for _, t in cleaned_segments]
            full_text, total_chars = tc.write_transcript_footer(
                f,
                text_parts=text_parts,
                num_units=len(cleaned_segments),
                unit_name="句",
                elapsed=elapsed,
                total_seconds=total_seconds,
                extra_lines=[
                    f"实时比(RTF)：{rtf:.3f}x",
                    f"VAD：rms" + (f"  分段：{num_chunks}" if use_split else ""),
                ],
                out_path=out_path,
            )

        part_path.replace(out_path)

        print(sep)
        print(f"\n文字稿已写入：{out_path}")
        print(f"共 {len(cleaned_segments)} 句，约 {total_chars} 字，实时比 RTF={rtf:.3f}x")

        return full_text, len(cleaned_segments)

    return _backend


# ── 对外入口 ──────────────────────────────────────────────────────────────────

def transcribe_to_file(
    audio_path: str,
    transcript_path: str | None = None,
    use_local: bool = False,
    cloud_model: str | None = None,
    language: str | None = None,
    cloud_chunk_minutes: int = CLOUD_CHUNK_MINUTES,
    summarize: bool = True,
) -> Path:
    """
    将音频文件转写为带时间戳的文字稿并写入文件。

    默认使用云端 STT API（OpenAI 兼容 /v1/audio/transcriptions）；传 use_local=True
    改用本地 SenseVoice（句级时间戳）。两种模式均使用 RMS 能量法 VAD 断句。
    转写完成后默认调用 LLM 生成内容总结。

    参数：
      audio_path          音频文件路径
      transcript_path     输出文件路径（可选）
      use_local           True = 本地 SenseVoice；False（默认）= 云端 API
      cloud_model         云端 STT 模型名（可选）
      language            语言代码（如 zh/en，可选）
      cloud_chunk_minutes 云端模式切段粒度（分钟，默认 CLOUD_CHUNK_MINUTES=2）
      summarize           是否生成 AI 总结（默认 True）

    返回：实际写入的文字稿路径（Path 对象）
    """
    backend = (
        _make_local_backend()
        if use_local
        else _make_cloud_backend(cloud_model, language, cloud_chunk_minutes)
    )
    return tc.transcribe_to_file(
        audio_path,
        backend=backend,
        transcript_path=transcript_path,
        summarize=summarize,
        step_label="4/4",
    )


# ── 主函数 ────────────────────────────────────────────────────────────────────

def main() -> int:
    tc.configure_utf8_stdout()

    if len(sys.argv) < 2:
        print(__doc__)
        print("错误：请提供音频文件路径、目录路径或视频 URL。")
        return 1

    first_arg = sys.argv[1]

    try:
        raw_args = sys.argv[2:]

        use_local = "--local" in raw_args
        summarize = "--no-summary" not in raw_args
        cloud_model: str | None = None
        language: str | None = None
        cloud_chunk_minutes: int = CLOUD_CHUNK_MINUTES
        download_dir = str(_ROOT / "workspace" / "downloads")
        workers: int = BATCH_WORKERS

        pos_args: list[str] = []
        for arg in raw_args:
            if arg in ("--local", "--no-summary"):
                continue
            if arg.startswith("--model="):
                cloud_model = arg[len("--model="):].strip() or None
            elif arg.startswith("--language="):
                language = arg[len("--language="):].strip() or None
            elif arg.startswith("--chunk-minutes="):
                try:
                    cloud_chunk_minutes = max(1, int(arg[len("--chunk-minutes="):]))
                except ValueError:
                    print(f"[警告] --chunk-minutes 值无效，使用默认值 {CLOUD_CHUNK_MINUTES}")
            elif arg.startswith("--download-dir="):
                download_dir = arg[len("--download-dir="):]
            elif arg.startswith("--workers="):
                try:
                    workers = max(1, int(arg[len("--workers="):]))
                except ValueError:
                    print(f"[警告] --workers 值无效，使用默认值 {BATCH_WORKERS}")
            else:
                pos_args.append(arg)

        first_path = Path(first_arg)

        if first_path.is_dir():
            mode_label = "本地SenseVoice" if use_local else "云端API"
            print(f"       STT 模式：{mode_label}  并发数：{workers}")

            def _one(audio: Path) -> None:
                transcribe_to_file(
                    str(audio),
                    use_local=use_local,
                    cloud_model=cloud_model,
                    language=language,
                    cloud_chunk_minutes=cloud_chunk_minutes,
                    summarize=summarize,
                )

            tc.batch_transcribe_dir(first_path, _one, workers=workers)
            return 0

        elif tc.is_url(first_arg):
            transcript_path: str | None = pos_args[0] if pos_args else None

            print("[0/3] 检测到 URL，准备用 yt-dlp 提取音频…")
            print(f"       URL：{first_arg}")
            print(f"       下载目录：{download_dir}")
            audio_path = tc.download_url(first_arg, download_dir)

            if transcript_path is None:
                transcript_path = str(Path(audio_path).with_suffix(".txt"))

            mode_label = "本地SenseVoice" if use_local else "云端API"
            print(f"       STT 模式：{mode_label}")
            transcribe_to_file(
                audio_path,
                transcript_path,
                use_local=use_local,
                cloud_model=cloud_model,
                language=language,
                cloud_chunk_minutes=cloud_chunk_minutes,
                summarize=summarize,
            )
            return 0

        else:
            transcript_path = pos_args[0] if pos_args else None
            mode_label = "本地SenseVoice" if use_local else "云端API"
            print(f"       STT 模式：{mode_label}")
            transcribe_to_file(
                first_arg,
                transcript_path,
                use_local=use_local,
                cloud_model=cloud_model,
                language=language,
                cloud_chunk_minutes=cloud_chunk_minutes,
                summarize=summarize,
            )
            return 0

    except FileNotFoundError as e:
        print(f"[错误] {e}")
        return 1
    except RuntimeError as e:
        print(f"[错误] {e}")
        return 1
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
