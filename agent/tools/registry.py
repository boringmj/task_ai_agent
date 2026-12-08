"""工具注册表:自动发现本包下的工具模块,收集工具函数与它们的 schema。

每个工具在**自己所在的模块**里,用 `@tool(description=..., parameters=...)` 声明自己的
描述与参数(也就是模型看到的提示词),不再集中到本文件里维护。
本模块在导入时自动扫描 agent/tools/ 下的所有模块并收集 —— 新增一个工具只要在对应域模块
里写函数 + 装饰器,不必回来改这里。

约定:模块名以下划线开头视为私有,不参与扫描;工具名默认取函数名,也可以在装饰器里用 name= 覆盖。
"""
from __future__ import annotations

import contextvars
import importlib
import json
import queue
import threading
from pathlib import Path

from .. import ctx, ops

_TOOL_FUNCS: dict[str, object] = {}   # 工具名 -> 实现函数
_TOOL_AGENTS: dict[str, tuple] = {}   # 工具名 -> 谁能调用(默认授权)
_TOOL_LONG_RUNNING: dict[str, bool] = {}   # 工具名 -> 是否按"长任务"执行(见 dispatch_interruptibly)
_TOOL_TOUCHES: dict[str, tuple] = {}  # 工具名 -> ((参数名, 动作), ...) —— 它声明自己碰了哪些路径
_TOOLS: list[dict] = []               # 全部工具的 JSON schema(发给模型看)


def tool(description: str, parameters: dict | None = None, name: str | None = None,
         agents: tuple = ("main",), long_running: bool = False,
         touches: tuple | None = None):
    """把一个函数登记为模型可调用的工具,并附上它的 JSON schema。

    description 写清楚"什么时候用它",模型选工具主要靠这段文字;parameters 是
    JSON Schema 形式的参数说明(缺省表示无参数工具)。

    `agents` 声明**默认谁能调用**,只认 `"main"` / `"sub"`。**默认只有主 agent** ——
    新加的工具必须显式写上 `agents=("main", "sub")` 子 agent 才拿得到。默认给宽的话,
    以后谁加了个能干重活(或危险活)的工具,子 agent 会一声不响地就有了;默认给窄,
    最坏的结果是子 agent 用不了、报错信息告诉它去找主 agent —— 这个方向的错好收拾。

    **注意:这不影响发给模型的工具表。** 那张表是全局固定的(见 TOOLS 的注释),
    这里的声明只在**调用时**判 —— 授权是动态的,工具表不能是。

    `long_running` 标的是"这个工具会阻塞好几秒到几分钟"。标了之后循环会把它放进
    工作线程、主线程轮询等待 —— 不这样的话,等待期间 Ctrl+C 在 Windows 上根本按不动
    (主线程卡在 C 调用里,中断出不来)。**只标真会久的**:每个工具一个线程,快工具不值得。

    `touches` 声明这个工具**碰了哪些路径参数**,供操作审计用(见 agent/ops.py):每项是
    (参数名, 动作) 对,动作认 read / write / delete / restore / scan。数组参数逐个记;
    **参数名在参数里找不到时,把它当字面路径**(给 remember 这种写死 .agent/memory.md
    的工具用)。scan 是「批量遍历」(grep/find/list):声明它只为过启动体检,**不进日志**
    —— 一次搜索几百条路径,记下来只会把真正的改动淹没。不声明(缺省 None)= 这个工具
    不碰文件,不参与审计;**直接碰文件的模块(fs/trash/memory)里的工具必须声明**,
    哪怕声明成 touches=()(见 _check_file_tools_declare_touches)。
    """
    def decorate(fn):
        tool_name = name or fn.__name__
        if tool_name in _TOOL_FUNCS:
            raise RuntimeError(f"工具名重复:{tool_name}(来自 {fn.__module__})")
        bad = [a for a in agents if a not in ("main", "sub")]
        if bad:
            raise RuntimeError(f"工具 {tool_name} 的 agents 里有不认识的角色 {'、'.join(bad)}")
        if touches is not None:
            for item in touches:
                if not (isinstance(item, tuple) and len(item) == 2
                        and isinstance(item[0], str) and item[1] in ops.MODES):
                    raise RuntimeError(
                        f"工具 {tool_name} 的 touches 声明不对:{item!r} —— "
                        f"每项要写成 (参数名, 动作),动作认 {'/'.join(ops.MODES)}")
            _TOOL_TOUCHES[tool_name] = tuple(touches)
        _TOOL_FUNCS[tool_name] = fn
        _TOOL_AGENTS[tool_name] = tuple(agents)
        _TOOL_LONG_RUNNING[tool_name] = bool(long_running)
        _TOOLS.append({
            "type": "function",
            "function": {
                "name": tool_name,
                "description": description,
                "parameters": parameters or {"type": "object", "properties": {}},
            },
        })
        return fn                      # 装饰器不改变函数本身,原有直接调用照常可用
    return decorate


