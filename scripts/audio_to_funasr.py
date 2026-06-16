"""
音频转文字稿脚本（fun-asr 后端版）：基于阿里云百炼 DashScope fun-asr 模型。
将音频/视频文件转为带时间戳的文字稿并写入文件。

与 audio_to_transcript.py 的差异：
- 后端：DashScope fun-asr 异步文件转写接口（vs OpenAI 兼容同步接口）
- 时间戳：fun-asr API 自带 begin_time / end_time（vs RMS VAD 自切段）
- 分段：默认按 medium 粒度合并相邻短句（gap≤1.5s, 段≤30s, ≤80字, 同说话人）
- 流程：本地音频 → 阿里云 OSS 公网签名 URL → 提交异步任务 → 轮询 → 拉取结果 → 合并断句
- 配置：从 .env 读 DASHSCOPE_API_KEY / OSS_* 一组配置（兼容 stt_test 项目）

用法：
  # 本地音频文件（默认 medium 合并粒度）
  uv run python scripts/audio_to_funasr.py <音频路径> [文字稿路径]

  # 指定其他合并粒度
  uv run python scripts/audio_to_funasr.py <音频> --ts-grouping=long      # 演讲/课程
  uv run python scripts/audio_to_funasr.py <音频> --ts-grouping=sentence  # 不合并，逐句

  # 自定义阈值
  uv run python scripts/audio_to_funasr.py <音频> --merge-gap=1.2 --merge-duration=25 --merge-chars=60

  # 视频 URL（先用 yt-dlp 下载，再走 fun-asr）
  uv run python scripts/audio_to_funasr.py <URL> [--download-dir=<路径>]

  # 目录批量模式
  uv run python scripts/audio_to_funasr.py <目录路径> [--workers=4]

参数：
  audio_path        音频/视频文件路径、视频网站 URL，或目录路径
  transcript_path   文字稿输出路径（可选；默认与音频同目录改 .txt）
  --language=<code> 语言提示，如 zh / en / mtl（默认 zh+en 双语提示）
  --env-file=<path> 指定 .env 文件路径
                    （默认顺序：本项目 .env → C:\\Users\\ALD\\Documents\\dev\\my_project\\stt_test\\.env）
  --poll-timeout=N  轮询任务超时秒数（默认 1800s，30 分钟）
  --no-summary      跳过 AI 总结（默认：转写完成后自动生成总结）
  --no-diarization  关闭说话人分离（默认开启 2 人分离）
  --download-dir=   视频下载目录（仅 URL 模式，默认 workspace/downloads/）
  --workers=N       目录批量模式并发数（默认 4）

句子合并参数：
  --ts-grouping=<mode>  分段粒度（默认 medium）
                        - sentence：不合并，逐句输出（适合字幕）
                        - short：  gap≤1.0s, 段≤15s, ≤40字（快节奏对话）
                        - medium： gap≤1.5s, 段≤30s, ≤80字（一般播客）← 默认
                        - long：   gap≤2.0s, 段≤60s, ≤150字（演讲/课程）
                        - custom： 配合下方三个阈值参数使用
  --merge-gap=N         custom 模式：段间停顿阈值（秒）
  --merge-duration=N    custom 模式：单段总时长上限（秒）
  --merge-chars=N       custom 模式：单段字符数上限
  注：开启 diarization 时，说话人切换会强制断段（不可关闭）

.env 必需字段：
  DASHSCOPE_API_KEY=sk-xxx
  DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/api/v1  # 可选，默认即此
  OSS_BUCKET=<bucket>
  OSS_ENDPOINT=<oss-cn-xxx.aliyuncs.com>
  OSS_ACCESS_KEY_ID=<key>
  OSS_ACCESS_KEY_SECRET=<secret>
  OSS_PREFIX=stt-test/                      # 可选，对象 key 前缀
  OSS_URL_EXPIRES=86400                     # 可选，签名 URL 有效期秒（默认 24h）

可选 AI 总结配置（沿用 audio_to_transcript.py 同名变量）：
  BASE_URL / API_KEY / FAST_MODEL（任一项缺失时自动跳过总结）

依赖：
  uv add httpx oss2
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# ── 路径注入 ──────────────────────────────────────────────────────────────────
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.lib import transcript_common as tc

# ── 常量 ──────────────────────────────────────────────────────────────────────
BATCH_WORKERS: int = tc.BATCH_WORKERS

# fun-asr API 路径
SUBMIT_PATH: str = "/services/audio/asr/transcription"
QUERY_PATH_FMT: str = "/tasks/{task_id}"

# 默认轮询参数
DEFAULT_POLL_INTERVAL_S: float = 3.0
DEFAULT_POLL_TIMEOUT_S: int = 1800  # 30 分钟

# 默认 fun-asr 调用参数
DEFAULT_LANGUAGE_HINTS: list[str] = ["zh", "en"]
DEFAULT_SPEAKER_COUNT: int = 2

# .env 兜底路径（stt_test 项目）
_STT_TEST_ENV_PATH = Path(r"C:\Users\ALD\Documents\dev\my_project\stt_test\.env")


# ── 句子合并预设 ──────────────────────────────────────────────────────────────

@dataclass
class GroupingThresholds:
    """合并阈值：满足所有条件 + 同一说话人才合并。"""
    max_gap_sec: float       # 段间停顿上限（秒）
    max_duration_sec: float  # 单段总时长上限（秒）
    max_chars: int           # 单段字符数上限


# 4 档预设；'sentence' 由调用方特殊处理（直接跳过合并）
GROUPING_PRESETS: dict[str, GroupingThresholds] = {
    "short":  GroupingThresholds(max_gap_sec=1.0, max_duration_sec=15.0, max_chars=40),
    "medium": GroupingThresholds(max_gap_sec=1.5, max_duration_sec=30.0, max_chars=80),
    "long":   GroupingThresholds(max_gap_sec=2.0, max_duration_sec=60.0, max_chars=150),
}
DEFAULT_GROUPING: str = "medium"


@dataclass
class Sentence:
    """fun-asr 返回的句子结构（解析后）。"""
    begin_sec: float                  # 起始时间（秒）
    end_sec: float                    # 结束时间（秒，缺失时与 begin_sec 相同）
    text: str
    speaker_id: int | None = None


@dataclass
class Segment:
    """合并后的段（一行文字稿）。"""
    begin_sec: float
    end_sec: float
    texts: list[str] = field(default_factory=list)
    speaker_id: int | None = None

    @property
    def total_chars(self) -> int:
        return sum(len(t) for t in self.texts)

    @property
    def joined_text(self) -> str:
        return "".join(self.texts)


# ── .env 加载 ─────────────────────────────────────────────────────────────────

def _load_env(env_file: str | None) -> None:
    """
    按优先级加载 .env：
      1. 显式 --env-file 参数
      2. 本项目根 .env
      3. stt_test 项目 .env 兜底
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        print("[警告] 未安装 python-dotenv，跳过 .env 加载。请执行：uv add python-dotenv")
        return

    candidates: list[Path] = []
    if env_file:
        candidates.append(Path(env_file).expanduser().resolve())
    candidates.append((_ROOT / ".env").resolve())
    candidates.append(_STT_TEST_ENV_PATH.resolve())

    seen: set[str] = set()
    loaded_any = False
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if p.exists():
            load_dotenv(p, override=False)
            print(f"       [.env] 加载：{p}")
            loaded_any = True

    if not loaded_any:
        print("       [.env] 未找到任何 .env 文件，将依赖系统环境变量")


