"""/ops:翻 AI 的操作账 —— 本会话里它(主 agent 和每个子 agent)动过哪些文件。

这条指令是**用户私有的**(hidden_from_model,注册时就不进模型的系统提示词):
账本是用户核对用的,不是给模型表演用的。它自己的文件工具也够不到这份账
(sessions/ 在工作区外),两头都干净。
"""
from __future__ import annotations

from . import Context, command
from .. import ops
from ..session import current_session_id

# 默认给最近多少条。全量可能上千行,默认只看尾巴,要全量有 all。
DEFAULT_LIMIT = 50

# 动作怎么读给人看。账是给用户翻的,别让他对着一堆英文猜。
_MODE_LABEL = {"read": "读", "write": "写", "delete": "删", "restore": "还原"}


def _fmt_size(n) -> str:
    return "?" if n is None else f"{n} B"


def _fmt_path(item: dict) -> str:
    mode = _MODE_LABEL.get(item.get("mode"), item.get("mode", "?"))
    text = f"{item['p']}  {mode}"
    if item.get("mode") == "write":
        before, after = item.get("before"), item.get("after")
        # 新建/覆盖一眼要能分出来:before 是 None 就是凭空建的
        text += f"  ({'新建' if before is None else _fmt_size(before)} -> {_fmt_size(after)})"
    elif item.get("mode") == "delete":
        text += f"  (原 {_fmt_size(item.get('before'))})"
    return text


@command(
    "/ops",
    "查看 AI 在本会话动过哪些文件(操作审计,含子 agent;只覆盖文件读写删,不含网络/VM/容器)",
    usage=(
        "/ops               最近 50 条(时间正序)\n"
        "/ops <条数>         看最近这么多条,如 /ops 200\n"
        "/ops <路径片段>     只看动过含这个片段的路径的记录,如 /ops reports/\n"
        "/ops all            全部记录(可能很长)"
    ),
    hidden_from_model=True,
)
def cmd_ops(c: Context) -> str:
    sid = current_session_id()
    args = (c.args or "").strip()
    limit = DEFAULT_LIMIT
    frag = ""
    if args.lower() == "all":
        limit = 0
    elif args.isdigit():
        limit = int(args)
    else:
        frag = args

    entries = ops.read_entries(sid)
    show_all = args.lower() == "all"
    # 默认只看最近一次「会话重置」之后的账。账本本身不删 —— /ops all 是完整历史。
    cut = 0
    if not show_all:
        for i, e in enumerate(entries):
            if e.get("event") == "reset":
                cut = i + 1
        entries = entries[cut:]
    total = len(entries)
    if frag:
        entries = [e for e in entries
                   if any(frag in it.get("p", "") for it in e.get("paths", []))]

    # 浏览器动作单独一本账(browser.jsonl):它不是文件路径 schema,不塞进上面的
    # ops 条目里。只显示最近一段,免得把文件账淹没;完整记录看日志文件本身。
    try:
        from ..tools import browser as browser_tool
        browser_entries = browser_tool.read_browser_entries(sid)
    except Exception:  # noqa: BLE001 - 读不到浏览器账不该影响 /ops
        browser_entries = []

    if not entries and not browser_entries:
        scope = f"(含「{frag}」的)" if frag else ""
        when = "自上次重置以来" if cut else "本会话"
        tip = "重置前的旧账用 /ops all 查。" if cut else ""
        return f"{when}还没有 AI 动文件的记录{scope}。\n{tip}日志位置:{ops.ops_file(sid)}"

    if entries:
        shown = entries if limit == 0 else entries[-limit:]
        when = "自上次重置以来共" if cut and not show_all else "共"
        head_line = f"{when} {total} 条,显示最近 {len(shown)} 条(时间正序)。"
        if cut and not show_all:
            head_line += "更早的用 /ops all。"
        lines = [head_line + f"日志位置:{ops.ops_file(sid)}", ""]
        for e in shown:
            if e.get("event") == "reset":
                lines.append("———— 会话重置 ————")
                continue
            head = f"{e.get('ts', '?')}  {e.get('who', '?'):<5}  {e.get('tool', '?')}"
            if not e.get("ok", True):
                head += f"  失败:{e.get('err', '')}"
            lines.append(head)
            for it in e.get("paths", []):
                lines.append(f"    {_fmt_path(it)}")
    else:
        scope = f"(含「{frag}」的)" if frag else ""
        when = "自上次重置以来" if cut else "本会话"
        lines = [f"{when}还没有 AI 动文件的记录{scope}。",
                 f"日志位置:{ops.ops_file(sid)}"]

    if browser_entries:
        recent = browser_entries[-20:]
        lines.append("")
        lines.append(f"浏览器动作(共 {len(browser_entries)} 条,显示最近 {len(recent)} 条):")
        for b in recent:
            head = f"  {b.get('ts', '?')}  {b.get('action', '?')}"
            if b.get("url"):
                head += f"  {b.get('url')}"
            if b.get("ref"):
                head += f"  ref={b.get('ref')}"
            if b.get("name"):
                head += f" ({b.get('name')})"
            if b.get("tab") is not None:
                head += f"  tab={b.get('tab')}"
            if b.get("path"):
                head += f"  -> {b.get('path')}"
            if not b.get("ok", True):
                head += f"  失败:{b.get('err', '')}"
            lines.append(head)
    return "\n".join(lines)
