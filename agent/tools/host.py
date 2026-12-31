from __future__ import annotations

from .registry import tool

import os
import subprocess
import threading
import time
from pathlib import Path

from .. import ctx
from ..core import ROOT, clip_text
from ..hostguard import audit, jobs, paths, review as reviewer, shells
from ..hostguard.envelope import current as current_envelope
from ..hostguard.parse import analyze, dialect_hint
from ..hostguard.rules import ALLOW, BLOCK, DENY, REVIEW, evaluate, may_write, worst

# 单条命令的长度上限。超过这个长度的命令本身就可疑(也说明模型在硬凑一次调用),
# 而且会撑爆审查器和审计;直接在工具层拒绝。
try:
    HOST_MAX_COMMAND = int(os.environ.get("HOST_SHELL_MAX_COMMAND", "20000"))
except (TypeError, ValueError):
    # 配置写坏不该让整个 agent 在导入工具时崩掉;退回默认值。
    HOST_MAX_COMMAND = 20000
# 空话式 purpose。中文两个字就能表达目的(「清理」),所以不按长度一刀切,
# 只拦明显没信息量的和空白。
_VAGUE_PURPOSE = {"执行命令", "运行命令", "执行", "运行", "跑一下", "命令", "测试"}


def _deny(rule: str, reason: str, hint: str = "", env=None, extra: str = "") -> str:
    """统一的拒绝话术。**说清是哪条规则、为什么、怎么改** —— 模型改道靠这三样。"""
    # 用户也看得见:自动模式不停下来问,但"被拒了"不能只告诉模型。
    try:
        ctx.out().print(f"! 宿主机命令被拒绝({rule})", style="yellow", markup=False)
    except Exception:  # noqa: BLE001 - 打不出来不影响返回
        pass
    lines = [f"错误:宿主机命令被拒绝({rule})", f"原因:{reason}"]
    if hint:
        lines.append(f"建议:{hint}")
    if extra:
        lines.append(extra)
    if env is not None:
        lines.append(f"当前授权:{env.describe()}")
    return "\n".join(lines)


def _resolve_cwd(raw: str | None) -> Path:
    """`cwd` 默认工作区;相对路径按工作区解析。"""
    if not raw or not str(raw).strip():
        return ROOT
    text = str(raw).strip().strip('"\'')
    if text.startswith("~"):
        text = str(Path.home()) + text[1:]
    p = Path(text)
    if not p.is_absolute():
        p = ROOT / p
    return p.resolve(strict=False)


def _confirm_body(command: str, purpose: str, cwd: Path, findings, env, hint: str,
                  background: bool = False) -> str:
    numbered = "\n".join(f"  {i}| {line}" for i, line in enumerate(command.splitlines(), 1))
    rules = "\n".join(f"  - {f.rule} [{f.level}] {f.reason}" for f in findings) or "  (无)"
    parts = [
        f"授权范围:{env.describe()}",
        f"运行方式:{'后台常驻(工具托管,本进程退出时终止)' if background else '前台等待'}",
        f"工作目录:{cwd}",
        f"AI 自述:{purpose}",
        "命令:",
        numbered,
        "规则结论:",
        rules,
    ]
    if hint:
        parts.append(f"提示:{hint}")
    return "\n".join(parts)


def _ask_user(command: str, purpose: str, cwd: Path, findings, env, hint: str,
              background: bool = False) -> bool:
    """manual 模式的确认。没有确认钩子(非交互/测试)一律拒绝。"""
    confirm = getattr(ctx.current(), "confirm", None)
    if not callable(confirm):
        return False
    try:
        return bool(confirm(
            "宿主机命令需要确认",
            _confirm_body(command, purpose, cwd, findings, env, hint, background),
        ))
    except Exception:  # noqa: BLE001 - 确认环节出错不能当成"同意"
        return False