# ── DashScope 配置 ────────────────────────────────────────────────────────────

class DashScopeConfig:
    """fun-asr API 调用所需的最小配置。"""

    def __init__(self, api_key: str, base_url: str):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    @classmethod
    def from_env(cls) -> "DashScopeConfig":
        api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError(
                "DASHSCOPE_API_KEY 未设置。\n"
                "请在 .env 中配置：DASHSCOPE_API_KEY=sk-xxx\n"
                "（或使用 --env-file=<path> 指定其他 .env 文件）"
            )
        base_url = os.getenv(
            "DASHSCOPE_BASE_URL",
            "https://dashscope.aliyuncs.com/api/v1",
        ).strip()
        return cls(api_key=api_key, base_url=base_url)


# ── OSS 上传 ──────────────────────────────────────────────────────────────────

class OSSConfig:
    """OSS 上传所需配置。"""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        access_key_secret: str,
        prefix: str,
        url_expires: int,
    ):
        self.endpoint = endpoint
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.access_key_secret = access_key_secret
        self.prefix = prefix
        self.url_expires = url_expires

    @classmethod
    def from_env(cls) -> "OSSConfig":
        endpoint = os.getenv("OSS_ENDPOINT", "").strip()
        bucket = os.getenv("OSS_BUCKET", "").strip()
        ak = os.getenv("OSS_ACCESS_KEY_ID", "").strip()
        sk = os.getenv("OSS_ACCESS_KEY_SECRET", "").strip()
        missing = [k for k, v in (
            ("OSS_ENDPOINT", endpoint),
            ("OSS_BUCKET", bucket),
            ("OSS_ACCESS_KEY_ID", ak),
            ("OSS_ACCESS_KEY_SECRET", sk),
        ) if not v]
        if missing:
            raise RuntimeError(
                "OSS 配置不完整，fun-asr 必须把本地音频上传到公网。\n"
                f"缺失字段：{', '.join(missing)}\n"
                "请在 .env 中补全（或使用 --env-file 指向已配置好的 .env，"
                "例如 stt_test 项目自带的 .env）"
            )

        prefix = os.getenv("OSS_PREFIX", "audio-transcript/").strip()
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        expires = int(os.getenv("OSS_URL_EXPIRES", "86400") or 86400)

        return cls(
            endpoint=endpoint,
            bucket=bucket,
            access_key_id=ak,
            access_key_secret=sk,
            prefix=prefix,
            url_expires=expires,
        )


