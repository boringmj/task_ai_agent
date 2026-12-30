"""查看类指令(token 用量、指令清单)与退出。"""
from __future__ import annotations

from . import Context, all_commands, command, lookup


@command(
    "/tokens",
    "查看当前上下文用了多少 token:占模型上限的百分比、本轮输出、缓存命中,以及本会话累计。",
    usage="""
/tokens          看用量。
                三段口径:上下文(现在有多大)、本轮(这句话花了多少)、
                本会话(一共花了多少)。一轮里每调一次工具就多发一次请求,
                所以"本轮"是那几次之和,不是最后那一次。
""",
    hint="用户问「用了多少 token / 上下文满了吗」,或你想确认还有多少空间时。",
)
def cmd_tokens(ctx: Context) -> str:
    from ..llm import usage_detail
    return usage_detail()


@command(
    "/help",
    "列出所有可用的终端指令及一句话作用;带指令名则打出那一条的详细用法。",
    usage="""
/help            列出全部指令(只有名字和一句话作用)。
/help <指令>     看那一条的详细用法,如 /help subtasks。
                带不带前导斜杠都行,别名也认(/help quit 会打 /exit)。
""",
    hint="用户问「有哪些指令 / 能敲什么 / 这个指令怎么用」时。",
)
def cmd_help(ctx: Context) -> str:
    """指令清单 / 单条详情。**用户问「怎么用」时答不上来,代价比多打几行大得多。**"""
    want = (ctx.args or "").strip()
    if want:
        entry = lookup(want)
        if entry is None:
            names = "、".join(n for n, *_ in all_commands())
            return f"没有名为 {want} 的指令。可用:{names}\n(想找哪条就 /help <指令名>)"
        name, desc, _hint, aliases, usage = entry
        lines = [f"{name} —— {desc}"]
        if aliases:
            lines.append(f"别名:{aliases}")
        lines += ["", "用法:", usage]
        return "\n".join(lines)

    lines = ["可用指令(敲 /help <指令> 看详细用法):", ""]
    for name, desc, _hint, aliases, _usage in all_commands():
        # 别名直接跟在名字后面 —— 用户找的往往是"那个 /new 是干嘛的",而不是新名字
        alias_note = f"(别名 {'、'.join(aliases.split('、'))})" if aliases else ""
        lines.append(f"  {name} {alias_note}".rstrip())
        lines.append(f"      {desc}")
    return "\n".join(lines)


_VERBOSE_LEVELS = {
    "quiet": ("安静", False, False, 160),
    "think": ("思考", True, False, 160),
    "full": ("全部", True, True, 0),
}
_VERBOSE_ALIASES = {
    "quiet": "quiet", "安静": "quiet", "0": "quiet", "off": "quiet",
    "think": "think", "思考": "think", "1": "think",
    "full": "full", "全部": "full", "2": "full", "verbose": "full",
}


def _verbose_level() -> str:
    """按当前的模块开关反推档位(用户可能直接用环境变量设过)。"""
    from .. import llm, loop
    if not getattr(llm, "REASONING_VERBOSE", False) and \
            not getattr(loop, "PRETHINK_VERBOSE", False):
        return "quiet"
    if getattr(loop, "PRETHINK_VERBOSE", False):
        return "full"
    return "think"


def _set_verbose_level(level: str) -> None:
    """改档位。**要改所有读过这些常量的模块** —— 它们都是导入时抓到本模块属性里的,
    只改 core 的那一份,屏幕上不会有任何变化。"""
    from .. import cli, core, llm, loop, ui
    _label, reasoning, prethink, limit = _VERBOSE_LEVELS[level]
    core.REASONING_VERBOSE = reasoning
    core.PRETHINK_VERBOSE = prethink
    llm.REASONING_VERBOSE = reasoning
    loop.PRETHINK_VERBOSE = prethink
    cli.REASONING_VERBOSE = reasoning
    cli.PRETHINK_VERBOSE = prethink
    ui.TOOL_ARGS_LIMIT = limit


