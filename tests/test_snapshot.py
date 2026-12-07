"""每轮快照:影子 git 仓库在会话目录里,每轮拍一对(轮前基线 before + 轮后 after)。

快照是**真起 git 子进程**的(不是 mock)—— mock git 等于测了个假的:排除项、
空改动不拍、累积补拍这些全靠 git 自己的行为,值得为它们付这点测试时间。
宿主没有 git 时整个文件跳过(生产代码对这种情况是降级,不是报错)。

helpers 默认 AUTO_SNAPSHOT=0,这里的用例自己打开。工作区每个测试都被 conftest
清空,但影子仓库在会话目录里、**不会**被清 —— 所以所有计数断言都用相对值。
"""
from __future__ import annotations

import json
import os
import shutil

import pytest

from agent import loop, session, snapshot
from agent.commands import Context, dispatch as dispatch_command
from agent.ctx import AgentCtx, use
from agent.tools import registry

from helpers import WS    # noqa: E402  (conftest 已把 tests/ 放上 sys.path)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="宿主机没有安装 git")

SID = None    # 每个用例现取(conftest 先建好测试会话)


def _snap(monkeypatch) -> str:
    """机器层的直通车:force=True 绕过门控。

    这些用例用 Path 直写文件(模拟外部改动),不经 dispatch、不会置位门控 ——
    它们测的是**门控以下**的机器(建仓/排除/体积闸),所以直达。
    门控行为本身由下面几个走真循环的用例测。
    """
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    sid = session.current_session_id()
    globals()["SID"] = sid
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn(force=True)
    return sid


def _count(sid: str) -> int:
    r = snapshot.run_git(sid, "rev-list", "--count", "HEAD")
    return int(r.stdout.strip()) if r is not None and r.returncode == 0 else 0


def _files(sid: str) -> list[str]:
    r = snapshot.run_git(sid, "ls-files")
    return r.stdout.split() if r is not None else []


def test_first_turn_creates_the_shadow_repo(monkeypatch):
    """第一次拍:仓库建出来,工作区内容全部入镜,提交信息是机器口径(before/after/exit)。"""
    (WS / "docs").mkdir(exist_ok=True)
    (WS / "docs" / "a.md").write_text("第一份内容", encoding="utf-8")
    sid = _snap(monkeypatch)

    assert (snapshot.shadow_dir(sid) / "HEAD").is_file()
    assert "docs/a.md" in _files(sid)
    log = snapshot.run_git(sid, "log", "-1", "--pretty=format:%s").stdout
    assert log.split(":", 1)[0] in ("before", "after", "exit")


def test_no_change_no_empty_snapshot(monkeypatch):
    """空改动不拍 —— 空快照只会把清单灌成噪音。"""
    (WS / "b.txt").write_text("内容", encoding="utf-8")
    sid = _snap(monkeypatch)
    before = _count(sid)

    with use(AgentCtx(role="main")):
        snapshot.end_of_turn(force=True)   # 什么都没变,再拍一次

    assert _count(sid) == before


def test_change_makes_a_new_snapshot(monkeypatch):
    """变了就有一张新的;改动被收进去。"""
    (WS / "b.txt").write_text("第一版", encoding="utf-8")
    sid = _snap(monkeypatch)
    before = _count(sid)

    (WS / "b.txt").write_text("第二版", encoding="utf-8")
    (WS / "new.txt").write_text("新增", encoding="utf-8")
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn(force=True)

    assert _count(sid) == before + 1
    assert "new.txt" in _files(sid)
    diff = snapshot.run_git(sid, "show", "--stat", "HEAD").stdout
    assert "b.txt" in diff


