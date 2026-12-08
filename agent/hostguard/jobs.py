"""宿主机后台命令的生命周期管理。

**为什么需要单独一层**:一条命令在后台跑,「谁还能管它」就变成了核心问题 ——
前台命令的超时、Ctrl+C、进程树清理全都建立在「工具调用还没返回」这个前提上;
一旦返回,那条命令就漂在系统里,既没有归属,也没人知道它什么时候结束。

这里给它一个明确的归属:

    · **有 id、有状态**:`bg1` 起,运行中 / 完成 / 失败 / 超时 / 被停止
    · **有输出**:stdout/stderr 合流,持续落盘(上限可配),可随时看尾部
    · **有生命周期**:主 agent 可主动停;会话重置/切换时整批停;本进程退出时全停
    · **有通知**:跑完把结果交给主 agent(走 loop 的安全注入点,不是随便插消息)

**为什么不做成「让 agent 自己写 Start-Process / nohup / &」**:那些写法把进程交给
操作系统,工具拿到的只是一个已经退出的 shell —— 退出码、输出、子进程全丢了,
更管不到它的生死。后台执行必须是**工具托管**的,才谈得上生命周期。

**边界**:进程被强杀(任务管理器、崩溃)时,`atexit` 不会跑,Windows 又没有 Job
Object 把子进程连坐 —— 那种情况下后台命令可能残留。正常退出(/exit、Ctrl+C 收尾)
都会先停掉它们。
"""
from __future__ import annotations

import atexit
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..core import STATE_DIR, clip_text
from . import audit, shells


def _int_env(name: str, default: int) -> int:
    """**配置写坏不能拖垮启动。** 这些常量在导入工具模块时求值,`HOST_BG_MAX_LOG=2M`
    这种手滑会让整个 agent 还没进界面就 ValueError。坏值退回默认,由用户自己发现。"""
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# 同时跑几个。每个都是一条真实进程,不是越多越好;超过就拒绝,让 agent 先停掉旧的。
MAX_RUNNING = _int_env("HOST_BG_MAX_RUNNING", 8)
# 每个后台命令输出的落盘上限(字节)。超出后继续读、继续丢弃 —— 不能让它把磁盘写满,
# 更不能因为没人读把管道堵死(见 shells.background_popen_kwargs)。
MAX_LOG = _int_env("HOST_BG_MAX_LOG", 2_000_000)
# 通知里带多少最近输出(字符)。够看出它为什么结束,又不至于占满上下文。
NOTICE_TAIL = _int_env("HOST_BG_NOTICE_TAIL", 3000)
# 内存里保留多少已结束的任务。太久远的用日志文件看,不再占着列表。
KEEP_DONE = _int_env("HOST_BG_KEEP_DONE", 30)
# `host_job wait` 一次最多等多久(秒)。工具本身是 long_running,期间可以 Ctrl+C。
WAIT_MAX = _float_env("HOST_BG_WAIT_MAX", 300.0)
# 后台命令显式申请时限时的上限。不申请就是**不限**(直到被停止或进程退出)—— 常驻服务
# 本来就不该被一个默认的 15 分钟砍掉;但给了时间就得有个顶,免得一条笔误变成永久进程。
MAX_TIMEOUT = _float_env("HOST_BG_MAX_TIMEOUT", 86400.0)

_LOCK = threading.RLock()
_JOBS: dict[str, "Job"] = {}
_SEQ = 0
_SHUTTING_DOWN = False

_LABEL = {
    "running": "运行中",
    "done": "已完成",
    "failed": "失败",
    "timeout": "超时被终止",
    "killed": "已停止",
}


def _safe(name: str) -> str:
    return "".join(c for c in (name or "") if c.isalnum() or c in "-_") or "unknown"


def _session_id() -> str:
    try:
        from .. import session
        return session.current_session_id()
    except Exception:  # noqa: BLE001 - 独立调用(测试/脚本)时没有会话
        return "unknown"


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


