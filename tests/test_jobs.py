# -*- coding: utf-8 -*-
"""后台任务管理测试：状态流转、失败记录、查询与关闭。"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from doclens.jobs import JobManager


@pytest.fixture()
def manager(tmp_path: Path) -> Iterator[JobManager]:
    """提供一个使用临时数据库的任务管理器。"""
    instance = JobManager(tmp_path / "jobs.db")
    yield instance
    instance.close()


def _wait_for_finish(manager: JobManager, job_id: str, timeout: float = 10.0) -> dict:
    """轮询等待任务进入终态，并返回任务信息。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job is not None and job["status"] in {"completed", "failed"}:
            return job
        time.sleep(0.01)
    pytest.fail(f"任务 {job_id} 在 {timeout} 秒内未完成")


def test_submit_eventually_completed(manager: JobManager, sample_pdf: Path) -> None:
    """提交有效 PDF 后，任务最终完成并保存摄取结果。"""
    job_id = manager.submit(sample_pdf, title="后台摄入测试", force=True)

    job = _wait_for_finish(manager, job_id)

    assert job["status"] == "completed"
    assert job["result"]["status"] == "indexed"
    assert job["result"]["title"] == "后台摄入测试"
    assert job["error"] is None
    assert job["created_at"] <= job["started_at"] <= job["finished_at"]


def test_bad_file_marks_job_failed(manager: JobManager, tmp_path: Path) -> None:
    """无法解析的文件会让任务失败，而不是中断工作线程。"""
    broken = tmp_path / "broken.pdf"
    broken.write_text("这不是 PDF", encoding="utf-8")

    job_id = manager.submit(broken)
    job = _wait_for_finish(manager, job_id)

    assert job["status"] == "failed"
    assert job["result"] is None
    assert job["error"]
    assert job["started_at"] <= job["finished_at"]


def test_get_unknown_job_returns_none(manager: JobManager) -> None:
    """未知任务标识返回 None。"""
    assert manager.get("not-a-real-job-id") is None


def test_list_and_close(manager: JobManager, sample_pdf: Path, tmp_path: Path) -> None:
    """列表返回副本；关闭幂等且已排队任务仍能完成。"""
    good_id = manager.submit(sample_pdf)
    broken = tmp_path / "broken.pdf"
    broken.write_text("坏文件", encoding="utf-8")
    bad_id = manager.submit(broken)

    manager.close()
    manager.close()

    good = _wait_for_finish(manager, good_id)
    bad = _wait_for_finish(manager, bad_id)
    assert good["status"] == "completed"
    assert bad["status"] == "failed"

    jobs = manager.list()
    assert [job["job_id"] for job in jobs] == [good_id, bad_id]

    # 修改查询结果不能污染管理器内部状态，包括嵌套的 result。
    jobs[0]["status"] = "failed"
    jobs[0]["result"]["title"] = "被外部修改"
    assert manager.get(good_id)["status"] == "completed"
    assert manager.get(good_id)["result"]["title"] != "被外部修改"

    with pytest.raises(RuntimeError):
        manager.submit(sample_pdf)
