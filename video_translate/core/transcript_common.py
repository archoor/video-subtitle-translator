"""转录脚本共用模块。

抽取自 scripts/audio_to_transcript.py 的公共能力，供 audio_to_transcript.py、
audio_to_funasr.py 等同类脚本复用。

主要内容：
- 常量配置（音频扩展名、VAD 阈值、批量并发数等）
- URL/路径/文件名工具
- ffmpeg/ffprobe 媒体处理（时长、切段、片段提取）
- RMS 能量法 VAD 断句
- yt-dlp 下载
- LLM AI 总结（中文/非中文双语 prompt）
- 文字稿读写、断点检测
- 批量并发调度
- 统一入口 transcribe_to_file（接受 backend 回调）

设计要点：
- 每个具体 STT 后端（OpenAI 兼容 / 本地 SenseVoice / fun-asr）只需实现一个
  TranscribeBackend 回调，其他流程全部复用本模块。
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

# ── 常量 ──────────────────────────────────────────────────────────────────────

# 项目根目录（lib/ 在 scripts/ 下，再上一级是项目根）
ROOT: Path = Path(__file__).resolve().parent.parent.parent

# 支持的音频/视频扩展名
AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    ".wav", ".mp3", ".flac", ".ogg", ".m4a", ".mp4",
    ".webm", ".aac", ".opus", ".wma",
})

# 切段相关
CHUNK_MINUTES: int = 30          # 本地模式：超过此时长才切分（分钟）
CLOUD_CHUNK_MINUTES: int = 2     # 云端固定切段降级模式粒度（分钟）

# 批量并发默认值
BATCH_WORKERS: int = 4

# RMS 能量法 VAD 参数
MIN_SILENCE_MS: int = 500        # 断句静音阈值（毫秒）；越小断句越密
SILENCE_THRESHOLD: float = 0.01  # RMS 能量阈值；越小越灵敏
MIN_SPEECH_MS: int = 200         # 有效语音段最小时长，过滤噪声毛刺（毫秒）

# AI 总结
SUMMARY_MODEL: str = os.getenv("SUMMARY_MODEL", "")
SUMMARY_MAX_INPUT_CHARS: int = 80_000


# 后端类型签名：(audio_path, out_path, part_path) -> (full_text, segment_count)
# 后端职责：把转写内容（带时间戳）写入 part_path，全部完成后由调用方重命名为 out_path
TranscribeBackend = Callable[[Path, Path, Path], "tuple[str, int]"]


# ── URL / 路径 / 文件名工具 ──────────────────────────────────────────────────

def is_url(s: str) -> bool:
    """判断字符串是否为 HTTP(S) URL。"""
    return s.startswith("http://") or s.startswith("https://")


def url_hash(url: str) -> str:
    """取 URL 的 MD5 前 8 位作为兜底文件名前缀。"""
    return hashlib.md5(url.encode("utf-8")).hexdigest()[:8]


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """将字符串转换为合法文件名（替换非法字符、压缩下划线、截断）。"""
    import re as _re
    cleaned = _re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    cleaned = _re.sub(r'_+', "_", cleaned)
    cleaned = cleaned.strip("_. ")
    cleaned = cleaned[:max_len].rstrip("_. ")
    return cleaned


def fmt_ts(sec: float) -> str:
    """将浮点秒数格式化为 [HH:MM:SS]。"""
    total = int(sec)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"[{h:02d}:{m:02d}:{s:02d}]"


def resolve_output_path(audio_path: Path, transcript_path: str | None) -> Path:
    """决定文字稿输出路径（未指定则与音频同目录，扩展名改为 .txt）。"""
    if transcript_path:
        return Path(transcript_path).expanduser().resolve()
    return audio_path.with_suffix(".txt")


def detect_language(text: str) -> str:
    """粗判文本语言：中文字符占比 ≥ 20% 返回 'zh'，否则返回 'other'。"""
    if not text:
        return "zh"
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    ratio = cjk / max(len(text.replace(" ", "")), 1)
    return "zh" if ratio >= 0.20 else "other"


# ── yt-dlp 下载 ──────────────────────────────────────────────────────────────

_YTDLP_DOWNLOAD_TIMEOUT = 7200
_YTDLP_META_TIMEOUT = 30
_YTDLP_SOCKS5_PROXY = "socks5://127.0.0.1:12080"


class YtdlpNetworkError(Exception):
    """yt-dlp 连接/网络超时。"""


def _is_connection_timeout(text: str) -> bool:
    """判断 yt-dlp 输出是否包含连接超时类网络错误。"""
    lowered = text.lower()
    return (
        "timed out" in lowered
        and ("connect timeout" in lowered or "connection to" in lowered)
    ) or "connection timed out" in lowered


def _ytdlp_cmd(*args: str, proxy: str | None = None) -> list[str]:
    cmd = ["yt-dlp", "--no-update", *args]
    if proxy:
        cmd.extend(["--proxy", proxy])
    return cmd


def _run_ytdlp(
    cmd: list[str],
    timeout: int,
    *,
    switch_proxy_on_timeout: bool,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """
    运行 yt-dlp 并实时透传输出。
    switch_proxy_on_timeout=True 时，一旦检测到连接超时就终止进程并抛出 YtdlpNetworkError。
    on_line：可选回调，每读到一行输出即调用（用于解析下载进度等）。
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    output_parts: list[str] = []

    try:
        for line in proc.stdout:
            output_parts.append(line)
            print(line, end="" if line.endswith("\n") else "\n", flush=True)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception:
                    pass
            if switch_proxy_on_timeout and _is_connection_timeout(line):
                proc.kill()
                proc.wait()
                raise YtdlpNetworkError(line.strip())

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait()
                raise subprocess.TimeoutExpired(cmd, timeout)

        remaining = deadline - time.monotonic()
        returncode = proc.wait(timeout=max(remaining, 0))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise

    if returncode != 0:
        full_output = "".join(output_parts)
        if switch_proxy_on_timeout and _is_connection_timeout(full_output):
            raise YtdlpNetworkError(full_output.strip().splitlines()[-1] if full_output else "")
        raise subprocess.CalledProcessError(returncode, cmd)


