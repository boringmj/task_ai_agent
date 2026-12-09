from __future__ import annotations

from .registry import tool

import os
import shlex
import subprocess
from pathlib import Path

from ..core import (
    GIT_DIR,
    ROOT,
    is_system_dir,
    safe_path,
    _assert_public_url,
)


# ---- git 工具专属配置(环境变量名不变,仍可在 .env 覆盖)----
GIT_MAX_OUTPUT = int(os.environ.get("GIT_MAX_OUTPUT", "20000"))  # 单次命令输出进上下文的字符上限
GIT_TIMEOUT = int(os.environ.get("GIT_TIMEOUT", "120"))  # 单条 git 命令的硬超时(秒);clone/pull 走网络,给宽一点
# 正常管理版本所需的安全指令;不在白名单里的指令一律拒绝(不管 confirm)
GIT_SAFE = {
    "status", "add", "commit", "log", "diff", "show", "rm", "mv",
    "branch", "switch", "checkout", "stash", "restore", "ls-files",
    "init", "rev-parse", "tag",
}
# 会改写工作区或历史的:威力中等,执行前必须 confirm=true
GIT_RISKY = {"reset", "revert", "merge", "pull", "push"}
# 彻底不可逆或对纯本地版本管理无用:即使用户确认也拒绝
GIT_FORBIDDEN = {"gc", "clean", "rebase", "filter-branch"}

# **提示词里必须把名单写全。** 只写「常用:status、diff、log、add、commit、branch」
# 会让模型把「没列出来」当成「不许用」,于是 show / tag / rev-parse / stash 这些
# 明明在白名单里的指令也不敢调 —— 实测:用户指出后它强行试一次,成功了。
# 名单从常量生成,以后增删指令不用再改描述,也就不会再漏。
_GIT_SAFE_TEXT = "、".join(sorted(GIT_SAFE))
_GIT_RISKY_TEXT = "、".join(sorted(GIT_RISKY))
_GIT_FORBIDDEN_TEXT = "、".join(sorted(GIT_FORBIDDEN))
# 工作区仓库要忽略的本地状态目录(含容器持久化的 .pylibs 包、agent 的临时区)。
# clones/ 只是**惯例**目录(技能脚本按它写),不再是强制位置 —— 克隆到别处也允许,
# 所以这里继续忽略它只为照顾照旧习惯的用户;克隆到别处的仓库由模型自己别 add 进根仓库。
GIT_EXCLUDE = (".agent/", ".trash/", "clones/", "__pycache__/", ".pylibs/", ".tmp/",
               # pip 的下载缓存(见 container.py):容器每次重建都要用它,但不该进版本库
               ".pip-cache/")


# ---------------- git:工作区内容的版本管理 ----------------
# 仓库就是 workspace/.git,与项目根的那个仓库无关。工作区是用户自己的项目时,
# 这里就是他的仓库 —— 这正是 git 工具的本意:版本历史属于工作区,用户能接着用。
# 代价(工作区里的 .git 可写 → 钩子逃逸)是已知并接受的,见 README「安全边界与已知风险」。
# 每轮自动快照不走这个仓库:它用会话目录里的影子仓库(见 snapshot.py)。


def _git_exec(cmd: list[str]) -> subprocess.CompletedProcess:
    """跑一条 git 命令,带硬超时 —— clone/pull 走网络,挂住时不能把会话无限堵死。

    强制 LC_ALL=C 很重要 —— Windows 中文系统下 git 默认按 GBK 输出,和 Python
    的 UTF-8 对不上,内容会被 errors=replace 替换成乱码。英文输出是稳定的。
    超时按"失败"返回(returncode=-1),调用方已有的错误分支会把它如实报出去。
    """
    env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        def _text(v) -> str:
            return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")
        return subprocess.CompletedProcess(
            exc.cmd, -1, _text(exc.stdout),
            _text(exc.stderr) + (
                f"\n(git 超过 {GIT_TIMEOUT}s 未返回,已中止。克隆大仓库或网络慢时,"
                f"可用环境变量 GIT_TIMEOUT 调大)"
            ),
        )


