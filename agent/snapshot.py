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

**口径:一轮一对,轮前基线 + 轮后状态**。这是归因的关键:

- 本轮第一次**真要动文件**时(registry.dispatch 在**执行之前**调 pre_turn),
  拍一张 `before:` —— 它记的是 AI 动手之前工作区长什么样;
- 轮结束(loop.run 的收尾)拍一张 `after:` —— AI 这一轮到底碰了哪些文件,就是
  这两张之间的 diff。`/snap <after 的号>` 只列这批文件,恢复命令也只动这批文件;
- 没有 before: 的话,第一笔写会和整个仓库现状混进同一张快照,事后 diff 出来是
  "全仓库都是 AI 新增的",回滚时分不清哪些是自己的 —— 这个坑必须用基线堵住;
- 轮与轮之间你手改的内容,被下一次 `before:` 收走,不会算在 AI 头上(它记在
  基线里,而基线不是 AI 的改动);退出时再兜一张 `exit:`(后台子 agent 的收尾
  改动可能没人触发过快照)。
- **门控**:只有本轮 AI 真的动过(或尝试动过)文件才拍(见 ctx.file_ops_this_turn
  —— 纯聊天的轮不该为快照去扫整个工作区),判据在 registry._arms_snapshot:
  声明了写/删/还原的工具,以及不走声明的写类工具族(容器/git/download/vm_pull)。
  外部改动(用户手改、别的进程写的)不单独触发快照 —— 它们会顺带收进**下一个**
  AI 编辑轮的 before:,或退出时那张;
- 空改动不拍(状态和上一张一样,上一张就是现成的基线/现状)。add -A 是累积的:
  哪次没抢到锁被跳过,下一张会把漏掉的内容一并收进来,不会丢东西 —— 只会晚一点;