def _ytdlp_download_audio(url: str, out_template: str, *, proxy: str | None = None) -> None:
    """调用 yt-dlp 提取 MP3；proxy 为 None 时直连，并在连接超时时可上层切换代理。"""
    cmd = _ytdlp_cmd(
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "--no-playlist",
        "-o", out_template,
        url,
        proxy=proxy,
    )
    _run_ytdlp(cmd, _YTDLP_DOWNLOAD_TIMEOUT, switch_proxy_on_timeout=(proxy is None))


def _fetch_video_meta(url: str) -> tuple[str | None, str | None]:
    """获取视频标题与 ID；直连失败时自动尝试 SOCKS5 代理。"""
    video_title: str | None = None
    video_id: str | None = None

    for attempt, proxy in enumerate((None, _YTDLP_SOCKS5_PROXY)):
        if attempt == 1:
            print(f"       [提示] 获取元信息失败，尝试 SOCKS5 代理 {proxy}…")
        cmd = _ytdlp_cmd(
            "--print", "title", "--print", "id",
            "--no-download", "--no-playlist", url,
            proxy=proxy,
        )
        try:
            meta_result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=_YTDLP_META_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            if proxy:
                break
            continue

        output = (meta_result.stdout or "") + (meta_result.stderr or "")
        if meta_result.returncode == 0:
            lines = [line.strip() for line in meta_result.stdout.splitlines() if line.strip()]
            if len(lines) >= 2:
                video_title = lines[0] or None
                video_id = lines[1] or None
            elif len(lines) == 1:
                video_id = lines[0] or None
            return video_title, video_id

        if proxy or not _is_connection_timeout(output):
            break

    return video_title, video_id


