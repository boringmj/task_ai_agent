"""长期记忆进对话历史的策略:**冻结在前,变更只追加**。

原来的做法是把记忆作为 system 消息塞在开头,文件一变就原地替换 —— 那等于每改一次
记忆,后面整段对话的前缀缓存全部作废。这里钉住新约定:
  · 新会话把记忆冻结成**第一条 user 消息**,之后永不改动;
  · 变更只往末尾追加一条全量通知(「以此为准,历史里那份已过期」);
  · 重启时比对哈希,没变就什么都不发;
  · 压缩把冻结那份摘要掉时,立刻把当前记忆补回去。
"""
from __future__ import annotations

import io
from types import SimpleNamespace as NS

import helpers  # noqa: F401 - 先导入,把测试环境钉好
from rich.console import Console

from agent import cli, ctx, loop, memory_history, session


def _memory(workspace, text: str):
    path = workspace / ".agent" / "memory.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sid() -> str:
    """每个用例一个独立会话 —— 否则 memory_seen.sha 会在用例之间串。"""
    return session.new_session_id()


# ============================== 冻结 ==============================

def test_a_new_session_freezes_memory_as_the_first_user_message(workspace):
    _memory(workspace, "用户偏好:先给结论。")
    messages = [{"role": "system", "content": "sys"}]
    sid = _sid()

    assert memory_history.freeze(messages, sid) is True

    assert messages[1]["role"] == "user"
    assert messages[1]["content"].startswith(session.SYSTEM_TAG)
    assert "先给结论" in messages[1]["content"]
    assert session.is_system_message(messages[1]), "重放时不能把它当成用户说的话"
    assert (session.session_dir(sid) / memory_history.SEEN_FILE).is_file()


def test_an_empty_memory_freezes_nothing(workspace):
    _memory(workspace, "")
    messages = [{"role": "system", "content": "sys"}]

    assert memory_history.freeze(messages, _sid()) is False
    assert len(messages) == 1


def test_an_old_session_gets_memory_appended_not_inserted(workspace):
    """老会话的历史是只追加的 jsonl,往中间插一条 = 整体重写(破坏性),不做。"""
    _memory(workspace, "约定 A")
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "以前聊的"},
                {"role": "assistant", "content": "好"}]

    assert memory_history.ensure(messages, _sid()) is True

    assert messages[1]["content"] == "以前聊的"
    assert "约定 A" in messages[-1]["content"]


# ============================== 变更 ==============================

def test_an_unchanged_memory_is_not_sent_again(workspace):
    _memory(workspace, "约定 A")
    messages = [{"role": "system", "content": "sys"}]
    sid = _sid()
    memory_history.freeze(messages, sid)
    n = len(messages)

    assert memory_history.ensure(messages, sid) is False
    assert len(messages) == n, "文件没变却又发了一遍"


def test_a_changed_memory_appends_a_full_update_and_keeps_the_frozen_copy(workspace):
    _memory(workspace, "约定 A")
    messages = [{"role": "system", "content": "sys"}]
    sid = _sid()
    memory_history.freeze(messages, sid)
    frozen = messages[-1]

    _memory(workspace, "约定 B")
    assert memory_history.sync(messages, sid) is True

    assert messages[-2] is frozen and "约定 A" in frozen["content"], \
        "冻结那份被改写了 —— 前缀缓存会整段失效"
    update = messages[-1]
    assert memory_history.is_update_message(update)
    assert "约定 B" in update["content"] and "以此为准" in update["content"]
    assert memory_history.sync(messages, sid) is False, "改一次却追加了两条"


def test_a_restart_with_the_same_memory_sends_nothing(workspace):
    _memory(workspace, "约定 A")
    sid = _sid()
    first = [{"role": "system", "content": "sys"}]
    memory_history.freeze(first, sid)

    # 模拟重启:历史从磁盘读回来(冻结那条还在),system 重新拼
    restored = [{"role": "system", "content": "sys"}] + first[1:]
    assert memory_history.ensure(restored, sid) is False
    assert len(restored) == len(first)


