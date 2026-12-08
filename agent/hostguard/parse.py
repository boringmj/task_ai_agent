"""命令的保守解析:分段、取词、找重定向目标。

**为什么不用 shlex**:PowerShell 不是 POSIX shell,`shlex` 会把它的引号、反引号、
`$()` 解错。**为什么不做完整 AST**:v1 用保守的分词 + 明显特征匹配,解析不了就
交审查器或拒绝;完整 PowerShell AST 解析放到后续版本。

这里的目标不是"理解命令",而是把**能确定的部分**抽出来给规则用:
每一段的可执行名、参数、重定向目标、通配符和变量。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

_OPERATORS = ("&&", "||", ";", "\n", "|")

# 包在真命令前面的 shell 关键字/调用符。**不剥掉它们,规则看到的就是 `(rm`、
# `then`、`time` 这种名字,后面的危险命令整条漏过去** —— 实测 `(rm -rf *)`、
# `time rm -rf *` 在旧解析下要么 REVIEW 要么直接 ALLOW。
_PREFIX_WORDS = {
    "&", ".", "(", "{", "then", "do", "else", "elif", "if", "while", "until",
    "!", "time", "command", "exec", "builtin",
}
# 环境变量赋值可以出现在命令前:`FOO=1 rm -rf *` / `env FOO=1 rm ...`。
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 只有闭合作用域的段,没有命令。
_CLOSERS = {")", "}", "fi", "done", "esac"}

# 启动器:自己不是要执行的命令,后面那个才是。不剥掉它们,`timeout 5 rm -rf *`
# 在规则眼里就是 `timeout` 一条未知命令 —— trusted 模式下照跑不误。
# 值是「这个启动器里带参数的开关」;其余开关按无值处理,值另由纯数字/时长规则跳过。
_LAUNCHERS = {
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid"},
    "taskset": {"-p", "--pid", "-c", "--cpu-list"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "watch": {"-n", "--interval"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "setsid": set(),
}
_DURATION = re.compile(r"^\d+(\.\d+)?[smhd]?$", re.I)


def _skip_launcher_args(name: str, words: list[str]) -> list[str]:
    """跳过启动器自己的开关和值,留下真正要执行的命令。

    `timeout 5 rm ...` / `nice -n 10 rm ...` / `env -i rm ...` 都要剥到 `rm`。
    拿不准时**不猜**:遇到不认识的非开关词就停 —— 宁可多一段未知命令进审查,
    也不要把真正的命令名跳过。
    """
    takes_value = _LAUNCHERS.get(name, set())
    out = list(words)
    while out:
        first = out[0]
        low = first.lower()
        if low == "--":
            out.pop(0)
            continue
        if low in takes_value:
            out.pop(0)
            if out:
                out.pop(0)       # 开关的值
            continue
        if first.startswith("-"):
            out.pop(0)
            continue
        if _DURATION.match(first):
            out.pop(0)           # timeout 的时长 / 数字参数
            continue
        break
    return out


@dataclass
class Segment:
    raw: str
    words: list[str] = field(default_factory=list)

    @property
    def _command_words(self) -> list[str]:
        """真正的命令词。PowerShell 的 `& 'C:\\x\\cmd.exe' /c ...` 和点源 `. .\\x.ps1`
        前面多一个调用符,得剥掉,否则规则会把 `&` 当成可执行名,后面的危险参数全漏掉。

        这里还剥**分组/条件前缀**(`(`, `{`, `then`, `time`, `!` …)和环境变量赋值。
        它们不是命令本身,却是最常见的「让规则看不见真命令」的写法。
        """
        words = list(self.words)
        while words:
            first = words[0]
            if first in _CLOSERS:
                return []
            # `env` 只有在带着命令时才是启动器;单独一个 `env`(或只有开关/赋值,
            # 如 `env -0`)是「导出环境变量」,必须留给 READ/UNKNOWN 规则,
            # 不能被剥成空、更不能因此落进 ALLOW。
            if first == "env" and len(words) > 1:
                rest = _skip_launcher_args("env", words[1:])
                while rest and _ASSIGNMENT.match(rest[0]):
                    rest.pop(0)
                if rest:
                    words = rest
                    continue
                # 没有命令:`env -0` / `env FOO=1` 本身就是「导出环境变量」,
                # 让 env 留在命令位上,交给 READ/UNKNOWN 规则。
                break
            if first.lower() in _LAUNCHERS and len(words) > 1:
                words.pop(0)
                words = _skip_launcher_args(first.lower(), words)
                continue
            if first in _PREFIX_WORDS:
                words.pop(0)
                continue
            if _ASSIGNMENT.match(first):
                words.pop(0)
                continue
            # `(rm` / `{rm` 这种和括号粘在一起的写法。只剥开头的分组符号,
            # 不碰正常的路径;剥完还有内容就停,让 exe 取到真正的命令名。
            stripped = first.lstrip("({!")
            if stripped != first:
                if stripped:
                    words[0] = stripped
                else:
                    words.pop(0)
                continue
            break
        return words

    @property
    def exe(self) -> str:
        """可执行名(去目录、去 .exe、小写)。"""
        words = self._command_words
        if not words:
            return ""
        name = os.path.basename(words[0].replace("\\", "/"))
        name = name.lower()
        return name[:-4] if name.endswith(".exe") else name

    @property
    def args(self) -> list[str]:
        return self._command_words[1:]


@dataclass
class CommandInfo:
    raw: str
    dialect: str
    segments: list[Segment]
    redirects: list[str]           # 写到哪里(`>` / `>>` / `Out-File` 的目标由规则再抽)
    has_pipe: bool
    has_chain: bool

    @property
    def lower(self) -> str:
        return self.raw.lower()

    @property
    def words(self) -> list[str]:
        out = []
        for seg in self.segments:
            out.extend(seg.words)
        return out

    @property
    def exes(self) -> list[str]:
        return [seg.exe for seg in self.segments if seg.exe]

    @property
    def scripts(self) -> list[str]:
        suffix = (".ps1", ".bat", ".cmd", ".py", ".js", ".sh", ".vbs", ".rb", ".pl", ".php")
        return [w for w in self.words if w.lower().endswith(suffix)]


def _split(text: str, dialect: str) -> list[str]:
    """按 `;`、`&&`、`||`、`|`、换行拆段,**引号里的不拆**。

    不拆 `$()` 里的:它的边界由括号决定,硬拆会把一条命令切成两半。
    """
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and dialect == "posix" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == "`" and dialect == "powershell" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "`" and dialect == "powershell" and i + 1 < len(text):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "$" and i + 1 < len(text) and text[i + 1] == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            buf.append(ch)
            i += 1
            continue
        if depth == 0:
            two = text[i:i + 2]
            if two in ("&&", "||"):
                out.append("".join(buf))
                buf = []
                i += 2
                continue
            if ch in (";", "\n", "|"):
                out.append("".join(buf))
                buf = []
                i += 1
                continue
            if ch == "&" and dialect == "cmd":
                out.append("".join(buf))
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def _tokenize(text: str, dialect: str) -> list[str]:
    """按 shell 的引号规则取词。引号去掉,引号内的空格保留在同一个词里。"""
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0

    def flush():
        if buf:
            out.append("".join(buf))
            buf.clear()

    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and dialect == "posix" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            elif ch == "`" and dialect == "powershell" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            else:
                buf.append(ch)
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch.isspace():
                flush()
            else:
                buf.append(ch)
        i += 1
    flush()
    return out


def _redirects(words: list[str]) -> list[str]:
    """抽重定向目标:`> a`、`>>a`、`2> err.log`、`*> all.txt`。"""
    out = []
    for i, word in enumerate(words):
        m = re.match(r"^(?:[12]?>>?|\*>>?)(.+)$", word)
        if m:
            out.append(m.group(1))
            continue
        if word in (">", ">>", "1>", "2>", "*>") and i + 1 < len(words):
            out.append(words[i + 1])
    return out


def _substitutions(text: str, dialect: str) -> list[str]:
    """找出 `$(...)`(POSIX/PowerShell)和反引号(POSIX)里的命令体。

    `echo "$(rm -rf *)"` 在分词后只是 `echo` 的一个参数;不把里面的命令单独拿出来,
    规则就完全看不见它。这里只做括号配平,不做完整语法 —— 找不到配平就放弃,
    由「认不出 → REVIEW」兜底。

    **双引号里的 `$()` 是活的**(两种方言都是),单引号里才不展开 —— 所以不能一见到
    引号就整段跳过,否则最常见的 `echo "$(危险命令)"` 正好漏掉。
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            j = text.find("'", i + 1)
            if j < 0:
                break
            i = j + 1
            continue
        if ch == '"':
            # 双引号只是切换状态;里面的 $() 仍要往下找。
            i += 1
            while i < len(text):
                ch = text[i]
                if ch == '"':
                    i += 1
                    break
                if ch == "\\" and dialect == "posix":
                    i += 2
                    continue
                if ch == "$" and i + 1 < len(text) and text[i + 1] == "(":
                    depth = 1
                    j = i + 2
                    inner_quote = ""
                    while j < len(text):
                        c = text[j]
                        if inner_quote:
                            if c == inner_quote:
                                inner_quote = ""
                            elif c == "\\" and inner_quote == '"' and dialect == "posix":
                                j += 2
                                continue
                        else:
                            if c in ("'", '"'):
                                inner_quote = c
                            elif c == "(":
                                depth += 1
                            elif c == ")":
                                depth -= 1
                                if depth == 0:
                                    break
                        j += 1
                    if depth == 0:
                        out.append(text[i + 2:j])
                        i = j + 1
                        continue
                # POSIX 双引号里的反引号同样是命令替换。
                if dialect != "powershell" and ch == "`":
                    j = text.find("`", i + 1)
                    if j > i:
                        out.append(text[i + 1:j])
                        i = j + 1
                        continue
                i += 1
            continue
        if ch == "$" and i + 1 < len(text) and text[i + 1] == "(":
            depth = 1
            j = i + 2
            inner_quote = ""
            while j < len(text):
                c = text[j]
                if inner_quote:
                    if c == inner_quote:
                        inner_quote = ""
                    elif c == "\\" and inner_quote == '"' and dialect == "posix":
                        j += 2
                        continue
                else:
                    if c in ("'", '"'):
                        inner_quote = c
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            break
                j += 1
            if depth == 0:
                out.append(text[i + 2:j])
                i = j + 1
                continue
        elif dialect != "powershell" and ch == "`":
            j = text.find("`", i + 1)
            if j > i:
                out.append(text[i + 1:j])
                i = j + 1
                continue
        i += 1
    return out


