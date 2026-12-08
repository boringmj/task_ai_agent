"""宿主机的 shell 探测与进程环境。

**为什么按平台固定一种 shell,而不是给模型一个 `shell` 参数**:每多一种方言,
规则引擎、路径语义、提示词、测试就整套翻倍;而模型最擅长的事之一就是把两种方言
混着写。固定一种,提示词里才能给出一张准确的方言卡。

- Windows:PowerShell(优先 `pwsh` 7,回退 `powershell.exe` 5.1)。Windows 原生管理
  (服务、注册表、计划任务)本来就是 PowerShell 的形状;cmd 能做的外部命令在
  PowerShell 里照样能调,反过来不成立。
- Linux:bash(没有就 `/bin/sh`)。POSIX 一套规则通吃。

**编码**:Windows 上用 `-EncodedCommand` 把命令以 UTF-16LE base64 传进去。这是
**启动器自己的写法**,为了绕开 `-Command` 的引号地狱;agent 写的原文、规则、审查、
审计看到的始终是明文。规则里拦的 `-EncodedCommand` 是 agent 自己写的那种,不冲突。
"""
from __future__ import annotations

import base64
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class ShellSpec:
    dialect: str          # powershell / posix
    path: str
    label: str            # 给人看的版本名
    is_bash: bool = False


def detect() -> ShellSpec:
    """探测当前宿主该用哪个 shell。结果只取决于平台,不取决于会话。"""
    if os.name == "nt":
        pwsh = shutil.which("pwsh")
        if pwsh:
            return ShellSpec("powershell", pwsh, "PowerShell 7")
        exe = shutil.which("powershell") or "powershell.exe"
        return ShellSpec("powershell", exe, "Windows PowerShell 5.1")
    bash = shutil.which("bash")
    if bash:
        return ShellSpec("posix", bash, "bash", is_bash=True)
    return ShellSpec("posix", "/bin/sh", "sh")


def build_argv(spec: ShellSpec, command: str) -> list[str]:
    """把一条明文命令变成要执行的 argv。"""
    if spec.dialect == "powershell":
        encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
        return [
            spec.path,
            "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass",
            "-EncodedCommand", encoded,
        ]
    if spec.is_bash:
        # --noprofile/--norc:不读用户的 alias/函数,行为才可复现、审计才对得上。
        return [spec.path, "--noprofile", "--norc", "-c", command]
    return [spec.path, "-c", command]


# 子进程能看见的环境变量:够工具链跑起来,但**不是**整份 os.environ。
# 整份继承的话,一句 `Get-ChildItem Env:` 就能把用户 shell 里的密钥全打出来。
_KEEP = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "USERNAME", "USERDOMAIN", "LOGONSERVER",
    # PowerShell 靠它找模块(ScheduledTasks、NetTCPIP 等)。去掉会让一部分 cmdlet
    # 报「找不到命令」,而那不是安全边界。
    "PSMODULEPATH",
}
_SECRET_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION)", re.I)


def minimal_env(extra: dict | None = None) -> dict:
    """构造子进程环境:只保留工具链需要的,名字像凭据的一律剔除。"""
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        upper = name.upper()
        if upper not in _KEEP and not upper.startswith(("LC_", "LANG")):
            continue
        if _SECRET_NAME.search(upper):
            continue
        env[name] = value
    # 工具链会说中文路径;LC_ALL=C 能让输出格式稳定,但中文文件名仍是 UTF-8 字节。
    env.setdefault("LC_ALL", "C")
    env.setdefault("LANG", "C")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    for name, value in (extra or {}).items():
        if not _SECRET_NAME.search(name.upper()):
            env[name] = str(value)
    return env


_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"          # CSI
    r"|\x1b\][^\x07]*(?:\x07|\x1b\\)"   # OSC
    r"|\x1b[@-_]"                        # 其它两字节转义
)


def strip_ansi(text: str) -> str:
    """去掉终端控制序列。

    命令输出是**外面来的文本**:一行 `\x1b[2K` 就能把终端上已经打印的内容擦掉。
    它进模型上下文之前先清掉,审计里也只留干净的文本。
    """
    return _ANSI.sub("", text).replace("\x00", "")


def decode_output(data: bytes) -> str:
    """把输出字节解成文本:UTF-8 → 系统编码 → GBK → latin-1。"""
    for enc in ("utf-8", "utf-8-sig", locale.getpreferredencoding(False) or "gbk", "gbk"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("latin-1", "replace")


def kill_tree(pid: int) -> None:
    """杀掉整个进程树。

    只杀 shell 是不够的:超时之后 npm/python 这些子进程会继续跑,用户看不见,
    它们还在改文件。Windows 用 `taskkill /T`,POSIX 用进程组。
    """
    if pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001 - 进程可能已经自己退了;收尾失败不该再抛
        pass


def _process_kwargs() -> dict:
    """启动宿主进程的公共部分:无窗口、独立进程组/会话、stdin 断开。

    **独立进程组是为了能整组杀掉**(见 kill_tree)。它同时意味着 Ctrl+C 不会顺带
    打到后台命令上 —— 后台任务该不该停由用户/主 agent 决定,不该由终端的一次中断
    替他们决定。
    """
    kw = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kw["start_new_session"] = True
    return kw


def popen_kwargs() -> dict:
    """前台命令的启动参数:两条输出管道分开收。"""
    kw = _process_kwargs()
    kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return kw


def background_popen_kwargs() -> dict:
    """后台命令的启动参数:stdout/stderr 合流成一条管道,由读取线程持续抽走。

    **必须有人持续读**:管道写满(Windows 约 64KB)之后,子进程会卡在 write 上,
    表现成"服务莫名其妙不动了"。读取线程把输出抽到日志文件里,顺带解决这个问题。
    """
    # **保留默认缓冲**:读取线程要用 `read1` 才拿得到「现在已到达」的数据。
    # 设成 bufsize=0 会拿到裸 FileIO,它的 read(n) 会一直等满 n 字节 —— 一个安静的服务
    # 要等到退出或攒够 64KB,日志和通知就都成了摆设。
    kw = _process_kwargs()
    kw.update(stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return kw


def platform_label() -> str:
    """一句"这是哪台机器",进审计和给用户看的抬头。"""
    return f"{sys.platform} / {os.name}"
