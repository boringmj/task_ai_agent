"""agent 自己的**运行状态**不混进用户工作区;但 git 仓不在此列。

工作区是用户的成果树:容器的包库/缓存这些实现细节放进去,用户的备份/打包会被污染。
所以它们住 STATE_DIR(默认 项目/.agent-state/<工作区>/)。

**git 是例外,而且必须留在工作区里**:git 工具管的就是这个工作区的版本历史,
用户(尤其拿仓库当根目录时)要能看到、能接着用的提交。另开一个隐藏仓库没有意义,
快照那层另说(影子仓库在会话目录里,见 snapshot.py)。
"""
from __future__ import annotations

import shutil

import pytest

from agent import core, skills
from agent.ctx import AgentCtx, use
from agent.tools import git as git_tool


def test_pip_state_lives_outside_the_workspace():
    assert not core.STATE_DIR.is_relative_to(core.ROOT), \
        "状态目录必须在工作区之外 —— 否则它照样会出现在用户的成果树里"
    assert core.PYLIBS_DIR == core.STATE_DIR / "pylibs"
    assert core.PIP_CACHE_DIR == core.STATE_DIR / "pip-cache"
    assert skills.PYLIBS == core.PYLIBS_DIR, "宿主侧的包检查也得看状态目录"


def test_git_stays_with_the_workspace():
    """git 仓是工作区的一部分:用户拿仓库当根目录时,提交就该落在那个仓库里。"""
    assert core.GIT_DIR == core.ROOT / ".git", \
        "git 工具不能另开一个隐藏仓库 —— 版本历史属于工作区"


@pytest.mark.skipif(shutil.which("git") is None, reason="宿主机没有安装 git")
def test_the_git_tool_initializes_the_workspace_repo():
    git_tool._git_ensure_repo()

    assert (core.GIT_DIR / "HEAD").is_file(), "仓库该照常建在工作区里"
    assert core.GIT_DIR == core.ROOT / ".git"
    assert not (core.STATE_DIR / "git").exists(), "状态目录里不该再出现第二个 git 仓"


def test_pip_state_is_mounted_from_the_state_dir():
    """宿主来源在状态目录,容器挂载点在 /opt/agent 下。

    **挂载点不能放在 /workspace 下**:/workspace 本身是宿主工作区的 bind mount,
    Docker 为嵌套挂载建目标目录时,目录会直接出现在用户工作区里。2026-12-08 实测:
    每跑一次容器,工作区就多出 .pylibs 和 .pip-cache,即使内容其实在状态目录。
    """
    from agent.tools.container import (
        PIP_CACHE_IN_CONTAINER,
        PYLIBS_IN_CONTAINER,
        _workspace_mounts,
    )

    with use(AgentCtx(role="main")):
        joined = " ".join(_workspace_mounts())

    assert f"{core.PYLIBS_DIR}:{PYLIBS_IN_CONTAINER}" in joined
    assert f"{core.PIP_CACHE_DIR}:{PIP_CACHE_IN_CONTAINER}" in joined
    assert not PYLIBS_IN_CONTAINER.startswith("/workspace/"), \
        "包目录挂到 /workspace 下会让 Docker 把挂载点建进工作区"
    assert not PIP_CACHE_IN_CONTAINER.startswith("/workspace/"), \
        "缓存目录挂到 /workspace 下会让 Docker 把挂载点建进工作区"
    assert not (core.ROOT / ".pylibs").exists(), "包库不该再落到工作区"
    assert not (core.ROOT / ".pip-cache").exists(), "pip 缓存不该再落到工作区"
