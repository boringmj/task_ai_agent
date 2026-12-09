"""git 工具的描述必须和真正的白名单一致。

模型只看得到 `description`。名单里漏写一个指令,它就会把那个指令当成「不许用」而
绕路 —— 实测:描述里只写了 status/diff/log/add/commit/branch,show、tag、
rev-parse 明明在白名单里,模型却不敢调;用户指出后它强行试一次,成功了。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.tools import git as gt
from agent.tools.registry import TOOLS

from helpers import WS


def _description() -> str:
    for item in TOOLS:
        if item["function"]["name"] == "git":
            return item["function"]["description"]
    raise AssertionError("工具表里没有 git")


def test_the_description_names_every_allowed_command():
    """白名单、危险名单、禁止名单都要原样出现在描述里。

    直接用生成好的整串比,顺便保证三条名单之间的分隔符没被写错(模型按「、」读)。
    """
    desc = _description()

    assert gt._GIT_SAFE_TEXT in desc
    assert gt._GIT_RISKY_TEXT in desc
    assert gt._GIT_FORBIDDEN_TEXT in desc

    # 顺带钉住:每条命令都能在描述里按名字找到(防止哪天有人只写了一半)
    for command in gt.GIT_SAFE | gt.GIT_RISKY:
        assert command in desc, f"{command} 在白名单里,描述里却没写"


def test_a_whitelisted_command_is_not_blocked_for_want_of_confirm(monkeypatch):
    """`show` 不在「常用」里,但在白名单里 —— 它必须能直接跑,不用 confirm。"""
    called: list[tuple] = []
    monkeypatch.setattr(gt, "_git_ensure_repo", lambda: None)
    monkeypatch.setattr(
        gt, "_git_run",
        lambda *args: called.append(args) or SimpleNamespace(
            returncode=0, stdout="ok", stderr=""),
    )

    assert gt.git("show HEAD") == "ok"
    assert called and called[0][0] == "show"


def test_an_unknown_command_error_lists_both_whitelists(monkeypatch):
    """撞到「不在允许的指令里」时,报错要把两类都列出来。

    只列安全指令的话,模型会以为 pull/push 也根本不存在,而不是「要 confirm」。
    """
    monkeypatch.setattr(gt, "_git_ensure_repo", lambda: None)

    with pytest.raises(PermissionError) as exc:
        gt.git("fetch")

    message = str(exc.value)
    assert gt._GIT_SAFE_TEXT in message
    assert gt._GIT_RISKY_TEXT in message
    assert "clone" in message


def test_a_leading_global_option_says_where_it_belongs(monkeypatch):
    """`-c` 写在子命令前面:报错要讲清位置,别让模型推广成「-c 不能用」。

    白名单按第一个词认指令,`git -c … clone …` 必然撞墙;但 clone 自己的
    `-c/--config` 写在 clone 后面是允许的 —— 两件事得说明白。
    """
    monkeypatch.setattr(gt, "_git_ensure_repo", lambda: None)

    with pytest.raises(PermissionError) as exc:
        gt.git("-c http.proxy=http://127.0.0.1:1080 status")

    message = str(exc.value)
    assert "clone -c" in message, "得给出能用的写法"
    assert "HTTPS_PROXY" in message, "环境变量这条路也要说"


def test_clone_accepts_config_before_the_url(monkeypatch):
    """`clone -c http.proxy=… <url> <目标>`:配置值不能被当成 URL。"""
    monkeypatch.setattr(gt, "_git_ensure_repo", lambda: None)
    monkeypatch.setattr(gt, "_assert_public_url", lambda url: None)
    calls: list[tuple] = []
    monkeypatch.setattr(
        gt, "_git_run_in",
        lambda repo, *args: calls.append((repo, args)) or SimpleNamespace(
            returncode=0, stdout="", stderr=""))

    gt.git("clone -c http.proxy=http://127.0.0.1:1080 "
           "https://example.com/team/proj.git vendor/proj")

    args = calls[0][1]
    assert "http.proxy=http://127.0.0.1:1080" in args
    assert "https://example.com/team/proj.git" in args
    assert str(WS / "vendor" / "proj") in args, "目标目录该原样交给 git"


def test_clone_can_land_anywhere_in_the_workspace(monkeypatch):
    """clones/ 只是惯例,不是强制位置 —— 用户可能自己要用那个目录。"""
    monkeypatch.setattr(gt, "_git_ensure_repo", lambda: None)
    monkeypatch.setattr(gt, "_assert_public_url", lambda url: None)
    calls: list[tuple] = []
    monkeypatch.setattr(
        gt, "_git_run_in",
        lambda repo, *args: calls.append((repo, args)) or SimpleNamespace(
            returncode=0, stdout="", stderr=""))

    out = gt.git("clone https://example.com/team/proj.git vendor/proj")

    assert "vendor/proj" in out or str(WS / "vendor" / "proj") in out
    args = calls[0][1]
    assert str(WS / "vendor" / "proj") in args, "目标目录该原样交给 git"


def test_clone_target_must_stay_in_the_workspace(monkeypatch):
    """位置自由,但仍在工作区里 —— 越界的目标照旧拒绝。"""
    monkeypatch.setattr(gt, "_git_ensure_repo", lambda: None)
    monkeypatch.setattr(gt, "_assert_public_url", lambda url: None)

    with pytest.raises(PermissionError):
        gt.git("clone https://example.com/proj.git ../outside")


def test_repo_param_cannot_escape_the_workspace():
    with pytest.raises(PermissionError):
        gt.git("status", repo="..")


def test_any_repository_root_in_the_workspace_is_usable(monkeypatch):
    """不只是 clones/ 下的仓库 —— 工作区里任何位置的仓库都能用 repo 指定。"""
    repo = WS / "vendor" / "lib"
    repo.mkdir(parents=True)

    def fake(run_repo, *args):
        if args[:2] == ("rev-parse", "--show-toplevel"):
            return SimpleNamespace(returncode=0, stdout=str(repo), stderr="")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(gt, "_git_run_in", fake)

    assert gt.git("status", repo="vendor/lib") == "ok"
