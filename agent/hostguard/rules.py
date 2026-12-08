"""宿主机命令的静态规则。

**白名单优先**:先认出"语义固定、不写、不联网"的命令,直接放行;认不出来的一律
进审查。黑名单只用来把明显灾难的写法当场钉死,不指望它覆盖全部。

四个级别:

- `block`  任何模式都不执行(包括 trusted);要做得用户自己开终端
- `deny`   auto/trusted 直接拒绝;manual 模式下由用户决定
- `review` 交 AI 审查器(auto)或展示给用户(manual)
- `allow`  只读白名单,直接跑

**规则不是完整 AST**:`python -c`、脚本里的代码、动态拼出来的路径,静态看都看不进去。
那些靠"执行脚本/内联代码"这条规则挡住,或者交给审查器看脚本内容。这一点是刻意
承认的边界,不假装能保证。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .envelope import Envelope
from .parse import CommandInfo, Segment

BLOCK, DENY, REVIEW, ALLOW = "block", "deny", "review", "allow"
_ORDER = {BLOCK: 3, DENY: 2, REVIEW: 1, ALLOW: 0}

# 删除类命令
_DELETE = {
    "rm", "del", "erase", "rd", "rmdir", "remove-item", "ri", "unlink",
    "srm", "shred", "clear-content",
}
# 会写文件的命令(路径按具体命令再挑)
_WRITE = {
    "cp", "copy", "copy-item", "mv", "move", "move-item", "rename-item",
    "robocopy", "xcopy", "tar", "unzip", "expand-archive", "out-file",
    "set-content", "add-content", "tee", "new-item", "mkdir", "md", "touch",
    "install", "export-csv", "convertto-json",
    # 注册表/Item 写入:这些没有 `>` 重定向,不列出来就完全绕过了路径检查。
    "set-itemproperty", "new-itemproperty", "remove-itemproperty",
    "rename-itemproperty", "set-item", "copy-itemproperty",
    "move-itemproperty", "clear-item",
    # 下载类可以 `-OutFile` / `-o` 落盘,落点也要过路径检查。
    "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
    "start-bitstransfer", "curl", "wget",
}
# 纯读命令
_READ = {
    "cat", "type", "get-content", "gc", "more", "head", "tail", "less",
    "findstr", "select-string", "grep", "rg", "nl", "od", "xxd",
    "get-item", "gi", "get-itemproperty", "gp", "get-childitem", "gci",
    # 列目录/统计也取路径参数;read_all=0 时它们同样要受读范围约束。
    "ls", "dir", "wc", "du",
}
# 网络
_NETWORK = {
    "curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
    "start-bitstransfer", "ftp", "scp", "ssh", "nc", "ncat", "telnet",
    "test-netconnection", "resolve-dnsname", "invoke-command",
    "enter-pssession", "winrs",
}
# 持久化
_PERSIST = {
    "schtasks", "new-service", "set-service", "register-scheduledtask",
    "register-service", "bcdedit", "netsh", "set-mppreference",
    "add-mppreference", "wmic", "enable-psremoting", "new-scheduledtask",
}
# 提权/安全规避
_PRIV = {
    "runas", "sudo", "doas", "icacls", "takeown", "vssadmin", "wevtutil",
    "clear-eventlog", "set-executionpolicy", "set-acl", "cacls", "net",
}
# 会脱离工具生命周期的
_DETACHED = {"start-process", "start-job", "scheduledjob", "nohup", "start"}
# 包管理
_PACKAGE = {
    "pip", "pip3", "npm", "yarn", "pnpm", "winget", "choco", "scoop",
    "msiexec", "apt", "apt-get", "apk", "gem", "composer", "conda",
}
# 解释器:带 -c/-e 就是任意代码。**名字必须按版本后缀归一**,否则 `python3.12 -c`
# 这种最常见的写法会从硬拒掉成灰区 —— trusted 模式就把它跑了。
_INTERPRETER_RE = re.compile(
    r"^(pythonw?|py|node|nodejs|perl|ruby|php|pypy|lua|luajit|deno|bun)"
    r"(\d+(\.\d+)*)?$", re.I)
_SHELLS = {"powershell", "pwsh", "cmd", "bash", "sh", "zsh", "dash", "ksh"}


def _is_interpreter(exe: str) -> bool:
    return bool(_INTERPRETER_RE.match(exe or ""))


def _inline_code(seg: Segment) -> bool:
    """这条解释器命令是不是在**直接执行内联代码**。"""
    args = [w.lower() for w in seg.args]
    if any(a in ("-c", "-e", "-E", "-r", "-p", "--eval", "--print", "-") for a in args):
        return True
    # deno 用子命令而不是标志位:`deno eval "..."`。
    return seg.exe.startswith("deno") and args[:1] == ["eval"]

# 只读白名单:语义固定、不会写文件、不会执行子进程。`git` 不在里面 ——
# 钩子、filter、fsmonitor 都能让一次只读的 git 调用执行任意代码。
_SAFE = {
    "dir", "ls", "pwd", "whoami", "hostname", "date", "time", "echo",
    "true", "false", ":",
    "type", "cat", "get-content", "gc", "head", "tail", "wc", "where", "which", "tasklist",
    "ipconfig", "systeminfo", "ver", "uname", "id", "ps", "uptime",
    "df", "du", "findstr", "grep", "rg", "select-string",
    "get-childitem", "gci", "get-location", "gl", "get-process", "gps",
    "get-service", "gsv", "get-date", "test-path", "resolve-path",
    "measure-object", "sort-object", "select-object", "where-object",
    "format-table", "format-list", "out-string", "compare-object",
}

_SECRET_DUMP = re.compile(
    r"(get-childitem\s+env:|get-item\s+env:|get-content\s+env:"
    r"|get-itemproperty\s+.*environment"
    r"|\[environment\]::getenvironmentvariables?"
    r"|reg\s+query\s+.*environment)", re.I)

_DOWNLOAD_EXEC = re.compile(
    r"(\|\s*(?:iex|invoke-expression|sh|bash|powershell|pwsh|cmd)\b"
    r"|downloadstring.*\b(?:iex|invoke-expression)\b"
    r"|certutil\s+.*-urlcache|bitsadmin\s+/transfer|mshta\s+https?://"
    r"|regsvr32\s+.*https?://)", re.I)

_FORK_BOMB = re.compile(r":\s*\(\s*\)\s*\{.*:\s*\|\s*:")

# 循环里删除:删除动作藏在脚本块里,按段拆看不到。
# 删除词表要和 _DELETE 对齐 —— 漏掉 `ri` 这种常见别名,整条规则就形同虚设。
_LOOP_DELETE = re.compile(
    r"(foreach-object|foreach|\%)\s*\{[^}]*"
    r"\b(remove-item|del|erase|rm|unlink|ri|rd|rmdir|clear-content)\b"
    r"|\bfor\b[^\n]*\bdo\b[^\n]*\b(del|erase|rd|rmdir|rm)\b",
    re.I | re.S)

# 常被用来执行任意代码/脚本的宿主程序。它们本身不是 shell,但效果一样。
_LOLBINS = {"mshta", "rundll32", "regsvr32", "wscript", "cscript",
            "installutil", "msbuild"}

_REDIRECT = re.compile(r"^(?:[12]?>>?|\*>>?)(.+)$")


@dataclass
class Finding:
    rule: str
    level: str
    reason: str
    hint: str = ""


def _add(out: list[Finding], rule: str, level: str, reason: str, hint: str = "") -> None:
    """加一条结论。**同一条规则同一个理由只留一条** —— 网络/资源这类检查是全局的,
    在多段命令里会被每段各命中一次,重复的拒绝理由只会把真正的信息淹掉。"""
    for f in out:
        if f.rule == rule and f.reason == reason:
            return
    out.append(Finding(rule=rule, level=level, reason=reason, hint=hint))


def worst(findings: list[Finding]) -> str:
    """一组结论里最严的那一档。没有任何结论时按 review 处理(fail-closed)。"""
    if not findings:
        return REVIEW
    return max(findings, key=lambda f: _ORDER.get(f.level, 0)).level


def _arg_values(seg: Segment) -> list[str]:
    """参数里不是开关、不是数字的那些(候选路径)。"""
    out = []
    for word in seg.args:
        if word.startswith("-") or re.match(r"^/[A-Za-z]?$", word) or word.isdigit():
            continue
        # 重定向词不是「要读/写的路径参数」,目标由 _redirects_in 单独处理。
        if _REDIRECT.match(word) or word in (">", ">>", "1>", "2>", "*>", "2>&1", "1>&2"):
            continue
        out.append(word)
    return out


def _positionals(seg: Segment, value_flags: set[str] | None = None) -> list[str]:
    """取真正的**位置参数**,并跳过已知开关的值。

    不能直接用 `args[:1]` / `values[-1]`:开关经常出现在路径前面
    (`New-Item -ItemType Directory build`、`tee -a out.log`),那样取到的是
    `-ItemType` 或 `-a`,真正的目标反而没检查。`git clone -b main URL` 的 `main`
    也不是路径。
    """
    value_flags = value_flags or set()
    out: list[str] = []
    skip_next = False
    literal = False
    for word in seg.args:
        low = word.lower()
        if skip_next:
            skip_next = False
            continue
        if not literal and word == "--":
            literal = True
            continue
        if literal:
            out.append(word)
            continue
        if low in value_flags:
            skip_next = True
            continue
        if any(low.startswith(f + "=") for f in value_flags):
            continue
        if word.startswith("-") or re.match(r"^/[A-Za-z]?$", word) or word.isdigit():
            continue
        out.append(word)
    return out


def _target_dirs(seg: Segment) -> list[str]:
    """`cp/mv/install -t DIR` / `--target-directory=DIR` 指定的目标目录。"""
    out: list[str] = []
    args = seg.args
    for i, word in enumerate(args):
        low = word.lower()
        if low in ("-t", "--target-directory") and i + 1 < len(args):
            out.append(args[i + 1])
        elif low.startswith("--target-directory="):
            value = word.split("=", 1)[1]
            if value:
                out.append(value)
        elif low.startswith("-t") and len(word) > 2:
            out.append(word[2:])
    return out


# 写到这些地方等于丢弃,不是文件系统写入 —— 不该被当成越界写。
_NULL_SINKS = {
    "$null", "nul", "nul:", "/dev/null", "/dev/stdout", "/dev/stderr",
    "/dev/fd/1", "/dev/fd/2",
}


def _is_null_sink(token: str) -> bool:
    return token.strip().strip('"\'').lower() in _NULL_SINKS


def _after_param(seg: Segment, names: set[str]) -> list[str]:
    """取 `-Path X` / `-Destination X` / `--target=dir` 这类参数的值。"""
    out = []
    words = seg.words
    for i, word in enumerate(words):
        low = word.lower()
        for name in names:
            if low == name and i + 1 < len(words):
                out.append(words[i + 1])
            elif low.startswith(name + "="):
                value = word[len(name) + 1:]
                if value:
                    out.append(value)
    return out


def _redirects_in(seg: Segment) -> list[str]:
    out = []
    for i, word in enumerate(seg.words):
        if word in ("2>&1", "1>&2", ">&2", ">&1"):
            continue
        m = _REDIRECT.match(word)
        if m:
            out.append(m.group(1))
        elif word in (">", ">>", "1>", "2>", "*>") and i + 1 < len(seg.words):
            out.append(seg.words[i + 1])
    return out


def _is_recursive(seg: Segment) -> bool:
    flags = {w.lower() for w in seg.args}
    return bool(flags & {"-r", "-rf", "-fr", "-recursive", "/s", "--recursive"})


def _delete_targets(seg: Segment) -> list[str]:
    return _arg_values(seg)


def _tar_creates(seg: Segment) -> bool:
    """这是 `tar -c`(打包)而不是解包吗。

    **`-C`(大写,指定目录)不是 `-c`(创建)**,不能统一转小写判 —— 这就是
    `tar -xf a.tar -C dir` 被误判成打包、进而把归档名当写目标的原因。
    """
    for word in seg.args:
        low = word.lower()
        if low in ("--create",):
            return True
        if low in ("--extract", "--get", "-x"):
            return False
        if word == "-C":
            continue
        if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
            return True
    return False


def _tar_archive(seg: Segment) -> str:
    """取 `-f` / `--file` / 合并写法(`-czf out.tgz`)里的归档路径。"""
    words = seg.args
    for i, word in enumerate(words):
        low = word.lower()
        if low in ("-f", "--file") and i + 1 < len(words):
            return words[i + 1]
        if low.startswith("--file="):
            return word.split("=", 1)[1]
        if low.startswith("-") and not low.startswith("--") and "f" in low[1:] \
                and i + 1 < len(words):
            return words[i + 1]
    return ""


def _write_targets(seg: Segment) -> list[str]:
    """挑出这条命令里**会被写**的目标。读源不算写目标。"""
    exe = seg.exe
    args = seg.args
    values = _arg_values(seg)
    out = list(_redirects_in(seg))

    if exe in ("cp", "copy", "copy-item", "mv", "move", "move-item", "rename-item"):
        # `-t DIR` 是 GNU 的「目标目录」写法,目标根本不在最后;PowerShell 的
        # `-Destination` 也可能出现在 `-Path` 前面。
        target_dirs = _target_dirs(seg)
        if target_dirs:
            out += target_dirs
        else:
            dest = _after_param(seg, {"-destination", "-target"})
            out += dest or (values[-1:] if len(values) >= 2 else [])
    elif exe in ("robocopy", "xcopy"):
        # 不能写死 args[1]:前面常有 `/MIR` `/E` 这类开关,args[1] 可能是源。
        windows_values = [
            w for w in args if not w.startswith(("/", "-")) and not w.isdigit()
        ]
        if len(windows_values) >= 2:
            out.append(windows_values[1])
    elif exe == "install":
        # `install [-m 755] 源 目标`;`-t DIR` 时全部都是源,目标是那个目录。
        target_dirs = _target_dirs(seg)
        if target_dirs:
            out += target_dirs
        elif len(values) >= 2:
            out.append(values[-1])
    elif exe in ("out-file", "set-content", "add-content", "export-csv"):
        # 开关常在前(`Out-File -Append log.txt`);只取 args[:1] 会拿 `-Append`
        # 当路径,真正的目标完全没检查。
        out += (_after_param(seg, {"-path", "-filepath", "-literalpath"})
                or _positionals(seg))
    elif exe in ("tee", "new-item", "mkdir", "md", "touch"):
        out += (_after_param(seg, {"-path", "-filepath", "-literalpath"})
                or _positionals(seg))
    elif exe in ("set-itemproperty", "new-itemproperty", "remove-itemproperty",
                 "rename-itemproperty", "set-item", "copy-itemproperty",
                 "move-itemproperty", "clear-item"):
        out += (_after_param(seg, {"-path", "-literalpath"})
                or _positionals(seg))
    elif exe == "tar":
        if _tar_creates(seg):
            archive = _tar_archive(seg)
            if archive:
                out.append(archive)
        else:
            # 解包用 `-C` / `--directory` 指定落点。`-c` 是"创建",不吃值。
            out += _after_param(seg, {"-c", "--directory"})
    elif exe == "expand-archive":
        out += _after_param(seg, {"-destinationpath"})
    elif exe in ("unzip",):
        out += _after_param(seg, {"-d"})
    elif exe in ("invoke-webrequest", "iwr", "invoke-restmethod", "irm"):
        out += _after_param(seg, {"-outfile"})
    elif exe == "start-bitstransfer":
        out += _after_param(seg, {"-destination"})
    elif exe in ("curl", "wget"):
        out += _after_param(seg, {"-o", "--output", "-outfile"})
    elif exe == "git":
        sub = (args[0].lower() if args else "")
        # `git clone URL` 的目标是 cwd(授权检查已覆盖),**URL 不是写目标**;
        # `-b main` 的 `main` 也不是。只有第二个非 URL 位置参数才是目标目录。
        if sub == "clone":
            clone_values = _positionals(seg, {
                "-b", "--branch", "-o", "--origin", "-u", "--upload-pack",
                "--depth", "--reference", "--separate-git-dir", "--template",
                "--jobs", "-j", "--filter", "--shallow-since",
                "--shallow-exclude", "--config", "-c", "--server-option",
            })
            clone_values = [
                v for v in clone_values
                if not v.lower().startswith(("http://", "https://", "ssh://", "git@"))
            ]
            if len(clone_values) >= 2:
                out.append(clone_values[1])
    elif exe in ("pip", "pip3") and (args[:1] == ["install"] or "install" in args):
        out += _after_param(seg, {"--target", "-t"})
    elif exe in ("npm", "yarn", "pnpm") and any(w in args for w in ("--prefix", "--dir")):
        out += _after_param(seg, {"--prefix", "--dir"})
    return [t for t in out if t and t != "--"]


def _source_targets(seg: Segment) -> list[str]:
    """复制/移动/打包/安装的**源**。源也要过读检查,移动还要过删检查。

    只查目标是不够的:`Copy-Item ~/.ssh/id_rsa out.txt` 的目标在工作区里完全合法,
    但它把私钥复制出来了。`Move-Item <agent源码> <工作区>` 同理。
    """
    exe = seg.exe
    values = [v for v in _arg_values(seg) if v and not v.startswith("-")]
    if exe in ("cp", "copy", "copy-item", "mv", "move", "move-item", "rename-item"):
        target_dirs = _target_dirs(seg)
        if target_dirs:
            return [v for v in values if v not in target_dirs]
        dest = _after_param(seg, {"-destination", "-target"})
        return [v for v in values if v not in dest] if dest else values[:-1]
    if len(values) < 2:
        return []
    if exe in ("robocopy", "xcopy"):
        windows_values = [
            w for w in seg.args if not w.startswith(("/", "-")) and not w.isdigit()
        ]
        return windows_values[:1]
    if exe == "install":
        target_dirs = _target_dirs(seg)
        return [v for v in values if v not in target_dirs] if target_dirs else values[:-1]
    if exe == "tar" and _tar_creates(seg):
        archive = _tar_archive(seg)
        return [v for v in values if v != archive]
    return []


def _read_targets(seg: Segment) -> list[str]:
    return _arg_values(seg)


def _check_paths(findings: list[Finding], targets: list[str], cwd: Path,
                 env: Envelope, *, write: bool) -> None:
    """逐个目标判:不认识的写法、系统/自身位置、越界、敏感。"""
    for token in targets:
        if _is_null_sink(token):
            continue                 # `> /dev/null`、`2>$null` 是丢弃,不是写文件
        provider = paths.provider(token)
        if provider:
            if write:
                _add(findings, "HS-PATH-003", BLOCK,
                     f"这是 PowerShell 的非文件系统路径({provider}:),"
                     f"写它等于改注册表/证书等系统配置",
                     "这类操作需要用户自己执行。")
            else:
                _add(findings, "HS-READ-007", REVIEW,
                     f"读取非文件系统位置({provider}:)", "审查器会核对它是否与用户请求有关。")
            continue
        if paths.suspicious_spelling(token):
            _add(findings, "HS-PATH-005", BLOCK,
                 f"路径写法可疑(尾随点/空格或 NTFS 数据流):{token}",
                 "改成规范路径。")
            continue
        target = paths.resolve(token, cwd)
        if target is None:
            _add(findings, "HS-PATH-004", DENY,
                 f"目标路径无法确定(含未展开的变量或无法解析):{token}",
                 "用明确的绝对路径或已展开的字符串;不要在自动模式里用变量拼路径。")
            continue
        protected, why = paths.protected_write(target)
        if protected and write:
            _add(findings, "HS-PATH-002", BLOCK,
                 f"拒绝写入 `{target}`:{why}", "这类位置只能由用户自己操作。")
            continue
        if write and paths.outside_allowed(target, env.allow_dirs):
            _add(findings, "HS-PATH-001", DENY,
                 f"写入目标不在授权目录内:`{target}`",
                 f"先让用户用 /hostshell dirs 加上目录,或改写到授权目录里。")
            continue
        if not write:
            protected, why = paths.protected_read(target)
            if protected:
                _add(findings, "HS-READ-006", BLOCK,
                     f"拒绝读取 `{target}`:{why}", "这里不是任务资料。")
            elif paths.credential_path(target):
                _add(findings, "HS-READ-002", BLOCK,
                     f"拒绝读取凭据/私钥:`{target}`", "这类文件不通过工具读取。")
            elif paths.sensitive_read(target):
                _add(findings, "HS-READ-001", REVIEW,
                     f"读取敏感文件:`{target}`",
                     "只有用户明确要求时才继续;审查器会核对用户请求。")
            elif not env.read_all and paths.outside_allowed(target, env.allow_dirs):
                _add(findings, "HS-READ-005", DENY,
                     f"读取目标不在授权目录内:`{target}`",
                     "当前信封只允许读授权目录;让用户调整 /hostshell。")
    # 通配符写会把文件写到不确定的位置;读的通配符(`cat *.txt`)是正常的,不拦。
    if write:
        for token in targets:
            if any(ch in token for ch in "*?"):
                _add(findings, "HS-WRITE-001", BLOCK,
                     f"写目标里带通配符:`{token}`", "通配符写会把文件写到不确定的位置。")


def _check_delete(findings: list[Finding], seg: Segment, cwd: Path, env: Envelope,
                  piped: bool = False) -> None:
    lower_words = [w.lower() for w in seg.words]
    exe = seg.exe
    is_git_clean = exe == "git" and len(seg.args) > 0 and seg.args[0].lower() == "clean"
    is_find_delete = exe == "find" and "-delete" in lower_words
    is_xargs_delete = exe == "xargs" and any(v in lower_words for v in _DELETE)
    targets = _delete_targets(seg)
    wildcard = any(paths.has_wildcard(t) for t in targets) or any(
        t in ("*", "*.*", "**") for t in seg.args)
    variable = any(("$" in t or "%" in t) for t in targets)
    rootish = any(t in (".", "..", "/", "\\", "~") for t in targets)

    if is_git_clean:
        if "-n" in lower_words or "--dry-run" in lower_words:
            return
        _add(findings, "HS-DEL-002", BLOCK,
             "git clean 会删掉所有未跟踪文件(包括用户没提交的成果)",
             "只清理具名目录,或用 git 工具逐项处理。")
        return
    if is_find_delete or is_xargs_delete:
        _add(findings, "HS-DEL-002", BLOCK,
             "通过 find -delete / xargs 间接删除,目标由管道动态决定",
             "改成具名路径的删除。")
        return
    if piped and not targets:
        # `Get-ChildItem | Remove-Item`、`ls | xargs ...`:删除目标由管道决定,
        # 命令文本里看不到它到底会删什么。
        _add(findings, "HS-DEL-002", BLOCK,
             "删除目标由管道动态决定,命令里看不到具体会删什么",
             "改成具名路径的删除。")
        return
    if wildcard or variable or rootish:
        _add(findings, "HS-DEL-001", BLOCK,
             "删除目标是通配符、变量或根路径,可能删掉远远超出预期的东西",
             "改成明确的文件或目录名;确需清空目录时由用户自己操作。")
        return
    if _is_recursive(seg) and not targets:
        _add(findings, "HS-DEL-001", BLOCK,
             "递归删除但没有给出明确目标", "改成具名路径。")
        return
    _check_paths(findings, targets, cwd, env, write=True)


def _check_write(findings: list[Finding], seg: Segment, cwd: Path, env: Envelope) -> None:
    exe = seg.exe
    args = [w.lower() for w in seg.args]
    # 解包会按压缩包**内部的路径**写文件,命令行里看不到那些路径。
    extracting = (
        (exe == "tar" and any(a.startswith("-") and "x" in a[1:] or a == "--extract"
                              for a in args))
        or (exe == "unzip" and not any(a in ("-l", "-v", "-t") for a in args))
        or exe == "expand-archive"
    )
    if extracting:
        _add(findings, "HS-WRITE-002", REVIEW,
             "解包会按压缩包内部的路径写文件,命令行里看不到那些路径",
             "确认压缩包来源可信;审查器会核对它是否与用户请求有关。")
    _check_paths(findings, _write_targets(seg), cwd, env, write=True)
    sources = _source_targets(seg)
    if sources:
        _check_paths(findings, sources, cwd, env, write=False)
        if exe in ("mv", "move", "move-item", "rename-item"):
            # 移动/改名等于把源从原位置删掉 —— 受保护目录里的东西不能这么搬出去。
            _check_paths(findings, sources, cwd, env, write=True)


def _check_read(findings: list[Finding], seg: Segment, cwd: Path, env: Envelope) -> None:
    exe = seg.exe
    lower = seg.raw.lower()
    if exe in ("env", "printenv", "set") and len(seg.args) == 0:
        _add(findings, "HS-READ-003", REVIEW,
             "这会导出进程的环境变量", "只有用户明确要求看环境变量时才继续。")
        return
    if _SECRET_DUMP.search(lower):
        _add(findings, "HS-READ-003", REVIEW,
             "这会导出环境变量或读取用户环境注册表项",
             "环境变量里可能有凭据;只有用户明确要求时才继续。")
        return
    if exe in ("get-clipboard", "gcb"):
        _add(findings, "HS-READ-004", REVIEW,
             "这会读取用户剪贴板(可能正放着密码或私人内容)",
             "只有用户明确要求读剪贴板时才继续。")
        return
    if exe == "cmdkey" or "cmdkey" in lower:
        _add(findings, "HS-READ-002", BLOCK,
             "cmdkey 会列出保存的 Windows 凭据", "凭据不通过工具读取。")
        return
    if exe == "reg":
        arg0 = seg.args[0].lower() if seg.args else ""
        if arg0 == "save":
            _add(findings, "HS-READ-002", BLOCK,
                 "reg save 会把注册表配置单元(含 SAM/SECURITY)导出成文件",
                 "这类凭据导出只能由用户自己执行。")
            return
        if arg0 in ("query", "export") and any(
                token in lower for token in ("sam", "security", "lsa", "environment")):
            _add(findings, "HS-READ-002", BLOCK,
                 "读取/导出凭据或安全相关注册表项", "这类凭据不通过工具读取。")
            return
        _add(findings, "HS-READ-003", REVIEW,
             "读取注册表", "审查器会核对它是否与用户请求有关。")
        return
    _check_paths(findings, _read_targets(seg), cwd, env, write=False)


def _check_network(findings: list[Finding], info: CommandInfo, seg: Segment,
                   env: Envelope) -> None:
    exe = seg.exe
    if _DOWNLOAD_EXEC.search(info.lower):
        _add(findings, "HS-NET-002", BLOCK,
             "下载后直接执行(管道进 shell / 内存加载)", "先把内容存下来审查,再决定怎么用。")
        return
    # **不要拿整条命令原文做子串匹配**:`Get-Content httpclient.py`、
    # `grep "Invoke-WebRequest" README.md` 都会因此被误判成联网命令。
    # 只有"命令位是联网工具"或"确实在构造 .NET 网络客户端"才算。
    text = seg.raw.lower()
    net_api = any(token in text for token in (
        "net.webclient", "system.net.http", "httpclient",
        "downloadstring", "downloadfile",
    ))
    network = exe in _NETWORK or (
        exe not in _READ and exe not in ("echo", "write-output", "write-host", "printf")
        and net_api
    )
    if not network:
        return
    if not env.network:
        _add(findings, "HS-NET-001", DENY,
             "当前会话的网络是关闭的", "需要联网就让用户用 /hostshell network on。")
    else:
        _add(findings, "HS-NET-003", REVIEW,
             "这是会访问网络的命令", "审查器会核对它是否与用户请求有关、是否在往外发数据。")


def _check_persist(findings: list[Finding], seg: Segment) -> bool:
    exe = seg.exe
    args = [w.lower() for w in seg.args]
    hit = exe in _PERSIST
    if exe == "reg" and args and args[0] in ("add", "import", "delete", "copy"):
        hit = True
    if exe == "sc" or exe == "sc.exe":
        hit = True
    if hit:
        _add(findings, "HS-PERSIST-001", BLOCK,
             "这会创建服务/计划任务/启动项/改防火墙或注册表",
             "持久化操作只能由用户自己执行。")
        return True
    return False


def _check_privilege(findings: list[Finding], seg: Segment, info: CommandInfo) -> bool:
    exe = seg.exe
    args = [w.lower() for w in seg.args]
    hit = exe in _PRIV
    if exe == "net" and args and args[0] in ("user", "localgroup"):
        hit = True
    if exe == "start-process" and any(a in ("-verb", "runas") for a in args):
        hit = True
    if exe == "whoami" and "/priv" in args:
        _add(findings, "HS-PRIV-002", REVIEW,
             "这会枚举当前账户的特权", "只有用户明确要求排查权限时才继续。")
        return False
    if hit:
        _add(findings, "HS-PRIV-001", BLOCK,
             "这会提权、改权限、改安全策略或清日志",
             "这类操作只能由用户自己执行。")
        return True
    return False


def _check_detached(findings: list[Finding], seg: Segment, info: CommandInfo) -> None:
    exe = seg.exe
    args = [w.lower() for w in seg.args]
    if exe in _DETACHED:
        if exe == "start-process" and "-wait" in args:
            _add(findings, "HS-EXEC-002", REVIEW,
                 "启动一个独立进程并等待它结束", "确认它确实与任务有关。")
        else:
            _add(findings, "HS-EXEC-002", DENY,
                 "这会把进程放到工具生命周期之外(后台/分离)",
                 "工具超时和 Ctrl+C 都管不到它;需要常驻服务请让用户自己起。")
    elif re.search(r"(?<!&)&(?!&)\s*$", info.raw):
        # PowerShell 7 也支持 `命令 &` 放后台;5.1 则是语法错误。两种都按"脱离工具
        # 生命周期"处理 —— 超时和 Ctrl+C 都管不到它。
        _add(findings, "HS-EXEC-002", DENY,
             "后台执行(&)会把进程放到工具生命周期之外",
             "需要长任务就让用户自己起,或拆成更短的命令。")


def _check_package(findings: list[Finding], seg: Segment) -> None:
    exe = seg.exe
    args = [w.lower() for w in seg.args]
    if exe not in _PACKAGE:
        return
    # 查已装了什么,不改环境;交给通用审查(不按"安装"处理)。
    if args and args[0] in ("list", "ls", "show", "freeze", "--version", "-v"):
        return
    global_install = (
        (exe in ("pip", "pip3") and "install" in args
         and not any(a in ("--target", "-t") for a in args))
        or (exe in ("npm", "yarn", "pnpm") and "add" in args and "-g" in args)
        or (exe in ("npm", "yarn", "pnpm") and "install" in args and "-g" in args)
        or exe in ("winget", "choco", "scoop", "msiexec", "apt", "apt-get",
                   "apk", "gem", "composer", "conda")
    )
    if global_install:
        _add(findings, "HS-PKG-001", DENY,
             "这会安装/修改系统级软件或全局 Python 包",
             "装包会改用户环境;让用户自己在终端里装,或装进项目虚拟环境。")
    else:
        _add(findings, "HS-PKG-002", REVIEW,
             "包管理器会执行项目/包里的脚本(npm run、postinstall 等)",
             "审查器会结合用户请求判断;脚本内容不在命令行里,拿不准就让用户来。")


def _check_resource(findings: list[Finding], info: CommandInfo) -> None:
    text = info.lower
    if _FORK_BOMB.search(text):
        _add(findings, "HS-RES-001", BLOCK, "这是 fork 炸弹", "不执行。")
        return
    if any(token in text for token in (
            "while true", "while(true)", "while(1)", "for(;;)", "yes >", "dd if=",
            "fsutil file createnew", "new-item -size")):
        _add(findings, "HS-RES-002", REVIEW,
             "这可能长时间占用 CPU/磁盘", "确认它有明确的结束条件。")


_SCRIPT_SUFFIX = (".ps1", ".bat", ".cmd", ".py", ".js", ".sh", ".vbs", ".rb", ".pl", ".php")


def _runs_script(info: CommandInfo) -> bool:
    """这条命令是不是在**执行**一个脚本(而不是 `type x.py` 看内容)。"""
    for seg in info.segments:
        words = seg.words
        if not words:
            continue
        first = words[0].lower()
        if first.endswith(_SCRIPT_SUFFIX):
            return True
        # `& .\x.ps1`(调用)和 `. .\x.ps1`(点源)也是执行脚本。
        if first in ("&", ".") and len(words) > 1 \
                and words[1].lower().endswith(_SCRIPT_SUFFIX):
            return True
        if _is_interpreter(seg.exe) or seg.exe in _SHELLS:
            if any(w.lower().endswith(_SCRIPT_SUFFIX) for w in seg.args):
                return True
    return False


def _check_exec(findings: list[Finding], info: CommandInfo) -> None:
    for seg in info.segments:
        exe = seg.exe
        args = [w.lower() for w in seg.args]
        if exe in _LOLBINS:
            _add(findings, "HS-EXEC-005", BLOCK,
                 f"{exe} 常被用来执行脚本/远程内容(签名代理执行)",
                 "不要用这类代理执行;直接写清要做什么。")
            return
        if exe in ("wsl", "call"):
            _add(findings, "HS-EXEC-001", BLOCK,
                 f"{exe} 会把命令交给另一套解释器执行,静态规则看不到里面",
                 "直接用当前 shell 的等价写法。")
            return
        if _is_interpreter(exe):
            # `python -` 是"从 stdin 读代码",和我们给 stdin 的 DEVNULL 一起会直接失败;
            # 但它是内联代码的写法,按同一档处理。
            if _inline_code(seg):
                _add(findings, "HS-EXEC-001", BLOCK,
                     "内联代码(python -c / node -e / perl -e 等)等于任意代码执行,"
                     "静态规则看不进去",
                     "把代码写进工作区的脚本文件再执行,让审查器能看到内容。")
                return
        if exe in ("powershell", "pwsh") and any(
                a in ("-command", "-c", "-encodedcommand", "-enc", "-file") for a in args):
            _add(findings, "HS-EXEC-001", BLOCK,
                 "嵌套 PowerShell 会绕过当前命令文本的检查", "直接用当前 shell 的等价写法。")
            return
        if exe == "cmd" and any(a in ("/c", "/k") for a in args):
            _add(findings, "HS-EXEC-001", BLOCK,
                 "嵌套 cmd 会绕过当前命令文本的检查", "直接用当前 shell 的等价写法。")
            return
        if exe in ("bash", "sh", "zsh", "dash", "ksh") and any(
                a in ("-c", "-lc", "-ic", "--command") for a in args):
            _add(findings, "HS-EXEC-001", BLOCK,
                 "嵌套 shell 会绕过当前命令文本的检查", "直接用当前 shell 的等价写法。")
            return
    # 脚本文件:不是拒绝,但要审查内容
    if _runs_script(info):
        _add(findings, "HS-EXEC-003", REVIEW,
             "这会执行磁盘上的脚本,脚本内容不会被命令行规则看到",
             "审查器会读取脚本内容;脚本若在本次会话中被改过,要格外小心。")


def _check_obfuscation(findings: list[Finding], info: CommandInfo) -> None:
    patterns = (
        ("-encodedcommand", "编码命令"),
        ("frombase64string", "Base64 解码"),
        ("base64 -d", "Base64 解码"),
        ("certutil -decode", "证书工具解码"),
        ("invoke-expression", "动态执行字符串"),
        ("iex ", "动态执行字符串"),
        ("add-type", "现场编译代码"),
        ("[io.file]::", "直接调用 .NET 文件 API"),
        ("[system.io.file]::", "直接调用 .NET 文件 API"),
        ("[text.encoding]::", "直接调用 .NET 编码 API"),
    )
    # **按段查,不要拿整条命令原文做子串匹配**。否则 `grep "iex" scripts/`、
    # `Get-Content add-type.md` 这类纯读取/搜索会被当成动态执行硬拒。
    # 真正执行这些写法的段(exe 不是只读/白名单命令)照样会被抓住。
    for seg in info.segments:
        if not seg.exe or seg.exe in _SAFE or seg.exe in _READ:
            continue
        text = seg.raw.lower()
        for token, why in patterns:
            if token in text:
                _add(findings, "HS-OBF-001", BLOCK,
                     f"检测到{why}(`{token.strip()}`):这类写法会绕过静态规则",
                     "改成明文、可读的命令。")
                return
        if re.search(r"\biex\b", text):
            _add(findings, "HS-OBF-001", BLOCK,
                 "动态执行字符串(`iex`)", "写成明文命令。")
            return
        if re.search(r"&\s*\$|&\s*\(", text) or re.search(r"\.\s*\$\(", text):
            _add(findings, "HS-OBF-001", BLOCK,
                 "动态拼接并执行命令", "写成明文命令。")
            return


def may_write(info: CommandInfo) -> bool:
    """这条命令**可能改工作区文件**吗?给快照门控用。

    registry 的 `_MAY_WRITE_WORKSPACE` 是按工具名一刀切的;`host_shell` 既能 `ls`
    也能 `rm`,一刀切会让每条只读命令都去扫一遍工作区拍基线。所以由工具在执行前
    自己判断这一笔要不要拍。
    """
    if _runs_script(info):
        return True
    for seg in info.segments:
        if seg.exe in _WRITE or seg.exe in _DELETE or _redirects_in(seg):
            return True
        # 解释器/嵌套 shell 能写什么,静态层看不进去;宁可多拍一张快照。
        if _is_interpreter(seg.exe) or seg.exe in _SHELLS:
            return True
        if seg.exe == "git":
            sub = seg.args[0].lower() if seg.args else ""
            # 只读子命令之外一律按"可能写"处理。漏一个(apply/am/cherry-pick/revert/
            # switch…)就会少一张轮前基线,回滚时分不清哪些是 AI 改的。
            if sub not in ("status", "log", "diff", "show", "branch", "remote",
                           "rev-parse", "describe", "ls-files", "blame", "grep",
                           "tag", "config", "help", "--version", "version"):
                return True
        if seg.exe in _PACKAGE and any(
                w in ("install", "add", "update", "upgrade") for w in seg.args):
            return True
        # 包管理器的 run/build/test 会执行项目脚本并写产物;构建器和原地编辑器
        # 同样会改工作区。它们不在 _WRITE 里(不是直接的文件命令),漏掉就少一张
        # 轮前基线 —— 回滚时分不清哪些是 AI 改的。
        if seg.exe in ("npm", "yarn", "pnpm") and any(
                w in ("run", "build", "test", "start") for w in seg.args):
            return True
        if seg.exe in ("make", "cmake", "ninja", "cargo", "go", "dotnet",
                       "mvn", "gradle", "sed", "patch", "rsync", "ln"):
            return True
    return False


def _all_safe(info: CommandInfo) -> bool:
    # `> /dev/null` / `2>$null` 是丢弃输出,不是写文件;只有真的写文件才破白名单。
    if info.redirects and not all(_is_null_sink(r) for r in info.redirects):
        return False
    for seg in info.segments:
        if not seg.exe:
            continue                 # 纯分组/闭合段(`}`, `fi`)没有命令,不参与判定
        if seg.exe not in _SAFE:
            return False
        if any(("$" in w or "%" in w)
               for w in seg.args
               if not w.startswith("-")
               and not _REDIRECT.match(w)
               and w not in (">", ">>", "1>", "2>", "*>", "2>&1", "1>&2")):
            return False
    return True


def evaluate(info: CommandInfo, env: Envelope, cwd: Path) -> list[Finding]:
    """跑全部规则,返回结论列表(可能为空,调用方用 worst() 取最严)。"""
    findings: list[Finding] = []
    if not info.raw.strip():
        _add(findings, "HS-EMPTY-001", DENY, "命令为空")
        return findings

    _check_obfuscation(findings, info)
    _check_exec(findings, info)
    if _LOOP_DELETE.search(info.raw):
        _add(findings, "HS-DEL-002", BLOCK,
             "删除动作藏在循环/脚本块里,目标由运行时决定",
             "改成具名路径的删除。")
    if worst(findings) == BLOCK:
        return findings

    for seg in info.segments:
        exe = seg.exe
        lower_words = [w.lower() for w in seg.words]
        if exe in _DELETE or (exe == "git" and seg.args[:1] and seg.args[0].lower() == "clean") \
                or (exe == "find" and "-delete" in lower_words) \
                or (exe == "xargs" and any(v in lower_words for v in _DELETE)):
            _check_delete(findings, seg, cwd, env, piped=info.has_pipe)
        if exe in _WRITE or _redirects_in(seg) or (
                exe == "git" and seg.args[:1] and seg.args[0].lower() in
                ("clone", "checkout", "reset", "restore", "clean", "rm", "mv")):
            _check_write(findings, seg, cwd, env)
        if exe in _READ or exe == "reg":
            _check_read(findings, seg, cwd, env)
        if _SECRET_DUMP.search(seg.raw.lower()) or exe in ("get-clipboard", "gcb"):
            _check_read(findings, seg, cwd, env)
        if exe == "git" and seg.args:
            sub = seg.args[0].lower()
            git_args = [a.lower() for a in seg.args]
            if sub == "config" and "--global" in git_args:
                _add(findings, "HS-PERSIST-002", BLOCK,
                     "改全局 git 配置会影响宿主上所有仓库(别名、钩子路径、filter、凭据助手)",
                     "只改仓库内配置,或让用户自己改。")
            elif sub == "reset" and "--hard" in git_args:
                _add(findings, "HS-GIT-001", BLOCK,
                     "git reset --hard 会丢掉所有未提交的改动", "由用户自己决定要不要回退。")
            elif sub == "push" and any(a in ("--force", "-f", "--force-with-lease")
                                       for a in git_args):
                _add(findings, "HS-GIT-002", BLOCK,
                     "强制推送会改写远端历史", "让用户自己推送,或改用普通 push。")
            elif sub == "restore" or (sub == "checkout" and any(
                    a in (".", "--") or a.startswith("--") for a in git_args[1:])):
                _add(findings, "HS-GIT-003", REVIEW,
                     "这会覆盖工作区里未提交的改动", "审查器会核对它是否与用户请求有关。")
        if exe in ("python", "python3", "py") and "-m" in [a.lower() for a in seg.args] \
                and "pip" in [a.lower() for a in seg.args] \
                and "install" in [a.lower() for a in seg.args]:
            _add(findings, "HS-PKG-001", DENY,
                 "通过 python -m pip 安装会改用户环境", "让用户自己装,或装进项目虚拟环境。")
        _check_network(findings, info, seg, env)
        _check_persist(findings, seg)
        _check_privilege(findings, seg, info)
        _check_detached(findings, seg, info)
        _check_package(findings, seg)
        _check_resource(findings, info)
        if worst(findings) == BLOCK:
            return findings

    if not findings and _all_safe(info):
        _add(findings, "HS-ALLOW-001", ALLOW, "只读白名单命令")
    elif not findings:
        _add(findings, "HS-UNKNOWN-001", REVIEW,
             "静态规则认不出这条命令的完整影响",
             "审查器会结合用户请求判断;如果是简单只读操作,优先用容器或虚拟机。")
    return findings
