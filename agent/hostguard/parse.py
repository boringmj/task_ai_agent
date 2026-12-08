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


@dataclass
class Segment:
    raw: str
    words: list[str] = field(default_factory=list)

    @property
    def _command_words(self) -> list[str]:
        """真正的命令词。PowerShell 的 `& 'C:\\x\\cmd.exe' /c ...` 和点源 `. .\\x.ps1`
        前面多一个调用符,得剥掉,否则规则会把 `&` 当成可执行名,后面的危险参数全漏掉。"""
        if len(self.words) > 1 and self.words[0] in ("&", "."):
            return self.words[1:]
        return self.words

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


def analyze(command: str, dialect: str) -> CommandInfo:
    """把一条命令拆成规则引擎能吃的形状。"""
    segments = []
    for raw in _split(command, dialect):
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