- 排除项沿用 git.py 的 GIT_EXCLUDE,再加两条:**.git/**(工作区指向用户项目时,
  那是用户仓库的元数据,不该被复制进快照)和 **.env**(密钥文件 —— 工具层
  FS_DENY_READ 拦着 agent 不许读,快照层也不该背一份密钥);
- 用户自己的 .gitignore 照常生效:他标了不要版本管理的,快照也不替他管;
- 宿主没有 git → 整段停用,提示一次;/ops 的账目不受任何影响;
- **体积有闸**(AUTO_SNAPSHOT_MAX_MB,默认 1024):快照只增不减,反复改写大二进制
  的工作区能把仓库吃成磁盘黑洞 —— 超上限就停拍并明说一次,不闷头填满用户的盘;
- 快照失败不打断对话,但会在终端提一行(同一原因只提一次)—— 安全网破了得让
  用户知道,不能让他以为网还在。

**提交信息**:before: / after: / exit: + <时间> / <会话id> —— 纯机器口径,
翻 git log 一眼能认出来谁是什么。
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
_BASE_WAIT = 10.0               # 轮前基线抢锁最多等多久(它不能跳过:跳了本轮归因就脏了)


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
    # 两条配置每次 ensure 都补(对旧仓库也生效,和 exclude 同一个理由):
    #   · core.longpaths:Windows 上工作区路径一深,git add 会直接报 "Filename too long"
    #     并中止 —— 结果是一条文件都没暂存,commit 随后吐出 "Changes not staged" 的
    #     误导性输出(实测踩过)。这行的代价只是一次 config 读取。
    #   · core.autocrlf=false:快照要原样保存字节。若继承 Windows 常见的 autocrlf=true,
    #     blob 会被换行归一化,将来 restore 回工作区时会把 CRLF 文件改成 LF ——
    #     "恢复"反而改坏了文件。
    _git(shadow, "config", "core.longpaths", "true")
    _git(shadow, "config", "core.autocrlf", "false")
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


def _commit(shadow: Path, sid: str, label: str, establish: bool = False) -> bool:
    """把工作区现状收进一张快照:add -A,有变化才提交。返回是否真的提交了。

    没有变化就不造空提交(空快照只会把清单灌成噪音);上一张的状态就是现在的状态,
    拿它当基线同样成立。**例外是 establish**:仓库还没有任何提交时,哪怕工作区是空的
    也要拍一张空基线 —— 否则第一张就成了 after:,整棵树都被算成 AI 新增的,
    而真正的"AI 改了什么"就没了参照物。
    """
    added = _git(shadow, "add", "-A")
    if added.returncode != 0:
        # add 一失败,后面 commit 只会拿不到暂存内容、吐一段 "Changes not staged" 的
        # 误导性输出(把真正的原因埋掉)。这里如实报 add 自己的错误。
        detail = (added.stderr or added.stdout).strip()[:300]
        _note(f"快照没能暂存工作区(add 失败):{detail}")
        return False
    changed = bool(_git(shadow, "status", "--porcelain").stdout.strip())
    if not changed:
        head = _git(shadow, "rev-parse", "--verify", "-q", "HEAD")
        if not (establish and head.returncode != 0):
            return False
    stamp = datetime.now().isoformat(timespec="seconds")
    extra = [] if changed else ["--allow-empty"]
    result = _git(shadow, "commit", *extra, "-m", f"{label}: {stamp} / {sid}")
    if result.returncode != 0:
        _note(f"快照提交失败:{(result.stderr or result.stdout).strip()[:200]}")
        return False
    # 只有真拍了快照才量体积 —— 没改动的轮不用为闸门多起一个 git 进程
    _check_size(shadow, sid)
    return True


def pre_turn() -> None:
    """本轮第一次要动文件时调 —— dispatch 在工具**执行之前**调,拍轮前基线(before:)。

    **为什么非有不可**:第一笔写如果和仓库的现状混进同一张快照,事后 diff 出来是
    "全仓库都是 AI 新增的";用户想回滚这一轮,根本分不清哪些是自己本来就有的。
    有了 before: 这一张,同一轮的 after: 与它做 diff,剩下的才是 AI 真正碰过的
    文件;两次 AI 编辑之间你手改的内容,被下一次 before: 收走,不会算在 AI 头上。

    一轮只拍一次(同一轮的连续写共用同一个基线)。失败只提示,不影响工具执行 ——
    但那意味着这一轮的 diff 可能混进外部改动,提示里会说清。
    """
    if not _env_flag("AUTO_SNAPSHOT"):
        return
    me = ctx.current()
    if me.snapshot_before_taken:
        return
    me.snapshot_before_taken = True     # 先置位:这一轮不再重试(写失败/没 git 都一样)
    if shutil.which("git") is None:
        return                          # 提示交给 end_of_turn 统一说一次
    if not _LOCK.acquire(timeout=_BASE_WAIT):
        _note("快照锁被占住,这一轮的轮前基线没拍成 —— 本轮的改动可能和外部改动混在"
              "同一张 after: 里,恢复前先核对文件清单。")
        return
    try:
        sid = ops.session_id()
        if sid in _CAPPED:
            return
        shadow = shadow_dir(sid)
        _ensure(shadow, sid)
        _commit(shadow, sid, "before", establish=True)
    except Exception as exc:            # noqa: BLE001 - 安全网破了不能带倒工具
        _note(f"轮前快照失败:{type(exc).__name__}: {exc}")
    finally:
        _LOCK.release()


def mark_reset(sid: str) -> None:
    """在影子仓库里提交一个空的 `reset:` 分界,把新旧对话的快照隔开。

    快照**不删** —— 重置后照样能用旧快照号恢复(`/snap <号>`),`/snap all` 也还
    列得出它们;只是 `/snap` 默认从这条线之后开始显示,新对话不会一打开就撞见一屏
    旧快照。仓库还没建时什么都不做 —— 纯聊天会话不该因为一次 /new 冒出个仓库。
    """
    if shutil.which("git") is None:
        return
    shadow = shadow_dir(sid)
    if not (shadow / "HEAD").exists():
        return
    if not _LOCK.acquire(timeout=_BASE_WAIT):
        return
    try:
        stamp = datetime.now().isoformat(timespec="seconds")
        _git(shadow, "commit", "--allow-empty", "-m", f"reset: {stamp} / {sid}")
    except Exception as exc:            # noqa: BLE001 - 分界线画不上不该影响重置
        _note(f"重置分界快照失败:{type(exc).__name__}: {exc}")
    finally:
        _LOCK.release()


def end_of_turn(force: bool = False) -> None:
    """一轮结束时调(见 loop.run 的包装),拍轮后状态(after:)。任何失败都不影响对话。

    force=True 绕过门控,退出收尾用:后台子 agent 可能在主 agent 最后一轮之后
    还改过文件,它的改动没人触发过主会话的快照,退出时值得补一张(记成 exit:,
    表示它是兜底的混合状态,不是某一轮的界面)。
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
        _commit(shadow, sid, "exit" if force else "after")
    except Exception as exc:        # noqa: BLE001 - 安全网破了不能带倒主流程
        _note(f"快照失败:{type(exc).__name__}: {exc}")
    finally:
        _LOCK.release()