def test_clearing_memory_says_it_is_now_empty(workspace):
    _memory(workspace, "约定 A")
    messages = [{"role": "system", "content": "sys"}]
    sid = _sid()
    memory_history.freeze(messages, sid)

    _memory(workspace, "# 长期记忆\n")
    assert memory_history.sync(messages, sid) is True
    assert "没有任何长期记忆" in messages[-1]["content"]


def test_is_memory_message_means_the_frozen_copy_not_the_update(workspace):
    _memory(workspace, "约定 A")
    messages = [{"role": "system", "content": "sys"}]
    sid = _sid()
    memory_history.freeze(messages, sid)
    frozen = messages[-1]

    _memory(workspace, "约定 B")
    memory_history.sync(messages, sid)
    update = messages[-1]

    assert memory_history.is_memory_message(frozen)
    assert not memory_history.is_memory_message(update)
    assert memory_history.is_update_message(update)
    assert memory_history.has_memory_message(messages)


# ============================== 压缩 ==============================

def test_compaction_reinjects_memory_after_summarizing_it(monkeypatch, workspace):
    _memory(workspace, "最新的约定")
    messages = [{"role": "system", "content": "sys"}]
    sid = session.current_session_id()
    memory_history.freeze(messages, sid)
    messages += [{"role": "user", "content": "u" * 20},
                 {"role": "assistant", "content": "a" * 20}]

    def create(**kwargs):
        return NS(choices=[NS(message=NS(content="摘要"))])

    monkeypatch.setattr(loop, "client", NS(chat=NS(completions=NS(create=create))))
    with ctx.use(ctx.AgentCtx(role="main")):
        loop.compact(messages)

    kept = [m for m in messages if memory_history.is_any_memory(m)]
    assert len(kept) == 1, "压缩把记忆摘要掉后没有补回来"
    assert "最新的约定" in kept[0]["content"]


def test_compaction_reinjects_a_no_memory_notice_when_it_was_cleared(monkeypatch, workspace):
    """清空后的压缩不能只把旧记忆摘要掉就算完 —— 摘要里可能还留着旧偏好。"""
    _memory(workspace, "旧的约定")
    messages = [{"role": "system", "content": "sys"}]
    sid = session.current_session_id()
    memory_history.freeze(messages, sid)
    _memory(workspace, "")
    messages += [{"role": "user", "content": "u" * 20},
                 {"role": "assistant", "content": "a" * 20}]

    def create(**kwargs):
        return NS(choices=[NS(message=NS(content="摘要"))])

    monkeypatch.setattr(loop, "client", NS(chat=NS(completions=NS(create=create))))
    with ctx.use(ctx.AgentCtx(role="main")):
        loop.compact(messages)

    notices = [m for m in messages if memory_history.is_any_memory(m)]
    assert notices and "没有任何长期记忆" in notices[-1]["content"], \
        "旧记忆被摘要进摘要里,却没有任何提示说明它已作废"


# ============================== 别把记忆当成用户的话 ==============================

def test_prethink_transcript_ignores_program_messages():
    from agent import llm

    transcript = llm._prethink_transcript([
        {"role": "user", "content": "[系统] # 长期记忆\n- 不该出现的秘密"},
        {"role": "user", "content": "真实问题"},
    ])

    assert "不该出现的秘密" not in transcript
    assert "真实问题" in transcript


def test_rule_digest_does_not_label_memory_as_user():
    from agent import compaction

    text = compaction.digest([
        {"role": "user", "content": "[系统] # 长期记忆\n- 不该出现的秘密"},
    ])

    assert "不该出现的秘密" not in text


# ============================== 重放 ==============================

def test_replay_collapses_memory_to_one_line(monkeypatch, workspace):
    _memory(workspace, "这是一条很长的记忆。" * 30)
    messages = [{"role": "system", "content": "sys"}]
    memory_history.freeze(messages, _sid())
    messages.append({"role": "user", "content": "真实输入"})

    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, width=100))
    monkeypatch.setattr(cli, "SESSION_RESUME_MESSAGES", 10)
    cli._replay_history(messages[1:], "上次会话")

    out = buf.getvalue()
    assert "长期记忆" in out
    assert "这是一条很长的记忆。" not in out, "整段记忆被倒进重放了"
    assert "真实输入" in out
