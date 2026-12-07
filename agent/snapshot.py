"""每轮快照:把工作区内容拍进会话目录里自己的影子 git 仓库。

**为什么要有它**:ops.jsonl 记的是「谁动过哪个文件」的账,但账回不了滚 —— 而且
容器里的脚本、VM 里改的文件根本不从声明路径走,账上也看不见。快照补这一层:
每轮结束给整个工作区存一个时点版本,出了事能把文件恢复到任意一轮之前。

**为什么是「影子」仓库**:快照绝不能提交进用户自己的仓库 —— AGENT_WORKSPACE
可能就指向用户的项目,往他的 .git 里灌 auto: 提交正是被否掉的第一代做法(Aider
那种,行业也否了它)。所以仓库放在 sessions/<会话>/shadow.git,和主流收敛出的
做法(Claude Code 的 checkpoint)同一个思路:git 照用,但用**我们自己的**仓库。
放会话目录里还有一层附带的安全收益:它在工作区之外,agent 的文件工具够不到 ——
钩子逃逸那条已知风险(写 .git/ 里的钩子让宿主 git 执行)因此天然失效。

**口径**:
- **门控**:只有本轮 AI 真的动过(或尝试动过)文件才拍(见 ctx.file_ops_this_turn
  —— 纯聊天的轮不该为快照去扫整个工作区)。两路置位:ops 账里出现写/删/还原,
  或调了不走声明的写类工具族(容器/git/download/vm_pull,见 registry 的
  _MAY_WRITE_WORKSPACE)。外部改动(用户手改、别的进程写的)不受门控保护 ——
  它们会顺带收进**下一个** AI 编辑轮的快照,退出时再兜一张;
- 每轮结束(loop.run 的收尾)拍一次,空改动不拍。add -A 是累积的:哪次没抢到锁
  被跳过,下一张会把漏掉的内容一并收进来,不会丢东西 —— 只会晚一点;
- 排除项沿用 git.py 的 GIT_EXCLUDE,再加两条:**.git/**(工作区指向用户项目时,
  那是用户仓库的元数据,不该被复制进快照)和 **.env**(密钥文件 —— 工具层
  FS_DENY_READ 拦着 agent 不许读,快照层也不该背一份密钥);
- 用户自己的 .gitignore 照常生效:他标了不要版本管理的,快照也不替他管;
- 宿主没有 git → 整段停用,提示一次;/ops 的账目不受任何影响;
- **体积有闸**(AUTO_SNAPSHOT_MAX_MB,默认 1024):快照只增不减,反复改写大二进制
  的工作区能把仓库吃成磁盘黑洞 —— 超上限就停拍并明说一次,不闷头填满用户的盘;
- 快照失败不打断对话,但会在终端提一行(同一原因只提一次)—— 安全网破了得让
  用户知道,不能让他以为网还在。

**提交信息**:auto: <时间> / <会话id> —— 纯机器口径,翻 git log 一眼能认出来。
"""
from __future__ import annotations

import os
import shutil
import threading
from datetime import datetime
from pathlib import Path

from . import ctx, ops
from .core import ROOT, _env_flag
from .session import session_dir
from .tools.git import GIT_EXCLUDE, _git_exec

# 影子仓库额外排除的(在 git.py 的 GIT_EXCLUDE 之上),理由见模块头。
SHADOW_EXCLUDE = GIT_EXCLUDE + (".git/", ".env")

_LOCK = threading.Lock()        # 同进程里几个 agent 线程都可能来拍;抢不到锁就跳过
_READY: set[str] = set()        # 哪些会话的仓库已建好(免得每轮都 rev-parse 验一遍)
_WARNED: set[str] = set()       # 提示过一次的原因(同一原因不刷屏)
_CAPPED: set[str] = set()      # 体积超过上限、已停拍的会话(见 _check_size)


def shadow_dir(sid: str) -> Path:
    """某个会话的影子仓库路径。名字带 .git 是为了让 `git --git-dir` 直接吃它。"""
    return session_dir(sid) / "shadow.git"


def _git(shadow: Path, *args: str):
    """在影子仓库上跑一条 git。执行口径(超时/编码/GBK)复用 git.py 的 _git_exec,
    别 fork 一份 —— 两处口径漂移了,排查的人会先怀疑人生再怀疑代码。"""
    return _git_exec(["git", "--git-dir", str(shadow), "--work-tree", str(ROOT), *args])


def run_git(sid: str, *args: str):
    """在会话的影子仓库上跑一条**查询**用 git(给 /snap 用)。仓库还没建返回 None。"""
    shadow = shadow_dir(sid)
    if not (shadow / "HEAD").exists():
        return None
    return _git(shadow, *args)