@command(
    "/verbose",
    "控制终端刷多少:思考正文、前置思考、工具参数。默认「安静」;嫌刷屏或想看推理时调。",
    usage="""
/verbose             看当前档位。
/verbose 安静        思考只留「* 思考中...」,前置思考只留一行,工具参数截到 160 字(默认)。
/verbose 思考        额外把模型思考逐字打出来;前置思考仍只留一行。
/verbose 全部        再加上前置思考全文;工具参数只受终端宽度限制。
                    完整参数始终在 /ops 的账里,屏幕上只占一行。
                    也能写 quiet / think / full 或 0 / 1 / 2。
                    这只影响屏幕;前置思考本身还要 PRETHINK=1 才会运行。
""",
    hint="用户嫌屏幕上字太多、或在问「怎么看模型在想什么」时,可以建议他用这个。",
)
def cmd_verbose(ctx: Context) -> str:
    want = (ctx.args or "").strip().lower()
    if not want:
        level = _verbose_level()
        label = _VERBOSE_LEVELS[level][0]
        return (f"当前:{label}\n"
                "  安静 —— 思考/前置思考只留一行,工具参数截到 160 字(默认)\n"
                "  思考 —— 额外逐字打出模型思考\n"
                "  全部 —— 再加上前置思考全文;工具参数只受终端宽度限制\n"
                "用法:/verbose 安静|思考|全部")
    level = _VERBOSE_ALIASES.get(want)
    if level is None:
        return "不认识的档位。用法:/verbose 安静|思考|全部(或 quiet/think/full)。"
    _set_verbose_level(level)
    label = _VERBOSE_LEVELS[level][0]
    return f"已切到「{label}」。只影响屏幕显示,不影响功能是否运行。"


@command(
    "/effort",
    "查看或切换当前主 agent 的思考强度(档位随模型而定,如 none/low/high/max)。",
    usage="""
/effort                 看当前模型、当前档位和该模型支持的档位。
/effort <档位>          切换主 agent 的思考强度,立即生效(下一轮请求带上 reasoning_effort)。
                        默认模型支持 none / low / high / max(none 关闭思考);
                        不同模型支持哪些档位由 MODEL_EFFORTS 配置,
                        没单独配置时回退到 SUBAGENT_EFFORTS。
                        只影响主 agent 及之后继承该设置的子 agent;
                        退出重启后回到 .env 的 REASONING_EFFORT 设置。
""",
    hint="用户觉得简单请求太慢(可降档)或硬任务推理不够深(可升档),"
         "或在问当前模型思考强度时,可以建议他用这个指令。",
)
def cmd_effort(c: Context) -> str:
    from .. import core, ctx as agent_ctx, llm
    me = agent_ctx.current()
    model = getattr(me, "model", "") or core.MODEL
    levels = tuple(core.efforts_for_model(model))
    current = llm.active_effort()
    want = (c.args or "").strip().lower()
    if not want:
        shown = current or "未显式设置(请求不发送 reasoning_effort,由服务端默认;DeepSeek 默认 high)"
        return (f"当前模型:{model}\n"
                f"当前思考强度:{shown}\n"
                f"该模型可用档位:{' / '.join(levels) or '(无)'}\n"
                f"用法:/effort <档位>")
    if want not in levels:
        return (f"模型 {model} 不支持思考强度 {want!r}。"
                f"可用档位:{' / '.join(levels) or '(无)'}。")
    me.reasoning_effort = want
    core.REASONING_EFFORT = want
    llm.REASONING_EFFORT = want
    note = "(会关闭思考模式)" if want == "none" else ""
    return f"主 agent 思考强度已切到 {want}{note}。下一轮请求生效;重启后回到 .env 的设置。"


@command(
    "/exit",
    "退出程序。",
    usage="""
/exit            退出。等价于裸敲 exit 或 quit。
/quit            同上(旧名,等价)。
退出前会把还在跑的子 agent 收拢掉;正在跑的那一轮不会替你写完。
""",
    hint="用户表示聊完了、想关掉时,可以提醒他敲这个(或它的别名 /quit)。"
         "但别在用户没说要结束时主动建议退出。",
    aliases=("/quit",),
)
def cmd_exit(ctx: Context) -> str:
    """退出程序:只声明「用户要退出」这个事实,真正结束 REPL 是 cli 那边的事。

    和 session_reset 同理 —— 指令的返回值只是要打印的文本,自己管不了循环。
    """
    ctx.events.add("exit")
    return "再见。"
