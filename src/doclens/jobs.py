# -*- coding: utf-8 -*-
"""后台任务管理：用单个工作线程串行执行文档摄入。"""

from __future__ import annotations

import copy
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .backends.base import BackendError
from .pipeline import IngestPipeline, get_backend
from .store import Store


class JobManager:
    """管理后台摄入任务。

    每个任务都会在工作线程内创建自己的存储连接，避免 SQLite 连接
    跨线程共享。任务按提交顺序串行执行。

    Attributes:
        db_path: 摄入结果写入的 SQLite 数据库路径。
    """

    def __init__(self, db_path: str | Path) -> None:
        """创建任务管理器并启动后台工作线程。

        Args:
            db_path: SQLite 数据库文件路径。
        """
        self.db_path = Path(db_path)
        self._queue: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(
            target=self._run,
            name="doclens-job-worker",
            daemon=True,
        )
        self._thread.start()

    def submit(
        self,
        path: str | Path,
        *,
        title: str | None = None,
        force: bool = False,
        backend: str = "local",
        cleanup_if_skipped: bool = False,
        ocr: str | None = None,
        ocr_min_useful_chars: int | None = None,
    ) -> str:
        """提交一个摄入任务。

        Args:
            path: 待摄入的文件路径。
            title: 可选的标题覆盖值。
            force: 是否忽略增量判定并强制重新解析。
            backend: 解析后端名称。
            cleanup_if_skipped: 任务结果为 skipped 时删除输入文件；仅用于临时上传文件。
            ocr: PDF OCR 策略。
            ocr_min_useful_chars: auto 模式的原生有用文本阈值。

        Returns:
            任务标识。

        Raises:
            RuntimeError: 管理器已经关闭。
        """
        job_id = uuid.uuid4().hex
        request = {
            "path": str(path),
            "title": title,
            "force": force,
            "backend": backend,
            "cleanup_if_skipped": cleanup_if_skipped,
            "ocr": ocr,
            "ocr_min_useful_chars": ocr_min_useful_chars,
        }
        with self._lock:
            if self._closed:
                raise RuntimeError("任务管理器已关闭")
            self._jobs[job_id] = {
                "job_id": job_id,
                "path": request["path"],
                "title": title,
                "force": force,
                "backend": backend,
                "cleanup_if_skipped": cleanup_if_skipped,
                "ocr": ocr,
                "ocr_min_useful_chars": ocr_min_useful_chars,
                "status": "queued",
                "created_at": time.time(),
                "started_at": None,
                "finished_at": None,
                "result": None,
                "error": None,
            }
            # 与 close() 共用锁，保证关闭标记先于任何新任务生效。
            self._queue.put((job_id, request))
        return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        """获取任务状态。

        Args:
            job_id: 任务标识。

        Returns:
            任务信息的副本；任务不存在时返回 ``None``。
        """
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job is not None else None

    def list(self) -> list[dict[str, Any]]:
        """列出全部任务。

        Returns:
            按提交顺序排列的任务信息副本。
        """
        with self._lock:
            return copy.deepcopy(list(self._jobs.values()))

    def close(self) -> None:
        """非阻塞关闭任务管理器。

        关闭后不再接受新任务，已排队任务仍会按顺序执行。重复调用
        不会产生副作用，也不会等待工作线程结束。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # 关闭标记排在所有已提交任务之后，工作线程处理完队列再退出。
            self._queue.put(None)

    def _run(self) -> None:
        """串行消费任务队列，直到收到关闭标记。"""
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                job_id, request = item
                self._execute(job_id, request)
            finally:
                self._queue.task_done()

    def _execute(self, job_id: str, request: dict[str, Any]) -> None:
        """执行单个摄入任务并记录最终状态。"""
        with self._lock:
            job = self._jobs[job_id]
            job["status"] = "running"
            job["started_at"] = time.time()

        try:
            # 每个任务独立开关连接，确保 SQLite 连接不跨任务、跨线程共享。
            with Store(self.db_path) as store:
                pipeline = IngestPipeline(
                    store,
                    get_backend(
                        request["backend"],
                        ocr=request.get("ocr"),
                        ocr_min_useful_chars=request.get("ocr_min_useful_chars"),
                    ),
                )
                result = pipeline.ingest_file(
                    request["path"],
                    title=request["title"],
                    force=request["force"],
                    ocr=request.get("ocr"),
                    ocr_min_useful_chars=request.get("ocr_min_useful_chars"),
                )
        except Exception as exc:
            with self._lock:
                job["status"] = "failed"
                job["finished_at"] = time.time()
                job["error"] = f"{type(exc).__name__}: {exc}"
                job["error_details"] = (
                    exc.to_dict() if isinstance(exc, BackendError) else None
                )
        else:
            if request.get("cleanup_if_skipped") and result.get("status") == "skipped":
                try:
                    Path(request["path"]).unlink(missing_ok=True)
                except OSError:
                    # 清理失败不应改变摄取结果；索引层仍会按 skipped 处理。
                    pass
            with self._lock:
                job["status"] = "completed"
                job["finished_at"] = time.time()
                job["result"] = result
                job["parse_status"] = result.get("parse_status")
