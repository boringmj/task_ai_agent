"""前置思考:一次独立请求,结果替换用户原始输入。

**测试里默认 PRETHINK=0**(见 helpers.py)—— 否则每个走 `loop.run` 的用例都会真的
打一次模型。这里的用例自己把开关打开,并把 `llm.client` 换成假客户端,零网络。
"""
from __future__ import annotations

from types import SimpleNamespace

from agent import llm, loop
from agent.ctx import AgentCtx, use


class _Recorder:
    """假模型客户端:记下请求参数,返回固定文本。"""

    def __init__(self, reply: str = "", error: Exception | None = None):
        self.calls: list[dict] = []
        self.reply = reply
        self.error = error
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.reply))],
            usage=None,
        )


def test_prethink_is_a_separate_request_without_tools(monkeypatch):
    """它是一次独立的 chat 请求:不传 tools,系统提示词是「前置思考器」。"""
    rec = _Recorder(reply="# 前置思考结果\n\n## 用户原始输入\n\n你好\n\n## 回复建议\n\n简短回应")
    monkeypatch.setattr(llm, "client", rec)

    out = llm.prethink("你好", [
        {"role": "system", "content": "主会话的系统提示词,不该进前置思考"},
        {"role": "user", "content": "早"},
        {"role": "assistant", "content": "早"},
    ])

    assert out.startswith("# 前置思考结果")
    call = rec.calls[0]
    assert "tools" not in call, "前置思考不该带工具"
    system_text = call["messages"][0]["content"]
    user_text = call["messages"][1]["content"]
    assert "前置思考器" in system_text
    assert "你好" in user_text
    assert "早" in user_text, "最近对话要带进去,否则判断不了上下文"
    assert "主会话的系统提示词" not in user_text, "主系统提示词不该整段塞给前置思考"
    assert "{transcript}" not in user_text and "{user_input}" not in user_text


def test_prompts_keep_the_conversational_initiative_rule():
    """闲聊不该被 AI 抢话 —— 这条规则写在前置思考器的说明里,不能悄悄丢。"""
    from agent import prompts

    assert "对话主导权" in prompts.load("prethink_instruction")
    assert "主导权在用户" in prompts.load("prethink")
    # 光说「别引导」不够,得把最常见的抢话句式点名
    assert "有什么可以帮你" in prompts.load("prethink_instruction")
    assert "有什么可以帮你" in prompts.load("prethink")
    assert "别抢用户的话头" in prompts.load("common")
    # 主响应模型自己也必须知道这条规则,不能只写在前置思考器的提示词里
    assert "把节奏留给用户" in prompts.load("system")
    assert "硬性要求" in prompts.load("prethink_instruction")


def test_prethink_adds_the_heading_when_the_model_omits_it(monkeypatch):
    rec = _Recorder(reply="## 用户原始输入\n\n你好")
    monkeypatch.setattr(llm, "client", rec)

    out = llm.prethink("你好", [])

    assert out.startswith("# 前置思考结果")


def test_prethink_failure_returns_empty_and_does_not_raise(monkeypatch):
    rec = _Recorder(error=RuntimeError("boom"))
    monkeypatch.setattr(llm, "client", rec)

    assert llm.prethink("你好", []) == ""


def test_run_replaces_raw_input_with_structured_result(model, monkeypatch):
    """主 agent 的历史里是结构化结果,不是原始的那句话。"""
    monkeypatch.setattr(loop, "PRETHINK", True)
    monkeypatch.setattr(
        loop, "prethink",
        lambda text, messages: "# 前置思考结果\n\n## 用户原始输入\n\n你好\n\n"
                               "## 回复建议\n\n简短回应",
    )
    model.reply("你好,有什么可以帮你?")

    messages: list[dict] = [{"role": "system", "content": "x"}]
    loop.run("你好", messages)

    users = [m for m in messages if m["role"] == "user"]
    assert len(users) == 1
    assert users[0]["content"].startswith("[系统] # 前置思考结果")
    assert "你好" in users[0]["content"], "原始输入必须保留在结构化结果里"
    assert users[0]["content"] != "你好", "原始输入应该被结构化结果替换"


