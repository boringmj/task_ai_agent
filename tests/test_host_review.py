"""AI 审查器的输入构造与 fail-closed 行为(不调真模型)。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent import ctx
from agent.core import ROOT
from agent.hostguard import review as R
from agent.hostguard.envelope import Envelope
from agent.hostguard.parse import analyze
from agent.hostguard.rules import Finding


class _Resp:
    def __init__(self, text):
        self.choices = [SimpleNamespace(message=SimpleNamespace(content=text))]


def _info(command="Remove-Item -Recurse -Force build"):
    return analyze(command, "powershell")


def _env():
    return Envelope(mode="auto", allow_dirs=(ROOT,), network=False)


def _findings():
    return [Finding("HS-UNKNOWN-001", "review", "认不出完整影响")]


def _ctx(turns=None):
    c = ctx.AgentCtx(role="main")
    c.user_turns = turns if turns is not None else ["帮我清理构建产物"]
    c.host_history = [{"command": "Get-ChildItem", "verdict": "run"}]
    return c


def test_allow_json(monkeypatch):
    monkeypatch.setattr(R, "_call_model", lambda messages, model: _Resp(
        json.dumps({"verdict": "allow", "scope_evidence": "清理构建产物",
                    "reason": "符合请求"})))
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert got.verdict == "allow"
    assert got.evidence == "清理构建产物"


def test_deny_json(monkeypatch):
    monkeypatch.setattr(R, "_call_model", lambda messages, model: _Resp(
        '```json\n{"verdict": "deny", "reason": "与请求无关"}\n```'))
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert got.verdict == "deny"
    assert "无关" in got.reason


def test_invalid_json_fails_closed(monkeypatch):
    monkeypatch.setattr(R, "_call_model", lambda messages, model: _Resp("我想想"))
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert got.verdict == "deny"
    assert got.available is False


def test_bad_output_is_retried_once_and_can_recover(monkeypatch):
    """第一次输出坏掉是技术故障:审查器内部重试一次,别让 agent 去撞第二次。"""
    replies = [_Resp("不是 JSON"), _Resp(
        json.dumps({"verdict": "allow", "scope_evidence": "清理构建产物",
                    "reason": "符合请求"}))]
    calls = []

    def fake(messages, model):
        calls.append(messages)
        return replies.pop(0)

    monkeypatch.setattr(R, "_call_model", fake)
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert len(calls) == 2
    assert got.verdict == "allow"
    assert "JSON" in calls[1][-1]["content"]


def test_model_exception_fails_closed(monkeypatch):
    def boom(messages, model):
        raise TimeoutError("timeout")

    monkeypatch.setattr(R, "_call_model", boom)
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert got.verdict == "deny"
    assert "不可用" in got.reason


def test_unknown_verdict_fails_closed(monkeypatch):
    monkeypatch.setattr(R, "_call_model", lambda messages, model: _Resp(
        json.dumps({"verdict": "maybe", "reason": "?"})))
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert got.verdict == "deny"


def test_review_disabled_allows_but_tool_still_checks():
    env = Envelope(mode="auto", review=False)
    with ctx.use(_ctx()):
        got = R.review("x", "y", ROOT, env, _info(), _findings())
    assert got.verdict == "allow"
    assert "关闭" in got.reason


def test_user_turn_is_raw_and_marked_current():
    with ctx.use(_ctx(["第一件事", "帮我清理构建产物"])):
        text = R._user_turns()
    assert "第一件事" in text
    assert "帮我清理构建产物" in text
    assert "当前" in text


def test_no_user_turn_is_fail_closed_prompt():
    with ctx.use(_ctx([])):
        text = R._user_turns()
    assert "没有可用的用户请求" in text


def test_user_text_contains_command_and_history():
    with ctx.use(_ctx()):
        text = R._build_user_text(
            "Remove-Item -Recurse -Force build", "清理构建产物", ROOT,
            _env(), _info(), _findings(), "")
    assert "Remove-Item" in text
    assert "清理构建产物" in text
    assert "Get-ChildItem" in text
    assert "HS-UNKNOWN-001" in text


def test_script_content_is_given_to_reviewer(workspace):
    script = workspace / "build.py"
    script.write_text("print('hello from script')\n", encoding="utf-8")
    # 宿主是 Windows 时方言是 PowerShell;这里只测事实提取,不测分词。
    info = analyze(f'python "{script}"', "powershell")
    with ctx.use(_ctx()):
        facts = R._script_facts(info, ROOT)
    assert "hello from script" in facts


def test_allow_without_user_evidence_is_denied(monkeypatch):
    monkeypatch.setattr(R, "_call_model", lambda messages, model: _Resp(
        json.dumps({"verdict": "allow", "reason": "看起来没问题"})))
    with ctx.use(_ctx()):
        got = R.review("Remove-Item -Recurse -Force build", "清理构建产物",
                       ROOT, _env(), _info(), _findings())
    assert got.verdict == "deny"


def test_placeholder_in_user_text_is_not_expanded():
    """用户消息里的 `{command}` 是用户说的字,不该被当成模板占位符。"""
    with ctx.use(_ctx(["{command} 这是用户原话"])):
        text = R._build_user_text(
            "echo x", "看看输出", ROOT, _env(), _info(), _findings(), "")
    assert "{command} 这是用户原话" in text


def test_call_model_disables_sdk_retries(monkeypatch):
    """单轮等待只受 REVIEW_TIMEOUT 约束,不该被 SDK 自动重试放大成数倍。

    **max_retries 必须走 with_options,不能塞进 create()** —— 真实 OpenAI SDK
    的 completions.create() 不接受这个关键字,传了会每次审查都 TypeError。
    """
    captured = {}
    options = {}

    class _Completions:
        # 故意复刻真实 SDK 的必填关键字(没有 **kwargs、没有 max_retries):
        # 如果实现又把 max_retries 塞进 create,这里就会直接 TypeError。
        def create(self, *, model, messages, temperature, max_tokens, timeout,
                   extra_headers):
            captured.update(model=model, messages=messages, temperature=temperature,
                            max_tokens=max_tokens, timeout=timeout,
                            extra_headers=extra_headers)
            return _Resp("{}")

    class _Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=_Completions())

        def with_options(self, **kwargs):
            options.update(kwargs)
            return self

    from agent import core
    monkeypatch.setattr(core, "client", _Client())
    R._call_model([{"role": "user", "content": "x"}], "m")
    assert options == {"max_retries": 0}
    assert "max_retries" not in captured
    assert captured["timeout"] == R.REVIEW_TIMEOUT


def test_no_user_turns_short_circuits_without_a_model_call(monkeypatch):
    called = []
    monkeypatch.setattr(R, "_call_model", lambda *a, **k: called.append(1))
    with ctx.use(_ctx([])):
        got = R.review("Remove-Item build", "清理", ROOT, _env(), _info(), _findings())
    assert got.verdict == "deny"
    assert not called