def test_secrets_and_user_repo_metadata_never_enter_snapshots(monkeypatch):
    """.env 不入镜(工具层 FS_DENY_READ 拦读,快照也不该复制一份密钥);
    .git/ 不入镜(工作区指向用户自己的项目时,那是他仓库的元数据)。"""
    (WS / ".env").write_text("SECRET_KEY=值", encoding="utf-8")
    (WS / "user.git").mkdir()          # 换个名字模拟:排除规则认的是真 .git/,这里至少验证 .env
    (WS / "keep.md").write_text("正常文件", encoding="utf-8")
    sid = _snap(monkeypatch)

    files = _files(sid)
    assert ".env" not in files, "密钥文件不该被复制进快照"
    assert "keep.md" in files


def test_loop_run_snapshots_at_turn_end(model, monkeypatch):
    """走真的循环:一轮里模型写了文件,就拍一对 —— 动手前的 before 和收尾的 after。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    sid = session.current_session_id()
    globals()["SID"] = sid
    before = _count(sid)

    model.set(
        ("先写文件", [model.call(
            "write_file", path="snap_from_loop.md", content="轮内写入")], ""),
        ("写完了", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("写一个文件", [{"role": "system", "content": "x"}])

    assert _count(sid) == before + 2, "一轮一对:轮前基线 + 轮后状态"
    assert "snap_from_loop.md" in _files(sid)
    subjects = snapshot.run_git(sid, "log", "-2", "--pretty=format:%s").stdout.splitlines()
    assert subjects[0].startswith("after: ")
    assert subjects[1].startswith("before: ")


def test_error_returns_still_snapshot(model, monkeypatch):
    """模型调用失败的收场也要拍 —— 半截改动正是最需要留影的时候。

    真实剧本:第一步入了一次写文件(门控置位),第二步网络断了 —— 这轮以
    "调用模型失败"收场,快照照样要把已经落盘的半截改动收进去。
    """
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    sid = session.current_session_id()
    globals()["SID"] = sid
    snapshot._CAPPED.discard(sid)
    calls = {"n": 0}

    def fake(messages):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("先写文件", [model.call(
                "write_file", path="half.md", content="半截状态")], "")
        raise RuntimeError("网络断")

    monkeypatch.setattr(loop, "stream_model", fake)
    before = _count(sid)

    with use(AgentCtx(role="main")):
        loop.run("做点什么", [{"role": "system", "content": "x"}])

    assert _count(sid) == before + 2, "半截改动也值得一对:before 有,after 也得有"
    assert "half.md" in _files(sid)


def test_chat_only_turns_do_not_snapshot(model, monkeypatch):
    """门控:纯聊天的轮零 git 开销 —— AI 什么都没写,不该扫整个工作区。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "chat-only-here")
    model.reply("只是聊聊")
    with use(AgentCtx(role="main")):
        loop.run("你好", [{"role": "system", "content": "x"}])

    assert not (snapshot.shadow_dir("chat-only-here") / "HEAD").exists(), \
        "纯聊天轮不该建仓库、更不该起 git"