def allowed(name: str, role: str) -> bool:
    """这个角色能不能调这个工具(**声明层面**的默认授权)。

    比这更细的授权不在这儿 —— 那些跟着**单次任务**走(这个子 agent 被给了写权限吗?
    允许碰 VM 吗?),由下面的 _TASK_GRANTS 判。
    """
    agents = _TOOL_AGENTS.get(name)
    return bool(agents) and role in agents


# 跟**单次任务**走的授权:按工具名前缀归类,值是一个"当前 agent 配不配用"的判断。
# 放在这儿而不是散进各工具模块,是因为这类判断必须**在调用前统一生效** —— 写进某个
# 工具函数内部的话,漏一个就是一条后门,而且谁也不会注意到。
_TASK_GRANTS = {
    # **主 agent 永远有** —— VM 是它自己管的东西(cli 启动时就在用 vm_status)。
    # 这条闸门拦的是子 agent:它们没有自己的机器,要用得由主 agent 在派活时开。
    "vm_": (lambda c: c.role == "main" or c.vm_grant,
            "这次的活没给你 VM 使用权。VM 是主 agent 和所有子 agent **共用的一台** —— "
            "要用就得由主 agent 明确开给你(派活时指定),不能自己拿。"
            "如果这个任务确实需要 VM,把它写进报告交由主 agent 决定。"),
}

# 可能改工作区文件、但**不走 touches 声明**的工具(容器里的代码、git rm/mv/checkout
# 改写的工作区、下载落盘、vm_pull 拉回来的文件)。快照的门控和轮前基线都靠
# "本轮会不会动文件"判断(见 _arms_snapshot / snapshot.pre_turn),这些不在这儿
# 登记的话,纯容器轮 / 纯 git 轮就永远不会被快照收进去。新增这类工具时**有意**加进来。
_MAY_WRITE_WORKSPACE = ("run_python", "run_command", "git", "download", "vm_pull")

# 会改工作区文件的动作。read/scan 不算 —— 读不触发快照。
_WRITE_MODES = ("write", "delete", "restore")


def _arms_snapshot(name: str) -> bool:
    """这次调用会不会**改**工作区:声明过的写/删/还原,或不走声明的写类工具族。"""
    if name in _MAY_WRITE_WORKSPACE:
        return True
    return any(mode in _WRITE_MODES for _arg, mode in _TOOL_TOUCHES.get(name, ()))


def _arm_snapshot() -> None:
    """给这一轮的门控置位,并在工具**执行之前**拍一张轮前基线。

    基线为什么必须在执行前拍:第一笔写要是和仓库现状混进同一张快照,事后 diff
    出来就是"全仓库都是 AI 新增的"—— 回滚时分不清哪些是自己的(见 snapshot.pre_turn)。
    延迟导入 snapshot:它反过来依赖 tools.git,顶层导入会绕成环。
    """
    ctx.current().file_ops_this_turn = True
    try:
        from .. import snapshot
        snapshot.pre_turn()
    except Exception:  # noqa: BLE001 - 安全网自己出问题不能带倒工具
        pass


def _grant_denied(name: str, c) -> str:
    """按任务走的授权检查。返回拒绝理由,没被拒就返回空串。"""
    for prefix, (ok, why) in _TASK_GRANTS.items():
        if name.startswith(prefix) and not ok(c):
            return why
    return ""


def _discover() -> None:
    """导入本包下所有工具模块,触发它们的 @tool 注册。"""
    pkg = __name__.rsplit(".", 1)[0]            # "agent.tools"
    here = Path(__file__).parent
    for path in sorted(here.glob("*.py")):
        if path.stem.startswith("_") or path.stem == Path(__file__).stem:
            continue
        importlib.import_module(f"{pkg}.{path.stem}")
    _check_no_private_tools()
    _check_file_tools_declare_touches()


