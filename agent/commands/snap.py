"""/snap:翻工作区的每轮快照。

快照本身由 agent/snapshot.py 每轮自动拍(用户什么都不用做),这条指令只是给它
一个**看得见的入口**:列清单、看某一张改了什么、看「上次快照之后又有什么动了」。

**归因口径**:每一轮是一对 `before:`(轮前基线)和 `after:`(轮后状态)。
AI 这一轮到底碰了哪些文件 = 这两张之间的 diff —— 所以这里恢复命令只圈定
那批文件,绝不给 `restore -- .` 那种全仓库回滚(那会顺手把你自己改的东西一起
抹掉,而快照本来分不出谁是谁)。

和 /ops 一样是用户私有的(hidden_from_model)—— 快照是用户的后悔药,不是给
模型表演用的。
"""
from __future__ import annotations

import re

from . import Context, command
from ..session import current_session_id

# 快照号只认十六进制(git 的短/长 hash):/snap 后面跟的是用户从清单里抄来的
# 哈希,不是任意文本 —— 不拦这一道,用户敲个 --exec-path 进来会被 git 当参数吃掉。
_HASH = re.compile(r"^[0-9a-fA-F]{4,40}$")

# 一张快照里最多列这么多文件名;再多就只报数,不拼恢复命令(拼出来也没法看)。
_MAX_LIST = 40


def _footer(shadow) -> str:
    """仓库位置和查看入口 —— 恢复命令不在这儿,它跟具体的快照走(见 _view)。"""
    return (
        f"仓库:{shadow}(会话目录里的影子仓库,不碰你自己的 git)\n"
        f"看某张的完整改动:git --git-dir \"{shadow}\" show <快照号>\n"
        f"恢复:用 /snap <快照号> 末尾给出的命令 —— 它只动那一轮碰过的文件。"
    )


def _restore_hint(shadow, parent: str, rows: list[tuple[str, str]], heading: str) -> str:
    """按 diff 清单拼一条**只动这些文件**的恢复命令。

    A(新增)在 parent 里不存在,`restore --source` 找不到它 —— 得反过来用
    `git rm` 从工作区删掉;其余(M/D/T)恢复到 parent 那一版。
    路径一律加引号:文件名里有空格、连字符是常事,不加引号轻则命令废掉,
    重则路径被 git 当参数吃掉。
    """
    from ..core import ROOT
    base = f'git --git-dir "{shadow}" --work-tree "{ROOT}"'
    existing = [p for st, p in rows if st != "A"]
    added = [p for st, p in rows if st == "A"]
    lines = [heading]
    if existing:
        paths = " ".join(f'"{p}"' for p in existing)
        lines.append(f"  {base} restore --source={parent} -- {paths}")
    if added:
        lines.append("本轮新建的文件,要一并删掉:")
        paths = " ".join(f'"{p}"' for p in added)
        lines.append(f"  {base} rm -- {paths}")
    return "\n".join(lines)


def _reset_mark(snapshot, sid: str) -> str:
    """最近一次「会话重置」分界的提交号;没重置过就返回空串。"""
    r = snapshot.run_git(sid, "log", "-n", "1", "--format=%H", "--grep=^reset:")
    return r.stdout.strip() if r is not None and r.returncode == 0 else ""