def _git_run(*args: str) -> subprocess.CompletedProcess:
    """在 workspace 根仓库里跑 git:固定工作区。"""
    return _git_exec(
        ["git", "-c", "core.quotepath=false",
         "--git-dir", str(GIT_DIR), "--work-tree", str(ROOT), *args]
    )


def _git_run_in(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """在任意仓库(克隆进来的或 workspace 根)里跑 git。

    用 -C 让 git 自行发现该目录下的 .git,不预先假定仓库结构。
    """
    return _git_exec(["git", "-c", "core.quotepath=false", "-C", str(repo), *args])


def _git_is_repo() -> bool:
    """让 git 自己确认仓库是否有效。只看目录存在不够:Windows 上删除 .git 时
    常因文件被锁定留下残骸,目录是有的但仓库已损坏。"""
    result = _git_run("rev-parse", "--git-dir")
    return result.returncode == 0


def _git_ensure_exclude() -> None:
    """把本地状态目录补进 .git/info/exclude(幂等,已存在的仓库也会补)。

    始终写全 GIT_EXCLUDE 里缺失的项,而不是只在 init 时写一次 —— 否则后续新增
    的忽略项(如 .pylibs/)对被忽略的旧仓库不生效。
    """
    exclude_file = GIT_DIR / "info" / "exclude"
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    have = set(existing.splitlines())
    missing = [e for e in GIT_EXCLUDE if e not in have]
    if missing:
        prefix = existing if existing.rstrip() else ""
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        exclude_file.write_text(prefix + "\n".join(missing) + "\n", encoding="utf-8")


def _git_ensure_repo() -> None:
    """确保工作区是一个有效的仓库,并忽略 agent 自己的内部目录。

    不能靠 GIT_DIR 是否存在来判断 —— Windows 上 rmtree 删不掉被锁定的 git 文件,
    可能留下一个"目录还在但仓库已烂"的残骸。必须让 git 验证有效性,无效则清理重建。
    """
    if not _git_is_repo():
        if GIT_DIR.exists():
            # 清掉残缺的 .git(先去掉只读属性,否则 Windows 删不掉)
            for root, dirs, files in os.walk(GIT_DIR, topdown=False):
                for name in files:
                    p = Path(root) / name
                    p.chmod(0o666)
                    try:
                        p.unlink()
                    except OSError:
                        pass
            try:
                GIT_DIR.rmdir()
            except OSError:
                pass
        _git_run("init")
        _git_run("config", "user.name", "boringmj")
        _git_run("config", "user.email", "boringmj@github")
        (GIT_DIR / "info").mkdir(parents=True, exist_ok=True)
    _git_ensure_exclude()  # 无论新建还是已存在,都确保忽略项齐全


def _git_clone(repo: Path, *args: str) -> str:
    """把外部仓库克隆进工作区里的任意新子目录。

    **目标位置不再强制** —— 用户可能自己要用某个目录(比如 clones/),agent 不该
    把它占住。给什么路径就克隆到哪(必须仍在工作区内),不给就按仓库名落在工作区根,
    和 `git clone` 的习惯一致。

    clone 自带 .git,不需要 workspace 根仓库预先 init —— 这正是之前"自动初始化
    导致冲突"的根源。
    """
    if not args:
        raise ValueError("clone 需要一个仓库 URL。")

    url = next((a for a in args[1:] if a.startswith(("http://", "https://"))), None)
    if url is None:
        raise PermissionError("clone 只接受以 http:// 或 https:// 开头的 URL。")
    _assert_public_url(url)  # 复用抓取那套 SSRF 防护:公网才可,不许打内网

    parts = list(args)
    given_dest = next((i for i, a in enumerate(parts) if a == url), None)
    dest_arg = parts[given_dest + 1] if given_dest is not None and given_dest + 1 < len(parts) else ""

    if dest_arg:
        dest = safe_path(dest_arg, "write")      # 已在工作区内,且过了当前 agent 的写权限
        if dest == ROOT:
            raise PermissionError("克隆目标不能是工作区根目录本身,给一个子目录(如 myrepo 或 vendor/myrepo)。")
        if is_system_dir(dest):
            raise PermissionError(f"克隆目标不能是 agent 的系统目录:{dest}")
        # 把校验过的绝对路径回填给 git,免得"检查的是一个路径、实际落到另一个路径"
        parts[given_dest + 1] = str(dest)
    else:
        # 没给目标目录:按 URL 的仓库名落在工作区根(和 git clone 的默认一致)。
        # 名字来自外部输入,必须挡掉 ".." 之类能拼出工作区外的写法。
        name = url.rstrip("/").split("/")[-1].removesuffix(".git")
        dest = (ROOT / name).resolve()
        if not dest.is_relative_to(ROOT) or dest == ROOT:
            raise PermissionError(f"从 URL 推不出合法的仓库名,请显式给目标目录:{name!r}")
        parts.append(str(dest))

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"克隆目标 {dest} 已存在且非空,不能覆盖。换一个名字。")

    result = _git_run_in(repo, *parts)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        return f"git clone 失败(exit {result.returncode}):\n{output}"
    return f"已克隆到 {dest}(外部仓库,独立于 workspace 根仓库)。"


