"""压缩的兜底:**先确定性收缩,再摘要;摘要失败也必须能继续。**

这里盯的是「会话不能死」这条线。压缩请求本身超窗口是一件一旦发生就无法自救的事:
历史原样不动,下一轮再失败,用户只能 /new。所以测的不是摘要写得好不好,而是
**发出去的请求一定放得下**,以及**模型摘要失败时历史仍然会被替换掉**。
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import helpers  # noqa: F401 - 先导入,把测试环境钉好
from agent import compaction, core, loop


def _client(reply: str = "摘要", error: Exception | None = None):
    calls: list[dict] = []

    def create(**kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return NS(choices=[NS(message=NS(content=reply))])

    return NS(chat=NS(completions=NS(create=create))), calls


def _history(rounds: int, size: int) -> list[dict]:
    messages = [{"role": "system", "content": "sys"}]
    for i in range(rounds):
        messages.append({"role": "user", "content": f"第{i}轮" + "u" * size})
        messages.append({"role": "assistant", "content": "a" * size})
    return messages


# ============================== 估算与收缩 ==============================

def test_the_estimate_is_conservative_enough_to_protect_the_window():
    """中文按 1 字 1 token、其余按 4 字符 1 token —— 宁可估多。"""
    assert compaction._text_tokens("你好世界") >= 4
    assert compaction._text_tokens("a" * 4000) >= 1000
    assert compaction.estimate_messages(
        [{"role": "assistant", "tool_calls": [
            {"function": {"name": "read_file", "arguments": "x" * 4000}}]}]) >= 1000


def test_shrink_masks_old_tool_outputs_before_dropping_whole_turns():
    messages = [{"role": "user", "content": "任务"}]
    for i in range(6):
        messages.append({"role": "assistant", "content": "",
                         "tool_calls": [{"id": f"c{i}", "type": "function",
                                         "function": {"name": "read_file",
                                                      "arguments": '{"path":"a"}'}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}",
                         "content": "x" * 10000})

    out, changed = compaction.shrink(messages, budget=2000, keep_recent=2)

    assert changed
    assert compaction.estimate_messages(out) <= 2000
    tools = [m for m in out if m.get("role") == "tool"]
    assert any("工具输出已省略" in m["content"] for m in tools), \
        "旧的工具结果应当先被摘掉,而不是直接丢整段对话"
    assert out[0] == messages[0], "第一条消息(任务本身)要留着"


def test_masking_never_touches_user_or_assistant_messages():
    """只摘**工具结果**;用户的任务描述被当成工具输出摘掉,摘要就没内容可写了。"""
    messages = [{"role": "user", "content": "u" * 1000},
                {"role": "assistant", "content": "a" * 1000},
                {"role": "tool", "content": "t" * 1000}]

    out, _changed = compaction.mask_old_tool_outputs(messages, keep_last=0)

    assert out[0]["content"] == "u" * 1000
    assert out[1]["content"] == "a" * 1000
    assert "工具输出已省略" in out[2]["content"]


def test_shrink_makes_progress_when_the_second_message_is_also_a_user_turn():
    """上一次压缩后的历史是「摘要(user) + 尾巴(user)」—— 从索引 1 切会原地打转。"""
    messages = [{"role": "user", "content": "摘要"},
                {"role": "user", "content": "u" * 10000},
                {"role": "assistant", "content": "a" * 10000}]

    out, changed = compaction.shrink(messages, budget=1000, keep_recent=1)

    assert changed
    assert compaction.estimate_messages(out) <= 1000


def test_an_image_is_counted_as_a_fixed_visual_budget():
    """按 data URL 长度算会把一张截图估成几十万 token,本地阈值每轮都误报。"""
    huge = "data:image/png;base64," + "A" * 1_000_000
    messages = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": huge}}]}]

    assert compaction.estimate_messages(messages) < 5000


# ============================== 压缩请求本身必须放得下 ==============================

def test_compact_shrinks_the_input_before_summarizing(monkeypatch):
    monkeypatch.setattr(loop, "MAX_CONTEXT_TOKENS", 5000)
    monkeypatch.setattr(compaction, "COMPACT_RESERVE_TOKENS", 1000)
    client, calls = _client("摘要")
    monkeypatch.setattr(loop, "client", client)

    messages = _history(rounds=10, size=3000)
    note = loop.compact(messages)

    assert "已压缩上下文" in note
    sent = calls[0]["messages"]
    assert compaction.estimate_messages(sent) <= 5000, \
        "压缩请求自己就超窗口的话,这条路永远走不通"
    assert calls[0]["max_tokens"] == compaction.COMPACT_MAX_TOKENS


def test_compact_drops_tools_when_the_history_had_to_be_shrunk(monkeypatch):
    """收缩过说明已经很紧张:不带 tools,省 schema,也免得模型跑去调工具。"""
    monkeypatch.setattr(loop, "MAX_CONTEXT_TOKENS", 5000)
    monkeypatch.setattr(compaction, "COMPACT_RESERVE_TOKENS", 1000)
    client, calls = _client("摘要")
    monkeypatch.setattr(loop, "client", client)

    loop.compact(_history(rounds=10, size=3000))

    assert "tools" not in calls[0]


# ============================== 摘要失败也要有结果 ==============================

def test_compact_does_not_refuse_a_single_turn_that_is_over_the_window(monkeypatch):
    """只有一轮对话时 keep_recent 会把 head 削空 —— 不能因此放弃压缩。"""
    monkeypatch.setattr(loop, "MAX_CONTEXT_TOKENS", 5000)
    monkeypatch.setattr(compaction, "COMPACT_RESERVE_TOKENS", 1000)
    client, _calls = _client("摘要")
    monkeypatch.setattr(loop, "client", client)

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "任务" * 3000},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "read_file",
                                      "arguments": '{"path":"a"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "t" * 5000},
    ]

    note = loop.compact(messages, keep_recent=2)

    assert "已压缩上下文" in note, "单轮超窗的历史也必须能压"


def test_a_failed_summary_falls_back_to_a_rule_digest(monkeypatch):
    monkeypatch.setattr(loop, "MAX_CONTEXT_TOKENS", 5000)
    monkeypatch.setattr(compaction, "COMPACT_RESERVE_TOKENS", 1000)
    client, _calls = _client(error=RuntimeError("网络断了"))
    monkeypatch.setattr(loop, "client", client)

    messages = _history(rounds=3, size=3000)

    note = loop.compact(messages)

    assert "已压缩上下文" in note and "规则摘要兜底" in note
    assert messages[0] == {"role": "system", "content": "sys"}
    summary = messages[1]
    assert summary["role"] == "user"
    assert summary["content"].startswith("[系统]")
    assert "第0轮" in summary["content"], "规则摘要至少要把任务留住"


def test_a_transient_failure_leaves_history_intact(monkeypatch):
    """一次 503 不该把整场对话换成有损摘要 —— 它没有超预算,下次还能再压。"""
    client, _calls = _client(error=RuntimeError("503 Service Unavailable"))
    monkeypatch.setattr(loop, "client", client)

    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "重要的需求"},
                {"role": "assistant", "content": "重要的回答"}]
    before = [dict(m) for m in messages]

    note = loop.compact(messages)

    assert "压缩失败" in note
    assert messages == before, "没有超预算的失败不该动历史"


def test_an_empty_summary_says_why(monkeypatch):
    monkeypatch.setattr(loop, "MAX_CONTEXT_TOKENS", 5000)
    monkeypatch.setattr(compaction, "COMPACT_RESERVE_TOKENS", 1000)
    client, _calls = _client("")                 # 模型返回空文本
    monkeypatch.setattr(loop, "client", client)

    messages = _history(rounds=3, size=3000)
    note = loop.compact(messages)

    assert "模型没有返回文本" in note, "别打出一对空括号让人猜"


# ============================== 进历史前的硬护栏 ==============================

def test_a_tool_result_is_capped_before_it_enters_history(monkeypatch):
    monkeypatch.setattr(core, "TOOL_RESULT_MAX_CHARS", 1000)

    text = core.cap_tool_result("x" * 5000)

    assert len(text) > 1000, "截断后还要带上说明"
    assert "另有 4,000 字没有放进上下文" in text


def test_read_file_default_stays_within_the_tool_cap():
    from agent.tools import fs

    assert 0 < fs.FS_MAX_READ_CHARS <= core.TOOL_RESULT_MAX_CHARS
