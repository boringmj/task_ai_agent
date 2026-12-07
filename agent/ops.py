"""操作审计:AI 动过工作区里的哪些文件,一行一笔记在会话目录下。

**为什么记在会话目录而不是工作区**:账本不能放在被审计者手里 —— ops.jsonl 落在
sessions/<会话>/ 下,在工作区之外,模型的文件工具(safe_path 卡 ROOT)永远够不到它。

**为什么挂在 registry.dispatch**:主 agent 和每个子 agent 的每一次工具调用都过那
一个口,挂在那里就全覆盖,不用指望每个工具自己记得写 —— 漏一个工具就是漏一类操作,
而这类遗漏不会有任何报错,只会等用户翻账时发现少了一段。

**口径**:只记**碰了具体文件**的调用 —— 明确读一个文件(read_file)、写、删/移、还原。
grep / find / list 这类批量遍历**不记**:一次搜索就是几百条路径,记下来只会把真正的
改动淹没掉。网络、VM、容器也不记 —— 它们不改工作区文件;容器里跑的脚本写的文件,
由每轮快照兜底(见 agent/snapshot.py,那一层按树拍,不看声明)。

**这里只覆盖「声明过 touches 的工具调用」**。所以配套有一条启动体检(见 registry 的
_check_file_tools_declare_touches):fs / trash / memory 三个模块里的工具必须声明
touches,新加一个没声明的,启动直接报错 —— 审计的盲区要在启动时就暴露,不能等
事后翻账才发现。

**记账绝不能把工具搞挂**:下面每一步都包在 try 里,审计自身出任何问题都只等于
这一笔没记上,工具照常执行、照常返回。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

from . import ctx
from .core import ROOT

# 动作集。scan 是「批量遍历」—— 声明它是为了让启动体检过(如实说明这个工具
# 只读不写、且读法是扫描),但**不进日志**,理由见模块开头。
MODES = ("read", "write", "delete", "restore", "scan")

# 日志要落盘,主 agent 和几个子 agent 线程会同时写 —— 追加一行也得排队,
# 不然两行各写一半,整份账都读不回来。
_LOCK = threading.Lock()


def ops_file(sid: str) -> Path:
    """某个会话的操作日志文件。"""
    from .session import session_dir
    return session_dir(sid) / "ops.jsonl"


def session_id() -> str:
    """这笔账记到哪个会话名下(公开给 snapshot 用,两处必须是同一套归属逻辑)。

    子 agent 用**自己**的 ctx.session —— 它是被派出去那一刻的会话,/switch 换掉
    前台会话也不该把它的账挪走(挪了它干活的痕迹就和它的任务目录分了家)。
    主 agent 不带 session,现取「当前会话」—— 切了就是切了,跟着前台走才对。
    """
    me = ctx.current()
    if me.session:
        return me.session
    from . import session
    return session.current_session_id()


def _size(p: str):
    """按 ROOT 拼出目标,能取到文件大小就取,取不到(不存在/是目录/路径古怪)返回 None。"""
    try:
        target = ROOT / p
        if target.is_file():
            return target.stat().st_size
    except Exception:  # noqa: BLE001 - 取个大小而已,失败就当没有
        pass
    return None


class _Call:
    """一次工具调用的记账。begin 时建好,执行完 done / fail 二选一,只关一次。

    账在 close 时才落盘 —— 工具半路被 Ctrl+C 掐断且没走到任何一个 close 的,
    这笔就不记(那时 begin 还没写任何东西,不存在半笔账)。
    """

    def __init__(self, sid: str, who: str, tool: str, entries: list[dict]):
        self._sid = sid
        self._entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "who": who,
            "tool": tool,
            "paths": entries,
        }

    def _close(self, ok: bool, err: str = "") -> None:
        for item in self._entry["paths"]:
            if item["mode"] == "write":     # 只有写可能改变大小;删/移完目标就不在了,还原的目标不在参数里
                item["after"] = _size(item["p"])
        self._entry["ok"] = ok
        self._entry["err"] = err[:300]      # 工具报错可能很长,账上留个可认的尾巴就够
        _append(self._sid, self._entry)

    def done(self) -> None:
        self._close(True)

    def fail(self, exc: BaseException) -> None:
        self._close(False, f"{type(exc).__name__}: {exc}")


def begin(name: str, spec: tuple | None, args: dict) -> _Call | None:
    """dispatch 在执行工具之前调它。返回 None 表示这次调用不用记(没声明 touches、
    或声明里只有批量遍历、或参数里根本没有路径)。

    spec 是 @tool(touches=...) 里声明的 (参数名, 动作) 对。参数名取出来是字符串就记
    一条,是数组就逐个记;**参数里没有这个名字时,把名字本身当字面路径用** —— 这条
    是给「写死路径」的工具留的(如 remember 永远写 .agent/memory.md,它没有路径参数)。
    """
    if not spec:
        return None
    try:
        me = ctx.current()
        entries = []
        for argname, mode in spec:
            if mode not in MODES or mode == "scan":
                continue
            raw = args.get(argname, argname)
            if raw is None:                 # 参数明确给了 null(如 purge_trash 不带 name)= 没有具体路径
                continue
            values = [raw] if isinstance(raw, str) else (
                list(raw) if isinstance(raw, (list, tuple)) else [str(raw)])
            for p in values:
                if not isinstance(p, str) or not p.strip():
                    continue
                item = {"p": p, "mode": mode}
                if mode in ("write", "delete"):
                    item["before"] = _size(p)   # 新建前是 None;执行前先存,执行后就取不到了
                entries.append(item)
        if not entries:
            return None
        # 快照的门控不在这儿置位 —— 那件事在 registry.dispatch 里做(声明了写/删/
        # 还原的工具和写类工具族都走同一条判据,见 _arms_snapshot)。这里只管记账。
        return _Call(session_id(), me.task_id or "main", name, entries)
    except Exception:  # noqa: BLE001 - 审计是旁路,记账失败只等于这笔没记
        return None


def _append(sid: str, entry: dict) -> None:
    line = json.dumps(entry, ensure_ascii=False)
    with _LOCK:
        try:
            path = ops_file(sid)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001 - 同上:落盘失败不许影响工具
            pass


def mark_reset(sid: str) -> None:
    """在账上留一条「会话已重置」的分隔线。

    账本**不清** —— 它是「发生过什么」的证据,`/new` 不该把证据抹掉。但 `/ops`
    默认只显示最近一次重置之后的记录,新对话就不会一开张就看见一屏旧账;
    `/ops all` 仍然翻得到全部。
    """
    _append(sid, {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "who": "system",
        "tool": "/reset",
        "event": "reset",
        "paths": [],
        "ok": True,
        "err": "",
    })


def read_entries(sid: str) -> list[dict]:
    """读回某会话的全部操作日志(时间正序)。坏行跳过 —— 一行损坏不该挡住整份账。"""
    path = ops_file(sid)
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