def _sha1_of_file(path: Path, chunk: int = 1 << 20) -> str:
    """计算文件 sha1，用于 OSS 对象去重命名。"""
    h = hashlib.sha1()
    with path.open("rb") as f:
        while True:
            data = f.read(chunk)
            if not data:
                break
            h.update(data)
    return h.hexdigest()


def _upload_to_oss(local_path: Path, cfg: OSSConfig) -> str:
    """
    将本地音频上传到 OSS，返回带签名的临时 URL。

    - 对象 key = {prefix}{sha1前16位}_{原文件名}
    - 若对象已存在则跳过上传
    - 签名 URL 默认 24h 有效（OSSConfig.url_expires）
    """
    try:
        import oss2
    except ImportError as e:
        raise RuntimeError(
            "缺少 oss2 依赖，fun-asr 需要先把本地音频上传到 OSS。\n"
            "请执行：uv add oss2"
        ) from e

    if not local_path.exists():
        raise RuntimeError(f"待上传文件不存在：{local_path}")
    if local_path.stat().st_size <= 0:
        raise RuntimeError(f"待上传文件为空：{local_path}")

    digest = _sha1_of_file(local_path)[:16]
    object_key = f"{cfg.prefix}{digest}_{local_path.name}"

    auth = oss2.Auth(cfg.access_key_id, cfg.access_key_secret)
    bucket = oss2.Bucket(auth, cfg.endpoint, cfg.bucket)

    try:
        exists = bucket.object_exists(object_key)
    except Exception as e:
        raise RuntimeError(f"OSS 探测对象失败：{type(e).__name__}: {e}") from e

    if exists:
        print(f"       [OSS] 复用已存在对象：{object_key}")
    else:
        size_mb = local_path.stat().st_size / (1024 * 1024)
        print(f"       [OSS] 上传中：{object_key}（{size_mb:.1f} MB）…")
        t0 = time.perf_counter()
        try:
            bucket.put_object_from_file(object_key, str(local_path))
        except Exception as e:
            raise RuntimeError(f"OSS 上传失败：{type(e).__name__}: {e}") from e
        print(f"       [OSS] 上传完成（{time.perf_counter() - t0:.1f}s）")

    try:
        signed_url = bucket.sign_url("GET", object_key, cfg.url_expires, slash_safe=True)
    except Exception as e:
        raise RuntimeError(f"OSS 签名 URL 失败：{type(e).__name__}: {e}") from e
    return signed_url


