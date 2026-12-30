from __future__ import annotations

from .registry import tool

import os

import shutil
import subprocess
import uuid
from datetime import datetime

from ..core import (
    PIP_CACHE_DIR,
    PYLIBS_DIR,
    ROOT,
    clip_text,
)
from .. import ctx
from ..ctx import FS_ANY
from ..skills import CONTAINER_SKILLS_DIR, SKILLS_DIR


# ---- container 工具专属配置(环境变量名不变,仍可在 .env 覆盖)----
# ---- 容器执行(Docker 沙箱)相关 ----
# 安全项全部硬编码在 _docker_run 里,不给 agent 配置入口。
CONTAINER_IMAGE = os.environ.get("DOCKER_IMAGE", "python:3.11-slim")
# 容器里 pip 的安装目标与下载缓存。宿主上它们住在 agent 状态目录里(见
# core.PYLIBS_DIR / PIP_CACHE_DIR)—— 工作区是用户的成果树,包和缓存这种实现细节
# 不该混进去。
#
# **容器内路径不能放在 /workspace 下**(2026-12-08 实测):/workspace 本身是宿主工作区
# 的 bind mount,再往它下面挂一层时,Docker 会先在容器里建出挂载点目录;这个"容器里"
# 的 /workspace/.pylibs 实际上就是宿主工作区里的 .pylibs,于是目录又被建回了用户的
# 成果树。挂到 /opt/agent 之后,挂载点是建在容器自己的 rootfs 上的,容器一销毁就没了。
CONTAINER_AGENT_ROOT = "/opt/agent"
PYLIBS_IN_CONTAINER = f"{CONTAINER_AGENT_ROOT}/pylibs"
PIP_CACHE_IN_CONTAINER = f"{CONTAINER_AGENT_ROOT}/pip-cache"
# 宿主路径 -> 容器路径。缓存**必须持久**而不能放 /tmp:容器 /tmp 是 tmpfs,
# 一销毁缓存就没了 —— 超时重试只能从头下载,大包永远卡在时限上(实测默认 PyPI
# 下 numpy 要 94s,而容器默认时限是 60s)。
_PERSISTENT_MOUNTS = (
    (PYLIBS_DIR, PYLIBS_IN_CONTAINER),
    (PIP_CACHE_DIR, PIP_CACHE_IN_CONTAINER),
)
# 可选的 pip 镜像。国内直连 PyPI 很慢(实测同一台机器:numpy 94s vs 清华源 4s),
# 在 .env 里配 PIP_INDEX_URL 就能把安装时间压到秒级。留空 = 用官方 PyPI。
PIP_INDEX_URL = os.environ.get("PIP_INDEX_URL", "").strip()
# 容器内命令的硬超时:用 GNU timeout 在容器内部自我了断。
# 即使 agent 进程崩溃,容器也能到点自毁并被 --rm 清掉,不会无限残留。
# 默认 3 分钟:装包、跑测试这类活在 60 秒里经常做不完,而超时被强杀之后重试很浪费时间。
CONTAINER_CMD_TIMEOUT = int(os.environ.get("DOCKER_CMD_TIMEOUT", "180"))
# 单条命令允许的上限。再长就别在一次工具调用里等 —— 应该拆开或者丢后台。
CONTAINER_MAX_TIMEOUT = int(os.environ.get("DOCKER_MAX_TIMEOUT", "1800"))
# 注:agent 侧的 subprocess 兜底超时不再单独定义 —— 它必须跟着**这一次调用**的
# budget 走(见 _docker_run),固定成常量会让 `timeout=` 参数失效。
CONTAINER_OUTPUT_MAX = int(os.environ.get("DOCKER_OUTPUT_MAX", "10000"))  # 输出进上下文的字符上限
CONTAINER_MEMORY = os.environ.get("DOCKER_MEMORY", "1g")
CONTAINER_CPUS = os.environ.get("DOCKER_CPUS", "2.0")
CONTAINER_PIDS = int(os.environ.get("DOCKER_PIDS", "200"))


# ---------------- 容器执行(Docker 沙箱) ----------------
# 让 agent 运行任意 Python/命令,但全程关在容器里:只挂 workspace,非 root,
# 无特权,cap-drop,资源封顶,超时强杀。网络默认开启(用户接受,便于装包干活)。


