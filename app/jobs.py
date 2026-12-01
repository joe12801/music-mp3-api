"""异步任务队列：适合首次下载较慢时先拿 job_id，再轮询进度。

同步接口 /api/music、/api/video 会一直等到下载完成；任务接口把同样的流程放到
后台线程池，前端可展示进度条，完成后用 /api/jobs/{id}/download 取文件。

音频与视频各用一个 JobManager（各自的参数名、产出链接不同），互不影响。
"""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import Settings
from .downloader import AudioResult
from .security import Target

WorkerFn = Callable[[Target, int, Callable[[float, str], None]], AudioResult]
UrlBuilder = Callable[[str, Any], dict]



@dataclass
class Job:
    id: str
    status: str  # queued | running | done | error
    params: dict
    created_at: float
    progress: float = 0.0
    message: str = "排队中"
    finished_at: float | None = None
    result: dict | None = None
    error: str | None = None
    artifact: AudioResult | Any | None = field(default=None, repr=False)

    def as_dict(self) -> dict:
        return {
            "job_id": self.id,
            "status": self.status,
            "progress": round(self.progress, 1),
            "message": self.message,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "params": self.params,
            "result": self.result,
            "error": self.error,
        }


class JobManager:
    def __init__(
        self,
        settings: Settings,
        worker: WorkerFn,
        *,
        kind: str = "audio",
        param_key: str = "bitrate",
        url_builder: UrlBuilder | None = None,
    ):
        self._worker = worker
        self._ttl = settings.job_ttl_sec
        self.kind = kind
        self._param_key = param_key
        self._url_builder = url_builder
        self._executor = ThreadPoolExecutor(
            max_workers=settings.job_workers, thread_name_prefix=f"music-job-{kind}"
        )
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def submit(
        self, target: Target, bitrate: int, extra: dict | None = None
    ) -> Job:
        """extra 会作为额外关键字参数透给 worker，并原样记进 params。

        视频用它传 ``ratelimit``（后台预缓存限速）；音频不传，行为完全不变。
        """
        self.prune()
        params = {
            "kind": target.kind,
            "type": self.kind,
            "value": target.display,
            "video_id": target.video_id,
            self._param_key: bitrate,
        }
        if extra:
            params.update(extra)
        job = Job(
            id=uuid.uuid4().hex,
            status="queued",
            params=params,
            created_at=time.time(),
        )
        with self._lock:
            self._jobs[job.id] = job
        self._executor.submit(self._run, job.id, target, bitrate, extra)
        return job

    def _update(self, job_id: str, **changes) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            for key, value in changes.items():
                setattr(job, key, value)

    def _run(
        self, job_id: str, target: Target, bitrate: int, extra: dict | None = None
    ) -> None:
        def on_progress(pct: float, message: str) -> None:
            self._update(job_id, progress=pct, message=message)

        self._update(job_id, status="running", message="开始处理", progress=0.0)
        try:
            if extra:
                result = self._worker(target, bitrate, on_progress, **extra)
            else:
                result = self._worker(target, bitrate, on_progress)
            payload = result.as_dict()
            payload["type"] = self.kind
            vid = result.meta.get("id")
            payload["download_url"] = f"/api/jobs/{job_id}/download"
            if self._url_builder is not None:
                payload.update(self._url_builder(job_id, result))
            elif vid:
                payload["audio_url"] = f"/api/music?video_id={vid}&bitrate={result.entry.bitrate}"
            self._update(
                job_id,
                status="done",
                progress=100.0,
                message="完成",
                finished_at=time.time(),
                result=payload,
                artifact=result,
            )
        except Exception as exc:  # 统一转成任务错误，不影响线程池
            self._update(
                job_id,
                status="error",
                message="失败",
                error=str(exc),
                finished_at=time.time(),
            )

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 50) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)[:limit]

    def prune(self) -> int:
        cutoff = time.time() - self._ttl
        with self._lock:
            expired = [k for k, j in self._jobs.items() if j.finished_at and j.finished_at < cutoff]
            for key in expired:
                del self._jobs[key]
        return len(expired)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
