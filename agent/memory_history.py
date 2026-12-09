"""长期记忆进对话历史的策略 —— **记忆固定成前缀,变更只追加通知**。

原来的做法是把记忆作为一条 system 消息放在开头,每轮发现文件变了就**原地替换**。
前缀缓存按内容算:那条一改,排在它后面的整段对话全部重算 —— 记忆越是常改,
这笔钱花得越多。

现在的做法(见 memory/decided-memory-in-history):
  · **新会话**:把当时的记忆作为对话的**第一条 user 消息**冻结进去,之后永不改动;
  · **记忆变了**:往末尾追加一条**全量**通知(「以此为准,历史里那份已过期」);
  · **重启**:磁盘上存一个记忆哈希(`memory_seen.sha`),没变就什么都不发;
  · **压缩**:历史里那份会被摘要掉 —— 正好在那一刻把当前记忆补回去(那时前缀本来
    就已经废了,零代价)。

用 user 角色而不是 system,是为了减少对下面内容的干扰;但消息带 `[系统]` 标记,
所以重放时不会被当成用户说的话,也不会被宿主命令审查器当成用户的任务范围。
"""
from __future__ import annotations

import hashlib

from . import prompts, session as _session
from .tools.memory import memory_text

FROZEN_MARK = "# 长期记忆"
UPDATE_MARK = "# 长期记忆(已更新)"
SEEN_FILE = "memory_seen.sha"


def _norm(text: str | None) -> str:
    """记忆的正文。文件可能带着 `# 长期记忆` 标题(remember 第一次写会加),
    模板自己也会加标题 —— 这里剥掉,免得注入时出现两条一样的标题。"""
    text = (text or "").strip()
    if text.startswith(FROZEN_MARK):
        text = text[len(FROZEN_MARK):].strip()
    return text


def memory_content() -> str:
    """当前记忆正文。读文件失败一律当空 —— 记忆不该把会话弄挂。"""
    try:
        return _norm(memory_text())
    except Exception:  # noqa: BLE001 - 权限/编码问题都按"没有记忆"处理
        return ""


def memory_digest(text: str | None = None) -> str:
    """当前记忆的指纹。None 表示现场读文件。"""
    raw = memory_content() if text is None else text
    return hashlib.sha256(_norm(raw).encode("utf-8")).hexdigest()


def _seen_path(sid: str):
    return _session.session_dir(sid) / SEEN_FILE


# 进程内的兜底:磁盘写不进去时,至少这次运行里别每轮都重发一遍全量记忆。
_SEEN_CACHE: dict[str, str] = {}


def _seen(sid: str) -> str:
    if sid in _SEEN_CACHE:
        return _SEEN_CACHE[sid]
    try:
        value = _seen_path(sid).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        value = ""
    _SEEN_CACHE[sid] = value
    return value


def mark_seen(sid: str, text: str | None = None) -> None:
    digest = memory_digest(text)
    _SEEN_CACHE[sid] = digest
    try:
        path = _seen_path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(digest, encoding="utf-8")
    except OSError:
        pass


def _body(message: dict) -> str | None:
    content = message.get("content")
    if not isinstance(content, str):
        return None
    if content.startswith(_session.SYSTEM_TAG):
        content = content[len(_session.SYSTEM_TAG):].lstrip()
    return content


def is_update_message(message: dict) -> bool:
    body = _body(message)
    return bool(body) and body.startswith(UPDATE_MARK)


def is_memory_message(message: dict) -> bool:
    """**冻结**那份(不含“已更新”通知)。"""
    body = _body(message)
    return bool(body) and body.startswith(FROZEN_MARK) and not body.startswith(UPDATE_MARK)


def is_any_memory(message: dict) -> bool:
    """冻结副本或更新通知 —— 只要历史里已经有记忆的权威说法。"""
    return is_memory_message(message) or is_update_message(message)


def has_memory_message(messages: list[dict]) -> bool:
    return any(is_any_memory(m) for m in messages)


def _tagged(text: str) -> dict:
    return {"role": "user", "content": _session.SYSTEM_TAG + " " + text}


def plain_message() -> dict | None:
    """当前记忆的普通注入消息;记忆为空时返回 None。"""
    memory = memory_content()
    if not memory:
        return None
    return _tagged(prompts.load("memory_injection", memory=memory))


def update_message() -> dict:
    """「以此为准」的全量通知。记忆被清空时也会说清「现在没有记忆,旧的作废」——
    这很重要:旧副本还留在历史里,只删不通知,模型会继续照旧的做。"""
    memory = memory_content() or "(当前没有任何长期记忆,之前那份作废。)"
    return _tagged(prompts.load("memory_update", memory=memory))


def _kept(messages: list[dict]) -> int:
    i = 0
    while i < len(messages) and messages[i].get("role") == "system":
        i += 1
    return i


def freeze(messages: list[dict], sid: str) -> bool:
    """把当前记忆冻结进对话,并记下哈希。返回有没有真的加。

    **新会话插在对话最前面**(它属于稳定前缀);**老会话追加在末尾** ——
    往老会话中间插一条意味着整体重写 jsonl,那是破坏性的,不做。
    """
    memory = memory_content()
    if not memory:
        mark_seen(sid, "")
        return False
    message = plain_message()
    if message is None:                 # 理论上走不到,防御一下
        return False
    kept = _kept(messages)
    if kept == len(messages):
        messages.insert(kept, message)  # 对话还是空的:它就是第一条
    else:
        messages.append(message)        # 老会话:只追加
    _session.append_messages([message], sid)
    mark_seen(sid, memory)
    return True


def sync(messages: list[dict], sid: str) -> bool:
    """记忆变了就往末尾追加一条全量通知。没变返回 False。"""
    if not has_memory_message(messages):
        return freeze(messages, sid)    # 历史里还没有记忆(老会话/新会话)
    digest = memory_digest()
    if digest == _seen(sid):
        return False
    message = update_message()
    messages.append(message)
    _session.append_messages([message], sid)
    mark_seen(sid)
    return True


def ensure(messages: list[dict], sid: str) -> bool:
    """启动/切会话时对齐:没有就冻结,有就看变没变。"""
    if has_memory_message(messages):
        return sync(messages, sid)
    return freeze(messages, sid)