@dataclass(eq=False)   # 按对象身份比较:同一个 job 就是同一个,没必要逐字段比
class Job:
    """一条后台命令。字段全部由 manager 维护,外部只读。"""

    id: str
    command: str
    purpose: str
    cwd: Path
    shell_label: str
    mode: str
    session: str
    timeout: float | None
    log_path: Path
    started_at: float = field(default_factory=time.time)
    status: str = "running"
    exit_code: int | None = None
    ended_at: float | None = None
    notified: bool = False
    error: str = ""
    proc: object = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _tail: bytearray = field(default_factory=bytearray, repr=False)
    _written: int = 0
    _kill_requested: bool = False
    _fh: object = None
    _reader: object = None
    _watcher: object = None
    _console: object = None

    # ---- 只读状态(都要拿锁:跑完发生在另一条线程上)----
    def running(self) -> bool:
        with self._lock:
            return self.status == "running"

    def label(self) -> str:
        with self._lock:
            return _LABEL.get(self.status, self.status)

    def elapsed(self) -> float:
        with self._lock:
            end = self.ended_at if self.ended_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def exit_text(self) -> str:
        with self._lock:
            if self.status == "running":
                return ""
            if self.exit_code is None:
                return "退出码未知"
            return f"退出码 {self.exit_code}"

    def tail_text(self) -> str:
        with self._lock:
            raw = bytes(self._tail)
        return shells.strip_ansi(shells.decode_output(raw))

    # ---- 由读取线程/等待线程调用 ----
    def feed(self, data: bytes) -> None:
        with self._lock:
            self._tail.extend(data)
            if len(self._tail) > 8192:
                del self._tail[:-8192]
            if self._fh is None or self._written >= MAX_LOG:
                return
            room = MAX_LOG - self._written
            chunk = data[:room]
            try:
                self._fh.write(chunk)
                self._fh.flush()
            except OSError:
                self._fh = None
                return
            self._written += len(chunk)

    def finish(self, code: int | None, timed_out: bool, error: str = "") -> None:
        with self._lock:
            if self.status != "running":
                return
            if timed_out:
                status = "timeout"
            elif self._kill_requested:
                status = "killed"
            elif code == 0:
                status = "done"
            else:
                status = "failed"
            self.status = status
            self.exit_code = code
            self.ended_at = time.time()
            self.error = error
            fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass


def _new_id() -> str:
    global _SEQ
    with _LOCK:
        _SEQ += 1
        return f"bg{_SEQ}"


def _prune_locked() -> None:
    """收掉太旧的**已通报**记录。调用方必须已经持有 _LOCK。

    只收已通报的:还没交给主 agent 的结果不能因为「太多了」被悄悄丢掉。
    """
    if KEEP_DONE <= 0:
        return
    done = sorted((j for j in _JOBS.values() if j.notified and not j.running()),
                  key=lambda j: j.started_at)
    for job in done[:-KEEP_DONE]:
        _JOBS.pop(job.id, None)


def start(spec: shells.ShellSpec, command: str, cwd: Path, purpose: str,
          mode: str, timeout: float | None) -> Job:
    """启动一条后台命令,立刻返回 Job(不等待它跑完)。

    启动失败(进程都起不来)直接抛 RuntimeError —— 调用方把它变成一条明确的拒绝,
    不要吞掉之后回一句「已启动」。
    """
    global _SHUTTING_DOWN
    with _LOCK:
        if _SHUTTING_DOWN:
            raise RuntimeError("进程正在退出,不能再启动后台命令")
        if sum(1 for j in _JOBS.values() if j.running()) >= MAX_RUNNING:
            raise RuntimeError(
                f"同时运行的后台命令已到上限({MAX_RUNNING} 个)。"
                f"先用 host_job(action=\"list\") 看一眼,停掉不需要的再试。")

    jid = _new_id()
    sid = _session_id()
    log_dir = STATE_DIR / "host-shell" / "jobs" / _safe(sid)
    log_path = log_dir / f"{jid}.log"
    limit = float(timeout) if timeout and timeout > 0 else None

    from .. import ctx
    argv = shells.build_argv(spec, command)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=shells.minimal_env(),
            **shells.background_popen_kwargs(),
        )
    except Exception as exc:  # noqa: BLE001 - 起不来就是起不来,如实回报
        raise RuntimeError(f"后台命令启动失败:{type(exc).__name__}: {exc}") from exc

    job = Job(
        id=jid,
        command=command,
        purpose=purpose,
        cwd=cwd,
        shell_label=spec.label,
        mode=mode,
        session=sid,
        timeout=limit,
        log_path=log_path,
        proc=proc,
    )
    try:
        job._console = ctx.out()
    except Exception:  # noqa: BLE001
        job._console = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        job._fh = log_path.open("wb")
    except OSError:
        job._fh = None

    with _LOCK:
        _JOBS[jid] = job
        _prune_locked()

    reader = threading.Thread(target=_pump, args=(job,), daemon=True,
                              name=f"host-{jid}-out")
    job._reader = reader
    reader.start()
    watcher = threading.Thread(target=_watch, args=(job,), daemon=True,
                               name=f"host-{jid}-wait")
    job._watcher = watcher
    watcher.start()
    return job


