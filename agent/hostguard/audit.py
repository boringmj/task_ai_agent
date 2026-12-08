"""宿主机命令的审计账。

**为什么单独一本,不并进 ops.jsonl**:ops 记的是「碰了工作区哪些文件」,一条一行、
按路径核对;宿主命令可能碰的是系统目录、注册表、网络,这些东西没有「路径」可言。
硬塞进 ops 会把两套口径混在一起,谁也读不清。所以单独一本,`/hostshell log` 翻。

**账本放在状态目录**,不在工作区 —— 和 ops 同一个道理:不能让被审计者够得到账本。
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path

from ..core import STATE_DIR

_LOCK = threading.Lock()

# 账本里最常见、也最不该原样落盘的几类值。**只遮值、不删命令** —— 命令本身是证据,
# 但「token=xxx」「sk-xxx」这种没必要留在磁盘上。
_REDACT = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(
        r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|apikey|credential)"
        r"(\s*[:=]\s*)(\S+)"), r"\1\2***"),
)


def _redact(text: str) -> str:
    for pattern, repl in _REDACT:
        text = pattern.sub(repl, text)
    return text


def _safe(name: str) -> str:
    return "".join(c for c in (name or "") if c.isalnum() or c in "-_") or "unknown"


def _session_id() -> str:
    try:
        from .. import session
        return session.current_session_id()
    except Exception:  # noqa: BLE001 - 独立调用(测试/脚本)时没有会话
        return "unknown"


def audit_file(sid: str | None = None) -> Path:
    return STATE_DIR / "host-shell" / f"{_safe(sid or _session_id())}.jsonl"


def record(entry: dict, sid: str | None = None) -> None:
    """追加一笔。**审计失败绝不能影响命令执行** —— 记不上只等于这笔没记。"""
    item = {"ts": datetime.now().isoformat(timespec="seconds"), **entry}
    for key in ("command", "purpose"):
        if isinstance(item.get(key), str):
            item[key] = _redact(item[key])
    with _LOCK:
        try:
            path = audit_file(sid)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass


def read(limit: int = 20, sid: str | None = None) -> list[dict]:
    """读最近的记录(时间正序)。坏行跳过,不让一条半截记录毁掉整本账。"""
    path = audit_file(sid)
    if not path.is_file():
        return []
    out = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-limit:] if limit > 0 else out