def download_url(url: str, download_dir: str) -> str:
    """
    用 yt-dlp 将 URL 对应的视频直接提取为 MP3 音频，保存到 download_dir。

    文件名优先级：视频标题（清理后）→ 视频 ID → URL MD5 前 8 位。
    若目标 MP3 文件已存在且非空则直接复用，不重复下载。
    返回本地 MP3 文件的绝对路径字符串。
    """
    try:
        subprocess.run(
            ["yt-dlp", "--version"],
            capture_output=True, timeout=10, check=True,
        )
    except FileNotFoundError:
        raise RuntimeError("yt-dlp 未找到，请先安装：\n  pip install yt-dlp")

    dl_dir = Path(download_dir)
    dl_dir.mkdir(parents=True, exist_ok=True)

    video_title: str | None = None
    video_id: str | None = None
    try:
        video_title, video_id = _fetch_video_meta(url)
        if video_title is None and video_id is None:
            print("       [警告] 获取视频元信息失败，将使用 URL hash 作为文件名")
    except Exception as e:
        print(f"       [警告] 获取视频元信息失败（{e}），将使用 URL hash 作为文件名")

    sanitized_title = sanitize_filename(video_title) if video_title else ""
    if sanitized_title:
        file_stem = sanitized_title
        print(f"       视频标题：{video_title}")
    elif video_id:
        file_stem = video_id
        print(f"       [提示] 标题提取失败，使用视频 ID 作为文件名：{video_id}")
    else:
        file_stem = url_hash(url)
        print(f"       [提示] 标题和 ID 均提取失败，使用 URL hash 作为文件名：{file_stem}")

    cache_file = dl_dir / f"{file_stem}.mp3"
    if cache_file.exists() and cache_file.stat().st_size > 0:
        print(f"       [复用缓存] {cache_file}")
        return str(cache_file)

    print(f"       下载目录：{dl_dir}  文件名：{file_stem}.mp3")
    out_template = str(dl_dir / f"{file_stem}.%(ext)s")

    last_error: Exception | None = None
    for attempt, proxy in enumerate((None, _YTDLP_SOCKS5_PROXY)):
        if attempt == 1:
            print(f"       [提示] 直连网络超时，尝试 SOCKS5 代理 {proxy}…")
        try:
            _ytdlp_download_audio(url, out_template, proxy=proxy)
            last_error = None
            break
        except YtdlpNetworkError as e:
            last_error = e
            if proxy:
                raise RuntimeError(
                    f"yt-dlp 下载失败（直连与代理均网络超时）：{url}"
                ) from e
        except subprocess.TimeoutExpired as e:
            last_error = e
            if proxy:
                raise RuntimeError(
                    f"yt-dlp 下载超时（直连与代理均失败，>{_YTDLP_DOWNLOAD_TIMEOUT}s）：{url}"
                ) from e
        except subprocess.CalledProcessError as e:
            last_error = e
            if proxy or not attempt == 0:
                raise RuntimeError(
                    f"yt-dlp 下载失败（exit {e.returncode}）：{url}"
                ) from e

    if last_error is not None:
        raise RuntimeError(f"yt-dlp 下载失败：{url}") from last_error

    if not cache_file.exists() or cache_file.stat().st_size == 0:
        raise RuntimeError(
            f"yt-dlp 完成但未找到 {cache_file}。\n"
            "可能原因：该站点不支持，或需要 cookies（可用 --cookies-from-browser chrome）。"
        )

    print(f"       下载完成：{cache_file}")
    return str(cache_file)


# ── ffmpeg / ffprobe 媒体处理 ────────────────────────────────────────────────

def get_duration(audio_path: str) -> float:
    """用 ffprobe 获取音频/视频文件时长（秒），失败返回 -1.0。"""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                audio_path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        return float(result.stdout.strip())
    except Exception:
        return -1.0


def extract_segment_ffmpeg(
    audio_path: str,
    start_sec: float,
    end_sec: float,
    output_path: str,
) -> bool:
    """
    用 ffmpeg 截取 [start_sec, end_sec] 音频片段到 output_path。
    优先无损流复制，失败时重编码为 mp3；返回是否成功。
    """
    duration = max(end_sec - start_sec, 0.1)
    suffix = Path(output_path).suffix.lower()
    for cmd in (
        ["ffmpeg", "-y", "-i", audio_path,
         "-ss", f"{start_sec:.3f}", "-t", f"{duration:.3f}",
         "-c", "copy", output_path],
        ["ffmpeg", "-y", "-i", audio_path,
         "-ss", f"{start_sec:.3f}", "-t", f"{duration:.3f}",
         "-q:a", "2",
         output_path if suffix in (".mp3", ".wav", ".flac") else output_path + ".mp3"],
    ):
        try:
            subprocess.run(cmd, capture_output=True, timeout=60, check=True)
            target = cmd[-1]
            if os.path.exists(target) and os.path.getsize(target) > 0:
                return True
        except Exception:
            continue
    return False


