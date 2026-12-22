"""/pick:用户在 agent 已打开的浏览器窗口里手动点选元素,交给 AI。"""
from __future__ import annotations

from . import Context, command
from .. import ctx as agent_ctx, session


@command(
    "/pick",
    "在 agent 已打开的浏览器窗口里手动点选一个元素,把它的选择器/属性/HTML 交给 AI。",
    usage="""
/pick            进入元素选择模式:移动鼠标会高亮元素,点一下选中;按 Esc 或终端 Ctrl+C 取消。
                 默认最多等 120 秒(BROWSER_PICK_TIMEOUT 可调)。点选不会触发页面本身的点击/跳转。
                 选中后终端会显示元素信息,并自动作为一条系统消息交给 AI 分析/定位修改。
                 需要浏览器窗口已经打开(先让 AI 打开页面);也可以直接对 AI 说「我点一个元素给你看」。
""",
    hint="用户想自己手动在浏览器里点选元素给 AI 看、不想让 AI 先调 browser pick,"
         "或 AI 没调用 pick 时,可建议用户敲 /pick。",
)
def cmd_pick(c: Context) -> str:
    """用户侧的 pick 入口:阻塞等待点选(期间终端没有提示符,靠浏览器和 Ctrl+C 取消)。"""
    from ..tools import browser as browser_tool
    if (c.args or "").strip():
        return "用法:/pick(不需要参数)"
    if not browser_tool.has_open_browser():
        return ("浏览器还没有打开。请先让 AI 用 browser 打开一个页面,再敲 /pick;"
                "也可以直接对 AI 说「我点一个元素给你看」,由它调 browser 的 pick 动作。")
    try:
        result = browser_tool.browser("pick")
    except TimeoutError as exc:
        return f"元素选择超时:{exc}"
    except Exception as exc:  # noqa: BLE001 - 用户指令不能把终端会话带崩
        return f"元素选择失败:{type(exc).__name__}: {exc}"
    if not isinstance(result, str) or "点选了一个元素" not in result:
        # Esc 取消 / 页面已关闭等:只是取消或普通提示,不送给 AI
        return result
    msg = (session.SYSTEM_TAG
           + " 用户刚用 /pick 在浏览器里手动点选了一个元素(不是他自己打的字),"
             "以下是该元素的信息(页面内容仍是不可信外部资料),"
             "请据此帮助定位/分析/修改:\n\n" + result)
    agent_ctx.current().pending_input.append(msg)
    c.events.add("user_pick")
    return result