def _pump(job: Job) -> None:
    """把输出从管道抽到日志/尾部缓冲。**必须一直读到 EOF** —— 否则子进程会被管道堵死。"""
    stream = getattr(job.proc, "stdout", None)
    if stream is None:
        return
    read = getattr(stream, "read1", None) or stream.read
    try:
        while True:
            chunk = read(65536)
            if not chunk:
                break
            job.feed(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass


def _watch(job: Job) -> None:
    """等进程结束(或超时),收尾、记账、通报。"""
    code: int | None = None
    error = ""
    timed_out = False
    try:
        code = job.proc.wait(timeout=job.timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        shells.kill_tree(job.proc.pid)
        try:
            code = job.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            code = None
    except Exception as exc:  # noqa: BLE001 - 等进程出错也要把状态收掉
        error = f"{type(exc).__name__}: {exc}"

    reader = job._reader
    if reader is not None:
        reader.join(timeout=5)
    job.finish(code, timed_out, error)

    audit.record({
        "mode": job.mode,
        "command": job.command,
        "purpose": job.purpose,
        "cwd": str(job.cwd),
        "shell": job.shell_label,
        "verdict": "job-end",
        "job_id": job.id,
        "status": job.status,
        "exit": code,
        "elapsed": round(job.elapsed(), 2),
        "background": True,
    }, sid=job.session)
    _announce(job)


def _announce(job: Job) -> None:
    """终端上打一行。**只是给用户看的**,给模型的那份由 loop 注入。"""
    try:
        if job._console is not None and not _SHUTTING_DOWN:
            tail = f"({job.exit_text()})" if job.exit_text() else ""
            job._console.print(f"! 后台命令 {job.id} {job.label()}{tail}",
                               style="yellow", markup=False)
    except Exception:  # noqa: BLE001
        pass


# ============================== 查询 ==============================

def get(job_id: str, sid: str | None = None) -> Job | None:
    """按 id 取当前会话的后台命令。**不跨会话** —— 另一个会话的活不该由这边管。"""
    sid = _session_id() if sid is None else sid
    with _LOCK:
        job = _JOBS.get(job_id)
    return job if job is not None and job.session == sid else None


def list_current(limit: int = 30) -> list[Job]:
    sid = _session_id()
    with _LOCK:
        items = [j for j in _JOBS.values() if j.session == sid]
    items.sort(key=lambda j: j.started_at)
    return items[-limit:]


def list_all(limit: int = 100) -> list[Job]:
    with _LOCK:
        items = list(_JOBS.values())
    items.sort(key=lambda j: j.started_at)
    return items[-limit:]


def pending_notices() -> list[Job]:
    """跑完、还没交给主 agent 的后台命令(限当前会话)。"""
    sid = _session_id()
    with _LOCK:
        return [j for j in _JOBS.values()
                if j.session == sid and not j.notified and not j.running()]


def has_pending() -> bool:
    return bool(pending_notices())


def mark_notified(items: list[Job]) -> None:
    for job in items:
        job.notified = True


def reconcile_announced(messages: list[dict]) -> None:
    """压缩把通报吃掉之后,让还没被看到的通报重报一次。

    和子 agent 的通报是同一个模型:它是一条**待办**,不是背景信息。已经写进对话的
    算已交付;被摘要顶掉的,把标记清回去,让 loop 下一步重新注入。
    """
    sid = _session_id()
    with _LOCK:
        # **必须把还没标记的也带上** —— 第一次 reconcile 会把被吃掉的通报改回未通报;
        # 下一次调用要是只看 notified,就再也看不见它,也就无从确认它已经又写回去了。
        items = [j for j in _JOBS.values() if j.session == sid and not j.running()]
    if not items:
        return
    marks = {j.id: f"[后台宿主命令 {j.id}" for j in items}
    alive: set[str] = set()
    for m in messages:
        content = m.get("content")
        if not isinstance(content, str):
            continue
        for jid, mark in marks.items():
            if mark in content:
                alive.add(jid)
    for job in items:
        job.notified = job.id in alive


# ============================== 管理 ==============================

def kill(job: Job) -> str:
    if not job.running():
        return f"{job.id} 已经结束({job.label()}),不用再停。"
    with job._lock:
        job._kill_requested = True
    shells.kill_tree(job.proc.pid)
    return f"已请求停止 {job.id} 的进程树。稍后用 host_job(action=\"list\") 确认它已结束。"


def kill_id(job_id: str) -> str:
    job = get(job_id)
    if job is None:
        return f"没有 {job_id} 这个后台命令(用 host_job(action=\"list\") 看现有任务)。"
    return kill(job)


def wait_until(job: Job, seconds: float, stop: threading.Event | None = None) -> bool:
    """等到结束或超时。返回 **True 表示还在运行**。"""
    deadline = time.monotonic() + max(0.0, seconds)
    while job.running() and time.monotonic() < deadline:
        if stop is not None:
            if stop.wait(0.25):
                break
        else:
            time.sleep(0.25)
    return job.running()


def _stop(items: list[Job]) -> int:
    killed = 0
    for job in items:
        if job.running():
            with job._lock:
                job._kill_requested = True
            shells.kill_tree(job.proc.pid)
            killed += 1
    return killed


def clear_session(sid: str | None = None) -> int:
    """停掉并移除某个会话的全部后台命令。返回真的停掉几个。"""
    sid = _session_id() if sid is None else sid
    with _LOCK:
        items = [j for j in _JOBS.values() if j.session == sid]
        for job in items:
            _JOBS.pop(job.id, None)
    return _stop(items)


def clear_all() -> int:
    global _SHUTTING_DOWN
    with _LOCK:
        items = list(_JOBS.values())
        _JOBS.clear()
    return _stop(items)


def shutdown() -> None:
    """进程退出时把还在跑的后台命令全部停掉。

    并行发 kill:串行的话,一个卡住的 taskkill 会把退出拖住十秒;用户按 /exit 时
    不该等这么久。
    """
    global _SHUTTING_DOWN
    with _LOCK:
        _SHUTTING_DOWN = True
        items = [j for j in _JOBS.values() if j.running()]
        _JOBS.clear()
    threads = []
    for job in items:
        with job._lock:
            job._kill_requested = True
        t = threading.Thread(target=shells.kill_tree, args=(job.proc.pid,), daemon=True)
        t.start()
        threads.append(t)
    # **总共只等 3 秒**,不是每个 3 秒 —— 8 个卡住的 taskkill 串起来会把退出拖到半分钟。
    deadline = time.monotonic() + 3
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.monotonic()))


