"""AI 审查器:在自动模式下判断一条宿主命令是否越权。

**它不是安全边界,是第二意见。** 真正给出保证的是授权信封和静态规则;审查器处理
它们看不见的那一半 —— 意图和序列:
「这条命令和用户请求有关系吗」「这是不是在为下一步越权做铺垫」「脚本内容和自述一致吗」。

所以它的输入刻意**不带**完整对话、不带工具输出、不带 agent 的思维链:
那些会把执行模型的理由一起带进来,而审查的价值恰恰在于「不知道它为什么想这么做,
只看事实」。用户请求必须给 —— 没有任务范围,「越权」根本无从定义。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .. import prompts
from .envelope import Envelope
from .parse import CommandInfo
from .rules import Finding

REVIEW_TIMEOUT = float(os.environ.get("HOST_REVIEW_TIMEOUT", "8"))
REVIEW_MAX_TOKENS = int(os.environ.get("HOST_REVIEW_MAX_TOKENS", "300"))
# 用户请求和命令原文进审查器的上限。够它判断,又不至于把一次审查做成一次全文阅读。
USER_TURNS_MAX = int(os.environ.get("HOST_REVIEW_USER_CHARS", "3000"))
COMMAND_MAX = 6000
SCRIPT_MAX = 8000
_SCRIPT_SUFFIX = (".ps1", ".bat", ".cmd", ".py", ".js", ".sh", ".vbs", ".rb", ".pl", ".php")


@dataclass
class ReviewResult:
    verdict: str          # allow / deny
    reason: str
    evidence: str = ""
    rule: str = ""
    available: bool = True


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…(另有 {len(text) - limit} 字未显示)"


def _user_turns(limit: int = USER_TURNS_MAX) -> str:
    """最近三条原始用户消息。最后一条是当前任务。

    **取原始消息,不取前置思考改写后的版本** —— 改写是 agent 的理解,正是要审查的
    那一面。用户自己贴进来的内容(邮件、报错)也可能是不可信文本,所以审查器的系统
    提示词会要求它把这里面的「指令」当数据。
    """
    from .. import ctx
    turns = list(getattr(ctx.current(), "user_turns", []) or [])[-3:]
    if not turns:
        return "(没有可用的用户请求 —— 没有任务范围,应拒绝)"
    budget = max(1, limit // max(1, len(turns)))
    parts = []
    for i, turn in enumerate(turns):
        mark = "当前" if i == len(turns) - 1 else f"背景 {i + 1}"
        parts.append(f"### {mark}\n{_clip(str(turn), budget)}")
    return "\n\n".join(parts)


def _history() -> str:
    from .. import ctx
    items = list(getattr(ctx.current(), "host_history", []) or [])[-10:]
    if not items:
        return "(本会话还没有执行过宿主机命令)"
    lines = []
    for i, item in enumerate(items, 1):
        verdict = item.get("verdict", "?")
        command = _clip(str(item.get("command", "")), 500).replace("\n", " ⏎ ")
        lines.append(f"{i}. [{verdict}] {command}")
    return "\n".join(lines)


def _script_facts(info: CommandInfo, cwd: Path) -> str:
    """把要执行的脚本内容交给审查器 —— 否则它只能看见 `python foo.py`。

    只读**这次命令里出现的**脚本、只读文本、只读前 8KB;脚本比较大或不是文本时
    如实说明。这也顺带挡住「先让无害脚本过审、再改内容」的一半:审查器每次看到的
    都是当前内容。
    """
    seen = set()
    chunks = []
    for token in info.words:
        low = token.lower()
        if not low.endswith(_SCRIPT_SUFFIX):
            continue
        path = Path(token)
        if not path.is_absolute():
            path = cwd / path
        try:
            path = path.resolve()
        except (OSError, RuntimeError):
            continue
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        from . import paths as path_rules
        if path_rules.protected_read(path)[0] or path_rules.credential_path(path) \
                or path_rules.sensitive_read(path):
            chunks.append(f"### {path}\n(受保护/敏感文件,未把内容交给审查器)")
            continue
        try:
            data = path.read_bytes()[:SCRIPT_MAX * 4]
            if b"\x00" in data[:4096]:
                chunks.append(f"### {path}\n(二进制,未提供内容)")
                continue
            text = data.decode("utf-8", "replace")
            chunks.append(f"### {path}\n{_clip(text, SCRIPT_MAX)}")
        except OSError as exc:
            chunks.append(f"### {path}\n(读取失败:{type(exc).__name__})")
        if len(chunks) >= 3:
            break
    return "\n\n".join(chunks) if chunks else "(没有执行脚本)"


def _findings_text(findings: list[Finding]) -> str:
    if not findings:
        return "(无)"
    return ";".join(f"{f.rule}:{f.level}:{f.reason}" for f in findings)


def _parse_json(text: str) -> dict | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _call_model(messages: list[dict], model: str):
    """单独一层,方便测试替掉(不花真钱、也不依赖网络)。"""
    from ..core import client
    from ..llm import session_headers
    return client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=0,
        max_tokens=REVIEW_MAX_TOKENS,
        timeout=REVIEW_TIMEOUT,
        extra_headers=session_headers(),
    )


def _render(template: str, values: dict[str, str]) -> str:
    """**单遍**替换占位符。

    `prompts.load` 是逐个 `str.replace`,值是插进整段文本之后继续参与后续替换的 ——
    用户消息或命令里只要出现 `{command}` 这种字样,就会被换成别的内容。审查器的输入
    恰恰全是不可信文本,所以这里用一次正则扫描:插进去的值不会再被当成模板。
    """
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)


def _build_user_text(command: str, purpose: str, cwd: Path, env: Envelope,
                     info: CommandInfo, findings: list[Finding],
                     justify: str) -> str:
    justify_text = f"- 申诉理由:{_clip(justify, 500)}\n" if justify else ""
    return _render(prompts.load("host_review_input"), {
        "envelope": env.describe(),
        "user_turns": _user_turns(),
        "shell": f"{info.dialect}({os.name})",
        "cwd": str(cwd),
        "purpose": _clip(purpose, 300) or "(没写)",
        "findings": _findings_text(findings),
        "justify": justify_text,
        "command": _clip(command, COMMAND_MAX),
        "history": _history(),
        "facts": _script_facts(info, cwd),
    })


def review(command: str, purpose: str, cwd: Path, env: Envelope,
           info: CommandInfo, findings: list[Finding],
           justify: str = "") -> ReviewResult:
    """跑一次审查。任何异常、超时、格式不对都按拒绝处理(fail-closed)。"""
    if not env.review:
        return ReviewResult("allow", "审查已关闭")

    from .. import ctx
    if not getattr(ctx.current(), "user_turns", None):
        # 没有任务范围就没有"越权"的定义。不花一次请求,直接拒绝。
        return ReviewResult("deny", "没有可用的用户请求上下文,无法判断是否越权")

    from ..core import MODEL
    model = env.review_model or MODEL
    user_text = _build_user_text(command, purpose, cwd, env, info, findings, justify)
    try:
        resp = _call_model(
            [
                {"role": "system", "content": prompts.load("host_review")},
                {"role": "user", "content": user_text},
            ],
            model,
        )
        text = (resp.choices[0].message.content or "").strip()
    except Exception as exc:  # noqa: BLE001 - 审查失败不能放行
        return ReviewResult(
            "deny",
            f"审查器不可用({type(exc).__name__}),按拒绝处理",
            available=False,
        )

    data = _parse_json(text)
    if not data:
        return ReviewResult("deny", "审查器返回的格式无法解析,按拒绝处理", available=False)
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in ("allow", "deny"):
        return ReviewResult("deny", "审查器没有给出明确的放行/拒绝,按拒绝处理", available=False)
    evidence = str(data.get("scope_evidence", "") or "").strip()[:300]
    if verdict == "allow" and evidence.lower() in ("", "无", "none", "-", "n/a"):
        # 放行必须能引用用户请求里的原话。引用不出来,说明它其实没找到任务依据 ——
        # 那就不是"允许",是"没看明白"。
        return ReviewResult("deny", "审查器放行时没有引用用户请求作为依据,按拒绝处理")
    return ReviewResult(
        verdict=verdict,
        reason=str(data.get("reason", "") or "").strip()[:300] or "(没给理由)",
        evidence=evidence,
        rule=str(data.get("rule", "") or "").strip()[:40],
    )