def _execute(spec: shells.ShellSpec, command: str, cwd: Path, timeout: float) -> tuple[int, str, str, float, bool]:
    """在全新进程里跑一条命令,返回 (退出码, stdout, stderr, 用时, 是否超时)。

    **每次都是新进程**:alias、函数、`cd` 都不残留,行为可复现、审计对得上。
    代价是 `cd x` 单独执行没有意义 —— 那正是我们想要的。
    """
    argv = shells.build_argv(spec, command)
    state = {"timeout": False}
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=shells.minimal_env(),
        **shells.popen_kwargs(),
    )

    def _kill() -> None:
        # 先看进程是不是已经自己退了:定时器和"刚好跑完"可能擦肩而过,那种情况
        # 不该把一次成功的命令报成超时。
        if proc.poll() is None:
            state["timeout"] = True
            shells.kill_tree(proc.pid)

    timer = threading.Timer(max(1.0, timeout), _kill)
    timer.daemon = True
    timer.start()

    me = ctx.current()
    old_cancel = me.cancel
    me.cancel = lambda: shells.kill_tree(proc.pid)
    start = time.time()
    try:
        out_b, err_b = proc.communicate()
    finally:
        timer.cancel()
        me.cancel = old_cancel
    elapsed = time.time() - start

    out = shells.strip_ansi(shells.decode_output(out_b))
    err = shells.strip_ansi(shells.decode_output(err_b))
    return proc.returncode, out, err, elapsed, state["timeout"]


def _format_result(code: int, out: str, err: str, elapsed: float,
                   timed_out: bool, env, spec: shells.ShellSpec) -> str:
    head = f"[宿主机命令] {spec.label} | 用时 {elapsed:.1f}s | 授权:{env.mode}"
    if timed_out:
        body = [f"{head}", f"超时被终止(上限 {env.timeout:.0f}s),进程树已清理。"]
        if out.strip():
            body.append("已产生的输出:")
            body.append(clip_text(out, env.max_output))
        return "\n".join(body)
    lines = [head, f"退出码:{code}"]
    if out.strip():
        lines.append("输出:")
        lines.append(clip_text(out, env.max_output))
    if err.strip():
        lines.append("stderr:")
        lines.append(clip_text(err, env.max_output))
    if not out.strip() and not err.strip():
        lines.append("(无输出)")
    return "\n".join(lines)


def _format_started(job: jobs.Job, env) -> str:
    """后台命令启动后的回执。**不要说「已完成」** —— 它才刚开始跑。"""
    life = (f"最长运行 {job.timeout:.0f}s" if job.timeout
            else "不限时(直到主动停止或本进程退出)")
    return "\n".join([
        f"[后台命令 {job.id}] 已启动,{life}。",
        f"工作目录:{job.cwd}",
        f"授权:{env.mode}",
        "它跑完会自动通知你;**不要反复 wait 或重复启动同一条命令**,先做别的事。",
        f"看输出:host_job(action=\"log\", job_id=\"{job.id}\")",
        f"停止:host_job(action=\"kill\", job_id=\"{job.id}\")",
        "注意:后台命令在本轮结束之后写的文件不在 /snap 快照范围内。",
    ])


def _record(command: str, purpose: str, cwd: Path, spec: shells.ShellSpec,
            env, findings, verdict: str, reason: str = "",
            evidence: str = "", decision: str = "", extra: dict | None = None) -> None:
    """落审计,并把这次调用记进会话历史(给审查器看序列)。"""
    me = ctx.current()
    try:
        hist = getattr(me, "host_history", None)
        if hist is not None:
            hist.append({"command": command, "verdict": verdict})
            del hist[:-20]
    except Exception:  # noqa: BLE001 - 旁路状态失败不影响主流程
        pass
    try:
        audit.record({
            "mode": env.mode,
            "command": command,
            "purpose": purpose,
            "cwd": str(cwd),
            "shell": spec.label,
            "rules": [{"rule": f.rule, "level": f.level, "reason": f.reason} for f in findings],
            "verdict": verdict,
            "reason": reason,
            "evidence": evidence,
            "decision": decision,
            **(extra or {}),
        })
    except Exception:  # noqa: BLE001
        pass


def _note_denial(command: str) -> int:
    """记一次拒绝,返回同一条命令(归一化后)被拒的次数。"""
    norm = " ".join(command.split()).lower()
    denied = getattr(ctx.current(), "host_denied", None)
    if denied is None:
        return 1
    denied.append(norm)
    del denied[:-50]
    return denied.count(norm)