def _view(snapshot, sid: str, shadow, ref: str) -> str:
    """一张快照的说明:它相对上一张改了什么,以及能安全照抄的恢复命令。"""
    got = snapshot.run_git(sid, "rev-list", "--parents", "-n", "1", ref)
    if got is None:
        return f"本会话还没有快照。仓库位置:{shadow}"
    if got.returncode != 0 or not got.stdout.strip():
        return f"没有叫 {ref} 的快照(git rev-list 失败):\n{(got.stderr or '').strip()[:300]}"
    parts = got.stdout.split()
    subject = snapshot.run_git(sid, "log", "-1", "--pretty=format:%s", ref).stdout.strip()
    kind = subject.split(":", 1)[0]

    if kind == "reset":
        return (
            f"{subject}\n\n"
            f"这是会话重置的分界线(空提交,没有文件变化)。重置前的快照仍在,"
            f"可用 /snap all 查看、用旧快照号恢复。\n\n" + _footer(shadow)
        )

    if len(parts) < 2:
        # 根提交 = 会话开始时的整个工作区。它**不是**某一次 AI 改动,
        # 别让人误以为"AI 改了全仓库"。
        tree = snapshot.run_git(sid, "ls-tree", "-r", "--name-only", ref)
        n = len(tree.stdout.splitlines()) if tree is not None else 0
        if kind == "before":
            return (
                f"{subject}\n\n"
                f"这是本会话的第一张快照(轮前基线),收了当时工作区的 {n} 个文件。\n"
                f"它记录的是「AI 动手之前长什么样」,不是 AI 的改动 —— 要看 AI 改了什么,"
                f"挑一条 after: 快照。\n\n" + _footer(shadow)
            )
        # 旧版快照(没有基线概念)或空工作区兜底:没有上一张可比,归因从这里开始。
        return (
            f"{subject}\n\n"
            f"这是本会话的第一张快照(旧版或空工作区兜底),把当时工作区的 {n} 个文件"
            f"全收了进来,没有上一张可比 —— 从下一条 after: 起才有「AI 改了什么」的归因。\n\n"
            + _footer(shadow)
        )

    parent = parts[1]
    # --no-renames:改名拆成「删 + 增」两条,恢复命令才好按 A / 非 A 分类。
    diff = snapshot.run_git(sid, "diff", "--no-renames", "--name-status", parent, ref)
    if diff.returncode != 0:
        return f"看快照 {ref} 失败:\n{(diff.stderr or '').strip()[:300]}"
    rows = [tuple(ln.split("\t", 1)) for ln in diff.stdout.splitlines() if "\t" in ln]

    out = f"{subject}\n\n"
    if not rows:
        return out + "相对上一张没有文件变化(空改动不拍,这多半是兜底提交)。\n\n" + _footer(shadow)

    shown = rows[:_MAX_LIST]
    body = "\n".join(f"{st}  {p}" for st, p in shown)
    if len(rows) > len(shown):
        body += f"\n…… 还有 {len(rows) - len(shown)} 个没列出来"

    if kind == "after":
        out += f"本轮 AI 改过 {len(rows)} 个文件(相对轮前基线):\n{body}\n\n"
        if len(rows) <= _MAX_LIST:
            out += _restore_hint(
                shadow, parent, rows,
                "恢复本轮之前(只动下面这些文件,工作区里别的都不碰):") + "\n\n"
        else:
            out += "改动太多,没给整条恢复命令 —— 照上面的清单挑文件,自己拼 restore。\n\n"
    elif kind == "before":
        out += (
            f"这是某一轮的轮前基线:这 {len(rows)} 个文件的变化来自你或别的进程,"
            f"不是 AI。\n{body}\n\n"
            f"回滚 AI 的改动请挑 after: 快照;这条不要动 —— 它正是 AI 动手前的样子。\n\n")
    else:
        out += (
            f"这是退出兜底(或旧版自动快照):相对上一张有 {len(rows)} 个文件变化,"
            f"里面可能混着你手改的内容。\n{body}\n\n")
        if len(rows) <= _MAX_LIST:
            out += _restore_hint(
                shadow, parent, rows,
                "恢复到这张之前(先核对清单,别把你自己改的也带回去):") + "\n\n"
        out += "只想撤 AI 的某一轮,挑那条 after: 更准。\n\n"
    return out + _footer(shadow)


@command(
    "/snap",
    "查看工作区的每轮快照(自动拍的时点版本,可恢复;在会话目录的影子仓库里,不碰你自己的 git)",
    usage=(
        "/snap               最近 20 张快照(每轮一对:before 是 AI 动手前的基线,after 是改完的样子)\n"
        "                    /new 之后默认只看重置之后的新快照\n"
        "/snap all           全部快照(含 /new 之前的;最多 100 张)\n"
        "/snap diff          上次快照之后工作区又变了什么 —— 你手改的、别的进程写的,都在这儿现形\n"
        "/snap <快照号>       那张改了哪些文件;after: 的会附上**只动这些文件**的恢复命令\n"
        "恢复命令为什么不是 restore -- . :那样会把你手改的也一起抹掉,快照分不出谁是谁。"
    ),
    hidden_from_model=True,
)
def cmd_snap(c: Context) -> str:
    from .. import snapshot

    sid = current_session_id()
    shadow = snapshot.shadow_dir(sid)
    args = (c.args or "").strip().lower()

    if args == "diff":
        r = snapshot.run_git(sid, "status", "--porcelain")
        if r is None:
            return f"本会话还没有快照。仓库位置:{shadow}"
        if r.returncode != 0:
            return f"git status 失败(exit {r.returncode}):\n{(r.stderr or '').strip()}"
        if not r.stdout.strip():
            return "自上次快照以来,工作区没有任何变化(排除清单里的除外)。"
        return "自上次快照以来的变化(相对最近一张快照):\n" + r.stdout.strip() + \
            "\n\n" + _footer(shadow)

    if args and _HASH.match(args):
        return _view(snapshot, sid, shadow, args)

    show_all = args == "all"
    if args and not show_all:
        return ("参数不对:/snap 看清单,/snap all 看全部(含重置前),/snap diff 看快照之后的变化,"
                "/snap <快照号> 看那一张的改动(快照号从清单里抄)。")

    # 默认从最近一次「会话重置」之后看起;快照本身不删,/snap all 仍能翻到旧的。
    base = "" if show_all else _reset_mark(snapshot, sid)
    rng = f"{base}..HEAD" if base else "HEAD"
    r = snapshot.run_git(sid, "log", "-n", "100" if show_all else "20",
                         "--pretty=format:%h  %ad  %s", "--date=format:%m-%d %H:%M", rng)
    if r is None:
        return f"本会话还没有快照。仓库位置:{shadow}(每轮结束自动拍)"
    if r.returncode != 0:
        return f"git log 失败(exit {r.returncode}):\n{(r.stderr or '').strip()}"
    if not r.stdout.strip():
        if base:
            return ("会话重置之后还没有新快照(重置前的旧快照还在,/snap all 可看)。\n\n"
                    + _footer(shadow))
        return f"快照仓库是空的(工作区还没有内容,或全在排除清单里)。仓库位置:{shadow}"
    title = "全部快照(新的在上,最多 100 张)" if show_all else "最近 20 张快照(新的在上)"
    if base and not show_all:
        title += ";更早的用 /snap all"
    return title + ":\n" + r.stdout.strip() + "\n\n" + _footer(shadow)
