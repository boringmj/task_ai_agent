"""/effort 运行时切换与按模型校验思考强度档位。"""
from __future__ import annotations

import helpers
from agent import core, llm, tasks
from agent.commands import Context, dispatch as dispatch_command
from agent.ctx import AgentCtx, use


def test_effort_command_uses_model_specific_levels(monkeypatch):
    monkeypatch.setattr(core, "MODEL_EFFORTS", {"m1": ("low", "max")})
    monkeypatch.setattr(core, "SUBAGENT_EFFORTS", ("low", "high"))
    monkeypatch.setattr(core, "REASONING_EFFORT", "")
    monkeypatch.setattr(llm, "REASONING_EFFORT", "")
    me = AgentCtx(role="main", model="m1")
    with use(me):
        out = dispatch_command("/effort", Context(messages=[]))
        assert "m1" in out and "low / max" in out

        bad = dispatch_command("/effort high", Context(messages=[]))
        assert "不支持" in bad and "low / max" in bad

        ok = dispatch_command("/effort max", Context(messages=[]))
        assert "max" in ok
        assert me.reasoning_effort == "max"
        assert llm.active_effort() == "max"


def test_effort_command_allows_none_and_warns(monkeypatch):
    monkeypatch.setattr(core, "MODEL_EFFORTS", {})
    monkeypatch.setattr(core, "SUBAGENT_EFFORTS", core.DEEPSEEK_REASONING_EFFORTS)
    monkeypatch.setattr(core, "REASONING_EFFORT", "")
    monkeypatch.setattr(llm, "REASONING_EFFORT", "")
    me = AgentCtx(role="main", model="x")
    with use(me):
        out = dispatch_command("/effort none", Context(messages=[]))
    assert "none" in out and "关闭思考" in out


def test_subagent_effort_is_validated_against_target_model(monkeypatch):
    monkeypatch.setattr(core, "SUBAGENT_MODELS", ("limited",))
    monkeypatch.setattr(core, "MODEL_EFFORTS", {"limited": ("low", "max")})
    monkeypatch.setattr(core, "SUBAGENT_EFFORTS", core.DEEPSEEK_REASONING_EFFORTS)

    r = tasks.dispatch("干活", fs=helpers.grant(), wait=False,
                       model="limited", effort="high")
    assert r["status"] == "error"
    assert "不支持" in r["message"] and "low" in r["message"] and "max" in r["message"]

    parent = AgentCtx(role="main", reasoning_effort="high")
    with use(parent):
        r2 = tasks.dispatch("干活", fs=helpers.grant(), wait=False, model="limited")
    assert r2["status"] == "error"
    assert "不支持继承" in r2["message"]


def test_model_efforts_parser_and_fallback():
    parsed = core._parse_model_efforts("a=low,max; b=none, high ;broken")
    assert parsed == {"a": ("low", "max"), "b": ("none", "high")}