def docker_health() -> tuple[bool, str]:
    """检查 Docker 是否可用:CLI 在不在、守护进程通不通。返回 (可用, 说明)。"""
    if shutil.which("docker") is None:
        return False, "未找到 docker 命令(请确认 Docker 已安装并在 PATH 中)"
    try:
        r = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Docker 守护进程不可达:{exc}"
    if r.returncode != 0:
        return False, f"Docker 守护进程不可达(cmn:{r.stderr.strip()[:120]})"
    return True, f"Docker 就绪(server {r.stdout.strip()})"


# 残留清理只动"够老"的容器:容器内 timeout 到 CONTAINER_CMD_TIMEOUT 就自我了断,
# 比它两倍还老还没死的,必然是崩溃残留。按创建时间判断而不是无脑按名字前缀清 ——
# 否则多开 agent 时,后启动的实例会把前一个实例正在跑的容器一起杀掉。
CONTAINER_STALE_AFTER = CONTAINER_CMD_TIMEOUT * 2


def docker_cleanup_stale() -> int:
    """清理上次会话残留的 agent-exec-* 容器。

    agent 进程一旦崩溃,容器内的 timeout 仍会在 CONTAINER_CMD_TIMEOUT 后自我了断,
    但若崩溃发生在运行中、或 timeout 因故没生效,容器可能残留。启动时兜底清一把。
    只清"创建超过 CONTAINER_STALE_AFTER 秒"的,避免误杀其它 agent 实例正在跑的容器。
    返回清掉的容器数量。
    """
    try:
        r = subprocess.run(
            ["docker", "ps", "-a", "--filter", "name=agent-exec-",
             "--format", "{{.ID}}\t{{.CreatedAt}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
    except Exception:  # noqa: BLE001
        return 0

    now = datetime.now().astimezone()
    ids = []
    for line in r.stdout.splitlines():
        cid, _, created = line.partition("\t")
        cid = cid.strip()
        if not cid:
            continue
        try:
            # Docker 给的是 "2026-09-13 01:41:37 +0800 CST",取到 %z 为止即可
            born = datetime.strptime(created.strip()[:25], "%Y-%m-%d %H:%M:%S %z")
        except ValueError:
            continue                     # 时间解析不出就保守跳过,宁可不删也不误杀
        if (now - born).total_seconds() >= CONTAINER_STALE_AFTER:
            ids.append(cid)

    for cid in ids:
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True, timeout=15)
    return len(ids)


def _docker_image_present() -> bool:
    """镜像是否已在本地。没在的话 docker run 第一次会自动拉(需网络)。"""
    r = subprocess.run(
        ["docker", "image", "inspect", CONTAINER_IMAGE],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
    )
    return r.returncode == 0


def _scope_kind(rel: str) -> str:
    """这个写范围**还不存在**时,按目录还是按文件建。

    **规则不带猜:末尾带 `/` 是目录,其余一律当文件。** 和匹配语义(`FsGrant._within`)
    是同一条 —— 那里也是"带斜杠才算目录"。

    为什么"否则当文件"是对的方向:判成目录是**放宽**(它下面的一切都放行),判成文件是
    **收紧**(只放行那一个路径)。非猜不可的时候,要选猜错时更安全的那一侧 —— 猜错成
    文件,大不了子 agent 写不进去、当场报错;**猜错成目录,是悄悄多给了一片权限**,
    而那正好是这套授权想防的事。
    """
    return "dir" if rel.endswith("/") else "file"


def prepare_scopes(write: tuple, created: list[str] | None = None) -> list[str]:
    """把写范围准备好(不存在就按 _scope_kind 建),返回**给人看的说明**。

    在派活时调一次。返回的那几句话**只打到终端,不进主 agent 的上下文** ——
    每向主 agent 说一句话,都要把它整段上下文重发一遍模型,这种边角信息不值得那个价。
    该看的是人,人看一眼就够了。

    `created` 非 None 时,把因文件范围预建的 0 字节占位文件路径追加进去(工作区相对
    POSIX 路径),供子 agent 的 write_file 识别为「程序占位、写入算新建」,也供文件
    变动核对把占位排除在基线外。
    """
    notes: list[str] = []
    for rel in write:
        if rel == FS_ANY:
            continue
        p = (ROOT / rel).resolve()
        if not p.is_relative_to(ROOT):
            notes.append(f"范围 {rel} 跑出工作区了,已忽略")
            continue
        if p.exists():
            continue
        try:
            if _scope_kind(rel) == "file":
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
                if created is not None:
                    created.append(p.relative_to(ROOT).as_posix())
                notes.append(f"范围 {rel} 原来不存在,按文件建了个空占位"
                             f"(供写入/容器挂载,不算已有数据;本意是目录的话,末尾加 /)")
            else:
                p.mkdir(parents=True, exist_ok=True)
                notes.append(f"范围 {rel} 原来不存在,按目录建了")
        except OSError as exc:
            notes.append(f"范围 {rel} 建不出来:{exc}")
    return notes


def _workspace_mounts() -> list[str]:
    """按当前 agent 的写权限,决定工作区**怎么挂进容器**。

    **为什么非这么做不可**:文件工具的读写检查(`safe_path`)只管得住走它的那些调用。
    容器里跑的是**任意代码**,而工作区是挂进去的 —— 只要挂的是可写的,一句
    `open("/workspace/x","w")` 就绕过去了。那不是"检查被绕过",是**那条路上根本没有检查**。
    而要说一句"请你不要这么做"就能拦住模型,这套东西的其余部分也就不用做了。

    所以把授权做进**挂载**里:底**只读**,允许写的那些地方再用更长的路径盖上去
    (重叠挂载时 Docker 取最具体的那条)。容器在操作系统层面就写不动别处 ——
    不依赖模型配合,也没有"换个法子绕过去"的余地。

    **pip 的包库和缓存**是两处例外:容器里所有 agent 都要能装包,所以宿主目录
    (在 agent 状态目录里,不在工作区)挂到固定的 /opt/agent/pylibs 和
    /opt/agent/pip-cache。**不能挂在 /workspace 下面** —— 那是宿主工作区的挂载点,
    Docker 为嵌套挂载建目标目录时,目录会直接出现在用户的成果树里(2026-12-08 实测)。
    这两个目录原来还兼作"受限子 agent 唯一的可写口子",于是中间产物往里倒
    (实测一份 28KB 的 raw.json 和 45 个装好的包混在一起)—— 临时区补上之后,
    那个洞不再是唯一出口了。
    """
    fs = ctx.current().fs
    if FS_ANY in fs.write:
        out = ["-v", f"{ROOT}:/workspace"]
    else:
        out = ["-v", f"{ROOT}:/workspace:ro"]
        writable = list(fs.write) + [s for s in fs.scratch if s not in fs.write]
        created: list[str] = []
        prepare_scopes(tuple(writable), created=created)   # 不该由挂载来"顺手建",但漏了也得兜住
        if created:
            try:
                ctx.current().placeholders.update(created)
            except Exception:  # noqa: BLE001 - 登记失败不该挡住容器
                pass
        for rel in writable:
            p = (ROOT / rel).resolve()
            if not p.is_relative_to(ROOT) or not p.exists():
                continue                  # 越界的、建不出来的:直接跳过,绝不放宽
            # 挂载点去掉末尾的 `/` —— 那个斜杠是给**匹配**看的方向标,不是路径的一部分
            out += ["-v", f"{p}:/workspace/{rel.rstrip('/')}"]
    for host, inner in _PERSISTENT_MOUNTS:
        try:
            host.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue                      # 建不出来就别挂:pip 会退回容器内临时目录
        out += ["-v", f"{host}:{inner}"]
    return out


def _docker_run(inner: list[str], timeout: int | None = None) -> str:
    """在容器里执行,安全项硬编码。inner 是镜像之后的命令(如 ['python','-c','...'])。

    `timeout` 是这条命令的时限(秒),默认 `CONTAINER_CMD_TIMEOUT`,上限
    `CONTAINER_MAX_TIMEOUT` —— 装包/跑测试可以传长一点,但也别把一次工具调用拖成
    半小时:它占着一个容器,而且等待期间 agent 没法继续做别的事。
    """
    ok, err = docker_health()
    if not ok:
        return f"错误:Docker 不可用 —— {err}(启动 Docker Desktop 后重试)"

    budget = CONTAINER_CMD_TIMEOUT if timeout is None else int(timeout)
    budget = max(1, min(budget, CONTAINER_MAX_TIMEOUT))

    name = f"agent-exec-{uuid.uuid4().hex[:10]}"
    pip_env = ["-e", f"PIP_INDEX_URL={PIP_INDEX_URL}"] if PIP_INDEX_URL else []
    cmd = [
        "docker", "run", "--rm",
        "--name", name,
        "--cap-drop", "ALL",                      # 去掉内核能力,减少逃逸面
        "--security-opt", "no-new-privileges",
        "--user", "1000:1000",                    # 非 root
        "--memory", CONTAINER_MEMORY,
        "--cpus", CONTAINER_CPUS,
        "--pids-limit", str(CONTAINER_PIDS),
        "--tmpfs", "/tmp",
        "-e", "HOME=/tmp",
        # PYTHONPATH 指向容器的 /opt/agent/pylibs:agent 用
        # `pip install --target /opt/agent/pylibs` 装一次就永久保留(宿主目录在 agent
        # 状态目录里,不随容器销毁),之后每次 run_python 都能 import。
        "-e", f"PYTHONPATH={PYLIBS_IN_CONTAINER}",
        # 技能脚本要知道同一个位置(它们不一定从 PYTHONPATH 导入,有的会自己
        # sys.path.insert)。给一个明确的环境变量,脚本就不必把路径写死。
        "-e", f"AGENT_PYLIBS={PYLIBS_IN_CONTAINER}",
        # pip 的缓存落在宿主盘上(容器销毁后还在)+ 可选的国内镜像(见顶部说明)。
        # 少一次版本检查请求、失败多重试几次 —— 都是为一件事:让安装在时限内跑完。
        "-e", f"PIP_CACHE_DIR={PIP_CACHE_IN_CONTAINER}",
        "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1",
        "-e", "PIP_RETRIES=5",
        *pip_env,
        *_workspace_mounts(), "-w", "/workspace",   # 挂法跟着授权走,见 _workspace_mounts
        # 技能目录**只读**挂进来:`:ro` 保证容器改不了它 —— 技能是项目里的事实来源,
        # 不该被跑在里面的代码篡改。技能自带的脚本因此能在容器里跑:
        #   skills/<名>/scripts/x.py  ->  /skills/<名>/scripts/x.py
        # (技能放在工作区之外,不挂的话容器根本看不到它。)
        "-v", f"{SKILLS_DIR}:{CONTAINER_SKILLS_DIR}:ro",
        CONTAINER_IMAGE,
        # 容器内自毁:到 CONTAINER_CMD_TIMEOUT 由 GNU timeout 终止,不依赖 agent 进程活着。
        # 这样 agent 崩溃也不会留下收不掉的容器(否则 --rm 只会等容器自己退出)。
        # -k 5:若进程忽略了 SIGTERM,5 秒后强制 SIGKILL,避免 timeout 自己也挂住。
        "timeout", "-k", "5", str(budget),
        *inner,
    ]

    def _kill() -> None:
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=10)

    me = ctx.current()

    def _cancel() -> None:
        """Ctrl+C 时由主线程调用(见 registry.dispatch_interruptibly)。"""
        _kill()
        # 这条说明会由 _abort_turn 写进 tool 结果 —— 只打在终端上模型是看不见的,
        # 下一次请求它就会按"没跑成"重试。
        me.cancel_note = ("（已取消:容器已终止,这条命令没有结果。"
                          "如果它可能有副作用(写文件、发请求、改状态),"
                          "继续之前先确认实际发生了什么。)")

    me.cancel = _cancel                 # 阻塞执行期间暴露一个取消钩子
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=budget + 8,
            stdin=subprocess.DEVNULL,  # 容器 stdin 直接给 EOF:交互式命令(input()、无参 cat)立即失败,不傻等
        )
    except subprocess.TimeoutExpired:
        _kill()
        return (f"执行超时({budget}s):容器已终止,这条命令没有结果。\n"
                f"工作区里的改动可能只写了一半(命令是被强杀的);"
                f"需要更长时间就带 timeout=... 重试。")
    finally:
        me.cancel = None

    # GNU timeout 到点自己退出时返回 124;-k 强杀可能返回 137。两条都按"超时"报,
    # 别让模型看到一句裸的 "exit 124" 还得自己猜。
    if r.returncode in (124, 137):
        return (f"执行超时({budget}s):容器已终止,这条命令没有结果。\n"
                f"工作区里的改动可能只写了一半(命令是被强杀的);"
                f"需要更长时间就带 timeout=... 重试。")

    out, err = r.stdout.strip(), r.stderr.strip()
    # 成功只返回 stdout(真正的结果);Docker 拉镜像的进度在 stderr,不该混进结果。
    # 失败才带上 stderr(真正的报错)。
    if r.returncode != 0:
        body = err or out
        return f"执行失败(exit {r.returncode}):\n{(clip_text(body, CONTAINER_OUTPUT_MAX) or '(无输出)')}"
    return (clip_text(out, CONTAINER_OUTPUT_MAX) if out else "(容器无输出)")