def test_external_changes_ride_the_next_ai_turn(model, monkeypatch):
    """门控的代价如实记着:外部改动(用户手改/别的进程写)不入纯聊天轮的快照,
    顺带收进下一个 AI 编辑轮 —— add -A 是累积的,内容不会丢,只是晚一班。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "gate-external")
    (WS / "hand_edit.txt").write_text("用户自己改的", encoding="utf-8")
    model.reply("只是聊聊")
    with use(AgentCtx(role="main")):
        loop.run("你好", [{"role": "system", "content": "x"}])
    assert not (snapshot.shadow_dir("gate-external") / "HEAD").exists()

    model.set(
        ("写文件", [model.call("write_file", path="ai_edit.md", content="AI 的改动")], ""),
        ("完成", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("再写一个", [{"role": "system", "content": "x"}])

    files = _files("gate-external")
    assert "ai_edit.md" in files
    assert "hand_edit.txt" in files, "外部改动该被 AI 编辑轮顺带收进来"


def test_the_first_edit_does_not_claim_the_whole_repo(model, monkeypatch):
    """第一次编辑也不能把工作区原有内容算成 AI 的:一轮只有 after 相对 before 的那点 diff。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "blame-first-edit")
    sid = "blame-first-edit"
    (WS / "existing.md").write_text("本来就有", encoding="utf-8")
    (WS / "src").mkdir(exist_ok=True)
    (WS / "src" / "old.py").write_text("旧的", encoding="utf-8")

    model.set(
        ("写", [model.call("write_file", path="ai_new.md", content="AI 的")], ""),
        ("好", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("写一个文件", [{"role": "system", "content": "x"}])

    names = snapshot.run_git(sid, "diff", "--name-only", "HEAD~1", "HEAD").stdout.split()
    assert names == ["ai_new.md"], f"这一轮只该有 AI 碰过的文件,却带上了:{names}"
    subjects = snapshot.run_git(sid, "log", "-2", "--pretty=format:%s").stdout.splitlines()
    assert subjects[0].startswith("after: ")
    assert subjects[1].startswith("before: "), "第一张必须是 AI 动手之前的基线"


def test_human_edits_between_turns_land_in_the_baseline(model, monkeypatch):
    """两次 AI 编辑之间你手改的内容,被下一轮的 before: 收走 —— 不算在 AI 头上。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "blame-hand-edit")
    sid = "blame-hand-edit"

    model.set(
        ("写 a", [model.call("write_file", path="a_ai.md", content="A")], ""),
        ("完", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("第一步", [{"role": "system", "content": "x"}])

    (WS / "hand.md").write_text("用户手改", encoding="utf-8")     # 轮与轮之间的人为改动

    model.set(
        ("写 b", [model.call("write_file", path="b_ai.md", content="B")], ""),
        ("完", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("第二步", [{"role": "system", "content": "x"}])

    names = snapshot.run_git(sid, "diff", "--name-only", "HEAD~1", "HEAD").stdout.split()
    assert names == ["b_ai.md"], f"AI 这一轮只碰了 b_ai.md,不该带上人为改动:{names}"
    baseline = snapshot.run_git(
        sid, "show", "--name-only", "--pretty=format:", "HEAD~1").stdout.split()
    assert "hand.md" in baseline, "人为改动该落在轮前基线里,而不是 AI 的 after 里"


def test_restore_advice_only_touches_the_turns_files(model, monkeypatch):
    """恢复命令只圈定这一轮碰过的文件 —— 绝不出现 `-- .` 那种全仓库回滚。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "scoped-restore")
    # 指令层是 import 时绑定的,得单独换(和 test_snap_command_on_a_fresh_session 同理)
    monkeypatch.setattr("agent.commands.snap.current_session_id", lambda: "scoped-restore")
    sid = "scoped-restore"
    (WS / "untouched.md").write_text("别碰我", encoding="utf-8")
    (WS / "existing.md").write_text("原有内容", encoding="utf-8")

    model.set(
        ("改一个、建一个", [
            model.call("write_file", path="existing.md", content="AI 改过的", overwrite=True),
            model.call("write_file", path="ai_new.md", content="AI 新建的"),
        ], ""),
        ("完", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("写", [{"role": "system", "content": "x"}])

    head = snapshot.run_git(sid, "rev-parse", "--short", "HEAD").stdout.strip()
    out = dispatch_command(f"/snap {head}", Context(messages=[]))
    assert "restore --source=" in out, "改过的已有文件要能恢复到基线那一版"
    assert '"existing.md"' in out
    assert "git" in out and " rm -- " in out, "新建的文件只能用 rm 撤"
    assert '"ai_new.md"' in out
    assert " -- ." not in out, "不能给全仓库回滚的命令"
    assert "untouched.md" not in out, "没被 AI 碰过的文件不该出现在恢复清单里"


def test_snap_of_the_baseline_says_it_is_not_the_ai_change(model, monkeypatch):
    """根快照是轮前基线:要明说它不是 AI 的改动,也不给恢复命令。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "baseline-view")
    monkeypatch.setattr("agent.commands.snap.current_session_id", lambda: "baseline-view")
    sid = "baseline-view"

    model.set(
        ("写", [model.call("write_file", path="one.md", content="x")], ""),
        ("完", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("写", [{"role": "system", "content": "x"}])

    root = snapshot.run_git(sid, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
    out = dispatch_command(f"/snap {root}", Context(messages=[]))
    assert "基线" in out
    assert "before:" in out
    assert "restore --source" not in out, "基线不是让人回滚的目标"


def test_only_writes_trip_the_gate():
    """读不置位、写置位 —— 门控的判据是「动过文件」,不是「碰过文件工具」。"""
    c = AgentCtx(role="main")
    with use(c):
        registry.dispatch("read_file", json.dumps({"path": "不存在.txt"}))
        assert c.file_ops_this_turn is False, "读(哪怕失败)不该触发门控"

        registry.dispatch("write_file", json.dumps({"path": "gated.txt", "content": "x"}))
        assert c.file_ops_this_turn is True


def test_unledgered_write_families_are_registered():
    """容器/git/download/vm_pull 不走 touches 声明但会改工作区 ——
    门控漏登记一个,那一族的轮就永远不会被快照收进。"""
    for name in ("run_python", "run_command", "git", "download", "vm_pull"):
        assert name in registry._MAY_WRITE_WORKSPACE, \
            f"{name} 可能改工作区文件,却不在门控的登记里"


def test_subagent_snapshots_land_in_its_own_session(monkeypatch):
    """子 agent 的快照进它自己会话的仓库 —— 和 /ops 的账同一个归属口径。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    (WS / "from_sub.md").write_text("子 agent 的产出", encoding="utf-8")
    with use(AgentCtx(role="sub", task_id="t5", session="snap-sub-session")):
        snapshot.end_of_turn(force=True)

    files = _files("snap-sub-session")
    assert "from_sub.md" in files


def test_size_cap_stops_snapshotting_and_says_so(monkeypatch):
    """体积闸:仓库超上限就停拍,之后再有改动也不拍 —— 宁可撤网,不填满用户的盘。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setenv("AUTO_SNAPSHOT_MAX_MB", "1")     # 上限压到 1MB,好让闸门快点触发
    sid = session.current_session_id()
    globals()["SID"] = sid
    snapshot._CAPPED.discard(sid)                        # 别的用例可能已经触发过,从头来

    # 3MB 不可压缩内容(os.urandom,zlib 压不动),拍一次就过 1MB 上限
    (WS / "big.bin").write_bytes(os.urandom(3 * 1024 * 1024))
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn(force=True)
    assert sid in snapshot._CAPPED, "仓库超了上限,该停拍了"
    before = _count(sid)

    # 闸落下之后再改文件:不拍、不提交
    (WS / "after_cap.txt").write_text("闸门落下之后", encoding="utf-8")
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn(force=True)
    assert _count(sid) == before


def test_missing_git_disables_snapshots(monkeypatch):
    """宿主没有 git:降级为不拍、不建仓库、不崩;提示一次(不在断言里,看终端即可)。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    # 用一个全新会话:别的用例已经把当前会话的仓库建起来了,这里要验的是"没建过"
    monkeypatch.setattr("agent.session.current_session_id", lambda: "no-git-here")
    sid = "no-git-here"

    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()

    assert not (snapshot.shadow_dir(sid) / "HEAD").exists()


def test_flag_off_means_completely_silent(monkeypatch):
    """AUTO_SNAPSHOT=0:不起 git、不建仓库、不提示(用户自己关的,不用跟他说什么)。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "0")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "flag-off-here")
    sid = "flag-off-here"

    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()

    assert not (snapshot.shadow_dir(sid) / "HEAD").exists()


# ---------------- /snap 指令 ----------------


def test_snap_command_lists_and_inspects(monkeypatch):
    """/snap 列清单、/snap <快照号> 看单张、/snap diff 现形快照之后的改动。"""
    sid = _snap(monkeypatch)                       # 先有一张
    # 体积闸的用例可能已把这个会话标进 _CAPPED(模块状态跨用例留着),先摘掉再拍。
    # force:文件是直写盘的(不经 dispatch),门控不会置位 —— 这里测的是指令层。
    snapshot._CAPPED.discard(sid)
    (WS / "manual.md").write_text("用户自己改的", encoding="utf-8")
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn(force=True)           # 收进第二张
    head = snapshot.run_git(sid, "rev-parse", "--short", "HEAD").stdout.strip()

    out = dispatch_command("/snap", Context(messages=[]))
    assert "exit:" in out and str(snapshot.shadow_dir(sid)) in out

    one = dispatch_command(f"/snap {head}", Context(messages=[]))
    assert "manual.md" in one, "单张视图里要能看到那张快照改的文件"
    assert "restore --source" in one, "恢复用的现成命令要打出来"
    assert " -- ." not in one, "不能出现全仓库回滚的命令"

    # 快照之后的外部改动(用户手写、别的进程写的)—— /snap diff 现形
    (WS / "outside.txt").write_text("快照之后冒出来的", encoding="utf-8")
    diff = dispatch_command("/snap diff", Context(messages=[]))
    assert "outside.txt" in diff


def test_snap_command_on_a_fresh_session(monkeypatch):
    """没拍过的会话:一句话说清,并给出仓库位置(用户该知道东西会在哪儿)。"""
    monkeypatch.setattr("agent.commands.snap.current_session_id",
                        lambda: "从没拍过快照的会话")
    out = dispatch_command("/snap", Context(messages=[]))
    assert "还没有快照" in out
    assert "shadow.git" in out


def test_reset_draws_a_snapshot_line_without_deleting_old_ones(model, monkeypatch):
    """`/new` 之后默认只看新快照;旧快照不删,还能按旧号恢复。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr("agent.session.current_session_id", lambda: "reset-snap")
    monkeypatch.setattr("agent.commands.snap.current_session_id", lambda: "reset-snap")
    sid = "reset-snap"

    model.set(
        ("写", [model.call("write_file", path="before_reset.md", content="x")], ""),
        ("完", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("写", [{"role": "system", "content": "x"}])
    old_head = snapshot.run_git(sid, "rev-parse", "--short", "HEAD").stdout.strip()

    out = dispatch_command("/reset", Context(messages=[]))
    assert "已重置" in out

    view = dispatch_command("/snap", Context(messages=[]))
    assert "重置之后还没有新快照" in view

    all_view = dispatch_command("/snap all", Context(messages=[]))
    assert "after:" in all_view and "before:" in all_view, "旧快照还在,只是默认不显示"

    # 旧快照号照常能看 —— 重置不该把后悔药弄丢
    one = dispatch_command(f"/snap {old_head}", Context(messages=[]))
    assert "before_reset.md" in one

    # 重置之后的新一轮照常拍,默认视图只显示这之后的
    model.set(
        ("再写", [model.call("write_file", path="after_reset.md", content="y")], ""),
        ("完", [], ""),
    )
    with use(AgentCtx(role="main")):
        loop.run("再写", [{"role": "system", "content": "x"}])

    default_view = dispatch_command("/snap", Context(messages=[]))
    assert default_view.count("after:") == 1, "默认视图只剩重置后的那一张"
    assert dispatch_command("/snap all", Context(messages=[])).count("after:") >= 2


def test_reset_without_snapshots_creates_no_repo(monkeypatch):
    """纯聊天会话按一次 /new,不该为此凭空建出影子仓库。"""
    monkeypatch.setattr("agent.session.current_session_id", lambda: "reset-empty")

    assert "已重置" in dispatch_command("/reset", Context(messages=[]))
    assert not (snapshot.shadow_dir("reset-empty") / "HEAD").exists()


def test_snap_is_hidden_from_the_model():
    """和 /ops 同一个口径:快照是用户的后悔药,不进模型的提示词。"""
    from agent.commands import system_message
    assert "/snap" not in system_message()