# 直接碰工作区文件的模块。这里面的**每一个**工具都必须声明 touches(哪怕 touches=()
# —— 「我什么都不碰」也是一句要写下来的话,和 @command 的 usage 必填是同一个道理)。
# 以后新开一个会写文件的模块,得**有意**把名字加进来 —— 这正是要的效果:审计的盲区
# 只能靠显式扩大,不能靠没人注意悄悄漏进去。
_FILE_TOOL_MODULES = tuple(f"{__name__.rsplit('.', 1)[0]}.{m}" for m in ("fs", "trash", "memory"))


def _check_file_tools_declare_touches() -> None:
    """注册表体检:文件模块里的工具必须声明 touches,漏了启动就报错。

    审计只记**声明过**的调用 —— 一个能改文件的工具没声明,它的一切操作就都从
    /ops 里消失了,而且不会有任何报错。所以这道检查必须在启动时把漏声明的
    拦下来:漏声明 = 审计有盲区,这是要在加工具的当场发现的,不是等用户翻账时。
    """
    missing = sorted(
        tool_name for tool_name, fn in _TOOL_FUNCS.items()
        if fn.__module__ in _FILE_TOOL_MODULES and tool_name not in _TOOL_TOUCHES
    )
    if missing:
        raise RuntimeError(
            f"这些工具直接碰文件却没声明 touches:{missing} —— "
            f"在 @tool 里加 touches=...(各项写成 (参数名, 动作),动作认 {'/'.join(ops.MODES)};"
            f"批量遍历用 scan,什么都不碰写 touches=())。不声明,它们的所有操作都不会进 /ops。"
        )


def _check_no_private_tools() -> None:
    """注册表体检:工具名不该以下划线开头。

    抓的是**装饰器错位** —— 往 `@tool` 和它的 `def` 之间插辅助函数时,装饰器会落到辅助
    函数头上,原工具反过来变成裸函数。症状很隐蔽:某个天天在用的工具莫名从清单里消失,
    多出一个没人认识的私有名,模型还会照着那个错名字去调。

    这个坑踩过三次(vm_status、read_file、delete_file 各一次),每次都是靠人肉核对工具表
    才发现。项目里所有工具都是公开名,私有名只可能是辅助函数 —— 所以一条断言就能兜住。
    """
    bad = sorted(n for n in _TOOL_FUNCS if n.startswith("_"))
    if bad:
        raise RuntimeError(
            f"这些工具名以下划线开头:{bad} —— 几乎可以肯定是 @tool 装饰器落错了位置"
            f"(插辅助函数时被夹在了 @tool 和原 def 之间,把装饰器抢走了)。"
        )


_discover()

# 对外的只读视图(名字保持不变,loop/llm 无需改动)
TOOL_FUNCS = _TOOL_FUNCS
TOOL_AGENTS = _TOOL_AGENTS
# **全部**工具的 schema,不做任何裁剪 —— 主 agent 和每个子 agent 拿到的都是这一份。
#
# 为什么不让每个 agent 各拿一份自己的:
#   · 工具表是请求前缀的一部分,DeepSeek 的缓存按前缀命中。所有人用同一份,
#     第一个子 agent 把这个块焐热,后面 9 个直接命中(实测过:带上 tools 命中
#     6912 tokens,不带则 0)。按角色裁表 = 每人一份冷前缀,那是真花钱的地方。
#   · 反过来,**"谁能用什么"必须在调用时判** —— 授权是动态的(子 agent 能临时
#     向主 agent 申请权限),而工具表一旦在中途变了,整段对话的缓存全部失效。
# 一句话:**工具表不能是动态的,授权必须是动态的。**
TOOLS = _TOOLS


