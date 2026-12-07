"""会话标识头:只有配置了 `SESSION_HEADER` 才会带。

这玩意儿对某些第三方网关是硬要求(漏了直接 400),但**默认不该出现在请求里** ——
DeepSeek 官方不需要它,多带一个自定义头只是噪音。所以它必须是一条兼容配置。
"""
from __future__ import annotations

from types import SimpleNamespace as NS

from agent import llm, loop, session
from agent.ctx import AgentCtx, use


class _Recorder:
    """假 client:记下每次请求的 kwargs,不碰网络。"""

    def __init__(self, reply: str = ""):
        self.calls: list[dict] = []
        self.reply = reply
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            return []                       # 流式:空迭代即可,拼装逻辑不需要数据
        return NS(choices=[NS(message=NS(content=self.reply))])


def test_no_custom_header_by_default(monkeypatch):
    """没配 SESSION_HEADER 时不发自定义头。"""
    rec = _Recorder()
    monkeypatch.setattr(llm, "client", rec)
    monkeypatch.setattr(llm, "SESSION_HEADER", "")

    llm.stream_model([{"role": "user", "content": "hi"}])

    assert rec.calls[0]["extra_headers"] == {}


def test_the_configured_header_carries_the_current_session(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(llm, "client", rec)
    monkeypatch.setattr(llm, "SESSION_HEADER", "x-session-id")

    llm.stream_model([{"role": "user", "content": "hi"}])

    sid = session.current_session_id()
    assert rec.calls[0]["extra_headers"] == {"x-session-id": sid}


def test_sub_agent_gets_its_own_session_id(monkeypatch):
    """子 agent 是另一段独立对话 —— 共用一个 id 会让路由和缓存互相干扰。"""
    monkeypatch.setattr(llm, "SESSION_HEADER", "x-session-id")
    main = _Recorder()
    monkeypatch.setattr(llm, "client", main)
    llm.stream_model([{"role": "user", "content": "hi"}])
    main_sid = main.calls[0]["extra_headers"]["x-session-id"]

    sub = _Recorder()
    monkeypatch.setattr(llm, "client", sub)
    with use(AgentCtx(role="sub", task_id="t7")):
        llm.stream_model([{"role": "user", "content": "hi"}])
    sub_sid = sub.calls[0]["extra_headers"]["x-session-id"]

    assert sub_sid == f"{session.current_session_id()}-t7"
    assert sub_sid != main_sid


def test_compact_requests_carry_the_same_header(monkeypatch):
    monkeypatch.setattr(llm, "SESSION_HEADER", "x-session-id")
    rec = _Recorder(reply="摘要")
    monkeypatch.setattr(loop, "client", rec)

    loop.compact([
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
    ])

    assert rec.calls, "压缩应当发出一次请求"
    assert rec.calls[0]["extra_headers"] == llm.session_headers()
