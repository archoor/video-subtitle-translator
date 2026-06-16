"""视频网站下载 + Windows 可播放转码（H.264 + AAC）。"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from scripts.lib.transcript_common import (
    _YTDLP_DOWNLOAD_TIMEOUT,
    _YTDLP_SOCKS5_PROXY,
    _fetch_video_meta,
    _run_ytdlp,
    get_duration,
    YtdlpNetworkError,
    sanitize_filename,
)

# 进度回调：参数为 0~100 的百分比
ProgressCallback = Callable[[float], None]

_YTDLP_PROGRESS_RE = re.compile(r"\[download\]\s+([\d.]+)%")
_FFMPEG_OUT_TIME_RE = re.compile(r"out_time=(\d+):(\d+):(\d+(?:\.\d+)?)")

_YTDLP_FORMAT = "bv*+ba/b"
_YTDLP_EXE: list[str] | None = None


def _resolve_ytdlp() -> list[str]:
    global _YTDLP_EXE
    if _YTDLP_EXE is not None:
        return _YTDLP_EXE
    for candidate in (["yt-dlp"], [sys.executable, "-m", "yt_dlp"]):
        try:
            subprocess.run(
                [*candidate, "--version"],
                capture_output=True,
                check=True,
                timeout=15,
            )
            _YTDLP_EXE = candidate
            return candidate
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError(
        "未找到 yt-dlp。请安装：pip install yt-dlp  或  uv add yt-dlp"
    )


def _ytdlp_cmd(*args: str, proxy: str | None = None) -> list[str]:
    cmd = [*_resolve_ytdlp(), *args]
    if proxy:
        cmd.extend(["--proxy", proxy])
    return cmd


def _probe_codec(path: Path, stream_type: str) -> str | None:
    """stream_type: 'v' 或 'a'。"""
    flag = "v:0" if stream_type == "v" else "a:0"
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", flag,
                "-show_entries", "stream=codec_name",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return result.stdout.strip() or None
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None


def needs_transcode(path: Path) -> bool:
    """非 H.264 视频或非 AAC 音频时需要转码。"""
    v = _probe_codec(path, "v")
    a = _probe_codec(path, "a")
    if not a:
        raise RuntimeError(f"文件无音轨，无法生成可播放视频：{path.name}")
    if v != "h264":
        return True
    if a not in ("aac", "mp3"):
        return True
    return False


def remux_playable(src: Path, dst: Path) -> None:
    """已是 H.264+AAC 时快速重封装，修正 faststart / 品牌标签。"""
    _run_ffmpeg(
        [
            "ffmpeg", "-y",
            "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0",
            "-c", "copy",
            "-disposition:v:0", "default",
            "-disposition:a:0", "default",
            "-movflags", "+faststart",
            "-brand", "mp42",
            str(dst),
        ]
    )


def transcode_playable(
    src: Path,
    dst: Path,
    *,
    on_progress: ProgressCallback | None = None,
    total_seconds: float | None = None,
) -> None:
    """转码为 Windows 通用 H.264 + AAC（立体声）。"""
    _run_ffmpeg(
        [
            "ffmpeg", "-y",
            "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-pix_fmt", "yuv420p", "-profile:v", "main", "-level", "4.0",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-profile:a", "aac_low",
            "-af", "aresample=async=1:first_pts=0",
            "-movflags", "+faststart",
            "-brand", "mp42",
            str(dst),
        ],
        on_progress=on_progress,
        total_seconds=total_seconds,
    )


def _run_ffmpeg(
    cmd: list[str],
    *,
    on_progress: ProgressCallback | None = None,
    total_seconds: float | None = None,
    timeout: int = 7200,
) -> None:
    """
    运行 ffmpeg。提供 on_progress 且已知 total_seconds 时，
    用 `-progress pipe:1 -nostats` 流式解析进度并回调（0~100）。
    否则保持原行为（subprocess.run）。
    """
    if not on_progress or not total_seconds or total_seconds <= 0:
        try:
            subprocess.run(cmd, check=True, timeout=timeout)
        except FileNotFoundError:
            raise RuntimeError("未找到 ffmpeg，请安装并加入 PATH") from None
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"ffmpeg 失败（exit {exc.returncode}）") from exc
        return

    # 在 ffmpeg 后插入机器可读进度参数；-nostats 去掉刷屏的 frame= 日志。
    # stderr 合并进 stdout，避免只读 stdout 时 stderr 管道写满导致死锁。
    prog_cmd = [cmd[0], "-nostats", "-progress", "pipe:1", *cmd[1:]]
    try:
        proc = subprocess.Popen(
            prog_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except FileNotFoundError:
        raise RuntimeError("未找到 ffmpeg，请安装并加入 PATH") from None

    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    from collections import deque
    tail: deque[str] = deque(maxlen=20)
    try:
        for line in proc.stdout:
            tail.append(line)
            m = _FFMPEG_OUT_TIME_RE.search(line)
            if m:
                sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                pct = max(0.0, min(99.0, sec / total_seconds * 100.0))
                try:
                    on_progress(pct)
                except Exception:
                    pass
            elif line.strip() == "progress=end":
                try:
                    on_progress(100.0)
                except Exception:
                    pass
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                raise RuntimeError("ffmpeg 转码超时")
        returncode = proc.wait(timeout=max(deadline - time.monotonic(), 0))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError("ffmpeg 转码超时") from None

    if returncode != 0:
        raise RuntimeError(f"ffmpeg 失败（exit {returncode}）：{''.join(tail)[-300:]}")


def make_playable(
    src: Path,
    dst: Path,
    *,
    force_transcode: bool = False,
    on_transcode_progress: ProgressCallback | None = None,
) -> str:
    """
    生成可播放 mp4。返回动作说明：'transcode' | 'remux' | 'skip'。
    dst 与 src 相同时先写入临时文件再替换。
    on_transcode_progress：转码进度回调（0~100），仅在实际转码时触发。
    """
    same = src.resolve() == dst.resolve()
    out = dst.with_suffix(".tmp.mp4") if same else dst
    out.parent.mkdir(parents=True, exist_ok=True)

    if force_transcode or needs_transcode(src):
        print("[转码] H.264 + AAC（Windows 可播放）…")
        total = get_duration(str(src))
        transcode_playable(
            src, out,
            on_progress=on_transcode_progress,
            total_seconds=total if total > 0 else None,
        )
        action = "transcode"
    else:
        print("[转码] 已是 H.264+AAC，快速重封装…")
        remux_playable(src, out)
        action = "remux"

    if same:
        out.replace(dst)

    return action


def _find_source_file(output_dir: Path, video_id: str | None) -> Path | None:
    if video_id:
        matches = list(output_dir.glob(f"*{video_id}.source.*"))
        if matches:
            return max(matches, key=lambda p: p.stat().st_mtime)
    matches = list(output_dir.glob("*.source.*"))
    if not matches:
        return None
    return max(matches, key=lambda p: p.stat().st_mtime)


def _make_ytdlp_progress_parser(
    on_progress: ProgressCallback | None,
) -> Callable[[str], None] | None:
    """构造解析 yt-dlp `[download] xx.x%` 行并回调百分比的函数。"""
    if on_progress is None:
        return None

    def _on_line(line: str) -> None:
        m = _YTDLP_PROGRESS_RE.search(line)
        if m:
            try:
                on_progress(float(m.group(1)))
            except Exception:
                pass

    return _on_line


def download_video(
    url: str,
    output_dir: Path,
    *,
    proxies: list[str | None],
    on_progress: ProgressCallback | None = None,
) -> tuple[Path, str | None, str | None]:
    """
    用 yt-dlp 下载视频到 output_dir，文件名为 %(title)s.%(id)s.source.%(ext)s。
    返回 (源文件路径, title, video_id)。
    on_progress：下载进度回调（0~100）。
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(output_dir / "%(title)s.%(id)s.source.%(ext)s")

    title, video_id = _fetch_video_meta(url)
    last_error: BaseException | None = None
    on_line = _make_ytdlp_progress_parser(on_progress)

    for i, proxy in enumerate(proxies):
        if proxy and i > 0:
            print(f"[下载] 尝试代理 {proxy}…")
        elif proxy is None and len(proxies) > 1:
            print("[下载] 直连…")
        cmd = _ytdlp_cmd(
            "-f", _YTDLP_FORMAT,
            "--merge-output-format", "mp4",
            "--no-playlist",
            "--newline",
            "-o", out_template,
            url,
            proxy=proxy,
        )
        try:
            _run_ytdlp(
                cmd,
                _YTDLP_DOWNLOAD_TIMEOUT,
                switch_proxy_on_timeout=(proxy is None),
                on_line=on_line,
            )
            src = _find_source_file(output_dir, video_id)
            if not src:
                raise RuntimeError("yt-dlp 完成但未找到 *.source.* 文件")
            return src, title, video_id
        except YtdlpNetworkError as exc:
            last_error = exc
            if proxy is None:
                print("[提示] 直连超时，将尝试 SOCKS5 代理…")
                continue
            raise RuntimeError(f"下载失败（网络超时）：{url}") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"yt-dlp 下载失败（exit {exc.returncode}）：{url}") from exc

    raise RuntimeError(f"下载失败：{url}") from last_error