def split_ffmpeg(
    audio_path: str,
    chunk_seconds: int,
    output_dir: str,
) -> list[str] | None:
    """
    用 ffmpeg 将音频按 chunk_seconds 切割为多个片段。

    返回按顺序排列的片段路径列表；ffmpeg 不可用时返回 None。
    优先流复制（快速无损），失败时重编码为 mp3。
    """
    try:
        subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True, timeout=10, check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None

    suffix = Path(audio_path).suffix.lower()
    out_ext = suffix if suffix in (".mp3", ".wav", ".flac", ".ogg", ".m4a") else ".mp3"

    duration = get_duration(audio_path)
    if duration <= 0:
        return None

    num_chunks = math.ceil(duration / chunk_seconds)
    chunk_paths: list[str] = []
    for i in range(num_chunks):
        start_sec = i * chunk_seconds
        chunk_path = os.path.join(output_dir, f"chunk_{i:04d}{out_ext}")

        success = False
        for cmd in (
            ["ffmpeg", "-y", "-i", audio_path, "-ss", str(start_sec),
             "-t", str(chunk_seconds), "-c", "copy", chunk_path],
            ["ffmpeg", "-y", "-i", audio_path, "-ss", str(start_sec),
             "-t", str(chunk_seconds), "-q:a", "2",
             os.path.join(output_dir, f"chunk_{i:04d}.mp3")],
        ):
            try:
                subprocess.run(cmd, capture_output=True, timeout=300, check=True)
                target = cmd[-1]
                if os.path.exists(target) and os.path.getsize(target) > 0:
                    chunk_paths.append(target)
                    success = True
                    break
            except Exception:
                continue

        if not success:
            print(f"[警告] 第 {i + 1}/{num_chunks} 段切割失败，跳过")

    return chunk_paths if chunk_paths else None


# ── RMS 能量法 VAD 断句 ──────────────────────────────────────────────────────

def get_vad_segments(
    audio_path: str,
    max_group_seconds: float = 60.0,
) -> list[tuple[float, float]] | None:
    """
    用 RMS 能量法对音频分段，返回 [(start_sec, end_sec), ...] 分组列表。

    通过 ffmpeg 解码到 16kHz 单声道 WAV，然后用滑动窗口计算逐帧 RMS，
    将低于 SILENCE_THRESHOLD 的连续区间视为静音并切断。相邻段之间静音 < 1s
    且合并后时长 < max_group_seconds 时自动合并为同一组。
    ffmpeg 不可用时返回 None（调用方降级为固定切段模式）。
    """
    import numpy as _np
    import tempfile as _tmp

    tmp_wav = _tmp.mktemp(suffix="_vad.wav")
    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", audio_path,
             "-ar", "16000", "-ac", "1", "-f", "wav", tmp_wav],
            capture_output=True, timeout=300,
        )
        if result.returncode != 0 or not os.path.exists(tmp_wav):
            print("       [VAD] ffmpeg 解码失败，跳过 VAD")
            return None

        try:
            import soundfile as _sf
            samples, sr = _sf.read(tmp_wav, dtype="float32", always_2d=False)
        except Exception as e:
            print(f"       [VAD] 音频加载失败：{e}")
            return None
    finally:
        if os.path.exists(tmp_wav):
            os.unlink(tmp_wav)

    total_sec = len(samples) / sr
    print(f"       [VAD] 音频加载完成：{total_sec:.1f}s，sr={sr}")

    frame_ms = 30
    frame_len = int(sr * frame_ms / 1000)
    min_speech_frames = max(1, int(MIN_SPEECH_MS / frame_ms))
    min_silence_frames = max(1, int(MIN_SILENCE_MS / frame_ms))

    n_frames = (len(samples) - frame_len) // frame_len
    rms_vals = _np.array([
        _np.sqrt(_np.mean(samples[i * frame_len:(i + 1) * frame_len] ** 2))
        for i in range(n_frames)
    ])

    raw_segs: list[tuple[float, float]] = []
    in_speech, speech_start, sil_count = False, 0, 0
    for i, r in enumerate(rms_vals):
        if r >= SILENCE_THRESHOLD:
            if not in_speech:
                speech_start = i
                in_speech = True
            sil_count = 0
        else:
            if in_speech:
                sil_count += 1
                if sil_count >= min_silence_frames:
                    speech_end = i - sil_count
                    if speech_end - speech_start >= min_speech_frames:
                        raw_segs.append((
                            speech_start * frame_ms / 1000,
                            speech_end * frame_ms / 1000,
                        ))
                    in_speech = False
                    sil_count = 0
    if in_speech:
        speech_end = n_frames - sil_count
        if speech_end - speech_start >= min_speech_frames:
            raw_segs.append((speech_start * frame_ms / 1000, speech_end * frame_ms / 1000))

    if not raw_segs:
        print("       [VAD] 未检测到有效语音段，回退到固定切段模式")
        return None

    print(f"       [VAD] 检测到 {len(raw_segs)} 个原始语音段")

    groups: list[tuple[float, float]] = []
    g_start, g_end = raw_segs[0]
    for s, e in raw_segs[1:]:
        if (s - g_end) <= 1.0 and (e - g_start) <= max_group_seconds:
            g_end = e
        else:
            groups.append((g_start, g_end))
            g_start, g_end = s, e
    groups.append((g_start, g_end))

    print(f"       [VAD] 合并后共 {len(groups)} 组")
    return groups