@tool(
    agents=("main",),
    long_running=True,
    touches=(),
    description=(
        "在**宿主机**上执行一条命令(不在容器/VM 里)。**仅主 agent 可用** —— 子 agent 需要"
        "宿主操作时用 suspend 交给主 agent。"
        "\n\n**什么时候用**:只有容器或虚拟机做不到的宿主机操作才用它 —— 装在本机的工具链、"
        "Windows 服务/注册表/计划任务、已装软件、本地网络共享等。"
        "\n\n**不要用它做简单命令**:`ls`、`cat`、`grep`、`find`、查看/复制/统计文件这类"
        "容器里就有的操作,一律用 `run_command`/`run_python`。宿主机每条命令都要过静态规则"
        "和(自动模式下)AI 审查,慢且费钱;`ls` 和 `cat` 在宿主机上跑没有任何收益。"
        "\n\n规则:Windows 固定 PowerShell,Linux 固定 bash,没有 shell 参数;不要写 "
        "`bash -c`、`cmd /c`、`powershell -c` 嵌套。`purpose` 必填,一句话说明这条命令为"
        "用户的哪个请求服务;写「执行命令」这种空话会被拒。自动模式下拒绝**不会停下来等"
        "用户**,而是直接返回理由;不要换写法绕过,按提示改道或如实报告。"
        "\n\n会被直接拒绝的:通配符/变量删除(`rm -rf *`)、`git clean -fdx`、写入授权目录"
        "之外、写系统目录或 agent 自身目录、读取凭据、持久化、提权、下载执行、内联代码"
        "(`python -c`)、编码/动态执行。每条命令在全新进程里跑,`cd` 不会保留。"
        "\n\n**后台常驻**(开发服务器、监听进程、要跑很久的任务)用 `background=true`,"
        "工具会托管它的生命周期:你能用 `host_job` 看输出/停止,跑完会通知你;本进程"
        "退出时会被一并终止。**不要自己写 `Start-Process`/`nohup`/`&` 脱离进程** —— "
        "那样工具就管不到它了,会被拒绝。后台命令在本轮之后写的文件不在 `/snap` 快照里。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "要执行的命令。Windows 用 PowerShell 语法,Linux 用 bash 语法。",
            },
            "purpose": {
                "type": "string",
                "description": (
                    "一句话说明:这条命令是为了完成用户的哪个请求、为什么必须在宿主机上跑。"
                    "审查器会拿它和用户原话对照。"
                ),
            },
            "cwd": {
                "type": "string",
                "description": "工作目录;默认是工作区。auto 模式下必须在授权目录内。",
            },
            "timeout": {
                "type": "number",
                "description": (
                    "前台:超时秒数,默认 120,上限由信封决定。"
                    "后台:最长存活秒数;省略或不传 = 不限,直到主动停止或本进程退出。"
                ),
            },
            "justify": {
                "type": "string",
                "description": "被拒绝后补充说明,只能再试一次;不要用它绕过明确的规则拒绝。",
            },
            "background": {
                "type": "boolean",
                "description": (
                    "true = 后台常驻。用于开发服务器、监听进程、长任务;启动后立刻返回 id,"
                    "跑完会通知,可用 host_job 看输出/停止。不要用它跑普通短命令。"
                ),
            },
        },
        "required": ["command", "purpose"],
    },
)
def host_shell(command: str, purpose: str, cwd: str | None = None,
               timeout: float | None = None, justify: str | None = None,
               background: bool = False) -> str:
    env = current_envelope()
    if env.mode == "off":
        return ("错误:宿主机命令当前关闭。需要时让用户用 `/hostshell manual|auto|trusted`"
                "打开(默认是 manual);能用容器或虚拟机完成的命令不要走这里。")
    if ctx.current().is_sub:
        return "错误:host_shell 只给主 agent。子 agent 需要宿主机操作时,用 suspend 交给主 agent。"

    command = (command or "").strip()
    purpose = (purpose or "").strip()
    if not command:
        return _deny("HS-EMPTY-001", "命令为空", env=env)
    if len(command) > HOST_MAX_COMMAND:
        return _deny("HS-EXEC-004",
                     f"命令过长({len(command)} 字符,上限 {HOST_MAX_COMMAND}),本身就可疑",
                     "拆成更小、可读的命令。", env=env)
    if len(purpose) < 2 or purpose in _VAGUE_PURPOSE:
        return _deny("HS-EMPTY-002",
                     "没有写 purpose,或写得太空泛。审查器需要知道这条命令为用户哪个请求服务",
                     "用一句话说明目的,例如「列出 D:\\proj 下的构建产物」。", env=env)

    try:
        cwd_path = _resolve_cwd(cwd)
    except (OSError, RuntimeError) as exc:
        return _deny("HS-PATH-000", f"工作目录无法解析:{exc}", env=env)
    if not cwd_path.is_dir():
        return _deny("HS-PATH-000", f"工作目录不存在或不是目录:{cwd_path}", env=env)
    # `git clone URL`、`git checkout -- .`、`npm install` 这些按 cwd 隐式写文件的命令,
    # 写目标根本不会出现在参数里。所以 auto/trusted 下 cwd 本身也必须在授权目录内;
    # manual 会把 cwd 展示给用户,由人判断。
    if env.mode in ("auto", "trusted") and paths.outside_allowed(cwd_path, env.allow_dirs):
        return _deny("HS-PATH-001",
                     f"工作目录不在授权目录内:{cwd_path}",
                     "让用户用 /hostshell dirs add <目录> 追加授权目录,或把 cwd 换到授权目录里。",
                     env=env)

    spec = shells.detect()
    try:
        info = analyze(command, spec.dialect)
        findings = evaluate(info, env, cwd_path)
    except Exception as exc:  # noqa: BLE001 - 规则引擎出错必须 fail-closed
        return _deny("HS-ENGINE-001", f"规则引擎无法解析这条命令({type(exc).__name__})",
                     "把命令简化成明确、单层的写法。", env=env)
    level = worst(findings)
    hint = dialect_hint(info)

    if level == BLOCK and not env.allow_catastrophic:
        _record(command, purpose, cwd_path, spec, env, findings, "deny", "灾难命令硬拒")
        _note_denial(command)
        return _deny(
            next((f.rule for f in findings if f.level == BLOCK), "HS-BLOCK"),
            next((f.reason for f in findings if f.level == BLOCK), "命中硬拒规则"),
            next((f.hint for f in findings if f.level == BLOCK), ""),
            env=env, extra=hint,
        )

    if background:
        # 后台命令的「时限」和前台不是一个意思:前台是"等多久",后台是"最多活多久"。
        # 不传就是不限 —— 常驻服务不该被一个默认值砍掉;传了才收进上限里。
        try:
            limit = (None if timeout is None or float(timeout) <= 0
                     else max(1.0, min(float(timeout), jobs.MAX_TIMEOUT)))
        except (TypeError, ValueError):
            return _deny("HS-ARG-001", f"timeout 不是数字:{timeout!r}", env=env)
    else:
        try:
            limit = env.timeout if timeout is None else max(
                1.0, min(float(timeout), env.max_timeout))
        except (TypeError, ValueError):
            return _deny("HS-ARG-001", f"timeout 不是数字:{timeout!r}", env=env)

    if background:
        # 后台执行的意义就是**由工具托管生命周期**。Start-Process / nohup / `&` 会把
        # 进程从这棵树上摘走 —— 工具管不到退出码、输出、子进程,也就不该放行。
        detached = next((f for f in findings if f.rule == "HS-EXEC-002"), None)
        if detached is not None:
            _record(command, purpose, cwd_path, spec, env, findings, "deny",
                    "后台命令不能自行脱离进程", decision="bg-detached")
            _note_denial(command)
            return _deny(
                "HS-BG-001",
                "这条命令会自己把进程放到工具生命周期之外,后台模式就管不住它了",
                "去掉 Start-Process/nohup/& 这类写法,直接写要长期运行的那条前台命令,"
                "再传 background=true。", env=env, extra=hint)

    if env.mode == "manual":
        # 后台命令即使是只读白名单也确认一次:它会在你离开后继续跑,值不值得留个
        # 长期进程,该由人点头。
        if level != ALLOW or background:
            stop = threading.Event()
            me = ctx.current()
            old_cancel, me.cancel = me.cancel, stop.set
            me.host_confirm_stop = stop
            try:
                allowed = _ask_user(command, purpose, cwd_path, findings, env, hint,
                                    background=background)
            finally:
                me.cancel = old_cancel
                me.host_confirm_stop = None
            if not allowed:
                _record(command, purpose, cwd_path, spec, env, findings, "deny",
                        "用户未确认", decision="manual-deny")
                _note_denial(command)
                return _deny("HS-USER-001", "用户没有确认这条命令", env=env, extra=hint)
            decision = "manual-allow"
        else:
            decision = "allowlist"
    elif env.mode == "auto":
        if level in (BLOCK, DENY):
            _record(command, purpose, cwd_path, spec, env, findings, "deny",
                    next((f.reason for f in findings if f.level == level), "规则拒绝"),
                    decision="rule-deny")
            _note_denial(command)
            return _deny(
                next((f.rule for f in findings if f.level == level), "HS-DENY"),
                next((f.reason for f in findings if f.level == level), "规则拒绝"),
                next((f.hint for f in findings if f.level == level), ""),
                env=env, extra=hint,
            )
        if level == REVIEW:
            if len(command) > 6000:
                _record(command, purpose, cwd_path, spec, env, findings, "deny",
                        "命令过长,审查器看不全", decision="review-too-long")
                return _deny("HS-EXEC-004",
                             f"命令有 {len(command)} 字符,超过审查器能完整看的长度",
                             "拆成几条更短、更明确的命令。", env=env)
            if not env.review:
                _record(command, purpose, cwd_path, spec, env, findings, "deny",
                        "自动模式关闭了 AI 审查,未分类命令不放行", decision="review-off")
                return _deny("HS-REVIEW-000",
                             "自动模式关闭了 AI 审查,未分类命令不能放行",
                             "要么让用户打开 /hostshell review on,要么改用已知安全的形式。",
                             env=env)
            try:
                ctx.out().print("* 宿主机命令审查中...", style="dim", markup=False)
            except Exception:  # noqa: BLE001
                pass
            result = reviewer.review(command, purpose, cwd_path, env, info, findings,
                                     justify=(justify or ""), background=background)
            if result.verdict != "allow":
                if not result.available:
                    # **技术故障不是内容拒绝。** 不计数、不锁、不诱导 agent 拿同一条
                    # 命令重试 —— 那只会再撞一次同样的故障,然后被误判成「被拒两次」。
                    # 实测就是这么把一条纯只读的验证命令锁死的。
                    _record(command, purpose, cwd_path, spec, env, findings, "deny",
                            result.reason, result.evidence,
                            decision="review-unavailable")
                    return _deny("HS-REVIEW-002",
                                 f"审查器这次没有给出可用结论:{result.reason}",
                                 "这是审查器的技术故障,**不是命令内容被拒绝**。"
                                 "不要重复提交同一条命令:把情况如实告诉用户,"
                                 "让用户切到 /hostshell manual 由人确认,或稍后再试。",
                                 env=env)
                count = _note_denial(command)
                _record(command, purpose, cwd_path, spec, env, findings, "deny",
                        result.reason, result.evidence, decision="review-deny")
                if count >= 2:
                    return _deny("HS-LOCK-001",
                                 "这条命令在本会话里已被拒绝两次,不再受理",
                                 "换个做法,或把情况如实报告给用户。", env=env)
                extra = "如果认为命令没问题,可以补充 justify 再试一次(仅一次)。"
                return _deny("HS-REVIEW-001", result.reason, extra, env=env)
            decision = "review-allow"
        else:
            decision = "allowlist"
    else:  # trusted:信封和硬拒仍然生效,只是不再逐条审查
        # **REVIEW 在这里等于放行。** 静态层不再按工具名判断「装包」之后,装依赖、
        # 装系统软件这类操作在 trusted 下不会被审查 —— 这是 trusted 的本意(不再逐条
        # 审查),也是在 rules.py 里放弃穷举时必须接受的一面。要这层保护就用 auto。
        if level in (BLOCK, DENY):
            _record(command, purpose, cwd_path, spec, env, findings, "deny",
                    next((f.reason for f in findings if f.level == level), "规则拒绝"),
                    decision="trusted-deny")
            _note_denial(command)
            return _deny(
                next((f.rule for f in findings if f.level == level), "HS-DENY"),
                next((f.reason for f in findings if f.level == level), "规则拒绝"),
                next((f.hint for f in findings if f.level == level), ""),
                env=env, extra=hint,
            )
        decision = "trusted"

    writes = may_write(info)
    if writes:
        # 工作区内的改动仍要进 /snap。**在执行之前**拍轮前基线,否则这一笔会和
        # 仓库现状混进同一张快照,回滚时分不清哪些是 AI 改的。
        try:
            from .. import snapshot
            ctx.current().file_ops_this_turn = True
            snapshot.pre_turn()
        except Exception:  # noqa: BLE001 - 快照坏了不能带倒命令
            pass

    if background:
        try:
            job = jobs.start(spec, command, cwd_path, purpose, env.mode, limit)
        except RuntimeError as exc:
            _record(command, purpose, cwd_path, spec, env, findings, "deny", str(exc),
                    decision="bg-start-failed")
            return _deny("HS-BG-002", str(exc), env=env)
        _record(command, purpose, cwd_path, spec, env, findings, "run",
                decision=decision,
                extra={"job_id": job.id, "background": True, "timeout": limit})
        return _format_started(job, env)

    code, out, err, elapsed, timed_out = _execute(spec, command, cwd_path, limit)
    result = _format_result(code, out, err, elapsed, timed_out, env, spec)
    if hint:
        result += f"\n提示:{hint}"
    _record(command, purpose, cwd_path, spec, env, findings, "run", decision=decision,
            extra={"exit": code, "elapsed": round(elapsed, 2), "timed_out": timed_out})
    return result


