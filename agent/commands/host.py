"""/hostshell:用户给宿主机命令划授权范围。

**这条指令是用户私有的开关**:模式、可写目录、网络、审查,全在这里定;工具参数和
记忆都改不了它。所以它不做 hidden_from_model —— 模型知道有这个指令,用户在需要时
才会被它提醒去开。
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from . import Context, command
from ..core import ROOT
from ..hostguard import audit, jobs
from ..hostguard import envelope as he
from ..hostguard import shells


def _sync_info(messages: list[dict]) -> None:
    """把系统提示词里那段宿主机事实同步成当前信封。

    它是一条独立的 system 消息,**放在所有 system 消息的最后**;改模式时原地换掉。
    不重建整份系统提示词:那会连角色、工具指南、技能清单一起动,前缀缓存全失效。
    """
    section = he.prompt_section()
    prefix = "# 宿主机命令"
    indexes = [
        i for i, m in enumerate(messages)
        if m.get("role") == "system" and str(m.get("content", "")).startswith(prefix)
    ]
    if section:
        item = {"role": "system", "content": section}
        if indexes:
            messages[indexes[0]] = item
            for i in reversed(indexes[1:]):
                del messages[i]
        else:
            messages.append(item)
    else:
        for i in reversed(indexes):
            del messages[i]


def _status(env: he.Envelope) -> str:
    spec = shells.detect()
    running = sum(1 for j in jobs.list_current(limit=500) if j.running())
    lines = [
        f"宿主机命令:{env.mode}",
        f"平台:{spec.label}({spec.dialect})",
        f"授权范围:{env.describe()}",
        f"后台命令:{running} 个运行中",
        "",
        "模式说明:",
        "  off      关闭",
        "  manual   每条非只读命令都由你确认;拒绝的命令不执行(默认)",
        "  auto     自动跑:规则 + AI 审查;拒绝会直接返回给 agent,不会停下来等你",
        "  trusted  只保留硬拒和授权信封,不再逐条审查",
        "",
        "命令:",
        "  /hostshell manual|auto|trusted   切换模式",
        "  /hostshell off                   关闭(并停掉后台命令)",
        "  /hostshell dirs <路径;[路径]>     设置可写目录(替换已有的)",
        "  /hostshell dirs add <路径;[路径]> 追加可写目录(保留已有的)",
        "  /hostshell dirs reset            恢复为工作区",
        "  /hostshell network on|off        允许/禁止联网命令(进入 auto/trusted 时默认打开)",
        "  /hostshell review on|off         auto 模式下是否启用 AI 审查",
        "  /hostshell jobs                  列出本会话的后台命令",
        "  /hostshell out <id> [行数]        查看某个后台命令的输出",
        "  /hostshell kill <id>             停止某个后台命令",
        "  /hostshell log [条数]            查看最近的宿主机命令审计",
    ]
    return "\n".join(lines)


def _log(args: str) -> str:
    try:
        limit = int(args) if args.strip() else 20
    except ValueError:
        limit = 20
    entries = audit.read(max(1, min(limit, 500)))
    if not entries:
        return f"还没有宿主机命令记录。\n日志位置:{audit.audit_file()}"
    lines = [f"最近 {len(entries)} 条宿主机命令记录(时间正序):"]
    for e in entries:
        head = f"{e.get('ts', '?')} [{e.get('mode', '?')}] {e.get('verdict', '?')}"
        if e.get("job_id"):
            head += f" {e['job_id']}"
        if e.get("decision"):
            head += f" ({e['decision']})"
        lines.append(head)
        cmd = str(e.get("command", "")).replace("\n", " ⏎ ")
        lines.append(f"  命令:{cmd[:300]}")
        if e.get("reason"):
            lines.append(f"  说明:{e['reason'][:300]}")
        if e.get("exit") is not None:
            lines.append(f"  退出码:{e['exit']}  用时:{e.get('elapsed', '?')}s")
    lines.append(f"完整日志:{audit.audit_file()}")
    return "\n".join(lines)


@command(
    "/hostshell",
    "设置 agent 在本机(宿主机)执行命令的授权范围与审查模式",
    usage=(
        "/hostshell                       查看当前模式与授权范围\n"
        "/hostshell manual|auto|trusted   切换模式(off 关闭)\n"
        "/hostshell dirs <路径;[路径]>     设置可写目录(替换已有的),多个用 ; 分隔\n"
        "/hostshell dirs add <路径;[路径]> 追加可写目录(保留已有的),多个用 ; 分隔\n"
        "/hostshell dirs reset            恢复为工作区\n"
        "/hostshell network on|off        允许/禁止联网命令(进入 auto/trusted 时默认打开)\n"
        "/hostshell review on|off         auto 模式下是否启用 AI 审查\n"
        "/hostshell jobs                  列出本会话的后台命令\n"
        "/hostshell out <id> [行数]        查看某个后台命令的输出\n"
        "/hostshell kill <id>             停止某个后台命令\n"
        "/hostshell log [条数]            查看最近的宿主机命令审计\n"
        "\n"
        "auto 模式不会停下来等你:规则或审查拒绝时,命令直接不执行,理由返回给 agent。\n"
        "trusted 模式不再逐条审查,但硬拒规则(通配符删除、写系统目录、凭据、持久化等)\n"
        "和授权信封仍然生效。\n"
        "网络默认跟随模式:进 auto/trusted 时自动打开,想收窄再用 /hostshell network off。\n"
        "装包、构建这类「和你请求有关但这个环境做起来是什么后果」的判断交给 AI 审查器\n"
        "(auto 模式);静态规则只认写法上就危险的命令。"
    ),
    hint=(
        "用户想让你在这台机器(宿主机)上执行命令、或要调整宿主机授权范围时。"
        "建议用户时写全子命令,不要自己发明写法:"
        "`/hostshell manual|auto|trusted` 切模式;"
        "`/hostshell dirs add <绝对路径>` 追加可写目录(多个用 ; 分隔,保留已有目录);"
        "`/hostshell dirs <绝对路径>` 是替换已有目录(只保留工作区+本次路径);"
        "`/hostshell dirs reset` 恢复为只允许工作区;"
        "`/hostshell network on|off` 联网开关;`/hostshell review on|off` 审查开关;"
        "`/hostshell jobs`、`/hostshell out <id>`、`/hostshell kill <id>` 管后台命令。"
    ),
)
def cmd_hostshell(c: Context) -> str:
    env = he.current()
    parts = (c.args or "").strip().split(None, 1)
    action = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""

    if not action:
        return _status(env)

    if action == "off":
        # 关了就按 off 的默认把网络也落下,状态页不会出现「已关闭;网络:开」。
        he.set_envelope(replace(env, mode="off", network=he.network_default("off")))
        _sync_info(c.messages)
        # 关掉宿主机命令却留着一堆后台进程,等于关了个寂寞 —— 一并停掉。
        stopped = jobs.clear_all()
        note = f"已停止 {stopped} 个后台命令。" if stopped else ""
        return "宿主机命令已关闭。" + note
    if action in ("manual", "auto", "trusted"):
        # **网络跟随模式**:auto/trusted 一进来就把网络打开 —— 用户开这个模式的意思
        # 就是「这些活你去干」,而干活大多要联网。想收窄再 `/hostshell network off`。
        # 但 `.env` 里显式设了 `HOST_SHELL_NETWORK` 就按它(见 envelope.network_default),
        # 否则「显式关闭」会被一次模式切换悄悄推翻。
        new = he.set_envelope(replace(
            env, mode=action, network=he.network_default(action)))
        _sync_info(c.messages)
        if action in ("auto", "trusted") and not new.network:
            net_note = ("网络保持关闭(HOST_SHELL_NETWORK 指定了默认值);"
                        "要用就 /hostshell network on。\n")
        elif action in ("auto", "trusted"):
            net_note = "网络已随模式打开;要收窄用 /hostshell network off。\n"
        else:
            net_note = ""
        if action == "trusted":
            return (
                "宿主机命令已切到 trusted。\n"
                "注意:未命中硬拒规则的命令会**直接执行**,不再逐条确认或审查 ——\n"
                "包括装包这类静态规则不再按工具名拦截、只在 auto 下交给审查器的操作。\n"
                "授权信封仍然生效:授权目录外的写入会被拒。\n"
                + net_note + new.describe()
            )
        if action == "auto" and not new.review:
            return ("宿主机命令已切到 auto,但 AI 审查是关闭的 —— 未分类命令会被拒绝。\n"
                    "要放行灰区命令,用 /hostshell review on。\n" + net_note + new.describe())
        return f"宿主机命令已切到 {action}。\n{net_note}{new.describe()}"
    if action == "dirs":
        if arg.lower() == "reset":
            new = he.set_envelope(replace(env, allow_dirs=(ROOT,)))
            _sync_info(c.messages)
            return f"可写目录已恢复为工作区:{ROOT}"
        # `dirs add <路径>` 在已有目录上追加;不带 add 的 `dirs <路径>` 是替换。
        parts = arg.strip().split(None, 1)
        add = bool(parts) and parts[0].lower() == "add"
        if add:
            body = parts[1] if len(parts) > 1 else ""
        else:
            body = arg
        body = body.replace("\n", ";")
        raw = [p.strip() for p in body.split(";") if p.strip()]
        if not raw:
            if add:
                return "用法:/hostshell dirs add <路径;[路径]>,多个用 ; 分隔"
            return ("用法:/hostshell dirs <路径;[路径]>,或 /hostshell dirs add <路径>、"
                    "/hostshell dirs reset")
        dirs = []
        bad = []
        for item in raw:
            try:
                p = Path(item).expanduser().resolve()
            except (OSError, RuntimeError):
                bad.append(item)
                continue
            if p.is_dir():
                dirs.append(p)
            else:
                bad.append(item)
        if bad:
            return ("这些路径不存在或不是目录,一个都没改:"
                    + "、".join(str(x) for x in bad))
        # 工作区永远保留 —— 不管是替换还是追加,都不会把工作区换掉。
        root = ROOT.resolve()
        if add:
            merged = [root] + [d for d in env.allow_dirs if d != root]
            for d in dirs:
                if d not in merged:
                    merged.append(d)
            verb = "追加"
        else:
            merged = [root] + [d for d in dirs if d != root]
            verb = "设置"
        new = he.set_envelope(replace(env, allow_dirs=tuple(merged)))
        _sync_info(c.messages)
        return f"可写目录已{verb}:{new.describe()}"
    if action == "network":
        if arg.lower() not in ("on", "off"):
            return "用法:/hostshell network on|off"
        new = he.set_envelope(replace(env, network=(arg.lower() == "on")))
        _sync_info(c.messages)
        return f"网络已{'开启' if new.network else '关闭'}。\n{new.describe()}"
    if action == "review":
        if arg.lower() not in ("on", "off"):
            return "用法:/hostshell review on|off"
        new = he.set_envelope(replace(env, review=(arg.lower() == "on")))
        _sync_info(c.messages)
        return f"AI 审查已{'开启' if new.review else '关闭'}。\n{new.describe()}"
    if action == "jobs":
        items = jobs.list_current()
        if not items:
            return ("本会话没有后台命令。agent 用 host_shell(background=true) 启动的"
                    "常驻命令会出现在这里。")
        return ("本会话的后台命令(旧 → 新):\n"
                + "\n".join(jobs.describe(j) for j in items)
                + "\n\n看输出:/hostshell out <id>;停止:/hostshell kill <id>。")
    if action == "out":
        parts = arg.split()
        if not parts:
            return "用法:/hostshell out <id> [行数]"
        job = jobs.get(parts[0])
        if job is None:
            return f"当前会话没有 {parts[0]} 这个后台命令。用 /hostshell jobs 看现有任务。"
        try:
            rows = int(parts[1]) if len(parts) > 1 else 80
        except ValueError:
            rows = 80
        return jobs.log_text(job, lines=rows)
    if action == "kill":
        if not arg:
            return "用法:/hostshell kill <id>"
        return jobs.kill_id(arg.split()[0])
    if action == "log":
        return _log(arg)
    return "不认识的子命令。\n\n" + _status(env)