def _note(reason: str) -> None:
    """同一原因只在终端提一次。"""
    if reason in _WARNED:
        return
    _WARNED.add(reason)
    from . import ctx
    try:
        ctx.out().print(f"! {reason}", style="yellow", markup=False)
    except Exception:  # noqa: BLE001 - 提不出来就别提了,别反过来影响对话
        pass


def _ensure(shadow: Path, sid: str) -> None:
    """确保影子仓库有效且忽略项齐全。建好了就记进 _READY,之后每轮直接用。"""
    if sid in _READY:
        return
    shadow.parent.mkdir(parents=True, exist_ok=True)
    # 只看目录存在不够(Windows 删 .git 常留残骸,git.py 踩过),让 git 自己验证
    ok = (shadow / "HEAD").exists() and _git(shadow, "rev-parse", "--git-dir").returncode == 0
    if not ok:
        if shadow.exists():
            shutil.rmtree(shadow, ignore_errors=True)   # 残缺的清掉重建;清不动会在 init 处报出来
        _git(shadow, "init")
        _git(shadow, "config", "user.name", "agent-snapshot")
        _git(shadow, "config", "user.email", "snapshot@agent.local")
    # 忽略项幂等补全(和 git.py 的 _git_ensure_exclude 同一个理由:后加的排除项
    # 对已存在的仓库也要生效)。info/ 由 init 建出来,残缺时兜底建一次。
    info = shadow / "info"
    info.mkdir(parents=True, exist_ok=True)
    exclude_file = info / "exclude"
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    have = set(existing.splitlines())
    missing = [e for e in SHADOW_EXCLUDE if e not in have]
    if missing:
        prefix = existing if existing.rstrip() else ""
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        exclude_file.write_text(prefix + "\n".join(missing) + "\n", encoding="utf-8")
    _READY.add(sid)


def _size_kb(shadow: Path) -> int:
    """仓库现在占多少 KB(git count-objects 的口径,含 loose + pack)。"""
    r = _git(shadow, "count-objects", "-v")
    for line in r.stdout.splitlines():
        if line.startswith("size"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return 0
    return 0


def _check_size(shadow: Path, sid: str) -> None:
    """体积闸:仓库超上限就停拍,并明说一次。

    快照只增不减(git 的本性),一个反复改写大二进制的工作区能把仓库吃成磁盘黑洞。
    到了上限**停拍并告知** —— 宁可让用户知道安全网撤了,也不闷头把他的磁盘填满。
    上限用 AUTO_SNAPSHOT_MAX_MB 调;设 0 = 不设限。
    """
    try:
        max_mb = int(os.environ.get("AUTO_SNAPSHOT_MAX_MB", "1024") or "0")
    except ValueError:
        max_mb = 1024
    if max_mb <= 0 or sid in _CAPPED:
        return
    if _size_kb(shadow) > max_mb * 1024:
        _CAPPED.add(sid)
        _note(f"影子仓库已超过 {max_mb}MB,本会话停止自动快照(/ops 的操作账不受影响)。"
              f"清理旧会话,或用 AUTO_SNAPSHOT_MAX_MB 调整上限。")


def end_of_turn(force: bool = False) -> None:
    """一轮结束时调(见 loop.run 的包装)。任何失败都不影响对话。

    force=True 绕过门控,退出收尾用:后台子 agent 可能在主 agent 最后一轮之后
    还改过文件,它的改动没人触发过主会话的快照,退出时值得补一张。
    """
    if not _env_flag("AUTO_SNAPSHOT"):
        return
    if not force and not ctx.current().file_ops_this_turn:
        return      # 门控:这轮 AI 没动过文件,不为快照起 git 扫整个工作区
    if shutil.which("git") is None:
        _note("宿主机没有安装 git,每轮快照未启用;/ops 的操作账不受影响。")
        return
    if not _LOCK.acquire(blocking=False):
        return          # 别的线程正在拍:跳过,下一轮的 add -A 会把这次的改动一并收进来
    try:
        sid = ops.session_id()
        if sid in _CAPPED:
            return
        shadow = shadow_dir(sid)
        _ensure(shadow, sid)
        _git(shadow, "add", "-A")
        if not _git(shadow, "status", "--porcelain").stdout.strip():
            return      # 这轮什么都没变,不造一张空快照
        stamp = datetime.now().isoformat(timespec="seconds")
        result = _git(shadow, "commit", "-m", f"auto: {stamp} / {sid}")
        if result.returncode != 0:
            _note(f"快照提交失败:{(result.stderr or result.stdout).strip()[:200]}")
        else:
            # 只有真拍了快照才量体积 —— 没改动的轮不用为闸门多起一个 git 进程
            _check_size(shadow, sid)
    except Exception as exc:        # noqa: BLE001 - 安全网破了不能带倒主流程
        _note(f"快照失败:{type(exc).__name__}: {exc}")
    finally:
        _LOCK.release()