def dispatch(name: str, arguments: str) -> str:
    """执行工具。出错不崩溃,把错误信息回传给模型,它通常能自己改参数重试。"""
    func = TOOL_FUNCS.get(name)
    if func is None:
        return f"错误:不存在名为 {name} 的工具"

    # 授权在**调用时**判,而不是靠"没给它看就调不到" —— 模型完全可能凭记忆报出一个
    # 它没被授予的工具名。只裁 schema 而不在这儿拦,前面所有授权都只是装饰。
    me = ctx.current()
    if not allowed(name, me.role):
        who = "主 agent" if me.role == "main" else "子 agent"
        return (f"错误:你是{who},没有 `{name}` 这个工具。"
                f"换个你能用的工具,或者把这件事报告给主 agent 由它决定 —— 别硬凑。")
    denied = _grant_denied(name, me)
    if denied:
        return f"错误:{denied}"

    # 快照的「开工」要在**执行前**:先拍轮前基线,且失败时也可能已经写了一半 ——
    # 那一半正是需要快照的时候。判据见 _arms_snapshot。
    if _arms_snapshot(name):
        _arm_snapshot()

    # 审计在**授权通过之后、执行之前**开账:被拒的调用什么都没碰,不记;
    # 失败的调用照记 —— 报错前可能已经动了一半,那正是要查的时候。
    # 记账自身出任何问题都不影响工具(见 ops.begin 的说明)。
    audit = None
    try:
        args = json.loads(arguments)
        audit = ops.begin(name, _TOOL_TOUCHES.get(name), args)
        result = str(func(**args))
    except Exception as exc:  # noqa: BLE001 - 任何异常都应该反馈给模型
        if audit is not None:
            audit.fail(exc)
        return f"错误:{type(exc).__name__}: {exc}"
    except BaseException as exc:    # Ctrl+C / 系统退出:账照记,中断原样交上去
        if audit is not None:
            audit.fail(exc)
        raise
    if audit is not None:
        audit.done()
    return result


_LONG_POLL = 0.25       # 主线程多久回一次字节码(和 tasks.WAIT_POLL 一致)


def is_long_running(name: str) -> bool:
    """这个工具是不是标了 `long_running=True`(见 tool 的说明)。"""
    return _TOOL_LONG_RUNNING.get(name, False)


def dispatch_interruptibly(name: str, arguments: str) -> str:
    """在后台线程里执行工具,主线程轮询等待 —— 让 Ctrl+C 在等待期间能落地。

    **为什么需要**:Windows 上主线程阻塞在 C 调用(recv/wait)里时,KeyboardInterrupt
    要等那个调用返回才会抛出来。容器命令这类长等待会让终端看起来"死了",按 Ctrl+C
    也没反应(见 README 的「已知限制」)。把阻塞调用挪到工作线程、主线程每 0.25s 回一次
    字节码,中断就能及时落地。

    **ContextVar 不会跟着新线程走**(见 ctx.py 开头):必须把当前上下文复制过去,否则
    工具会在**默认上下文**里执行 —— 权限、输出前缀、VM 授权全丢。这是这里最容易被
    写错的一处。

    取消:主线程被中断后,如果工具在 ctx 上挂了 `cancel` 钩子(容器工具挂的是
    docker kill),就调它把后台的活停掉;然后**重新抛出** KeyboardInterrupt ——
    由上层决定"本轮中止",而不是把中断吞掉让模型继续往下做。
    """
    me = ctx.current()
    me.cancel_note = ""                  # 别让上一次的说明漏到这一次
    box: queue.Queue = queue.Queue()
    snapshot = contextvars.copy_context()

    def worker() -> None:
        try:
            box.put(("ok", snapshot.run(dispatch, name, arguments)))
        except BaseException as exc:     # noqa: BLE001 - 交给主线程处理
            box.put(("err", exc))

    threading.Thread(target=worker, daemon=True, name=f"tool-{name}").start()
    try:
        while True:
            # 跨线程取消(见 ctx.cancel_requested)。抛出来由下面的 except 统一收尾:
            # 先看结果是不是刚好回来了,再调 cancel 钩子,最后原样抛出。
            if ctx.cancel_requested():
                raise KeyboardInterrupt
            try:
                kind, value = box.get(timeout=_LONG_POLL)
            except queue.Empty:
                continue                 # 回到字节码 —— 中断在这里落地
            if kind == "ok":
                return value
            raise value
    except KeyboardInterrupt:
        # 结果可能刚好回来:先非阻塞看一眼,别把成功的结果误报成"已取消"。
        #
        # 注意 `raise` 的位置:不能写在 `except queue.Empty` 里面 —— 那样裸 `raise`
        # 重抛的是**Empty**(当前正在处理的异常),真实的 KeyboardInterrupt 就丢了。
        # 实测就是这么翻的:测试里收到的异常是 _queue.Empty。
        try:
            kind, value = box.get_nowait()
            arrived = True
        except queue.Empty:
            arrived = False
        if arrived:
            if kind == "ok":
                return value
            raise value
        cancel = getattr(me, "cancel", None)
        if callable(cancel):
            try:
                cancel()                 # 容器工具:docker kill;说明由钩子写进 cancel_note
            except Exception:            # noqa: BLE001 - 取消失败也别再抛一个异常出来
                pass
        raise