# ── AI 总结 ──────────────────────────────────────────────────────────────────

def get_llm_config() -> tuple[str, str, str] | None:
    """
    获取 LLM 总结配置：(model, base_url, api_key)。
    base_url 优先级：SUMMARY_BASE_URL → BASE_URL。
    api_key 优先级：SUMMARY_API_KEY → API_KEY。
    model 优先级：SUMMARY_MODEL → FAST_MODEL → MAIN_MODEL。
    返回 None 表示配置不足，跳过总结。
    """
    try:
        from dotenv import load_dotenv
        load_dotenv(override=False)
    except ImportError:
        pass

    base_url = (
        os.getenv("SUMMARY_BASE_URL", "").strip()
        or os.getenv("BASE_URL", "").strip()
    )
    api_key = (
        os.getenv("SUMMARY_API_KEY", "").strip()
        or os.getenv("API_KEY", "").strip()
    )
    if not base_url or not api_key:
        return None

    for env_key in ("SUMMARY_MODEL", "FAST_MODEL", "MAIN_MODEL"):
        model = os.getenv(env_key, "").strip()
        if model:
            return model, base_url, api_key
    return None


_PODCAST_PROMPT_ZH = """\
# 角色
你是一位资深科技内容编辑，擅长从访谈、播客、圆桌对话的口语化文字稿中，
提炼出对从业者真正有价值的信息。你既有产品/工程背景，也熟悉行业脉络，
能区分"金句洞察"和"客套寒暄"。

# 任务
请对下方 <transcript> 标签中的文字稿（可能含 ASR 错别字、口语助词、说话人混杂）
生成结构化总结，按以下格式输出。

## 0. 元信息
- 主题（一句话）：
- 嘉宾/受访者（能识别则写姓名+身份，否则写"嘉宾A/B"）：
- 主持人（如有）：
- 内容类型：访谈 / 圆桌 / 单口分享 / 其他
- 文稿质量：是否有明显 ASR 错误、信息缺失、上下文断裂

## 1. TL;DR（≤150字）
用 3–5 句话概括：这段对话最值得知道的是什么、回答了什么核心问题。

## 2. 核心观点（按重要性排序，5–10 条）
每条格式（**要点整行必须用 Markdown 加粗**，即 `- **...**`）：
- **【观点】一句话陈述（≤30字，态度鲜明）**
  - 论据/案例：嘉宾给出的事实、数据、案例或经历
  - 适用前提：这个观点在什么情况下成立/不成立

## 3. 关键事实与数据
列出对话中出现的硬信息：数字、时间线、产品名、公司名、论文、技术名词。
格式：`事实/数据 —— 出处（嘉宾原话或语境）`
对存疑数据标注 ⚠（如年份模糊、ASR 可能听错）

## 4. 技术 / 产品 / 行业洞察
按「技术趋势 / 产品方法论 / 商业与市场 / 团队与组织 / 个人成长」分组，
只保留有信息增量的内容，用 bullet 列出，不要写成长段落。

## 5. 金句摘录（3–8 条）
摘录最有传播力或最反直觉的原话，尽量保留原味。
格式：> "原句" —— 嘉宾名（可附一句话上下文）

## 6. 待深挖问题 / 阅读延展
- 嘉宾提到但没展开的概念、人物、论文、产品
- 基于本次内容，值得进一步研究的 3 个开放问题

## 7. 一句话评价
站在编辑视角，给这期内容定性（信息密度、立场倾向、推荐人群）。

# 写作风格
- 中文输出，专业但不端着，避免"赋能/抓手/闭环"等空话
- 优先保留具体名词、数字、案例；剔除寒暄、广告、跑题闲聊
- 不要复述全文，做"信息蒸馏"而不是"逐段翻译"
- 不要编造文稿中没出现的信息；不确定的标注 ⚠

<transcript>
{transcript}
</transcript>"""