@tool(
    # **只给主 agent。** 两个理由,哪个单独都够:
    #   1. `restore`/`checkout`/`rm`/`mv` 都在允许名单里,它们**改写工作区文件** ——
    #      子 agent 的写权限是按范围划的,而这些命令一步就能把整个工作区退回某个状态,
    #      把别的 agent 正在写的东西一起抹掉。授权得覆盖得住,才算授权。
    #   2. 同一时刻只能有一个 git 在同一个仓库里干活(`index.lock`),几个子 agent
    #      并排提交是互相锁死。提交这种"给整批改动定一个点"的动作,本来就该由
    #      协调者做。
    description="执行 git 子命令(参数写在子命令后面,如 'add .';不要以 -c 之类的全局选项开头)。"
                "默认(不给 repo)操作工作区根仓库,管 workspace 内容自己的版本。"
                "clone 外部仓库时用 'clone <url> <目标目录>',目标可以是工作区里任意子目录"
                "(不给就按仓库名落在工作区根);克隆出来的仓库独立于根仓库。"
                "clone 要带配置(如代理)时写在克隆子命令后面:'clone -c http.proxy=<地址> "
                "<url> <目标目录>' —— 那是 clone 自己的 -c;写在 git 前面的全局 -c 本工具不识别。"
                "网络代理也可以设 HTTPS_PROXY / HTTP_PROXY 环境变量(.env 里即可,git 会继承)。"
                "操作工作区里的其他仓库时,把 repo 设成那个仓库的根目录(如 'clones/xxx' 或 'myrepo')。"
                f"可直接执行的安全指令(都在白名单里,不用 confirm):{_GIT_SAFE_TEXT}。"
                f"需要 confirm=true 的(会改动历史或连远程):{_GIT_RISKY_TEXT};"
                "确认前先征求用户同意。"
                f"禁止:{_GIT_FORBIDDEN_TEXT}。"
                "改完文件先 status 看看,再 add + commit 存版本。",
    parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的 git 子命令,例如 'status' 或 'add .',不含开头的 git",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": f"仅用于会改动 git 历史或连远程的命令({_GIT_RISKY_TEXT})。是否已获得用户确认,默认 false",
                    },
                    "repo": {
                        "type": "string",
                        "description": "要操作哪个仓库:默认 '.' 是工作区根仓库;工作区里的其他仓库填它的根目录(如 'clones/仓库名' 或 'vendor/lib')",
                    },
                },
                "required": ["command"],
            },
)
def git(command: str, confirm: bool = False, repo: str = ".") -> str:
    """在某个 git 仓库里执行 git 子命令。默认仓库是 workspace 根(自管版本);
    工作区里的其他仓库(克隆进来的、用户自己的)把 repo 设成它的根目录。

    不给 shell,只做 argv 级调用,所以不存在命令注入。"命令"是你要执行的 git
    子命令,例如 "status" 或 "commit -am '更新配置'"。
    """
    target = (ROOT / repo).resolve()
    if not target.is_relative_to(ROOT):
        raise PermissionError(f"git 只能操作工作区里的仓库,收到:{target}")
    if target == ROOT:
        # 工作区根仓库:确保已初始化,再走固定的 --git-dir/--work-tree
        _git_ensure_repo()
        is_root_repo = True
    else:
        # 工作区里的其他仓库:**位置不限制**(clones/ 只是惯例),但必须是仓库根目录。
        if is_system_dir(target):
            raise PermissionError(f"{target} 是 agent 的系统目录,不能当仓库操作")
        if not target.is_dir():
            raise FileNotFoundError(f"仓库目录 {target} 不存在;若是要克隆外部仓库,请用 git clone <url> <目标目录>")
        # --show-toplevel 而不是 --git-dir:后者在**子目录**里也会成功(git 会向上找),
        # 那会让 `repo=某个子目录` 悄悄操作到外层仓库,路径也相对子目录解释 —— 太容易错。
        check = _git_run_in(target, "rev-parse", "--show-toplevel")
        top = check.stdout.strip()
        if check.returncode != 0 or not top or Path(top).resolve() != target:
            raise ValueError(
                f"{target} 不是一个独立 git 仓库的根目录。"
                f"要操作克隆进来的仓库,repo 填它的根目录(如 'clones/xxx')。"
            )
        is_root_repo = False

    parts = shlex.split(command)  # 转义交给 shlex 处理,别手写 split
    if not parts:
        raise ValueError("git 命令不能为空")
    sub = parts[0]

    if sub.startswith("-"):
        # 全局选项写在子命令前面(`git -c … clone …`)。本工具按第一个词认指令,所以
        # 这种写法会被当成未知指令 —— **不是不能用 -c,是位置不对**:clone 的
        # `-c/--config` 要写在 clone 后面;其他命令用环境变量走代理。
        # 这条单独报,免得模型把「全局 -c 不认」推广成「-c 不能用」。
        raise PermissionError(
            "本工具按第一个词认指令,写在 git 前面的全局选项(如 `-c …`)识别不了。"
            "要带配置/代理:clone 请写在子命令后面 —— "
            "`clone -c http.proxy=http://127.0.0.1:1080 <url> <目标目录>`;"
            "其他命令可以在 .env 里设 HTTPS_PROXY / HTTP_PROXY(git 会继承该环境)。"
        )

    if sub in GIT_FORBIDDEN:
        raise PermissionError(
            f"git {sub} 被禁止:它对纯本地的工作区版本管理无用,或不可逆。"
            f"需要的版本操作优先用这些安全指令:{_GIT_SAFE_TEXT}。"
        )
    if sub == "clone":
        # 克隆统一从工作区根发起(目标位置由参数决定),不允许在当前仓库里嵌套克隆
        if not is_root_repo:
            raise PermissionError("只能在工作区根仓库里执行 clone;目标目录用参数指定。")
        return _git_clone(target, *parts)  # 不调用 _git_ensure_repo,避免抢占目标目录

    if sub not in GIT_SAFE and sub not in GIT_RISKY:
        # 白名单之外的一律不接受 —— 宁可不放行,也不靠黑名单逐个封。
        # **报错里把两类都列出来**:模型撞到这条时才知道 pull/push 不是"没有",
        # 而是"要 confirm";只列安全指令会让它以为这些也用不了。
        raise PermissionError(
            f"git {sub} 不在允许的指令里。可直接执行:{_GIT_SAFE_TEXT};"
            f"需要 confirm=true:{_GIT_RISKY_TEXT};clone 用 'clone <url> <目标目录>'。"
        )
    if sub in GIT_RISKY and not confirm:
        return (
            f"git {sub} 会改动 git 状态或历史,属于较危险的操作。"
            f"请先征求用户同意,确认后再带 confirm=true 重新调用。"
        )

    result = _git_run_in(target, *parts) if not is_root_repo else _git_run(*parts)
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        return f"git {sub} 失败(exit {result.returncode}):\n{output}"

    truncated = ""
    if len(output) > GIT_MAX_OUTPUT:
        output, truncated = output[:GIT_MAX_OUTPUT], "\n(输出过长,已截断)"
    return output + truncated if output else "(git 没有输出)"
