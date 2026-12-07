"""每轮快照:影子 git 仓库在会话目录里,每轮结束自动拍一张。

快照是**真起 git 子进程**的(不是 mock)—— mock git 等于测了个假的:排除项、
空改动不拍、累积补拍这些全靠 git 自己的行为,值得为它们付这点测试时间。
宿主没有 git 时整个文件跳过(生产代码对这种情况是降级,不是报错)。

helpers 默认 AUTO_SNAPSHOT=0,这里的用例自己打开。工作区每个测试都被 conftest
清空,但影子仓库在会话目录里、**不会**被清 —— 所以所有计数断言都用相对值。
"""
from __future__ import annotations

import os
import shutil

import pytest

from agent import loop, session, snapshot
from agent.commands import Context, dispatch as dispatch_command
from agent.ctx import AgentCtx, use

from helpers import WS    # noqa: E402  (conftest 已把 tests/ 放上 sys.path)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="宿主机没有安装 git")

SID = None    # 每个用例现取(conftest 先建好测试会话)


def _snap(monkeypatch) -> str:
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    sid = session.current_session_id()
    globals()["SID"] = sid
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()
    return sid


def _count(sid: str) -> int:
    r = snapshot.run_git(sid, "rev-list", "--count", "HEAD")
    return int(r.stdout.strip()) if r is not None and r.returncode == 0 else 0


def _files(sid: str) -> list[str]:
    r = snapshot.run_git(sid, "ls-files")
    return r.stdout.split() if r is not None else []


def test_first_turn_creates_the_shadow_repo(monkeypatch):
    """第一次拍:仓库建出来,工作区内容全部入镜,提交信息是机器口径。"""
    (WS / "docs").mkdir(exist_ok=True)
    (WS / "docs" / "a.md").write_text("第一份内容", encoding="utf-8")
    sid = _snap(monkeypatch)

    assert (snapshot.shadow_dir(sid) / "HEAD").is_file()
    assert "docs/a.md" in _files(sid)
    log = snapshot.run_git(sid, "log", "-1", "--pretty=format:%s").stdout
    assert log.startswith("auto: ")


def test_no_change_no_empty_snapshot(monkeypatch):
    """空改动不拍 —— 空快照只会把清单灌成噪音。"""
    (WS / "b.txt").write_text("内容", encoding="utf-8")
    sid = _snap(monkeypatch)
    before = _count(sid)

    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()      # 什么都没变,再拍一次

    assert _count(sid) == before


def test_change_makes_a_new_snapshot(monkeypatch):
    """变了就有一张新的;改动被收进去。"""
    (WS / "b.txt").write_text("第一版", encoding="utf-8")
    sid = _snap(monkeypatch)
    before = _count(sid)

    (WS / "b.txt").write_text("第二版", encoding="utf-8")
    (WS / "new.txt").write_text("新增", encoding="utf-8")
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()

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
    """走真的循环:一轮里模型写了文件,收尾就有一张包含它的快照(不需要谁记得调)。"""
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

    assert _count(sid) == before + 1
    assert "snap_from_loop.md" in _files(sid)


def test_error_returns_still_snapshot(model, monkeypatch):
    """模型调用失败的收场也要拍 —— 半截改动正是最需要留影的时候。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    monkeypatch.setattr(loop, "stream_model", lambda messages: (_ for _ in ()).throw(RuntimeError("网络断")))
    sid = session.current_session_id()
    globals()["SID"] = sid
    (WS / "half.txt").write_text("半截状态", encoding="utf-8")   # 模拟失败前已有的改动
    before = _count(sid)

    with use(AgentCtx(role="main")):
        loop.run("做点什么", [{"role": "system", "content": "x"}])

    assert _count(sid) == before + 1
    assert "half.txt" in _files(sid)


def test_subagent_snapshots_land_in_its_own_session(monkeypatch):
    """子 agent 的快照进它自己会话的仓库 —— 和 /ops 的账同一个归属口径。"""
    monkeypatch.setenv("AUTO_SNAPSHOT", "1")
    (WS / "from_sub.md").write_text("子 agent 的产出", encoding="utf-8")
    with use(AgentCtx(role="sub", task_id="t5", session="snap-sub-session")):
        snapshot.end_of_turn()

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
        snapshot.end_of_turn()
    assert sid in snapshot._CAPPED, "仓库超了上限,该停拍了"
    before = _count(sid)

    # 闸落下之后再改文件:不拍、不提交
    (WS / "after_cap.txt").write_text("闸门落下之后", encoding="utf-8")
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()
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
    # 体积闸的用例可能已把这个会话标进 _CAPPED(模块状态跨用例留着),先摘掉再拍
    snapshot._CAPPED.discard(sid)
    (WS / "manual.md").write_text("用户自己改的", encoding="utf-8")
    with use(AgentCtx(role="main")):
        snapshot.end_of_turn()                     # 收进第二张
    head = snapshot.run_git(sid, "rev-parse", "--short", "HEAD").stdout.strip()

    out = dispatch_command("/snap", Context(messages=[]))
    assert "auto:" in out and str(snapshot.shadow_dir(sid)) in out

    one = dispatch_command(f"/snap {head}", Context(messages=[]))
    assert "manual.md" in one, "单张视图里要能看到那张快照改的文件"
    assert "restore --source" in one, "恢复用的现成命令要打出来"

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


def test_snap_is_hidden_from_the_model():
    """和 /ops 同一个口径:快照是用户的后悔药,不进模型的提示词。"""
    from agent.commands import system_message
    assert "/snap" not in system_message()
