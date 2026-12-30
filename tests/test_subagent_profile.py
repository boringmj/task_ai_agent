"""子 agent 的模型/思考强度 profile:派活时固定、默认继承、白名单校验。"""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import helpers
import pytest
from agent import core, llm, loop, tasks
from agent.ctx import AgentCtx, use
from agent.tools.tasks import dispatch_task


class _Recorder:
    def __init__(self, reply: str = ""):
        self.calls: list[dict] = []
        self.reply = reply
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            return []
        return NS(choices=[NS(message=NS(content=self.reply))],
                  usage=None)


def _configure(monkeypatch, **kw):
    monkeypatch.setattr(core, "SUBAGENT_MODELS", kw.get("models", ()))
    monkeypatch.setattr(core, "SUBAGENT_EFFORTS", kw.get("efforts", core.DEEPSEEK_REASONING_EFFORTS))
    monkeypatch.setattr(core, "MODEL_EFFORTS", kw.get("model_efforts", {}))
    monkeypatch.setattr(core, "MODEL_CONTEXT_LIMITS", kw.get("limits", {}))
    monkeypatch.setattr(core, "REASONING_EFFORT", kw.get("effort", ""))


def test_default_efforts_are_the_official_deepseek_levels():
    assert core.DEEPSEEK_REASONING_EFFORTS == ("none", "low", "high", "max")


def test_stream_model_uses_the_agents_model_and_effort(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(llm, "client", rec)
    sub = AgentCtx(role="sub", task_id="t1", model="strong-model",
                   reasoning_effort="high")
    with use(sub):
        llm.stream_model([])
    assert rec.calls[0]["model"] == "strong-model"
    assert rec.calls[0]["reasoning_effort"] == "high"


def test_effort_is_omitted_when_not_configured(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(llm, "client", rec)
    monkeypatch.setattr(llm, "REASONING_EFFORT", "")
    with use(AgentCtx(role="main")):
        llm.stream_model([])
    assert "reasoning_effort" not in rec.calls[0]


def test_compact_uses_the_agents_model_effort_and_context_limit(monkeypatch):
    _configure(monkeypatch, limits={"small-model": 5000})
    rec = _Recorder(reply="摘要")
    monkeypatch.setattr(loop, "client", rec)
    monkeypatch.setattr(loop, "MAX_CONTEXT_TOKENS", 999999)
    sub = AgentCtx(role="sub", task_id="t1", model="small-model",
                   reasoning_effort="low", context_limit=5000)
    messages = []
    for i in range(8):
        messages.append({"role": "user", "content": "x" * 2000})
        messages.append({"role": "assistant", "content": "y" * 2000})
    with use(sub):
        loop.compact(messages)
    assert rec.calls[0]["model"] == "small-model"
    assert rec.calls[0]["reasoning_effort"] == "low"


def test_dispatch_fixes_profile_and_passes_it_to_the_subagent(model, monkeypatch):
    _configure(monkeypatch, models=("other", "big"),
               limits={"big": 64000})
    model.reply("干完了")
    r = tasks.dispatch("看一下", fs=helpers.grant(), wait=True,
                       model="big", effort="high")
    assert r["status"] == "done", r
    t = tasks.get(r["task_id"])
    assert t.model == "big" and t.reasoning_effort == "high"
    assert t.meta()["model"] == "big"
    assert t.meta()["reasoning_effort"] == "high"
    # 后端子 agent 的上下文真的拿到了 profile 和按模型取的窗口上限
    assert t.ctx.model == "big"
    assert t.ctx.reasoning_effort == "high"
    assert t.ctx.context_limit == 64000


def test_dispatch_inherits_parent_profile_when_not_given(model, monkeypatch):
    _configure(monkeypatch, efforts=("low", "high"))
    model.reply("好")
    parent = AgentCtx(role="main", model="main-other", reasoning_effort="low")
    with use(parent):
        r = tasks.dispatch("看一下", fs=helpers.grant(), wait=True)
    assert r["status"] == "done", r
    t = tasks.get(r["task_id"])
    assert t.model == "main-other"
    assert t.reasoning_effort == "low"


def test_dispatch_rejects_unlisted_model_or_effort(model, monkeypatch):
    _configure(monkeypatch, models=("other",), efforts=("low", "high"))
    r = tasks.dispatch("看一下", fs=helpers.grant(), wait=False,
                       model="invented-model")
    assert r["status"] == "error" and "SUBAGENT_MODELS" in r["message"]
    r2 = tasks.dispatch("看一下", fs=helpers.grant(), wait=False, effort="extreme")
    assert r2["status"] == "error" and "MODEL_EFFORTS" in r2["message"]
    assert not tasks._TASKS


def test_dispatch_tool_and_batch_pass_model_and_effort(model, monkeypatch):
    _configure(monkeypatch, models=("other",), efforts=("low", "high"))
    model.reply("好")
    out = dispatch_task(task="单件", model="other", effort="low")
    assert "已派给" in out
    t = tasks.get("t1")
    assert t.model == "other" and t.reasoning_effort == "low"

    model.set(*[("好", [], "")] * 2)
    out2 = dispatch_task(batch=[
        {"task": "甲", "model": "other", "effort": "high"},
        {"task": "乙"},
    ])
    assert "已派 2 件" in out2, out2
    assert tasks.get("t2").model == "other"
    assert tasks.get("t2").reasoning_effort == "high"
    assert tasks.get("t3").model == core.MODEL


def test_profile_survives_meta_roundtrip(model, monkeypatch, tmp_path):
    _configure(monkeypatch, models=("other",))
    model.reply("好")
    r = tasks.dispatch("看一下", fs=helpers.grant(), wait=True, model="other")
    tid = r["task_id"]
    meta = json.loads((tasks.task_dir(tid) / "meta.json").read_text(encoding="utf-8"))
    assert meta["model"] == "other"
    t = tasks._load(tid)
    assert t.model == "other"
