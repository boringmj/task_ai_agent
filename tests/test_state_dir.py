"""agent 自己的状态不混进用户工作区。

工作区是用户的成果树:版本库、容器的包库和缓存这些运行状态放进去,用户的备份/打包/
git status 都会被污染;工作区里若是用户自己的项目,那里的 .git 更是碰不得。
所以状态统一放 STATE_DIR(默认 项目/.agent-state/<工作区>/),工作区里不再出现它们。
"""
from __future__ import annotations

import shutil

import pytest

from agent import core, skills
from agent.ctx import AgentCtx, use
from agent.tools import git as git_tool


def test_state_lives_outside_the_workspace():
    assert not core.STATE_DIR.is_relative_to(core.ROOT), \
        "状态目录必须在工作区之外 —— 否则它照样会出现在用户的成果树里"
    assert core.GIT_DIR == core.STATE_DIR / "git"
    assert core.PYLIBS_DIR == core.STATE_DIR / "pylibs"
    assert core.PIP_CACHE_DIR == core.STATE_DIR / "pip-cache"
    assert skills.PYLIBS == core.PYLIBS_DIR, "宿主侧的包检查也得看状态目录"


@pytest.mark.skipif(shutil.which("git") is None, reason="宿主机没有安装 git")
def test_the_git_repo_is_not_created_in_the_workspace():
    """git 工具第一次用:仓库建在状态目录,工作区里不冒 .git。"""
    git_tool._git_ensure_repo()

    assert (core.GIT_DIR / "HEAD").is_file(), "仓库该建在状态目录里"
    assert not (core.ROOT / ".git").exists(), "工作区里不该冒出 agent 的 .git"


def test_pip_state_is_mounted_from_the_state_dir():
    """容器里路径不变(/workspace/.pylibs),但宿主来源在状态目录;工作区不再被塞包目录。"""
    from agent.tools.container import _workspace_mounts

    with use(AgentCtx(role="main")):
        joined = " ".join(_workspace_mounts())

    assert f"{core.PYLIBS_DIR}:/workspace/.pylibs" in joined
    assert f"{core.PIP_CACHE_DIR}:/workspace/.pip-cache" in joined
    assert not (core.ROOT / ".pylibs").exists(), "包库不该再落到工作区"
    assert not (core.ROOT / ".pip-cache").exists(), "pip 缓存不该再落到工作区"
