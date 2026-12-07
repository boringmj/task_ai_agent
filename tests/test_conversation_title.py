"""会话标题:DeepSeek 官方在首轮回答时顺带生成,不额外请求、不额外计费。

测的是三件事:
  · 只在**主 agent 的首轮请求**上要标题,拿到 / 要过之后不再要;
  · 子 agent 不要标题(它是任务,不是会话);
  · 官方没给(拒答、出错)时,用用户第一句话兜底,列表里总得有个名字。
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from agent import llm, session
from agent.ctx import AgentCtx, use


class _Client:
    """假 client:返回一条流式 chunk,并把请求参数记下来。"""

    def __init__(self, title: str | None = None):
        self.calls: list[dict] = []
        self.title = title
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        delta = NS(content="好", tool_calls=None, reasoning_content=None,
                   title=self.title)
        chunk = NS(choices=[NS(delta=delta)], usage=None, title=None)
        return iter([chunk])


@pytest.fixture
def titles(monkeypatch):
    """把标题的读写换成一个内存 dict,不碰索引文件。"""
    store: dict[str, str] = {}
    monkeypatch.setattr(session, "current_session_id", lambda: "s-title")
    monkeypatch.setattr(session, "session_title", lambda sid: store.get(sid, ""))
    monkeypatch.setattr(session, "set_session_title",
                        lambda sid, title: store.__setitem__(sid, title))
    monkeypatch.setattr(llm, "CONVERSATION_TITLE", True)
    llama = llm
    llama.reset_title_attempt()
    return store


def test_the_first_request_asks_for_a_title_and_stores_it(monkeypatch, titles):
    client = _Client(title="北京明天天气")
    monkeypatch.setattr(llm, "client", client)

    llm.stream_model([{"role": "user", "content": "北京明天会下雨吗"}])

    assert client.calls[0]["extra_body"] == {"title": {"enabled": True}}
    assert titles["s-title"] == "北京明天天气"


def test_the_title_is_only_requested_once(monkeypatch, titles):
    """拿到标题后不再要 —— 否则每轮都让服务端白等最多 5 秒。"""
    client = _Client(title="标题")
    monkeypatch.setattr(llm, "client", client)

    llm.stream_model([{"role": "user", "content": "第一句"}])
    llm.stream_model([{"role": "user", "content": "第二句"}])

    assert "extra_body" in client.calls[0]
    assert "extra_body" not in client.calls[1]


def test_a_session_that_already_has_a_title_does_not_ask_again(monkeypatch, titles):
    titles["s-title"] = "旧标题"
    client = _Client(title="新标题")
    monkeypatch.setattr(llm, "client", client)

    llm.stream_model([{"role": "user", "content": "hi"}])

    assert "extra_body" not in client.calls[0]


def test_sub_agents_never_ask_for_titles(monkeypatch, titles):
    client = _Client(title="不该出现的标题")
    monkeypatch.setattr(llm, "client", client)

    with use(AgentCtx(role="sub", task_id="t1")):
        llm.stream_model([{"role": "user", "content": "干活"}])

    assert "extra_body" not in client.calls[0]
    assert "s-title" not in titles


def test_title_can_be_switched_off(monkeypatch, titles):
    monkeypatch.setattr(llm, "CONVERSATION_TITLE", False)
    client = _Client(title="不要")
    monkeypatch.setattr(llm, "client", client)

    llm.stream_model([{"role": "user", "content": "hi"}])

    assert "extra_body" not in client.calls[0]


def test_the_first_user_message_is_the_fallback_title(monkeypatch, titles):
    """官方没给标题时,列表里至少要有用户第一句话。"""
    from agent import cli

    monkeypatch.setattr(cli, "TITLE_FALLBACK", True)

    cli._ensure_session_title("帮我看看这个报错到底是什么意思,一直重复出现")

    assert titles["s-title"].startswith("帮我看看这个报错")
    assert len(titles["s-title"]) <= 31


def test_a_fallback_never_overwrites_an_existing_title(monkeypatch, titles):
    from agent import cli

    titles["s-title"] = "官方标题"
    monkeypatch.setattr(cli, "TITLE_FALLBACK", True)

    cli._ensure_session_title("用户说的话")

    assert titles["s-title"] == "官方标题"


def test_the_fallback_still_works_when_official_titles_are_off(monkeypatch, titles):
    """第三方网关下 CONVERSATION_TITLE 是 False,但兜底不花请求,标题不该一起消失。"""
    from agent import cli

    monkeypatch.setattr(llm, "CONVERSATION_TITLE", False)
    monkeypatch.setattr(cli, "TITLE_FALLBACK", True)

    cli._ensure_session_title("第三方网关下的第一句话")

    assert titles["s-title"].startswith("第三方网关下的第一句话")


def test_an_interrupted_request_does_not_consume_the_title_attempt(monkeypatch, titles):
    """请求失败/被打断不算「要过了」—— 下一轮还得能要官方标题。"""
    class _Broken:
        def __init__(self):
            self.calls: list[dict] = []
            self.chat = NS(completions=NS(create=self._create))

        def _create(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise RuntimeError("网络断了")
            return iter([NS(choices=[NS(delta=NS(
                content="好", tool_calls=None, reasoning_content=None, title="重试成功"))],
                usage=None, title=None)])

    client = _Broken()
    monkeypatch.setattr(llm, "client", client)

    with pytest.raises(RuntimeError):
        llm.stream_model([{"role": "user", "content": "hi"}])
    llm.stream_model([{"role": "user", "content": "hi"}])

    assert len(client.calls) == 2
    assert "extra_body" in client.calls[1]
    assert titles["s-title"] == "重试成功"
