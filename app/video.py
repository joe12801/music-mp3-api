"""视频下载 + 本地缓存（MP4）。

和音频链路分开，是为了让两者互不干扰：

- 缓存目录独立（默认 ``data/cache/video``），容量 / TTL / 淘汰各自一套；
- 格式优先选 h264 + aac 的 MP4，浏览器、手机、电视盒子都能直接播；
- 下载完成后用 ffmpeg 做一次 ``-c copy -movflags +faststart`` 重封装，
  把 moov 前置，配合 Range 请求即可边下边播、随意拖动；
- 同一个 ``video_id + 高度`` 只会真正下载一次，后续请求直接命中本地文件。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .cache import CacheEntry, CacheManager
from .config import Settings
from .downloader import (
    DependencyMissing,
    DownloadError,
    FileTooLarge,
    MediaTooLong,
    ProgressCB,
    _base_opts,
    _cli_common_args,
    _emit,
    cookie_problem,
    find_cli,
    find_ffmpeg,
    probe,
    resolve_backend,
    suspend_cookies,
    without_cookies,
)

logger = logging.getLogger(__name__)

# 只接受这些容器落地；其它（如 flv / ts）会在收尾阶段尝试转封装
VIDEO_SUFFIXES = {".mp4", ".m4v", ".webm", ".mkv", ".mov"}
_SKIP_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp", ".info.json", ".description"}
VIDEO_CODEC = "mp4"


def parse_rate(text: str | None) -> int:
    """把 ``4M`` / ``500K`` / ``0`` 解析成字节/秒；0 或无法解析表示不限速。"""
    if not text:
        return 0
    s = str(text).strip().lower().replace(" ", "")
    if not s or s in {"0", "none", "off", "unlimited", "no"}:
        return 0
    mult = 1
    for suffix, factor in (("k", 1024), ("m", 1024 ** 2), ("g", 1024 ** 3)):
        if s.endswith(suffix):
            mult = factor
            s = s[:-1]
            break
    try:
        return max(0, int(float(s) * mult))
    except ValueError:
        return 0


def video_format_selector(height: int | None) -> str:
    """按浏览器兼容性排序的格式表达式。

    1. h264(avc1) 视频 + m4a 音频（最通用，iOS/Android/电视盒都能硬解）
    2. mp4 视频 + m4a 音频
    3. 单文件 mp4
    4. 任意最佳视频 + 音频
    5. 任意最佳单文件
    """
    h = f"[height<={int(height)}]" if height else ""
    parts = [
        f"bv*{h}[ext=mp4][vcodec^=avc1]+ba[ext=m4a]",
        f"bv*{h}[ext=mp4]+ba[ext=m4a]",
        f"b{h}[ext=mp4]",
        f"bv*{h}+ba",
    ]
    if h:
        parts.append(f"b{h}")
    parts.append("b")
    return "/".join(parts)


def normalize_height(value: int | None, settings: Settings, default: int | None = None) -> int:
    """把请求里的高度收敛到合理区间；None 时用默认档位。"""
    if value is None or value <= 0:
        return default or settings.video_default_height
    return max(144, min(2160, int(value)))


@dataclass
class VideoResult:
    entry: CacheEntry
    meta: dict
    cache_hit: bool
    height: int
    file_path: Path

    def as_dict(self) -> dict:
        return {
            "cache_hit": self.cache_hit,
            "height": self.height,
            "size": self.entry.size,
            "ext": self.entry.ext,
            "key": self.entry.key,
            **{
                k: self.meta.get(k)
                for k in ("id", "title", "channel", "duration", "webpage_url", "thumbnail")
            },
        }


class VideoDownloader:
    def __init__(self, settings: Settings, cache: CacheManager):
        self.settings = settings
        self.cache = cache
        self._sem = threading.BoundedSemaphore(settings.video_max_concurrent)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._ffmpeg_dir = find_ffmpeg(settings)
        self.backend = resolve_backend(settings)

    @property
    def has_ffmpeg(self) -> bool:
        return bool(self._ffmpeg_dir)

    def _lock_for(self, name: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(name, threading.Lock())

    # ------------------------------------------------------------ 主入口
    def get_video(
        self,
        target,
        height: int | None = None,
        progress_cb: ProgressCB = None,
        ratelimit: int | None = None,
    ) -> VideoResult:
        height = normalize_height(height, self.settings)

        # 1) 已知 video_id 时先查本地，完全离线
        if target.video_id:
            hit = self.cache.get(target.video_id, height, VIDEO_CODEC)
            if hit:
                _emit(progress_cb, 100, "缓存命中")
                return VideoResult(hit, dict(hit.meta), True, height, self.cache.path_of(hit))

        # 2) 同一输入只解析一次元数据（搜索词 / 短链都归一成 video_id）
        with self._lock_for("probe:" + target.value):
            _emit(progress_cb, 5, "解析视频信息")
            info = probe(target, self.settings)

        vid = info["id"]
        key = CacheManager.key_for(vid, height, VIDEO_CODEC)

        # 3) 按解析后的 video_id 去重，避免同一视频被并发下载多份
        with self._lock_for("vdl:" + key):
            hit = self.cache.get(vid, height, VIDEO_CODEC)
            if hit:
                _emit(progress_cb, 100, "缓存命中")
                return VideoResult(hit, dict(hit.meta), True, height, self.cache.path_of(hit))

            duration = info.get("duration")
            max_dur = self.settings.video_max_duration_sec
            if max_dur and duration and duration > max_dur:
                raise MediaTooLong(
                    f"视频时长 {duration}s 超过上限 {max_dur}s，"
                    "可通过 MUSIC_VIDEO_MAX_DURATION_SEC 调整"
                )

            with self._sem:
                _emit(progress_cb, 10, "开始下载视频")
                with tempfile.TemporaryDirectory(prefix="music-video-") as tmp:
                    tmpdir = Path(tmp)
                    src = self._download(info, height, tmpdir, progress_cb, ratelimit)
                    src = self._finalize(src, tmpdir)
                    size = src.stat().st_size
                    limit = self.settings.video_max_file_bytes
                    if limit and size > limit:
                        raise FileTooLarge(
                            f"视频 {size / 1024 / 1024:.1f}MB 超过上限 "
                            f"{limit / 1024 / 1024:.0f}MB（MUSIC_VIDEO_MAX_FILE_MB）"
                        )
                    entry = self.cache.put(vid, height, VIDEO_CODEC, src, meta=info)
            _emit(progress_cb, 100, "完成")
            return VideoResult(entry, info, False, height, self.cache.path_of(entry))

    # ------------------------------------------------------------ 下载
    def _download(
        self,
        info: dict,
        height: int,
        tmpdir: Path,
        progress_cb: ProgressCB,
        ratelimit: int | None = None,
    ) -> Path:
        vid = info["id"]
        url = info.get("webpage_url") or f"https://www.youtube.com/watch?v={vid}"
        outtmpl = str(tmpdir / f"{vid}.%(ext)s")
        if self.backend == "python":
            self._py_download(url, height, outtmpl, progress_cb, ratelimit)
        else:
            self._cli_download(url, height, outtmpl, progress_cb, ratelimit)
        return self._find_produced(tmpdir, vid)

    def _find_produced(self, tmpdir: Path, vid: str) -> Path:
        produced = [
            p
            for p in tmpdir.iterdir()
            if p.is_file()
            and p.name.startswith(f"{vid}.")
            and not any(p.name.endswith(s) for s in _SKIP_SUFFIXES)
            and p.suffix.lower() in VIDEO_SUFFIXES
        ]
        if not produced:
            raise DownloadError("下载完成但未找到视频文件（可能源不可下载或受区域限制）")
        return max(produced, key=lambda p: p.stat().st_size)

    def _ffmpeg_exe(self) -> str | None:
        if self._ffmpeg_dir:
            exe = Path(self._ffmpeg_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if exe.is_file():
                return str(exe)
        return shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")

    def _finalize(self, src: Path, tmpdir: Path) -> Path:
        """重封装成 faststart MP4：moov 前置，浏览器可以边下边播。

        只做 stream copy（不重新编码），几十秒内完成；失败时保留原始文件，
        不影响播放（Chrome / Firefox 会自己发 Range 请求去尾部取 moov）。
        """
        ext = src.suffix.lower()
        if ext not in {".mp4", ".m4v", ".mov", ".mkv"}:
            return src
        ffmpeg = self._ffmpeg_exe()
        if not ffmpeg:
            return src
        dest = tmpdir / f"{src.stem}.faststart.mp4"
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dest),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(180, self.settings.ytdlp_timeout * 10),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("视频重封装失败（保留原文件）：%s", exc)
            return src
        if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return dest
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        logger.warning("视频重封装失败（保留原文件）：%s", " / ".join(detail))
        return src

    def _py_download(
        self, url: str, height: int, outtmpl: str, progress_cb: ProgressCB,
        ratelimit: int | None = None,
    ) -> None:
        import yt_dlp

        limit = self.settings.video_max_file_bytes

        def hook(d: dict) -> None:
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                # 体积上限在下载途中就检查：放开时长上限后，避免把几十 GB 拉完才丢弃
                if limit and done > limit:
                    raise FileTooLarge(
                        f"视频已下载 {done / 1024 / 1024:.0f}MB，超过单文件上限 "
                        f"{limit / 1024 / 1024:.0f}MB（MUSIC_VIDEO_MAX_FILE_MB），已中止"
                    )
                pct = 10 + (done / total * 75 if total else 0)
                _emit(progress_cb, min(pct, 80), f"下载视频 {done / 1024 / 1024:.1f} MB")
            elif d.get("status") == "finished":
                _emit(progress_cb, 85, "下载完成，准备合并音轨")

        opts = _base_opts(self.settings)
        opts.update(
            {
                "format": video_format_selector(height),
                "outtmpl": outtmpl,
                "merge_output_format": "mp4",
                "overwrites": True,
                "noprogress": True,
                "progress_hooks": [hook],
            }
        )
        if limit:
            # 已知文件大小时直接由 yt-dlp 在开盘前拒绝，省一次无用下载
            opts["max_filesize"] = limit
        if ratelimit:
            # 后台预缓存限速：点开就排队慢慢下，不抢正在播放的带宽
            opts["ratelimit"] = ratelimit
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
        except FileTooLarge:
            raise
        except Exception as exc:
            if opts.get("cookiefile") and cookie_problem(exc):
                logger.warning("带 cookies 下载视频失败（%s），改用匿名请求重试", exc)
                suspend_cookies()
                try:
                    with yt_dlp.YoutubeDL(without_cookies(opts)) as ydl:
                        ydl.download([url])
                    return
                except Exception as retry_exc:
                    raise DownloadError(f"视频下载失败：{retry_exc}") from retry_exc
            raise DownloadError(f"视频下载失败：{exc}") from exc

    def _cli_download(
        self, url: str, height: int, outtmpl: str, progress_cb: ProgressCB,
        ratelimit: int | None = None,
    ) -> None:
        exe = find_cli()
        if not exe:
            raise DependencyMissing("未找到 yt-dlp 命令行")
        opts = _base_opts(self.settings)

        def build(opts_used: dict) -> list[str]:
            limit = self.settings.video_max_file_bytes
            return [
                exe, *_cli_common_args(self.settings, opts_used), "--no-progress",
                *(["--max-filesize", str(limit)] if limit else []),
                *(["--limit-rate", str(ratelimit)] if ratelimit else []),
                "-f", video_format_selector(height),
                "--merge-output-format", "mp4",
                "-o", outtmpl, url,
            ]

        _emit(progress_cb, 20, "下载视频流")
        try:
            proc = subprocess.run(
                build(opts),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(300, self.settings.ytdlp_timeout * 20),
            )
        except subprocess.TimeoutExpired as exc:
            raise DownloadError("视频下载超时") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
            error = DownloadError("视频下载失败：" + " / ".join(detail))
            if opts.get("cookiefile") and cookie_problem(error):
                logger.warning("带 cookies 下载视频失败，改用匿名请求重试")
                suspend_cookies()
                proc = subprocess.run(
                    build(without_cookies(opts)), capture_output=True, text=True,
                    encoding="utf-8", errors="replace",
                    timeout=max(300, self.settings.ytdlp_timeout * 20),
                )
                if proc.returncode == 0:
                    return
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
                error = DownloadError("视频下载失败：" + " / ".join(detail))
            raise error

    # ------------------------------------------------------------ 状态
    def health(self) -> dict:
        return {
            "enabled": self.settings.video_enabled,
            "backend": self.backend,
            "ffmpeg_available": self.has_ffmpeg,
            "codec": VIDEO_CODEC,
            "max_height": self.settings.video_max_height,
            "default_height": self.settings.video_default_height,
            "max_duration_sec": self.settings.video_max_duration_sec,
            "max_file_mb": self.settings.video_max_file_mb,
            "max_concurrent": self.settings.video_max_concurrent,
            "cache_dir": str(self.cache.dir),
        }