def _read_log_tail(path: Path, limit: int) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            # UTF-8 最多 4 字节/字符,按 4 倍回退,解出来后再按字符截。
            fh.seek(max(0, size - limit * 4))
            data = fh.read()
    except OSError:
        return ""
    text = shells.strip_ansi(shells.decode_output(data))
    return text[-limit:] if len(text) > limit else text


def log_text(job: Job, lines: int = 80, limit: int = 12000) -> str:
    """看一条后台命令的输出尾部。运行中的命令也能看。"""
    text = _read_log_tail(job.log_path, limit)
    if not text.strip():
        text = job.tail_text()
    rows = [r for r in text.splitlines() if r.strip()]
    if lines > 0:
        rows = rows[-max(1, min(lines, 500)):]
    body = "\n".join(rows)
    if not body:
        body = "(还没有输出)"
    else:
        body = clip_text(body, limit)
    head = f"[{job.id}] {job.label()} | 已运行 {_duration(job.elapsed())}"
    if job.exit_text():
        head += f" | {job.exit_text()}"
    if job.running():
        head += " | 输出仍在增长"
    more = (f"\n(只显示最近 {lines} 行;完整日志在 {job.log_path})" if lines > 0 else "")
    return f"{head}\n{body}{more}"


def describe(job: Job, verbose: bool = True) -> str:
    one = " ".join(job.command.split())
    if len(one) > 180:
        one = one[:180] + "…"
    head = f"{job.id}  [{job.label()}]  已运行 {_duration(job.elapsed())}"
    if job.exit_text():
        head += f"  {job.exit_text()}"
    lines = [head, f"  命令:{one}"]
    if verbose:
        lines.append(f"  目录:{job.cwd}")
        if job.purpose:
            lines.append(f"  目的:{job.purpose}")
        if job.timeout:
            lines.append(f"  时限:{_duration(job.timeout)}")
    return "\n".join(lines)


def notice_text(job: Job) -> str:
    """交给主 agent 的完成通报。**别把日志路径当可读路径给它** —— 它在工作区之外。"""
    head = f"[后台宿主命令 {job.id} {job.label()}]"
    lines = [
        head,
        f"命令:{' '.join(job.command.split())[:500]}",
        f"工作目录:{job.cwd}",
        f"用时:{_duration(job.elapsed())}",
    ]
    if job.exit_text():
        lines.append(job.exit_text())
    if job.status == "timeout":
        lines.append("达到时限被终止,进程树已清理。")
    elif job.status == "killed":
        lines.append("是被主动停止的,不是自己跑完的。")
    elif job.status == "failed":
        lines.append("它是**失败退出**的 —— 别把最后一段输出当成成功结果。")
    if job.error:
        lines.append(f"错误:{job.error}")
    tail = job.tail_text().strip()
    if tail:
        lines.append("最近输出:")
        lines.append(clip_text(tail, NOTICE_TAIL))
    else:
        lines.append("(没有输出)")
    lines.append(
        f"要看更多输出:host_job(action=\"log\", job_id=\"{job.id}\")。"
        f"这条命令已经结束,不需要再等它。")
    return "\n".join(lines)


atexit.register(shutdown)