@tool(
    agents=("main", "sub"),
    # 长任务:走 dispatch_interruptibly,等待期间 Ctrl+C 能落地(见 registry)。
    long_running=True,
    description="在安全的 Docker 隔离容器里执行一段 Python 代码。适合数据分析、计算、"
                "处理工作区文件 —— 你已有的工具做不到的运算用这个。"
                "容器只能访问工作区、非 root、无内核特权、资源封顶、超时强杀;"
                "执行完容器即销毁,不会留下任何东西。"
                "输出会截断到 1 万字符。**要装库就装进持久目录**:"
                "`pip install --target /opt/agent/pylibs 库名` —— 装一次以后每次都能 import"
                "(`--user` 会装进容器的临时目录,容器一销毁就没了)。下载缓存也持久保留,"
                "超时后重试不必从头下。"
                "注意路径:容器里的工作区在 /workspace,代码里用相对文件名或 /workspace/... 路径,"
                "别用文件工具返回的宿主路径(如 D:\\...),那在容器里不存在。",
    parameters={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "要执行的 Python 代码,可以多行",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": f"这条命令的时限(秒)。默认 {CONTAINER_CMD_TIMEOUT},"
                                       f"上限 {CONTAINER_MAX_TIMEOUT}。装包/跑测试可以给长一点",
                    },
                },
                "required": ["code"],
            },
)
def run_python(code: str, timeout: int | None = None) -> str:
    """在隔离容器里执行一段 Python 代码,只能访问工作区,不碰宿主其他内容。"""
    if not code.strip():
        raise ValueError("Python 代码不能为空")
    return _docker_run(["python", "-c", code], timeout=timeout)