@tool(
    agents=("main",),
    long_running=True,
    touches=(),
    description=(
        "管理 `host_shell(background=true)` 启动的后台宿主机命令。**不要拿它当轮询工具**:"
        "命令结束会自动通知你,启动后先去做别的事。"
        "\n\naction:\n"
        "- `list`:列出本会话的后台命令(id、状态、命令)。不知道 id 时先看这个。\n"
        "- `log`:看某个命令最近的输出;运行中的也能看。\n"
        "- `kill`:停止某个命令的整个进程树。\n"
        "- `wait`:最多等一段时间(默认 60 秒,上限 300),只在你**马上**要用它的结果时用;"
        "等不到就回去做别的,别反复等。\n"
        "\n后台命令只属于**当前会话**;会话重置/切换、`/hostshell off`、程序退出时会被停掉。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "log", "kill", "wait"],
                "description": "要看列表 / 看输出 / 停止 / 等它结束。",
            },
            "job_id": {
                "type": "string",
                "description": "后台命令 id(如 bg1)。除 list 外都必填。",
            },
            "lines": {
                "type": "integer",
                "description": "log 返回最近多少行,默认 80,上限 500。",
            },
            "timeout": {
                "type": "number",
                "description": "wait 最多等几秒,默认 60,上限 300。",
            },
        },
        "required": ["action"],
    },
)
def host_job(action: str, job_id: str = "", lines: int = 80,
             timeout: float = 60.0) -> str:
    act = (action or "").strip().lower()
    if act == "list":
        items = jobs.list_current()
        if not items:
            return ("本会话没有后台命令。启动方式:host_shell(..., background=true);"
                    "普通短命令不要用后台。")
        body = "\n".join(jobs.describe(j) for j in items)
        return ("本会话的后台命令(旧 → 新):\n" + body
                + "\n\n看输出用 host_job(action=\"log\", job_id=\"...\");"
                  "停止用 action=\"kill\"。")
    if act not in ("log", "kill", "wait"):
        return ("错误:action 只能是 list / log / kill / wait。"
                "不知道 id 时先用 host_job(action=\"list\")。")
    if not (job_id or "").strip():
        return "错误:这个操作需要 job_id(先用 host_job(action=\"list\") 看)。"
    job = jobs.get(job_id.strip())
    if job is None:
        return (f"错误:当前会话没有 {job_id} 这个后台命令。"
                f"用 host_job(action=\"list\") 看现有任务 —— 别的会话的任务不归这边管。")
    if act == "log":
        try:
            rows = int(lines)
        except (TypeError, ValueError):
            rows = 80
        return jobs.log_text(job, lines=rows)
    if act == "kill":
        return jobs.kill(job)

    # wait:把它放进可中断的等待里。Ctrl+C 时只停止等待,不替用户停掉那条命令。
    try:
        secs = float(timeout)
    except (TypeError, ValueError):
        secs = 60.0
    secs = max(1.0, min(secs, jobs.WAIT_MAX))
    stop = threading.Event()
    me = ctx.current()
    old_cancel = me.cancel
    me.cancel = stop.set
    try:
        still_running = jobs.wait_until(job, secs, stop)
    finally:
        me.cancel = old_cancel
    if still_running:
        return (f"{job.id} 仍在运行(已等 {secs:.0f}s)。**不要反复 wait** —— "
                f"它结束会自动通知你,先去处理别的事;要立刻停它就 "
                f"host_job(action=\"kill\", job_id=\"{job.id}\")。")
    # 结果已经亲手交给它了,别再让下一步的自动通报重复一遍(和子 agent 的 wait 一致)。
    jobs.mark_notified([job])
    return jobs.notice_text(job)