def resolve_output_path(
    output_dir: Path,
    title: str | None,
    video_id: str | None,
    explicit: Path | None,
) -> Path:
    if explicit:
        p = explicit.expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    stem = sanitize_filename(title or video_id or "video")
    return output_dir / f"{stem}.mp4"


def download_and_transcode(
    url: str,
    output_dir: Path,
    output_file: Path | None = None,
    *,
    proxy: str | None = None,
    no_proxy_fallback: bool = False,
    keep_source: bool = False,
    force_transcode: bool = False,
    on_download_progress: ProgressCallback | None = None,
    on_transcode_progress: ProgressCallback | None = None,
) -> Path:
    """
    下载并生成可播放 mp4，返回最终文件路径。
    on_download_progress / on_transcode_progress：可选进度回调（0~100）。
    """
    if proxy:
        proxies: list[str | None] = [proxy]
    elif no_proxy_fallback:
        proxies = [None]
    else:
        proxies = [None, _YTDLP_SOCKS5_PROXY]

    src, title, video_id = download_video(
        url, output_dir, proxies=proxies, on_progress=on_download_progress
    )
    dst = resolve_output_path(output_dir, title, video_id, output_file)

    if dst.exists() and dst.resolve() != src.resolve():
        print(f"[提示] 输出已存在，将覆盖：{dst.name}")

    make_playable(
        src, dst,
        force_transcode=force_transcode,
        on_transcode_progress=on_transcode_progress,
    )

    if not keep_source and src.resolve() != dst.resolve():
        src.unlink(missing_ok=True)

    return dst