@tool(
    agents=("main", "sub"),
    long_running=True,          # 见 run_python 上面的说明
    description="在安全的 Docker 隔离容器里执行一条 shell 命令。适合在环境里跑工具、"
                "装包、查看容器内情况。容器只能访问工作区、非 root、无内核特权、资源封顶、"
                "超时强杀,执行完即销毁。"
                "输出截断到 1 万字符。**装 Python 库用**"
                "`pip install --target /opt/agent/pylibs 库名`(不是 `--user`:那是容器里的"
                "临时目录,容器一销毁就没了)。下载缓存也持久保留,超时后重试会更快。"
                "注意:命令里访问的工作区之外的路径,是容器自己的文件系统,"
                "不是你宿主的 —— 它动不了宿主。容器里的工作区在 /workspace,用相对名或 /workspace/... 路径,"
                "别用宿主路径(如 D:\\...)。",
    parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的 shell 命令,例如 'ls -la' 或 "
                                       "'pip install --target /opt/agent/pylibs pandas'",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": f"这条命令的时限(秒)。默认 {CONTAINER_CMD_TIMEOUT},"
                                       f"上限 {CONTAINER_MAX_TIMEOUT}。装包/跑测试可以给长一点",
                    },
                },
                "required": ["command"],
            },
)
def run_command(command: str, timeout: int | None = None) -> str:
    """在隔离容器里执行一条 shell 命令,同样只访问工作区.给 agent 装包、跑工具。"""
    if not command.strip():
        raise ValueError("命令不能为空")
    return _docker_run(["/bin/sh", "-c", command], timeout=timeout)
