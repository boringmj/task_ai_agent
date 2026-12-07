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