_PODCAST_PROMPT_EN = """\
# Role
You are a senior tech content editor skilled at extracting valuable insights
from interview and podcast transcripts (may contain ASR errors or incomplete sentences).

# Task
Generate a structured summary of the transcript in <transcript> tags below.

## 0. Meta
- Topic (one sentence):
- Guests/Interviewees (name + title if identifiable, else "Guest A/B"):
- Host (if any):
- Content type: Interview / Panel / Solo talk / Other
- Transcript quality: obvious ASR errors, missing info, context breaks

## 1. TL;DR (≤100 words)
3–5 sentences: what is most worth knowing, what core question does it answer.

## 2. Key Points (ranked by importance, 5–10 items)
Each item (the point line MUST use Markdown **bold**, i.e. `- **...**`):
- **[Point] One clear statement (≤20 words, take a clear stance)**
  - Evidence/Example: facts, data, cases, or experiences cited
  - Premise: when this point holds / doesn't hold

## 3. Key Facts & Data
Hard information: numbers, timelines, product names, companies, papers, tech terms.
Format: `fact/data —— source (speaker's words or context)`
Mark uncertain data with ⚠

## 4. Tech / Product / Industry Insights
Group by: Technology Trends / Product Methodology / Business & Market / Team & Org / Personal Growth
Bullet points only, no long paragraphs.

## 5. Memorable Quotes (3–8)
Most shareable or counterintuitive original quotes.
Format: > "quote" —— Speaker (brief context)

## 6. Topics for Further Research
- Concepts, people, papers, products mentioned but not elaborated
- 3 open questions worth exploring based on this content

## 7. One-Line Review
As an editor: information density, bias/stance, recommended audience.

---

## 中文完整翻译（Full Chinese Translation）
Translate ALL sections above (0–7) completely into Chinese, preserving the same
structure, headings, and bullet formatting. Do not summarize or omit any content.
Section 2 key point lines must remain **bold** in Chinese (e.g. `- **【观点】...**`).

# Style
- Preserve specific nouns, numbers, and examples; remove pleasantries and off-topic chat
- Do not fabricate information; mark uncertain items with ⚠

<transcript>
{transcript}
</transcript>"""


def _is_fully_bold(text: str) -> bool:
    text = text.strip()
    return text.startswith("**") and text.endswith("**") and text.count("**") == 2


def _bolden_line_content(content: str) -> str:
    """将要点行合并局部加粗并整行包裹为 **...**。"""
    content = content.strip()
    if _is_fully_bold(content):
        return content
    plain = re.sub(r"\*\*([^*]+)\*\*", r"\1", content).strip()
    return f"**{plain}**"


def _bolden_summary_key_points(text: str) -> str:
    """后处理：确保「核心观点 / Key Points」章节的一级要点行加粗。"""
    lines = text.splitlines()
    result: list[str] = []
    in_key_points = False

    for line in lines:
        stripped = line.lstrip()
        if re.match(r"^#{2,4}\s*2\.\s*(核心观点|Key Points)", stripped, re.I):
            in_key_points = True
            result.append(line)
            continue
        if in_key_points and re.match(r"^#{2,4}\s", stripped):
            in_key_points = False

        if in_key_points and stripped.startswith("- ") and not line[: len(line) - len(stripped)]:
            indent = line[: len(line) - len(stripped)]
            content = stripped[2:]
            result.append(f"{indent}- {_bolden_line_content(content)}")
            continue

        result.append(line)

    return "\n".join(result)


