"""后台宿主机命令的生命周期。

**这里测的是「进程还归不归我们管」**:起得来、输出收得到、停得掉、超时收得掉、
通知只发一次。用 Python 自己当被测进程(`python -c ...`),不依赖外部命令是否装好。
"""
from __future__ import annotations

import sys
import time

import pytest

from agent import ctx, loop
from agent.core import ROOT
from agent.hostguard import jobs, shells

SPEC = shells.ShellSpec("posix", sys.executable, "Python")


def _start(code: str, timeout=None, purpose="测试后台命令"):
    return jobs.start(SPEC, code, ROOT, purpose, "auto", timeout)


def _wait(job, statuses=("done", "failed", "timeout", "killed"), seconds=15):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if job.status in statuses:
            return job
        time.sleep(0.05)
    raise AssertionError(f"{job.id} 没有在 {seconds}s 内进入 {statuses},当前 {job.status}")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    """每个用例一份干净的 manager;退出时把残留进程收掉。"""
    monkeypatch.setattr(jobs, "_session_id", lambda: "test-session")
    monkeypatch.setattr(jobs, "_SEQ", 0)
    with jobs._LOCK:
        jobs._JOBS.clear()
    jobs._SHUTTING_DOWN = False
    yield
    with jobs._LOCK:
        items = list(jobs._JOBS.values())
        jobs._JOBS.clear()
    for job in items:
        if job.running():
            shells.kill_tree(job.proc.pid)
    jobs._SHUTTING_DOWN = False


def test_start_finish_and_notice():
    job = _start("print('hello-bg', flush=True)")
    _wait(job)
    assert job.status == "done"
    assert job.exit_code == 0
    assert "hello-bg" in job.tail_text()
    assert job in jobs.pending_notices()
    text = jobs.notice_text(job)
    assert f"[后台宿主命令 {job.id}" in text
    assert "host_job" in text
    jobs.mark_notified([job])
    assert not jobs.pending_notices()


def test_failure_exit_code_is_kept():
    job = _start("import sys; sys.exit(3)")
    _wait(job)
    assert job.status == "failed"
    assert job.exit_code == 3
    assert "失败" in jobs.notice_text(job)


def test_output_goes_to_log_file():
    job = _start("print('line-1', flush=True); print('line-2', flush=True)")
    _wait(job)
    text = job.log_path.read_text(encoding="utf-8", errors="replace")
    assert "line-1" in text and "line-2" in text


def test_log_text_returns_tail_lines():
    code = "".join(f"print('row-{i}', flush=True)\n" for i in range(20))
    job = _start(code)
    _wait(job)
    text = jobs.log_text(job, lines=2)
    assert "row-19" in text
    assert "row-0" not in text


def test_kill_stops_process_tree():
    job = _start("import time; print('up', flush=True); time.sleep(60)")
    deadline = time.time() + 10
    while time.time() < deadline and "up" not in job.tail_text():
        time.sleep(0.05)
    assert job.running()
    jobs.kill(job)
    _wait(job, ("killed",))
    assert job.status == "killed"
    assert not job.running()


def test_timeout_is_enforced():
    job = _start("import time; time.sleep(60)", timeout=0.5)
    _wait(job, ("timeout",))
    assert job.status == "timeout"
    assert job.elapsed() < 15


def test_running_limit(monkeypatch):
    monkeypatch.setattr(jobs, "MAX_RUNNING", 1)
    first = _start("import time; time.sleep(60)")
    try:
        with pytest.raises(RuntimeError):
            _start("print('second')")
    finally:
        jobs.kill(first)
        _wait(first, ("killed",))


def test_clear_session_stops_everything():
    job = _start("import time; time.sleep(60)")
    assert jobs.get(job.id) is job
    assert jobs.clear_session("test-session") == 1
    assert jobs.get(job.id) is None
    _wait(job, ("killed",))


def test_other_session_is_invisible(monkeypatch):
    job = _start("print('x')")
    _wait(job)
    monkeypatch.setattr(jobs, "_session_id", lambda: "other-session")
    assert jobs.get(job.id) is None
    assert not jobs.pending_notices()
    assert not jobs.has_pending()


def test_reconcile_reannounces_swallowed_notice():
    job = _start("print('x')")
    _wait(job)
    jobs.mark_notified([job])
    assert job.notified

    messages = [{"role": "system", "content": "x"}]
    jobs.reconcile_announced(messages)
    assert not job.notified, "通报被压缩吃掉了,应该重报"

    messages.append({"role": "user", "content": jobs.notice_text(job)})
    jobs.reconcile_announced(messages)
    assert job.notified, "通报还在历史里,不该重报"


def test_loop_injects_notice_once():
    job = _start("print('notice-me', flush=True)")
    _wait(job)
    messages: list[dict] = [{"role": "system", "content": "x"}]
    with ctx.use(ctx.AgentCtx(role="main")):
        loop._inject_notices(messages)
        n = len(messages)
        loop._inject_notices(messages)
    assert len(messages) == n, "同一份后台命令通报被塞进对话两次"
    assert any(f"[后台宿主命令 {job.id}" in str(m.get("content")) for m in messages)
    assert job.notified


def test_shutdown_kills_running_jobs():
    job = _start("import time; time.sleep(60)")
    jobs.shutdown()
    _wait(job, ("killed",))
    assert not job.running()
    assert jobs._SHUTTING_DOWN is True


def test_bad_env_value_does_not_crash_import(monkeypatch):
    """`HOST_BG_MAX_LOG=2M` 这种手滑只能退回默认,不能让整个 agent 起不来。"""
    monkeypatch.setenv("HOST_BG_MAX_LOG", "2M")
    assert jobs._int_env("HOST_BG_MAX_LOG", 123) == 123
    monkeypatch.setenv("HOST_BG_WAIT_MAX", "5m")
    assert jobs._float_env("HOST_BG_WAIT_MAX", 4.5) == 4.5