def analyze(command: str, dialect: str) -> CommandInfo:
    """把一条命令拆成规则引擎能吃的形状。"""
    segments = []
    for raw in _split(command, dialect):
        segments.append(Segment(raw=raw, words=_tokenize(raw, dialect)))
    # 命令替换里的命令也要单独成段:外层只是一个 echo,里面的 rm 才是真动作。
    for inner in _substitutions(command, dialect):
        for raw in _split(inner, dialect):
            segments.append(Segment(raw=raw, words=_tokenize(raw, dialect)))
    has_pipe = bool(re.search(r"(?<!\|)\|(?!\|)", command))
    has_chain = bool(re.search(r"&&|\|\||;|\n", command)) or has_pipe
    return CommandInfo(
        raw=command,
        dialect=dialect,
        segments=segments,
        redirects=_redirects([w for seg in segments for w in seg.words]),
        has_pipe=has_pipe,
        has_chain=has_chain,
    )


# 方言错配:不拦,只给一句提示。模型写错语法时,让它当场知道该怎么改,
# 比等 PowerShell 抛一个 "parameter cannot be found" 更省步数。
_PS_MISMATCH = (
    (re.compile(r"(^|\s)rm\s+-[a-zA-Z]*[rf]", re.I),
     "PowerShell 里 `rm` 是 Remove-Item 的别名,`-rf` 不是合法参数;"
     "删除目录用 `Remove-Item -Recurse -Force <路径>`。"),
    (re.compile(r"(^|\s)cp\s+-r\b", re.I),
     "PowerShell 里复制目录用 `Copy-Item -Recurse`。"),
    (re.compile(r"(^|\s)(export|unset)\s+\w+=", re.I),
     "PowerShell 设置环境变量用 `$env:NAME = \"值\"`。"),
    (re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%"),
     "PowerShell 的环境变量写法是 `$env:NAME`,不是 `%NAME%`。"),
)

_POSIX_MISMATCH = (
    (re.compile(r"\b(Get-ChildItem|Remove-Item|Copy-Item|Set-Content|Out-File)\b", re.I),
     "这里是 bash,不是 PowerShell;对应的 POSIX 命令是 ls/rm/cp/tee 等。"),
    (re.compile(r"\$env:[A-Za-z_]", re.I),
     "这里是 bash,环境变量用 `$NAME`,不是 `$env:NAME`。"),
)


def dialect_hint(info: CommandInfo) -> str:
    """发现明显写错方言时给一句修正提示;没发现返回空串。"""
    text = info.raw
    table = _PS_MISMATCH if info.dialect == "powershell" else _POSIX_MISMATCH
    for rx, hint in table:
        if rx.search(text):
            return hint
    return ""
