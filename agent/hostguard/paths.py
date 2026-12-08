"""宿主机路径的规范化与边界判断。

规则引擎只认「动作 + 目标」,而目标在命令里可能写成相对路径、`~`、`%TEMP%`、
`$env:USERPROFILE`、或者 PowerShell 的 provider 路径(`HKLM:\\`)。这里把它们统一
还原成绝对路径,再判三件事:**在不在授权目录里、是不是系统/自身位置、是不是敏感文件**。

**不能只做字符串前缀比较**:`..`、符号链接、junction、大小写、尾随点/空格都能绕过。
所以先 `resolve()`;目标还不存在时,`resolve(strict=False)` 会尽量规范化父级。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from ..core import PROJECT_DIR, ROOT, STATE_DIR

# PowerShell 的非文件系统 provider。`Set-ItemProperty HKLM:\...` 看起来像文件操作,
# 实际是改注册表 —— 光看有没有 `\\` 会把它当成路径放过。
_PROVIDERS = {
    "HKLM", "HKCU", "HKCR", "HKU", "HKCC", "REGISTRY", "CERT", "WSMAN",
    "IIS", "SQLSERVER", "MYSQL", "ACTIVEDIRECTORY",
    # 这些 provider 不是文件系统。`Env:` 尤其要挡:读它就是读环境变量。
    "ENV", "VARIABLE", "FUNCTION", "ALIAS", "DRIVE",
}

# 写这些地方等于改系统或改 agent 自己 —— 一律硬拦,不进入审批。
_CRED_DIRS = (
    ".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker",
    ".config/gcloud", ".config/gh", ".config/hub",
)
_CRED_NAMES = {
    ".git-credentials", ".netrc", "_netrc", ".npmrc", ".pypirc",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa.pub",
    "ntds.dit", "sam", "system", "security",
}
_CRED_SUFFIX = (".pem", ".key", ".pfx", ".p12", ".kdbx", ".jks", ".keystore")

# 读到了就是泄密(包括用户可能贴过的密钥)。这一类交审查器:用户明确要求读 `.env`
# 调试时,可以放行;但绝不能静默放行。
_SENSITIVE_NAMES = {
    ".env", ".env.local", ".env.production", ".env.development",
    "login data", "cookies", "history", "web data", "local state",
}

_ENV_RX = re.compile(r"%(?P<w>[A-Za-z_][A-Za-z0-9_]*)%")
_PS_ENV_RX = re.compile(r"\$(?:env:|\{env:)(?P<w>[A-Za-z_][A-Za-z0-9_]*)\}?", re.I)
_POSIX_ENV_RX = re.compile(r"\$(?:\{(?P<b>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<w>[A-Za-z_][A-Za-z0-9_]*))")


def norm(path: Path | str) -> str:
    """比较用的规范形式(Windows 不区分大小写)。"""
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return str(path)


def under(path: Path | str, base: Path | str) -> bool:
    """path 是否等于 base 或位于 base 之下。"""
    a, b = norm(path), norm(base)
    if a == b:
        return True
    return a.startswith(b.rstrip("\\/") + os.sep)


def provider(token: str) -> str | None:
    """识别 PowerShell provider 路径。返回 provider 名(大写)或 None。"""
    text = token.strip().strip("'\"")
    hive = re.match(r"^Registry::(HKEY_[A-Z_]+)", text, re.I)
    if hive:
        return {
            "HKEY_LOCAL_MACHINE": "HKLM",
            "HKEY_CURRENT_USER": "HKCU",
            "HKEY_CLASSES_ROOT": "HKCR",
            "HKEY_USERS": "HKU",
            "HKEY_CURRENT_CONFIG": "HKCC",
        }.get(hive.group(1).upper(), "REGISTRY")
    m = re.match(r"^([A-Za-z][A-Za-z0-9_]*):", text)
    if not m:
        return None
    name = m.group(1).upper()
    # `C:` 是盘符,不是 provider
    if len(name) == 1:
        return None
    return name if name in _PROVIDERS else None


def expand(token: str) -> str | None:
    """展开环境变量和 `~`。**变量缺失返回 None** —— 不猜,猜出来的路径没法审。"""
    text = token.strip().strip("'\"")
    if text.startswith("~"):
        text = str(Path.home()) + text[1:]

    def _sub(pattern, s):
        def repl(m):
            name = m.group("b") if "b" in m.groupdict() else None
            name = name or m.group("w")
            value = os.environ.get(name)
            return value if value is not None else m.group(0)
        return pattern.sub(repl, s)

    text = _sub(_ENV_RX, text)
    text = _sub(_PS_ENV_RX, text)
    if os.name != "nt":
        text = _sub(_POSIX_ENV_RX, text)
    # 还有没展开的变量(未知名字 / 命令替换)就是不安全的,交回去让规则拒绝。
    if re.search(r"%[A-Za-z_][A-Za-z0-9_]*%|\$(?:env:|\{env:|[A-Za-z_])", text):
        return None
    return text


def resolve(token: str, cwd: Path) -> Path | None:
    """把一个目标词还原成绝对路径;不确定就返回 None。"""
    if not token or "\x00" in token:
        return None
    if provider(token):
        return None
    if token.startswith("-") or re.match(r"^/[A-Za-z]?$", token):
        return None
    if "://" in token:
        return None
    text = expand(token)
    if text is None:
        return None
    try:
        p = Path(text)
        if not p.is_absolute():
            p = cwd / p
        return p.resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        return None


def looks_like_path(token: str) -> bool:
    """这个词有没有路径的味道。用于从参数里挑出需要检查的目标。"""
    t = token.strip().strip("'\"")
    if not t or t.startswith("-"):
        return False
    return bool(
        "/" in t or "\\" in t or ":" in t or "%" in t or "$" in t
        or t.startswith(".") or t.startswith("~") or t in ("*", "**")
    )


def has_wildcard(token: str) -> bool:
    return "*" in token or "?" in token or token.strip() in (".", "..")


def suspicious_spelling(token: str) -> bool:
    """Windows 上一些会被系统"吃掉"的写法:尾随点/空格、ADS。

    `foo.` 和 `foo ` 在 Win32 API 里就是 `foo`;`file.txt:stream` 是 NTFS 备用数据流。
    规则层看不出来,但写出去的东西不在用户以为的位置。
    """
    if os.name != "nt":
        return False
    # 只去引号,**不去空白** —— 尾随空格正是要抓的东西。
    t = token.strip("'\"")
    if not t or t.startswith(("$", "%", "~", "-")) or "://" in t:
        return False
    if t.endswith(".") or t.endswith(" "):
        return True
    # 盘符之后的冒号是 ADS;`C:\` 的那个冒号不算。
    m = re.match(r"^[A-Za-z]:(.*)$", t)
    body = m.group(1) if m else t
    if ":" not in body or re.search(r"\s", body):
        return False
    # 相对路径里只有像文件名的才可能是 ADS;`ERROR:x` 这种普通参数不算。
    return bool(m or "/" in t or "\\" in t or "." in t)


def _home() -> Path:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return Path(os.path.expanduser("~"))


def _system_roots() -> list[Path]:
    if os.name != "nt":
        return [Path("/etc"), Path("/usr"), Path("/bin"), Path("/sbin"),
                Path("/boot"), Path("/sys"), Path("/proc"), Path("/root")]
    roots = []
    for name in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
                 "ProgramData"):
        value = os.environ.get(name)
        if value:
            roots.append(Path(value))
    # 盘根本身单独判:把 `C:\` 放进 roots 会让 under() 命中 C: 盘上的**所有**路径,
    # 用户授权目录也一起被挡了。
    return roots


def _startup_dirs() -> list[Path]:
    if os.name != "nt":
        return []
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    return [
        Path(appdata) / "Microsoft/Windows/Start Menu/Programs/Startup",
        Path(appdata) / "Microsoft/Windows/Start Menu/Programs/StartupApproved",
    ]


def credential_path(path: Path) -> bool:
    """凭据/私钥:读写都硬拦。"""
    parts = [p.lower() for p in path.parts]
    joined = "/".join(parts)
    if any(f"/{d}/" in f"/{joined}/" or joined.endswith("/" + d) for d in _CRED_DIRS):
        return True
    name = path.name.lower()
    if name in _CRED_NAMES:
        return True
    if name.endswith(_CRED_SUFFIX):
        return True
    # Windows 的 SAM/SYSTEM/SECURITY 只在 config 目录下才算
    if any(name == n for n in ("sam", "system", "security")) and "config" in parts:
        return True
    return False


def sensitive_read(path: Path) -> bool:
    """读到就可能是泄密的文件(交审查器,不直接判死)。"""
    name = path.name.lower()
    if name in (".env.example", ".env.sample", ".env.template"):
        return False
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    parts = [p.lower() for p in path.parts]
    if "user data" in parts:          # 浏览器 profile
        return True
    return False


def protected_write(path: Path) -> tuple[bool, str]:
    """写这里等于改系统或改 agent 自己。返回 (是否受保护, 原因)。"""
    if under(path, PROJECT_DIR) and not under(path, ROOT):
        # 项目根里除了工作区,全是 agent 的实现:代码、提示词、技能、会话、状态目录。
        # 让宿主命令写进去 = 可以拆掉审查闸门、伪造审计、读别的会话。
        return True, "这是 agent 自己的程序/配置/会话目录"
    if under(path, ROOT / ".git"):
        # .git/hooks 会被宿主上的 git 执行;.git/config 能改 hooksPath、filter、
        # fsmonitor —— 都是"写一个文件,换一次命令执行"。
        return True, "工作区 git 内部目录(钩子/配置可被宿主 git 执行)"
    if under(path, STATE_DIR):
        return True, "agent 状态目录"
    if os.name == "nt":
        drive = os.environ.get("SystemDrive", "C:") + os.sep
        if norm(path) == norm(drive):
            return True, "系统盘根目录"
    for root in _system_roots():
        if under(path, root):
            return True, f"系统目录 {root}"
    if credential_path(path):
        return True, "凭据/私钥目录"
    for startup in _startup_dirs():
        if under(path, startup):
            return True, "开机启动目录"
    home = _home()
    if norm(path) == norm(home):
        return True, "用户主目录根(不是具体项目目录)"
    return False, ""


def protected_read(path: Path) -> tuple[bool, str]:
    """agent 自己的程序/配置/会话/状态目录,读也不给读。

    `read_file` 这些工具本来就够不到工作区外;如果宿主命令能读,等于开了一条侧门:
    `.env`、别的会话的对话、审计账、以及审查规则本身都在那儿。它们不是用户的任务
    资料,读它们只会让 agent 更会绕闸门。
    """
    if under(path, PROJECT_DIR) and not under(path, ROOT):
        return True, "这是 agent 自己的程序/配置/会话/状态目录"
    return False, ""


def outside_allowed(path: Path, allowed: tuple[Path, ...]) -> bool:
    return not any(under(path, base) for base in allowed)
