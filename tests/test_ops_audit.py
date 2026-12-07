"""操作审计:AI 动过哪些文件,一行一笔落在 sessions/<会话>/ops.jsonl。

审计的口径和理由见 agent/ops.py 模块头。这里测三件事:

1. **没有盲区** —— fs/trash/memory 里的每个工具都声明了 touches(启动体检的镜像:
   体检拦的是"加工具时忘了声明",这里拦的是"有人把体检改松了");
2. **dispatch 真的记账** —— 写/删/失败都有账,批量遍历和被拒的调用没有账;
3. **账落在正确的会话名下** —— 子 agent 记它自己的会话,不会跟着 /switch 挪走。
"""
from __future__ import annotations

import json

from agent import ops, session
from agent.commands import Context, dispatch as dispatch_command
from agent.ctx import AgentCtx, use
from agent.tools import registry


def _entries(sid: str) -> list[dict]:
    return ops.read_entries(sid)


def test_every_file_tool_declares_its_touches():
    """文件模块里的工具必须全部声明 touches —— 这是"审计没有盲区"的根。"""
    for name, fn in registry.TOOL_FUNCS.items():
        if fn.__module__ in registry._FILE_TOOL_MODULES:
            assert name in registry._TOOL_TOUCHES, (
                f"{name} 直接碰文件却没声明 touches —— 它的操作不会进 /ops"
            )


def test_a_write_is_logged_with_before_and_after(monkeypatch):
    """一次 write_file:新建(before 为 None)→ 写入(after 是字节数),who 是 main。"""
    sid = session.current_session_id()
    before = len(_entries(sid))
    with use(AgentCtx(role="main")):
        out = registry.dispatch("write_file",
                                json.dumps({"path": "notes/a.md", "content": "你好"}))
    assert "已创建" in out

    entries = _entries(sid)
    assert len(entries) == before + 1
    e = entries[-1]
    assert e["tool"] == "write_file" and e["who"] == "main" and e["ok"]
    assert e["paths"] == [{"p": "notes/a.md", "mode": "write",
                           "before": None, "after": 6}]   # 「你好」UTF-8 正好 6 字节


def test_a_failed_call_is_logged_as_failed(monkeypatch):
    """工具抛错也要有账 —— 报错前可能已经动了一半,那正是要查的时候。"""
    sid = session.current_session_id()
    before = len(_entries(sid))
    with use(AgentCtx(role="main")):
        out = registry.dispatch(
            "edit_lines",
            json.dumps({"path": "notes/没有这个文件.md", "start_line": 1, "end_line": 1}))
    assert out.startswith("错误")

    entries = _entries(sid)
    assert len(entries) == before + 1
    e = entries[-1]
    assert e["tool"] == "edit_lines" and e["ok"] is False
    assert "FileNotFoundError" in e["err"]
    assert e["paths"][0]["p"] == "notes/没有这个文件.md"


def test_a_denied_call_is_not_logged(monkeypatch):
    """授权都没过的调用(角色不对)什么都没碰 —— 不该出现在账上。"""
    sid = session.current_session_id()
    before = len(_entries(sid))
    with use(AgentCtx(role="sub", task_id="t9", session=sid)):
        out = registry.dispatch("remember", json.dumps({"content": "子 agent 不该有这个工具"}))
    assert "没有" in out and "remember" in out

    assert len(_entries(sid)) == before, "被拒在授权层的调用不该记账"


def test_bulk_searches_are_not_logged(monkeypatch):
    """grep/find/list 是批量遍历 —— 记下来只会把真正的改动淹没(见 ops.py 的口径)。"""
    sid = session.current_session_id()
    before = len(_entries(sid))
    with use(AgentCtx(role="main")):
        registry.dispatch("list_files", json.dumps({"path": "."}))
        registry.dispatch("find_files", json.dumps({"name": "*.md"}))
        registry.dispatch("grep_files", json.dumps({"pattern": "你好"}))

    assert len(_entries(sid)) == before, "scan 类操作不该进日志"


def test_reads_are_logged_but_without_sizes(monkeypatch):
    """read_file 记一条「读」;大小是写操作的事,读不需要。"""
    sid = session.current_session_id()
    before = len(_entries(sid))
    with use(AgentCtx(role="main")):
        registry.dispatch("read_file", json.dumps({"path": "notes/a.md"}))

    entries = _entries(sid)
    assert len(entries) == before + 1
    assert entries[-1]["paths"] == [{"p": "notes/a.md", "mode": "read"}]


def test_a_subagent_logs_to_its_own_session():
    """子 agent 的账记在**它被派出时**的会话下,不跟着前台(/switch)挪。"""
    sid = session.current_session_id()
    with use(AgentCtx(role="sub", task_id="t7", session="task-session-7")):
        registry.dispatch("write_file",
                          json.dumps({"path": "reports/from-sub.md", "content": "子 agent 的产出"}))

    entries = _entries("task-session-7")
    assert len(entries) == 1
    assert entries[0]["who"] == "t7"
    assert entries[0]["paths"][0]["p"] == "reports/from-sub.md"
    # 前台会话的账本上**没有**这一笔 —— 账和任务目录在同一个会话下才查得回来
    assert all(e["who"] != "t7" for e in _entries(sid))


