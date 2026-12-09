"""跨重启的成本账:主会话用量落盘 + 子 agent 合计。

原来的账只活一半:子 agent 有 `meta.json.usage`,主会话只有内存里的 `total_usage`,
重启之后「这场会话花了多少」就没了。这里钉住落盘、读回,以及清单里的合计视角。
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import helpers  # noqa: F401 - 先导入,把测试环境钉好
from agent import cli, ctx, llm, session, tasks


def _usage(prompt=1000, completion=50, hit=900, miss=100):
    return NS(prompt_tokens=prompt, completion_tokens=completion,
              prompt_cache_hit_tokens=hit, prompt_cache_miss_tokens=miss)


# ============================== 落盘与读回 ==============================

def test_usage_round_trips_through_the_session_directory():
    sid = session.new_session_id()
    session.save_usage(sid, {"requests": 3, "prompt": 1200, "completion": 90,
                             "cache_hit": 1000, "cache_miss": 200})

    assert session.load_usage(sid) == {"requests": 3, "prompt": 1200,
                                       "completion": 90, "cache_hit": 1000,
                                       "cache_miss": 200}


def test_a_missing_or_broken_usage_file_reads_as_zero():
    sid = session.new_session_id()
    assert session.load_usage(sid)["requests"] == 0

    session.session_dir(sid).mkdir(parents=True, exist_ok=True)
    session.usage_file(sid).write_text("{ 这不是 json", encoding="utf-8")
    assert session.load_usage(sid) == {"requests": 0, "prompt": 0, "completion": 0,
                                       "cache_hit": 0, "cache_miss": 0}


def test_clearing_usage_removes_the_file():
    sid = session.new_session_id()
    session.save_usage(sid, {"requests": 1, "prompt": 10, "completion": 1})
    session.clear_usage(sid)

    assert not session.usage_file(sid).exists()


def test_nan_or_infinity_in_the_file_does_not_crash_startup():
    """json.loads 默认接受 NaN/Infinity,而 int(nan) 会抛异常 —— 启动不能因此崩。"""
    sid = session.new_session_id()
    session.session_dir(sid).mkdir(parents=True, exist_ok=True)
    session.usage_file(sid).write_text(
        '{"requests": NaN, "prompt": Infinity, "completion": 5}', encoding="utf-8")

    loaded = session.load_usage(sid)

    assert loaded["requests"] == 0 and loaded["prompt"] == 0
    assert loaded["completion"] == 5, "好的字段不该跟着坏字段一起丢"


def test_an_unreadable_file_is_not_read_as_zero_and_overwritten():
    """瞬时读不了(被占用)不等于账是 0;拿零去写会把旧账永久抹掉。"""
    sid = session.current_session_id()
    session.clear_usage(sid)
    session.usage_file(sid).mkdir(parents=True)     # read_text 会抛 IsADirectoryError
    try:
        main = ctx.AgentCtx(role="main")
        with ctx.use(main):
            cli._load_session_usage(sid)
            assert main.usage_unreadable is True
            llm._record_usage(_usage())
        assert session.usage_file(sid).is_dir(), "读不了的旧账被零值覆盖了"
    finally:
        session.usage_file(sid).rmdir()


# ============================== 谁在记账 ==============================

def test_the_main_agent_persists_every_request_immediately():
    sid = session.current_session_id()
    session.clear_usage(sid)
    main = ctx.AgentCtx(role="main")
    with ctx.use(main):
        llm._record_usage(_usage())

    assert session.load_usage(sid)["requests"] == 1, \
        "主会话的账没有落盘 —— 重启后又只剩一半"


def test_a_subagent_does_not_write_the_main_session_ledger():
    sid = session.current_session_id()
    session.clear_usage(sid)
    sub = ctx.AgentCtx(role="sub", task_id="t1")
    with ctx.use(sub):
        llm._record_usage(_usage())

    assert session.load_usage(sid)["requests"] == 0, \
        "子 agent 的账记到了主会话头上"


# ============================== 重启后的展示 ==============================

def test_restoring_usage_also_aligns_the_turn_start():
    sid = session.new_session_id()
    session.save_usage(sid, {"requests": 7, "prompt": 7000, "completion": 70,
                             "cache_hit": 6000, "cache_miss": 1000})
    main = ctx.AgentCtx(role="main")
    with ctx.use(main):
        cli._load_session_usage(sid)

        assert main.total_usage["requests"] == 7
        assert main.turn_start == main.total_usage, \
            "重启后 turn_start 没对齐,整段历史会被算成「本轮」"
        text = llm.usage_detail()

    assert "本会话:7 次请求" in text
    assert "重启后还没有新请求" in text


# ============================== 子 agent 合计 ==============================

def test_the_listing_adds_up_every_subagent_in_this_session():
    sid = tasks._sid()
    tasks._TASKS["t1"] = tasks.Task(
        id="t1", prompt="甲", session=sid, status="done",
        usage={"requests": 2, "prompt": 1000, "completion": 50,
               "cache_hit": 900, "cache_miss": 100})
    tasks._TASKS["t2"] = tasks.Task(
        id="t2", prompt="乙", session=sid, status="closed",
        usage={"requests": 3, "prompt": 2000, "completion": 80,
               "cache_hit": 1500, "cache_miss": 500})
    tasks._TASKS["t3"] = tasks.Task(
        id="t3", prompt="别的会话", session="other", status="done",
        usage={"requests": 99, "prompt": 99999, "completion": 999})

    out = tasks.listing()

    assert "本会话子 agent 合计:2 个" in out, "已关闭的也要算进去"
    assert "5 次请求" in out
    assert "输入 3,000" in out and "输出 130" in out
    assert "99" not in out, "把别的会话的账也算进来了"


def test_switching_loads_the_target_sessions_tasks():
    """`recover()` 只扫启动时的会话;切过去之后,目标会话的任务也得进内存。"""
    target = session.new_session_id()
    tasks._save(tasks.Task(
        id="t9", prompt="以前干的活", session=target, status="running",
        usage={"requests": 2, "prompt": 1000, "completion": 50,
               "cache_hit": 900, "cache_miss": 100}))

    assert tasks.adopt_session(target) == 1
    got = tasks.get("t9")
    assert got is not None and got.status == "interrupted", \
        "切过去时它早就是死的了,不能还挂着 running"
    assert "2 次请求" in tasks._usage_total_line(target)


def test_a_running_task_contributes_its_live_usage():
    """跑着的任务还没收尾,`t.usage` 是空的;合计得看它活上下文里的账。"""
    sid = session.new_session_id()
    t = tasks.Task(id="t3", prompt="长活", session=sid, status="running")
    t.ctx = ctx.AgentCtx(role="sub", task_id="t3")
    t.ctx.total_usage = {"requests": 2, "prompt": 1000, "completion": 50,
                         "cache_hit": 900, "cache_miss": 100}
    tasks._TASKS["t3"] = t

    line = tasks._usage_total_line(sid)

    assert "2 次请求" in line and "1 个" in line


def test_the_reset_marker_excludes_tasks_from_before_new():
    """`/new` 之后 `/tokens` 归零,子 agent 合计也得从同一条线后面算。"""
    sid = session.new_session_id()
    tasks._TASKS["old"] = tasks.Task(
        id="old", prompt="旧对话的活", session=sid, status="closed",
        created="2020-01-01 00:00:00",
        usage={"requests": 40, "prompt": 40000, "completion": 400})
    tasks.mark_reset(sid)
    tasks._TASKS["new"] = tasks.Task(
        id="new", prompt="新对话的活", session=sid, status="done",
        created="2099-01-01 00:00:00",
        usage={"requests": 2, "prompt": 2000, "completion": 20})

    line = tasks._usage_total_line(sid)

    assert "1 个" in line and "2 次请求" in line
    assert "40 次请求" not in line


# ============================== 别的请求也要记账 ==============================

def test_compaction_records_its_own_request(monkeypatch):
    from types import SimpleNamespace as NS

    from agent import loop

    usage = NS(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=50)
    monkeypatch.setattr(loop, "client", NS(chat=NS(completions=NS(
        create=lambda **kw: NS(choices=[NS(message=NS(content="摘要"))], usage=usage)))))
    main = ctx.AgentCtx(role="main")
    with ctx.use(main):
        loop.compact([{"role": "user", "content": "a"},
                      {"role": "assistant", "content": "b"}])

    assert main.total_usage["requests"] == 1, "压缩请求没记账"
