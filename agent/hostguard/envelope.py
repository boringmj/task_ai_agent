"""宿主机命令的授权信封:**这次会话允许碰哪儿、能不能联网、要不要审查**。

**为什么单独一个对象,而不是散在环境变量里**:信封是"用户把机器托付到什么程度"的
一次决定,必须能整体拿出来给模型看、给审计记、给测试构造。散着读的话,每次判断都要
重新拼一遍,而且很容易某个分支漏读一项 —— 漏掉的恰好是收紧的那一项。

**谁能改它**:只有用户在终端敲 `/hostshell`,以及启动时从 `.env` 读一次。工具参数
里没有、记忆里也没有 —— 记忆是模型可写的,把授权放进记忆等于让它自己给自己扩权。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from ..core import ROOT

MODES = ("off", "manual", "auto", "trusted")
_FALSE = ("0", "false", "off", "no", "否")


def _flag(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() not in _FALSE


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _with_root(dirs) -> tuple[Path, ...]:
    """工作区**永远**在可写目录里。

    它不是"用户额外给的权限",而是 agent 自己的成果树:排除掉的话,默认 cwd(工作区)
    在 auto 模式下会立刻被拒,模型连个临时文件都放不了。用户加的目录是**追加**,
    不是替换。
    """
    root = ROOT.resolve()
    out = [root]
    for item in dirs:
        p = Path(item).resolve()
        if p != root and p not in out:
            out.append(p)
    return tuple(out)


def _dirs_from_env() -> tuple[Path, ...]:
    """`HOST_SHELL_DIRS` 用 `;` 分隔(Windows 的 PATH 分隔符就是 `;`)。

    没配时只给工作区。宿主机上别的目录要用户显式加 —— 默认把整个用户目录开出去,
    等于信封一开始就没封上。
    """
    raw = os.environ.get("HOST_SHELL_DIRS", "").strip()
    if not raw:
        return (ROOT,)
    out = []
    for part in raw.replace("\n", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(Path(part).expanduser().resolve())
        except OSError:
            continue
    return _with_root(out or (ROOT,))


@dataclass(frozen=True)
class Envelope:
    """一次会话的宿主机授权。

    字段全是"限制"而不是"开关":默认取手动审查(每条非只读命令都要用户确认),
    要完全关闭或进一步放开都得由用户显式改。
    """

    mode: str = "manual"              # off / manual / auto / trusted
    allow_dirs: tuple[Path, ...] = (ROOT,)
    # 联网。**默认跟随模式**:auto/trusted 一进来就开(见 `from_env` 和 /hostshell),
    # 显式 `/hostshell network off` 或 `HOST_SHELL_NETWORK=0` 可以关掉。
    network: bool = False
    read_all: bool = True             # 读默认全盘,但敏感路径另有规则
    review: bool = True               # auto 模式下是否调用 AI 审查器
    review_model: str = ""            # 空 = 复用主模型
    timeout: float = 120.0            # 单条命令默认时限(秒)
    max_timeout: float = 900.0        # 模型能申请的上限
    max_output: int = 10000           # 每个输出流进上下文的字符上限
    allow_catastrophic: bool = False  # 是否允许灾难命令(默认连 trusted 都挡)

    def normalized(self) -> "Envelope":
        """把外部传进来的值收进合法范围 —— 信封本身不能因为一个手滑变成放行。"""
        mode = self.mode if self.mode in MODES else "off"
        timeout = max(1.0, min(float(self.timeout), float(self.max_timeout)))
        return replace(
            self,
            mode=mode,
            allow_dirs=tuple(Path(p).resolve() for p in self.allow_dirs) or (ROOT,),
            timeout=timeout,
            max_timeout=max(self.max_timeout, timeout),
            max_output=max(1000, int(self.max_output)),
        )

    def describe(self) -> str:
        """给人和模型看的一段说明。"""
        dirs = "、".join(str(p) for p in self.allow_dirs) or "(空)"
        return (
            f"模式:{self.mode};可写目录:{dirs};"
            f"网络:{'开' if self.network else '关'};"
            f"读:{'全盘(敏感路径除外)' if self.read_all else '仅可写目录'};"
            f"AI 审查:{'开' if self.review else '关'};"
            f"单条时限:{self.timeout:.0f}s"
        )


def network_default(mode: str) -> bool:
    """网络默认值跟着模式走:auto/trusted 是开的,manual/off 是关的。

    **为什么不是独立的开关**:用户开 auto 的意思是「这些活你去干」,而干活(装依赖、
    拉代码、调接口)大多要联网。再单独要求开一次网络,结果就是人以为已经授权了、
    agent 却处处被拦 —— 这比多给一点权限更糟,因为它不可预期。

    显式设了 `HOST_SHELL_NETWORK` 就按它(`0` = 强制关闭,`1` = 强制打开);
    **留空当作没设** —— `.env.example` 就是 `HOST_SHELL_NETWORK=` 的写法,取消
    注释却忘了填值时不能悄悄变成「开」。
    """
    raw = (os.environ.get("HOST_SHELL_NETWORK") or "").strip()
    if raw:
        return _flag("HOST_SHELL_NETWORK")
    return mode in ("auto", "trusted")


def from_env() -> Envelope:
    """按 `.env` 拼一份信封。**每次现读**,不在导入时冻结 —— 测试要能改环境变量。"""
    mode = os.environ.get("HOST_SHELL_MODE", "manual").strip().lower()
    return Envelope(
        mode=mode,
        allow_dirs=_dirs_from_env(),
        network=network_default(mode),
        read_all=_flag("HOST_SHELL_READ_ALL", "1"),
        review=_flag("HOST_SHELL_REVIEW", "1"),
        review_model=os.environ.get("HOST_REVIEW_MODEL", "").strip(),
        timeout=_float("HOST_SHELL_TIMEOUT", 120.0),
        max_timeout=_float("HOST_SHELL_MAX_TIMEOUT", 900.0),
        max_output=_int("HOST_SHELL_MAX_OUTPUT", 10000),
        allow_catastrophic=_flag("HOST_SHELL_ALLOW_CATASTROPHIC"),
    ).normalized()


def current() -> Envelope:
    """当前会话的信封:终端里改过的优先,否则按环境变量现拼。"""
    from .. import ctx
    env = ctx.current().host_envelope
    if env is None:
        return from_env()
    return env


def set_envelope(env: Envelope) -> Envelope:
    """把信封挂到当前主 agent 的上下文上。只有 `/hostshell` 和测试调用。"""
    from .. import ctx
    fixed = env.normalized()
    ctx.current().host_envelope = fixed
    return fixed


# **按会话记住用户给过的授权。** `/switch` 会换到另一段对话,而授权是用户针对那段
# 对话做的决定 —— 切走再切回来不该悄悄退回 .env 默认值(默认是 manual)。只在进程内记;
# 重启后回到 `.env` 的启动默认,重新由用户点开。
_SESSION_ENVELOPES: dict[str, Envelope] = {}


def remember_for_session(sid: str, env: Envelope | None = None) -> None:
    """把当前(或指定)信封记在会话名下。切换前调用。"""
    if not sid:
        return
    _SESSION_ENVELOPES[sid] = (env or current()).normalized()


def for_session(sid: str, default: Envelope | None = None) -> Envelope:
    """取会话记住的信封;没记过就退回 `default`(通常是 `.env` 的启动默认)。"""
    if sid and sid in _SESSION_ENVELOPES:
        return _SESSION_ENVELOPES[sid]
    return default or from_env()


def prompt_section(env: Envelope | None = None) -> str:
    """注入系统提示词的那段宿主机事实 —— 模型写命令前得知道自己在哪种方言里。"""
    env = env or current()
    from .shells import detect
    spec = detect()
    if env.mode == "off":
        return ""
    return (
        "# 宿主机命令\n\n"
        f"- 操作系统:{os.name == 'nt' and 'Windows' or 'Linux/Unix'};"
        f"固定 shell:{spec.label};方言:{spec.dialect}\n"
        f"- 授权范围:{env.describe()}\n"
        "- `host_shell` 只用于**容器或虚拟机做不到的宿主机操作**。`ls`、`cat`、`grep`、"
        "`find` 这类容器里就有的简单命令**不要**走宿主机 —— 宿主机每条命令都要过规则和"
        "审查,慢且费钱。\n"
        "- 需要常驻的开发服务器/监听进程,用 `host_shell(..., background=true)` 交给工具"
        "托管;**不要自己写 `Start-Process`/`nohup`/`&`**。后台命令用 `host_job` 看输出、"
        "停止;跑完会通知你,本进程退出时会被一并终止。\n"
        "- 宿主机命令被拒绝不是故障:不要换写法绕过,按拒绝理由改道或如实报告。"
    )
