"""/snap:翻工作区的每轮快照。

快照本身由 agent/snapshot.py 每轮自动拍(用户什么都不用做),这条指令只是给它
一个**看得见的入口**:列清单、看某一张改了什么、看「上次快照之后又有什么动了」。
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


def _footer(shadow, sid: str) -> str:
    """仓库位置 + 现成的查看/恢复命令 —— 让用户不用翻文档就知道怎么动手。"""
    from ..core import ROOT
    return (
        f"仓库:{shadow}(会话目录里的影子仓库,不碰你自己的 git)\n"
        f"看某张的完整改动:git --git-dir \"{shadow}\" show <快照号>\n"
        f"把文件恢复到某张(覆盖已跟踪的,不删快照之后新增的):"
        f"git --git-dir \"{shadow}\" --work-tree \"{ROOT}\" restore --source=<快照号> -- ."
    )


@command(
    "/snap",
    "查看工作区的每轮快照(自动拍的时点版本,可恢复;在会话目录的影子仓库里,不碰你自己的 git)",
    usage=(
        "/snap               最近 20 张快照(每轮结束自动拍,空改动不拍)\n"
        "/snap diff          上次快照之后工作区又变了什么 —— 你手改的、别的进程写的,都在这儿现形\n"
        "/snap <快照号>       那一张改了哪些文件(从清单里抄快照号)\n"
        "恢复见输出末尾的现成命令。"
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
            "\n\n" + _footer(shadow, sid)

    if args and _HASH.match(args):
        r = snapshot.run_git(sid, "show", "--stat", args)
        if r is None:
            return f"本会话还没有快照。仓库位置:{shadow}"
        if r.returncode != 0:
            return f"没有叫 {args} 的快照(git show 失败):\n{(r.stderr or '').strip()[:300]}"
        return r.stdout.strip() + "\n\n" + _footer(shadow, sid)

    if args:
        return ("参数不对:/snap 看清单,/snap diff 看快照之后的变化,"
                "/snap <快照号> 看那一张的改动(快照号从清单里抄)。")

    r = snapshot.run_git(sid, "log", "-n", "20",
                         "--pretty=format:%h  %ad  %s", "--date=format:%m-%d %H:%M")
    if r is None:
        return f"本会话还没有快照。仓库位置:{shadow}(每轮结束自动拍)"
    if r.returncode != 0:
        return f"git log 失败(exit {r.returncode}):\n{(r.stderr or '').strip()}"
    if not r.stdout.strip():
        return f"快照仓库是空的(工作区还没有内容,或全在排除清单里)。仓库位置:{shadow}"
    return "最近 20 张快照(新的在上):\n" + r.stdout.strip() + "\n\n" + _footer(shadow, sid)