# ── fun-asr 异步任务 ──────────────────────────────────────────────────────────

def _funasr_submit(
    cfg: DashScopeConfig,
    file_url: str,
    *,
    model: str,
    language_hints: list[str],
    diarization: bool,
    speaker_count: int,
) -> str:
    """提交异步转写任务，返回 task_id。"""
    try:
        import httpx
    except ImportError as e:
        raise RuntimeError("缺少 httpx 依赖，请执行：uv add httpx") from e

    body = {
        "model": model,
        "input": {"file_urls": [file_url]},
        "parameters": {
            "language_hints": language_hints,
            "diarization_enabled": bool(diarization),
            "speaker_count": int(speaker_count),
        },
    }
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    url = cfg.base_url + SUBMIT_PATH

    try:
        with httpx.Client(timeout=30.0) as cli:
            resp = cli.post(url, json=body, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as e:
        raise RuntimeError(
            f"提交 fun-asr 任务失败：HTTP {e.response.status_code}\n"
            f"        响应：{e.response.text[:500]}"
        ) from e
    except Exception as e:
        raise RuntimeError(f"提交 fun-asr 任务异常：{type(e).__name__}: {e}") from e

    out = data.get("output") or {}
    task_id = out.get("task_id")
    if not task_id:
        raise RuntimeError(f"未拿到 task_id：{data}")
    return task_id


def _funasr_poll(
    cfg: DashScopeConfig,
    task_id: str,
    *,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    poll_timeout: int = DEFAULT_POLL_TIMEOUT_S,
) -> dict:
    """轮询任务状态直到完成，返回完整响应 dict。"""
    try:
        import httpx
    except ImportError as e:
        raise RuntimeError("缺少 httpx 依赖，请执行：uv add httpx") from e

    url = cfg.base_url + QUERY_PATH_FMT.format(task_id=task_id)
    headers = {"Authorization": f"Bearer {cfg.api_key}"}

    deadline = time.time() + poll_timeout
    last_print_t = 0.0

    with httpx.Client(timeout=30.0) as cli:
        while True:
            try:
                resp = cli.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                raise RuntimeError(f"轮询异常：{type(e).__name__}: {e}") from e

            out = data.get("output") or {}
            status = out.get("task_status")

            now = time.time()
            if now - last_print_t >= 10.0:
                elapsed = poll_timeout - (deadline - now)
                print(f"       [轮询] 状态={status}  已等待 {elapsed:.0f}s")
                last_print_t = now

            if status == "SUCCEEDED":
                return data
            if status in ("FAILED", "CANCELED"):
                raise RuntimeError(f"任务未成功：status={status}, output={out}")

            if now > deadline:
                raise TimeoutError(
                    f"轮询超时（>{poll_timeout}s），最后状态={status}\n"
                    "        可通过 --poll-timeout=<秒> 调大超时阈值。"
                )

            time.sleep(poll_interval)


def _http_get_json(url: str) -> dict:
    """拉取 transcription_url 内容并解析为 JSON。

    结果文件托管在阿里云国内 OSS（dashscope-result-*.oss-cn-*.aliyuncs.com），
    属国内直连地址。这里用 httpx 且 trust_env=False 忽略系统代理（HTTP(S)_PROXY /
    ALL_PROXY），避免走代理隧道导致 RemoteDisconnected 等连接错误。
    """
    try:
        import httpx
    except ImportError:
        # 兜底：httpx 不可用时退回 urllib（仍可能受系统代理影响）
        with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310
            return json.loads(r.read().decode("utf-8"))

    with httpx.Client(timeout=60.0, trust_env=False, follow_redirects=True) as cli:
        resp = cli.get(url)
        resp.raise_for_status()
        return resp.json()


def _parse_funasr_result(payload: dict) -> list[Sentence]:
    """
    从 fun-asr 完整响应解析出句子列表（含 begin/end/text/speaker）。

    fun-asr 输出结构（简化）：
      output.results[0].transcription_url → JSON
        { "transcripts": [{
            "text": "...",
            "sentences": [{
              "begin_time": 100, "end_time": 3820, "text": "...", "speaker_id": 0
            }, ...]
        }] }
    """
    out = payload.get("output") or {}
    results = out.get("results") or []
    if not results:
        raise RuntimeError(f"results 为空：{out}")
    sub = results[0]
    sub_status = sub.get("subtask_status")
    if sub_status and sub_status != "SUCCEEDED":
        raise RuntimeError(f"子任务失败：{sub}")
    transcription_url = sub.get("transcription_url")
    if not transcription_url:
        raise RuntimeError(f"未拿到 transcription_url：{sub}")

    print(f"       [拉取] {transcription_url}")
    doc = _http_get_json(transcription_url)
    transcripts = doc.get("transcripts") or []

    sentences: list[Sentence] = []
    for tr in transcripts:
        for s in tr.get("sentences") or []:
            text = (s.get("text") or "").strip()
            if not text:
                continue
            begin_ms = s.get("begin_time")
            end_ms = s.get("end_time")
            begin_sec = float(begin_ms) / 1000.0 if begin_ms is not None else 0.0
            # end 缺失时退化为 begin（合并时按字数/gap 判断仍可用）
            end_sec = float(end_ms) / 1000.0 if end_ms is not None else begin_sec
            spk = s.get("speaker_id")
            sentences.append(Sentence(
                begin_sec=begin_sec,
                end_sec=end_sec,
                text=text,
                speaker_id=int(spk) if spk is not None else None,
            ))
    return sentences


# ── 句子合并 ──────────────────────────────────────────────────────────────────

def _merge_sentences(
    sentences: list[Sentence],
    thresholds: GroupingThresholds | None,
) -> list[Segment]:
    """
    按 (gap / duration / chars / speaker) 4 阈值合并相邻句为段。

    thresholds 为 None 时不合并（逐句模式），每个句子各自成段。
    返回 list[Segment]，调用方按 begin_sec 打时间戳输出。
    """
    if not sentences:
        return []

    if thresholds is None:
        return [
            Segment(
                begin_sec=s.begin_sec, end_sec=s.end_sec,
                texts=[s.text], speaker_id=s.speaker_id,
            )
            for s in sentences
        ]

    segments: list[Segment] = []
    cur = Segment(
        begin_sec=sentences[0].begin_sec,
        end_sec=sentences[0].end_sec,
        texts=[sentences[0].text],
        speaker_id=sentences[0].speaker_id,
    )

    for s in sentences[1:]:
        gap = s.begin_sec - cur.end_sec
        new_duration = s.end_sec - cur.begin_sec
        new_chars = cur.total_chars + len(s.text)
        speaker_changed = (
            cur.speaker_id is not None
            and s.speaker_id is not None
            and cur.speaker_id != s.speaker_id
        )

        can_merge = (
            not speaker_changed
            and gap <= thresholds.max_gap_sec
            and new_duration <= thresholds.max_duration_sec
            and new_chars <= thresholds.max_chars
        )

        if can_merge:
            cur.end_sec = s.end_sec
            cur.texts.append(s.text)
        else:
            segments.append(cur)
            cur = Segment(
                begin_sec=s.begin_sec, end_sec=s.end_sec,
                texts=[s.text], speaker_id=s.speaker_id,
            )

    segments.append(cur)
    return segments


def _resolve_grouping(
    grouping: str,
    custom_gap: float | None = None,
    custom_duration: float | None = None,
    custom_chars: int | None = None,
) -> tuple[str, GroupingThresholds | None]:
    """
    解析 --ts-grouping 取值，返回 (mode_label, thresholds_or_None)。

    grouping 取值：
      - 'sentence'  → 不合并（thresholds=None）
      - 'short' / 'medium' / 'long' → 使用预设
      - 'custom'    → 使用 custom_* 三参数；缺失时回落到 medium 对应值
      - 其他值      → 报错
    """
    mode = (grouping or DEFAULT_GROUPING).strip().lower()

    if mode == "sentence":
        return ("sentence（不合并）", None)

    if mode in GROUPING_PRESETS:
        th = GROUPING_PRESETS[mode]
        label = (
            f"{mode}（gap≤{th.max_gap_sec}s, 段≤{th.max_duration_sec:.0f}s, "
            f"≤{th.max_chars}字）"
        )
        return (label, th)

    if mode == "custom":
        base = GROUPING_PRESETS[DEFAULT_GROUPING]
        th = GroupingThresholds(
            max_gap_sec=custom_gap if custom_gap is not None else base.max_gap_sec,
            max_duration_sec=(
                custom_duration if custom_duration is not None else base.max_duration_sec
            ),
            max_chars=custom_chars if custom_chars is not None else base.max_chars,
        )
        label = (
            f"custom（gap≤{th.max_gap_sec}s, 段≤{th.max_duration_sec:.0f}s, "
            f"≤{th.max_chars}字）"
        )
        return (label, th)

    raise ValueError(
        f"--ts-grouping 取值无效：{grouping}\n"
        f"        支持：sentence / short / medium / long / custom"
    )


# ── fun-asr 主流程 ────────────────────────────────────────────────────────────

def _make_funasr_backend(
    *,
    language: str | None,
    diarization: bool,
    poll_timeout: int,
    grouping_label: str,
    grouping_thresholds: GroupingThresholds | None,
    model: str = "fun-asr",
) -> tc.TranscribeBackend:
    """构造 fun-asr backend 回调。

    grouping_thresholds=None 表示不合并（逐句输出，与原行为一致）。
    """

    def _backend(audio: Path, out_path: Path, part_path: Path) -> tuple[str, int]:
        dscfg = DashScopeConfig.from_env()
        ocfg = OSSConfig.from_env()

        language_hints = [language] if language else DEFAULT_LANGUAGE_HINTS

        print(f"[1/4] 检测音频时长：{audio.name}")
        duration = tc.get_duration(str(audio))
        total_seconds = duration if duration > 0 else 0.0
        if total_seconds > 0:
            print(f"       时长：{total_seconds:.1f}s（{total_seconds / 60:.1f} 分钟）")
        else:
            print("       [警告] ffprobe 探测时长失败，仍可尝试转录（时间戳可能不准）")

        print(f"[2/4] OSS 上传 …")
        t0 = time.perf_counter()
        signed_url = _upload_to_oss(audio, ocfg)
        print(f"       签名 URL：{signed_url[:80]}…")
        print(f"       OSS 阶段耗时：{time.perf_counter() - t0:.1f}s")

        print(f"[3/4] 提交 fun-asr 任务（模型={model}, 语言提示={language_hints}, "
              f"diarization={diarization}）")
        t_submit = time.perf_counter()
        task_id = _funasr_submit(
            dscfg, signed_url,
            model=model,
            language_hints=language_hints,
            diarization=diarization,
            speaker_count=DEFAULT_SPEAKER_COUNT,
        )
        print(f"       task_id={task_id}")

        print(f"       轮询任务（间隔 {DEFAULT_POLL_INTERVAL_S:.0f}s，超时 {poll_timeout}s）…")
        payload = _funasr_poll(dscfg, task_id, poll_timeout=poll_timeout)
        t_poll_done = time.perf_counter()
        print(f"       任务完成（提交+轮询共 {t_poll_done - t_submit:.1f}s）")

        sentences = _parse_funasr_result(payload)
        if not sentences:
            print("       [警告] fun-asr 返回结果中没有句子")

        # 按 grouping 规则把句子合并成段
        segments = _merge_sentences(sentences, grouping_thresholds)
        print(
            f"       句子合并：{len(sentences)} 句 → {len(segments)} 段  "
            f"分段策略={grouping_label}"
        )

        sep = "─" * 60
        out_path.parent.mkdir(parents=True, exist_ok=True)

        with open(part_path, "w", encoding="utf-8") as f:
            print(sep)

            text_parts: list[str] = []
            for seg in segments:
                line = f"{tc.fmt_ts(seg.begin_sec)} {seg.joined_text}"
                print(line)
                f.write(line + "\n")
                text_parts.append(seg.joined_text)
            f.flush()

            elapsed = time.perf_counter() - t0

            if not segments:
                no_speech = "（fun-asr 未返回任何句子，音频可能为静音或不支持的格式）"
                print(no_speech); f.write(no_speech + "\n")

            full_text, total_chars = tc.write_transcript_footer(
                f,
                text_parts=text_parts,
                num_units=len(segments),
                unit_name="段",
                elapsed=elapsed,
                total_seconds=total_seconds,
                extra_lines=[
                    f"STT：fun-asr",
                    f"原始句数：{len(sentences)}",
                    f"分段：{grouping_label}",
                ],
                out_path=out_path,
            )

        part_path.replace(out_path)

        print(sep)
        print(f"\n文字稿已写入：{out_path}")
        print(
            f"共 {len(segments)} 段（{len(sentences)} 句合并），"
            f"约 {total_chars} 字，总耗时 {elapsed:.1f}s"
        )

        return full_text, len(segments)

    return _backend


# ── 对外入口 ──────────────────────────────────────────────────────────────────

def transcribe_to_file(
    audio_path: str,
    transcript_path: str | None = None,
    language: str | None = None,
    diarization: bool = True,
    poll_timeout: int = DEFAULT_POLL_TIMEOUT_S,
    summarize: bool = True,
    model: str = "fun-asr",
    grouping: str = DEFAULT_GROUPING,
    custom_gap: float | None = None,
    custom_duration: float | None = None,
    custom_chars: int | None = None,
) -> Path:
    """
    用 fun-asr 将音频转写为带时间戳的文字稿（默认按 medium 合并粒度输出段）。

    参数：
      audio_path        音频文件路径
      transcript_path   输出文件路径（可选）
      language          语言代码（如 zh / en），省略时用 [zh, en] 双语提示
      diarization       是否开启说话人分离（默认 True，speaker 切换强制断段）
      poll_timeout      轮询任务超时秒数
      summarize         是否生成 AI 总结
      model             fun-asr 模型名（默认 fun-asr；可改 fun-asr-mtl）
      grouping          句子合并模式：sentence / short / medium / long / custom
      custom_gap        custom 模式下的 gap 阈值（秒）
      custom_duration   custom 模式下的段时长上限（秒）
      custom_chars      custom 模式下的字符数上限

    返回：实际写入的文字稿路径
    """
    grouping_label, grouping_thresholds = _resolve_grouping(
        grouping,
        custom_gap=custom_gap,
        custom_duration=custom_duration,
        custom_chars=custom_chars,
    )
    backend = _make_funasr_backend(
        language=language,
        diarization=diarization,
        poll_timeout=poll_timeout,
        grouping_label=grouping_label,
        grouping_thresholds=grouping_thresholds,
        model=model,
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

        summarize = "--no-summary" not in raw_args
        diarization = "--no-diarization" not in raw_args
        language: str | None = None
        env_file: str | None = None
        poll_timeout: int = DEFAULT_POLL_TIMEOUT_S
        download_dir = str(_ROOT / "workspace" / "downloads")
        workers: int = BATCH_WORKERS
        grouping: str = DEFAULT_GROUPING
        custom_gap: float | None = None
        custom_duration: float | None = None
        custom_chars: int | None = None

        pos_args: list[str] = []
        for arg in raw_args:
            if arg in ("--no-summary", "--no-diarization"):
                continue
            if arg.startswith("--language="):
                language = arg[len("--language="):].strip() or None
            elif arg.startswith("--env-file="):
                env_file = arg[len("--env-file="):].strip() or None
            elif arg.startswith("--poll-timeout="):
                try:
                    poll_timeout = max(30, int(arg[len("--poll-timeout="):]))
                except ValueError:
                    print(f"[警告] --poll-timeout 值无效，使用默认值 {DEFAULT_POLL_TIMEOUT_S}")
            elif arg.startswith("--download-dir="):
                download_dir = arg[len("--download-dir="):]
            elif arg.startswith("--workers="):
                try:
                    workers = max(1, int(arg[len("--workers="):]))
                except ValueError:
                    print(f"[警告] --workers 值无效，使用默认值 {BATCH_WORKERS}")
            elif arg.startswith("--ts-grouping="):
                grouping = arg[len("--ts-grouping="):].strip() or DEFAULT_GROUPING
            elif arg.startswith("--merge-gap="):
                try:
                    custom_gap = max(0.0, float(arg[len("--merge-gap="):]))
                except ValueError:
                    print(f"[警告] --merge-gap 值无效，忽略")
            elif arg.startswith("--merge-duration="):
                try:
                    custom_duration = max(1.0, float(arg[len("--merge-duration="):]))
                except ValueError:
                    print(f"[警告] --merge-duration 值无效，忽略")
            elif arg.startswith("--merge-chars="):
                try:
                    custom_chars = max(1, int(arg[len("--merge-chars="):]))
                except ValueError:
                    print(f"[警告] --merge-chars 值无效，忽略")
            else:
                pos_args.append(arg)

        # 给了 custom 阈值但忘了写 --ts-grouping=custom 时友好提示
        any_custom = any(v is not None for v in (custom_gap, custom_duration, custom_chars))
        if any_custom and grouping != "custom":
            print(
                f"[提示] 检测到 --merge-gap/--merge-duration/--merge-chars，"
                f"已自动切换为 --ts-grouping=custom"
            )
            grouping = "custom"

        # 一次性加载 .env（提前到主入口，让批量模式下子调用都能拿到）
        _load_env(env_file)

        first_path = Path(first_arg)

        if first_path.is_dir():
            print(f"       STT 模式：fun-asr  并发数：{workers}  分段：{grouping}")

            def _one(audio: Path) -> None:
                transcribe_to_file(
                    str(audio),
                    language=language,
                    diarization=diarization,
                    poll_timeout=poll_timeout,
                    summarize=summarize,
                    grouping=grouping,
                    custom_gap=custom_gap,
                    custom_duration=custom_duration,
                    custom_chars=custom_chars,
                )

            tc.batch_transcribe_dir(first_path, _one, workers=workers)
            return 0

        elif tc.is_url(first_arg):
            transcript_path: str | None = pos_args[0] if pos_args else None
            print("[0/4] 检测到 URL，准备用 yt-dlp 提取音频…")
            print(f"       URL：{first_arg}")
            print(f"       下载目录：{download_dir}")
            audio_path = tc.download_url(first_arg, download_dir)
            if transcript_path is None:
                transcript_path = str(Path(audio_path).with_suffix(".txt"))
            print(f"       STT 模式：fun-asr  分段：{grouping}")
            transcribe_to_file(
                audio_path,
                transcript_path,
                language=language,
                diarization=diarization,
                poll_timeout=poll_timeout,
                summarize=summarize,
                grouping=grouping,
                custom_gap=custom_gap,
                custom_duration=custom_duration,
                custom_chars=custom_chars,
            )
            return 0

        else:
            transcript_path = pos_args[0] if pos_args else None
            print(f"       STT 模式：fun-asr  分段：{grouping}")
            transcribe_to_file(
                first_arg,
                transcript_path,
                language=language,
                diarization=diarization,
                poll_timeout=poll_timeout,
                summarize=summarize,
                grouping=grouping,
                custom_gap=custom_gap,
                custom_duration=custom_duration,
                custom_chars=custom_chars,
            )
            return 0

    except FileNotFoundError as e:
        print(f"[错误] {e}")
        return 1
    except RuntimeError as e:
        print(f"[错误] {e}")
        return 1
    except ValueError as e:
        print(f"[错误] {e}")
        return 1
    except TimeoutError as e:
        print(f"[错误] {e}")
        return 1
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
