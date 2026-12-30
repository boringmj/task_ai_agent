"""文件级写范围预建的 0 字节占位不该把子 agent 挡在「覆盖确认」前。"""
from __future__ import annotations

import json

import helpers
from agent import ctx, tasks
from agent.tools import registry
from agent.tools.tasks import dispatch_task


def test_file_scope_placeholder_can_be_written_without_overwrite_confirm(model):
    model.set(
        ("写。", [model.call(
            "write_file", path="reports/subagent-test.md", content="内容")], ""),
        ("写完了。", [], ""),
    )
    out = dispatch_task(task="写测试件", write=["reports/subagent-test.md"])
    assert "已派给" in out, out
    tid = "t1"
    t = helpers.wait_status(tid, ("done", "waiting_input", "failed"))
    assert t.status == "done", f"实际 {t.status}, ask={t.ask!r}"
    assert helpers.WS.joinpath("reports/subagent-test.md").read_text(
        encoding="utf-8") == "内容"
    assert t.placeholders == [], "占位文件写过之后应清掉标记"
    msg = tasks.report(t)["message"]
    assert "+ reports/subagent-test.md" in msg
    assert "修改文件" in msg and "修改文件 0" in msg

    # 写完之后它已经是真实文件:再次写入必须恢复覆盖保护
    model.set(
        ("再写一次。", [model.call(
            "write_file", path="reports/subagent-test.md", content="别的")], ""),
        ("完。", [], ""),
    )
    tasks.tell(tid, "再写一次")
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    assert helpers.WS.joinpath("reports/subagent-test.md").read_text(
        encoding="utf-8") == "内容", "非占位已有文件不该被无 overwrite 覆盖"


def test_real_empty_file_is_still_protected_without_overwrite():
    p = helpers.WS / "empty-user-file.md"
    p.write_text("", encoding="utf-8")
    with ctx.use(ctx.AgentCtx(role="main")):
        out = registry.dispatch(
            "write_file", json.dumps({"path": "empty-user-file.md", "content": "新"}))
    assert "已存在" in out and "overwrite=true" in out
    assert p.read_text(encoding="utf-8") == ""