def test_run_falls_back_to_raw_input_when_prethink_fails(model, monkeypatch):
    monkeypatch.setattr(loop, "PRETHINK", True)
    monkeypatch.setattr(loop, "prethink", lambda text, messages: "")
    model.reply("好")

    messages: list[dict] = [{"role": "system", "content": "x"}]
    loop.run("你好", messages)

    assert [m["content"] for m in messages if m["role"] == "user"] == ["你好"]


class _Out:
    """接住当前 agent 的输出,检查屏幕上到底打了什么。"""

    def __init__(self):
        self.lines: list[str] = []

    def print(self, *args, **kwargs):
        if args:
            self.lines.append(str(args[0]))


def test_quiet_prethink_shows_a_hint_instead_of_the_analysis(model, monkeypatch):
    """折叠模式:前置思考照常跑,但屏幕上只有一行进度,不刷整段分析。"""
    monkeypatch.setattr(loop, "PRETHINK", True)
    monkeypatch.setattr(loop, "PRETHINK_VERBOSE", False)
    monkeypatch.setattr(
        loop, "prethink",
        lambda text, messages: "# 前置思考结果\n\n## 回复建议\n\n简短回应",
    )
    model.reply("好")

    out = _Out()
    messages: list[dict] = [{"role": "system", "content": "x"}]
    with use(AgentCtx(role="main", console=out)):
        loop.run("你好", messages)

    shown = "\n".join(out.lines)
    assert "* 前置思考中..." in shown
    assert "回复建议" not in shown, "折叠模式下不该把整段分析打到屏幕上"
    # 但历史里必须仍是结构化结果 —— 折叠的只是显示
    assert messages[1]["content"].startswith("[系统] # 前置思考结果")


def test_verbose_prethink_still_prints_the_analysis(model, monkeypatch):
    monkeypatch.setattr(loop, "PRETHINK", True)
    monkeypatch.setattr(loop, "PRETHINK_VERBOSE", True)
    monkeypatch.setattr(
        loop, "prethink",
        lambda text, messages: "# 前置思考结果\n\n## 回复建议\n\n简短回应",
    )
    model.reply("好")

    out = _Out()
    with use(AgentCtx(role="main", console=out)):
        loop.run("你好", [{"role": "system", "content": "x"}])

    assert "回复建议" in "\n".join(out.lines)


def test_run_skips_prethink_for_sub_agents(model, monkeypatch):
    """子 agent 接的是主 agent 写好的任务描述,不重复做一次前置思考。"""
    called: list[str] = []
    monkeypatch.setattr(loop, "PRETHINK", True)
    monkeypatch.setattr(loop, "prethink",
                        lambda text, messages: called.append(text) or "")
    model.reply("好")

    messages: list[dict] = [{"role": "system", "content": "x"}]
    with use(AgentCtx(role="sub", task_id="t1")):
        loop.run("干活", messages)

    assert called == []
    assert [m["content"] for m in messages if m["role"] == "user"] == ["干活"]


def test_prethink_transcript_accepts_image_content_list(monkeypatch):
    """带图片的消息 content 是 list;前置思考的最近对话不能拿 .strip() 撞上去。"""
    rec = _Recorder(reply="# 前置思考结果\n\n## 回复建议\n\n看图后回答")
    monkeypatch.setattr(llm, "client", rec)
    history = [
        {"role": "user", "content": [
            {"type": "text", "text": "这张截图是什么问题"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
        {"role": "assistant", "content": "看起来是磁盘分区的问题"},
    ]
    out = llm.prethink("继续", history)
    assert out.startswith("# 前置思考结果")
    transcript = rec.calls[0]["messages"][1]["content"]
    assert "这张截图是什么问题" in transcript
    assert "[图片]" in transcript
    assert "base64" not in transcript