def test_move_logs_source_and_destination(monkeypatch):
    """move_file 一次动两处:源记删、目标记写。"""
    sid = session.current_session_id()
    with use(AgentCtx(role="main")):
        registry.dispatch("write_file",
                          json.dumps({"path": "notes/old.md", "content": "x"}))
        registry.dispatch("move_file",
                          json.dumps({"source": "notes/old.md", "destination": "notes/new.md"}))

    e = _entries(sid)[-1]
    assert e["tool"] == "move_file"
    modes = {(it["p"], it["mode"]) for it in e["paths"]}
    assert ("notes/old.md", "delete") in modes
    assert ("notes/new.md", "write") in modes


def test_remember_logs_its_fixed_path(monkeypatch):
    """remember 没有路径参数 —— touches 里声明的字面路径要照样入账。"""
    sid = session.current_session_id()
    with use(AgentCtx(role="main")):
        registry.dispatch("remember", json.dumps({"content": "喜欢简洁的回答"}))

    e = _entries(sid)[-1]
    assert e["tool"] == "remember"
    assert e["paths"][0]["p"] == ".agent/memory.md"
    assert e["paths"][0]["mode"] == "write"


def test_deleting_goes_through_the_log(monkeypatch):
    """删除(进回收站)也入账:before 记着原大小,after 没有意义就不记。"""
    sid = session.current_session_id()
    with use(AgentCtx(role="main")):
        registry.dispatch("write_file",
                          json.dumps({"path": "notes/temp.md", "content": "即将删除"}))
        registry.dispatch("delete_file", json.dumps({"path": "notes/temp.md"}))

    e = _entries(sid)[-1]
    assert e["tool"] == "delete_file"
    assert e["paths"] == [{"p": "notes/temp.md", "mode": "delete", "before": 12}]


# ---------------- /ops 指令 ----------------


def test_ops_command_reads_the_log(monkeypatch):
    """/ops 默认看最近 50 条,能按路径过滤,能把日志位置告诉用户。"""
    with use(AgentCtx(role="main")):
        registry.dispatch("write_file",
                          json.dumps({"path": "reports/x.md", "content": "第一份"}))
        registry.dispatch("write_file",
                          json.dumps({"path": "notes/y.md", "content": "第二份"}))

    out = dispatch_command("/ops", Context(messages=[]))
    assert "reports/x.md" in out and "notes/y.md" in out
    assert str(ops.ops_file(session.current_session_id())) in out, "日志的原始位置要能看到"

    filtered = dispatch_command("/ops reports/", Context(messages=[]))
    assert "reports/x.md" in filtered and "notes/y.md" not in filtered

    # 数字参数 = 看最近这么多条
    only_one = dispatch_command("/ops 1", Context(messages=[]))
    assert "reports/x.md" not in only_one and "notes/y.md" in only_one


def test_ops_command_on_an_empty_log(monkeypatch):
    """新会话没账时,别说一堆空白 —— 一句话说清,并把日志位置给出来。"""
    monkeypatch.setattr("agent.commands.ops.current_session_id",
                        lambda: "从没记过账的会话")
    out = dispatch_command("/ops", Context(messages=[]))
    assert "还没有" in out
    assert "ops.jsonl" in out


def test_reset_draws_a_line_but_keeps_the_ledger(monkeypatch):
    """`/new` 之后默认视图是空的,但旧账还在(/ops all)—— 证据不该被重置抹掉。"""
    monkeypatch.setattr("agent.session.current_session_id", lambda: "reset-ledger")
    monkeypatch.setattr("agent.commands.ops.current_session_id", lambda: "reset-ledger")

    with use(AgentCtx(role="main")):
        registry.dispatch("write_file",
                          json.dumps({"path": "before_reset.md", "content": "x"}))

    out = dispatch_command("/reset", Context(messages=[]))
    assert "已重置" in out

    view = dispatch_command("/ops", Context(messages=[]))
    assert "before_reset.md" not in view, "重置后默认视图不该还挂着旧账"
    assert "自上次重置以来" in view

    # 重置后的新账照常记,而且默认视图里只有它
    with use(AgentCtx(role="main")):
        registry.dispatch("write_file",
                          json.dumps({"path": "after_reset.md", "content": "y"}))
    view2 = dispatch_command("/ops", Context(messages=[]))
    assert "after_reset.md" in view2 and "before_reset.md" not in view2

    full = dispatch_command("/ops all", Context(messages=[]))
    assert "before_reset.md" in full, "旧账必须还在 —— /ops all 翻得到"
    assert "会话重置" in full, "分界线本身也要留在账上"


def test_ops_is_hidden_from_the_model():
    """/ops 是用户私有的 —— 给模型看的指令清单里**不许**出现它。"""
    from agent.commands import system_message
    assert "/ops" not in system_message()
    # 但 /help 里要有 —— 用户得能发现它
    assert any(name == "/ops" for name, *_ in
               __import__("agent.commands", fromlist=["all_commands"]).all_commands())