def generate_ai_summary(full_text: str, transcript_path: Path) -> Path | None:
    """
    调用 LLM 对完整文字稿生成总结，保存到 <transcript_path>.summary.md。

    - 中文内容：生成中文总结
    - 非中文内容：生成原文总结 + 中文翻译版总结
    - 超过 SUMMARY_MAX_INPUT_CHARS 的文本自动截断并提示
    返回总结文件路径；LLM 不可用或生成失败时返回 None。
    """
    if not full_text.strip():
        print("       [总结] 文字稿为空，跳过总结。")
        return None

    cfg = get_llm_config()
    if cfg is None:
        print(
            "       [总结] 未检测到 BASE_URL / API_KEY 配置，跳过 AI 总结。\n"
            "              如需生成总结，请在 .env 中配置 BASE_URL、API_KEY 及 FAST_MODEL。"
        )
        return None

    model, base_url, api_key = cfg
    lang = detect_language(full_text)

    truncated = False
    input_text = full_text
    if len(full_text) > SUMMARY_MAX_INPUT_CHARS:
        input_text = full_text[:SUMMARY_MAX_INPUT_CHARS]
        truncated = True
        print(
            f"       [总结] 文字稿超过 {SUMMARY_MAX_INPUT_CHARS} 字，"
            f"已截断前 {SUMMARY_MAX_INPUT_CHARS} 字送入模型。"
        )

    prompt = (_PODCAST_PROMPT_ZH if lang == "zh" else _PODCAST_PROMPT_EN).format(
        transcript=input_text
    )

    print(f"       [总结] 调用模型 {model} 生成总结 …")
    t0 = time.perf_counter()

    try:
        from openai import OpenAI
        client = OpenAI(base_url=base_url, api_key=api_key)
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=4096,
            temperature=0.3,
        )
        summary_text = resp.choices[0].message.content.strip()
        summary_text = _bolden_summary_key_points(summary_text)
    except ImportError:
        print("       [总结] 未安装 openai 库，跳过总结。请执行：uv add openai")
        return None
    except Exception as e:
        print(f"       [总结] LLM 调用失败：{e}")
        return None

    elapsed = time.perf_counter() - t0
    stem = transcript_path.stem
    created = time.strftime("%Y-%m-%d")
    sep = "─" * 60
    lines = [
        f"---",
        f"type: transcript-summary",
        f"source: \"[[{stem}.txt]]\"",
        f"tags:",
        f"  - 转录/总结",
        f"created: {created}",
        f"---",
        f"",
        f"# 内容总结",
        f"",
        f"> 来源文字稿：[[{stem}.txt]]",
        f"> 总结模型：{model}",
        f"> 总结耗时：{elapsed:.1f}s",
        *(["> ⚠️ 文字稿超长，仅对前部分内容总结"] if truncated else []),
        f"",
        sep,
        f"",
        summary_text,
        f"",
    ]
    summary_content = "\n".join(lines)

    summary_path = transcript_path.with_suffix(".summary.md")
    summary_path.write_text(summary_content, encoding="utf-8")

    print(f"       总结已写入：{summary_path}（{elapsed:.1f}s）")
    return summary_path


# ── 文字稿读写工具 ───────────────────────────────────────────────────────────

def extract_full_text_from_transcript(content: str) -> str:
    """
    从已有文字稿中提取纯文本（"完整转写"区段）。

    文字稿格式：
      [HH:MM:SS] 逐段文字…
      ────────（分隔线）
      完整转写（共 N 段，约 N 字）
      ────────（分隔线）
      <纯文本>
      转写耗时: …（元数据行）

    成功解析时返回纯文本；未找到标记时返回原始全部内容。
    """
    sep = "─" * 60
    marker = "完整转写"
    idx = content.find(marker)
    if idx == -1:
        return content
    after_marker = content[idx:]
    sep_idx = after_marker.find(sep)
    if sep_idx == -1:
        return content
    raw = after_marker[sep_idx + len(sep):].strip()

    lines = raw.splitlines()
    text_lines: list[str] = []
    for line in lines:
        if line.startswith("转写耗时"):
            break
        text_lines.append(line)

    extracted = "\n".join(text_lines).strip()
    return extracted if extracted else content


def write_transcript_footer(
    f,
    *,
    text_parts: list[str],
    num_units: int,
    unit_name: str,
    elapsed: float,
    total_seconds: float,
    extra_lines: list[str],
    out_path: Path,
) -> tuple[str, int]:
    """
    写入文字稿末尾的汇总区（分隔线 + 完整转写 + 耗时 + Obsidian wikilink）。

    返回 (full_text, total_chars)，方便上层做后续处理。
    """
    sep = "─" * 60
    join_char = "" if unit_name == "句" else " "
    full_text = join_char.join(text_parts)

    summary_lines = [
        "",
        sep,
        f"完整转写（共 {num_units} {unit_name}，约 {len(full_text)} 字）",
        sep,
        full_text,
        "",
        (
            f"转写耗时：{elapsed:.1f}s  "
            f"音频时长：{total_seconds:.1f}s  "
            + "  ".join(extra_lines)
        ),
        f"",
        f"关联总结：[[{out_path.stem}.summary]]",
    ]
    f.write("\n".join(summary_lines) + "\n")
    return full_text, len(full_text)


# ── 批量处理 ─────────────────────────────────────────────────────────────────

def find_unprocessed_audio_files(directory: Path) -> tuple[list[Path], list[Path]]:
    """
    扫描目录（非递归），返回 (待处理列表, 已跳过列表)。

    判断规则：
    - 无 .txt（或为空）→ 待处理
    - 有 .txt 但无 .summary.md（或为空）→ 待处理（断点续总结）
    - 有 .txt 且有非空 .summary.md → 跳过
    """
    all_audio = sorted(
        p for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS
    )
    pending: list[Path] = []
    skipped: list[Path] = []
    for p in all_audio:
        txt = p.with_suffix(".txt")
        summary = p.with_suffix(".summary.md")
        fully_done = (
            txt.exists() and txt.stat().st_size > 0
            and summary.exists() and summary.stat().st_size > 0
        )
        if fully_done:
            skipped.append(p)
        else:
            pending.append(p)
    return pending, skipped


def batch_transcribe_dir(
    directory: Path,
    transcribe_one: Callable[[Path], None],
    workers: int = BATCH_WORKERS,
) -> int:
    """
    并发处理目录下所有未处理的音频文件。

    transcribe_one：单文件转录回调（由调用方注入，应内部处理所有参数）。
    已完成的文件自动跳过。返回成功处理的文件数。
    """
    pending, skipped = find_unprocessed_audio_files(directory)

    sep = "═" * 60
    print(sep)
    print(f"[批量] 目录：{directory}")

    if skipped:
        print(f"[批量] 已处理（跳过）：{len(skipped)} 个")
        for p in skipped:
            print(f"       ✓ {p.name}")

    if not pending:
        print("[批量] 没有待处理的音频文件，退出。")
        print(sep)
        return 0

    effective_workers = min(workers, len(pending))
    print(f"[批量] 待处理：{len(pending)} 个  并发数：{effective_workers}")
    for p in pending:
        print(f"       • {p.name}")
    print(sep)

    results: dict[str, bool] = {}
    print_lock = threading.Lock()

    def _worker(audio: Path) -> tuple[str, bool]:
        label = f"[{audio.name}]"
        try:
            with print_lock:
                print(f"\n{label} ▶ 开始")
            transcribe_one(audio)
            with print_lock:
                print(f"\n{label} ✓ 完成")
            return audio.name, True
        except Exception as e:
            with print_lock:
                print(f"\n{label} ✗ 失败：{e}")
            return audio.name, False

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        futures = {pool.submit(_worker, p): p for p in pending}
        for future in as_completed(futures):
            name, ok = future.result()
            results[name] = ok

    success_count = sum(1 for ok in results.values() if ok)
    failed_names = [name for name, ok in results.items() if not ok]

    print(f"\n{sep}")
    print(f"[批量] 完成 {success_count}/{len(pending)}  失败：{len(failed_names)}")
    if failed_names:
        for name in failed_names:
            print(f"       ✗ {name}")
    print(sep)
    return success_count


# ── 统一入口 ─────────────────────────────────────────────────────────────────

def transcribe_to_file(
    audio_path: str,
    backend: TranscribeBackend,
    transcript_path: str | None = None,
    summarize: bool = True,
    step_label: str = "4/4",
) -> Path:
    """
    将音频文件转写为带时间戳的文字稿并写入文件（统一入口）。

    流程：
      1. 解析输出路径
      2. 断点检查：.part 存在则删除重做；正式文件存在则跳过转录直接生成总结
      3. 调用 backend 完成转录（backend 负责写 part 文件 + 重命名）
      4. 可选 AI 总结

    backend 签名：(audio, out_path, part_path) -> (full_text, segment_count)

    参数：
      audio_path       音频文件路径
      backend          STT 后端回调（必须）
      transcript_path  输出路径（可选）
      summarize        是否生成总结（默认 True）
      step_label       传给 _generate_ai_summary 时显示的步骤号

    返回：写入的文字稿路径
    """
    audio = Path(audio_path).expanduser().resolve()
    if not audio.exists():
        raise FileNotFoundError(f"音频文件不存在：{audio}")

    out_path = resolve_output_path(audio, transcript_path)
    part_path = Path(str(out_path) + ".part")

    if part_path.exists():
        print(f"[断点] 发现未完成的转写文件：{part_path.name}，删除后重新转写…")
        part_path.unlink()

    if out_path.exists() and out_path.stat().st_size > 0:
        print(f"[断点] 发现已有文字稿：{out_path.name}")
        print("       跳过转录步骤，直接生成 AI 总结…")
        raw_content = out_path.read_text(encoding="utf-8")
        full_text = extract_full_text_from_transcript(raw_content)
        if summarize and full_text.strip():
            print(f"\n[1/1] 生成 AI 总结 …")
            generate_ai_summary(full_text, out_path)
        else:
            print("       文字稿为空或已指定 --no-summary，跳过总结。")
        return out_path

    full_text, _ = backend(audio, out_path, part_path)

    if summarize and full_text.strip():
        print(f"\n[{step_label}] 生成 AI 总结 …")
        generate_ai_summary(full_text, out_path)

    return out_path


# ── 终端 UTF-8 重配置（Windows 控制台必需）────────────────────────────────────

def configure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，云端返回含 emoji 等字符时 print 会崩溃。"""
    import sys
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
