from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import time
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from openai import OpenAI
from rich.console import Console


# 加载环境变量
load_dotenv()

# 模型名称
MODEL = os.environ.get("MODEL", "deepseek-flash")
# 思考强度(DeepSeek 官方 reasoning_effort 取值:none/low/high/max)。留空 = 不发送该字段。
REASONING_EFFORT = os.environ.get("REASONING_EFFORT", "").strip().lower()
# DeepSeek 官方文档 create-chat-completion 明确列出的 canonical 取值:
# none(关闭思考)、low、high、max(默认 high)。
DEEPSEEK_REASONING_EFFORTS = ("none", "low", "high", "max")


def _env_list(name: str, default: str = "") -> tuple[str, ...]:
    raw = os.environ.get(name, default)
    return tuple(x.strip() for x in raw.replace(";", ",").split(",") if x.strip())


# 子 agent 可选的模型白名单(当前主模型 MODEL 始终允许)。留空 = 只能继承主模型。
SUBAGENT_MODELS = _env_list("SUBAGENT_MODELS")
# 子 agent 可选的思考强度挡位(显式传 effort 时校验;不传则继承父 agent/全局默认)。
SUBAGENT_EFFORTS = _env_list("SUBAGENT_EFFORTS",
                             ",".join(DEEPSEEK_REASONING_EFFORTS))


def _parse_model_efforts(raw: str) -> dict[str, tuple[str, ...]]:
    """解析按模型区分的思考强度档位:`模型=low,max;模型2=none,high`。"""
    out: dict[str, tuple[str, ...]] = {}
    for part in (raw or "").split(";"):
        if "=" not in part:
            continue
        name, _, vals = part.partition("=")
        levels = tuple(v.strip().lower() for v in vals.split(",") if v.strip())
        if name.strip() and levels:
            out[name.strip()] = levels
    return out


# 按模型配置可用思考档位;没单独配的模型回退到 SUBAGENT_EFFORTS。
# 例:MODEL_EFFORTS=deepseek-flash=none,low,high,max;future-model=low,max
MODEL_EFFORTS = _parse_model_efforts(os.environ.get("MODEL_EFFORTS", ""))


def efforts_for_model(model: str) -> tuple[str, ...]:
    """这个模型允许的思考强度档位(先查 MODEL_EFFORTS,再回退 SUBAGENT_EFFORTS)。"""
    return MODEL_EFFORTS.get((model or "").strip()) or SUBAGENT_EFFORTS


def _parse_model_limits(raw: str) -> dict[str, int]:
    """解析 `模型=窗口token,模型2=窗口token`;坏项忽略,不阻塞启动。"""
    out: dict[str, int] = {}
    for part in raw.replace(";", ",").split(","):
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        try:
            limit = int(value.strip())
        except ValueError:
            continue
        if name and limit > 0:
            out[name] = limit
    return out


# 不同模型的上下文窗口:如 `MODEL_CONTEXT_TOKENS=deepseek-flash=1000000,deepseek-reasoner=64000`
MODEL_CONTEXT_LIMITS = _parse_model_limits(
    os.environ.get("MODEL_CONTEXT_TOKENS", ""))


def model_context_limit(model: str) -> int:
    """该模型的上下文窗口上限;没单独配就返回 0(用 MAX_CONTEXT_TOKENS)。"""
    return MODEL_CONTEXT_LIMITS.get((model or "").strip(), 0)
# 模型服务地址(OpenAI 兼容接口)。**只填到 /v1 为止**,SDK 会自己拼 /chat/completions;
# 填成 .../v1/responses 之类的完整端点会拼出一条不存在的路径(实测 404)。
# 默认 DeepSeek 官方。第三方兼容网关是**配置出来的**,不是代码里写死的:
# 换服务商只改 DEEPSEEK_BASE_URL 与对应的 key。
BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
# 官方 Search / Fetch 的基址。和对话基址分开:对话即使走了第三方兼容网关,
# 官方的搜索/抓取仍可单独使用(前提是 key 是官方的)。第三方网关通常没有这两个接口。
DEEPSEEK_TOOLS_BASE_URL = os.environ.get(
    "DEEPSEEK_TOOLS_BASE_URL", "https://api.deepseek.com"
).rstrip("/")
# 文档对**对话基址**的约定是「只填到 /v1 为止」,而下面拼接口时用的是 /v1/tools/...。
# 用户照同一个约定把它填成 .../v1 的话,就会拼出 /v1/v1/tools 全 404 —— 这里替他剥掉。
if DEEPSEEK_TOOLS_BASE_URL.endswith("/v1"):
    DEEPSEEK_TOOLS_BASE_URL = DEEPSEEK_TOOLS_BASE_URL[:-3]
# 少数第三方网关要求每个请求带一个会话标识头。默认不发送 ——
# 这是兼容配置,不是默认行为;填头名(如 x-xxx-session)后才会带上。
SESSION_HEADER = os.environ.get("SESSION_HEADER", "").strip()
# 单次模型请求的空闲超时(秒)。流式下 SDK 按「两次收到数据之间」计时,所以它管的是
# 「多久没动静算断」,不是总时长 —— 正文一直在流就不会被打断。不设的话 SDK 默认 600 秒:
# 一个卡死的请求会把整轮拖十分钟,期间 Ctrl+C 也只能等它回来。设 0 = 不显式限定。
try:
    REQUEST_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "120").strip() or 0)
except ValueError:
    raise ValueError(
        "REQUEST_TIMEOUT 必须是数字(秒),例如 120;设 0 = 用 SDK 默认的 600 秒。"
        f"当前值:{os.environ.get('REQUEST_TIMEOUT')!r}"
    ) from None
_FALSE = ("0", "false", "off", "no", "否")


def _env_flag(name: str, default: str = "1") -> bool:
    """读一个布尔开关:0/false/off/no/否 算关,其余算开。"""
    return os.environ.get(name, default).strip().lower() not in _FALSE


def _env_flag_or(name: str, default: bool) -> bool:
    """没设这个变量就用 `default`;设了就按它的值来(允许单独覆盖档位)。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in _FALSE


# 前置思考:每条用户消息先做一轮理解、追问判断、回复形式选择,再作答。
# 它是**拿 token 换回答质量**的开关 —— 默认开;设 PRETHINK=0 可关掉省成本。
PRETHINK = _env_flag("PRETHINK")
# 展示档位,只管屏幕上刷多少,**不影响功能是否运行**。三档:
#   quiet(默认)= 思考只留一行「* 思考中...」,前置思考只留一行,工具参数截短
#   think      = 额外把模型思考逐字打出来
#   full       = 再加上前置思考全文;工具参数只受终端宽度限制
# 老的 PRETHINK_VERBOSE / REASONING_VERBOSE 仍然认;显式设了就盖过档位默认值
# (不想动它们的老配置不会因为这次改默认值而变吵/变静)。
_VERBOSE_LEVEL = os.environ.get("VERBOSE", "quiet").strip().lower()
_LEVEL_DEFAULTS = {
    "quiet": (False, False), "0": (False, False), "off": (False, False),
    "安静": (False, False),
    "think": (True, False), "1": (True, False), "思考": (True, False),
    "full": (True, True), "2": (True, True), "全部": (True, True),
    "verbose": (True, True),
}
_reason_default, _prethink_default = _LEVEL_DEFAULTS.get(_VERBOSE_LEVEL, (False, False))
REASONING_VERBOSE = _env_flag_or("REASONING_VERBOSE", _reason_default)
PRETHINK_VERBOSE = _env_flag_or("PRETHINK_VERBOSE", _prethink_default)
# 会话标题:DeepSeek 官方在首轮回答时**顺带生成**,不额外计费,也不用多一次请求。
# auto(默认)= 只有对话基址是官方时才开启;第三方网关未必认这个字段,别硬发。
# 1 强制开、0 关。标题只在本会话首轮请求上要,拿到后不再要。
_title_switch = os.environ.get("CONVERSATION_TITLE", "auto").strip().lower()
if _title_switch in ("1", "true", "on", "yes", "是"):
    CONVERSATION_TITLE = True
elif _title_switch in ("0", "false", "off", "no", "否"):
    CONVERSATION_TITLE = False
else:
    CONVERSATION_TITLE = urlparse(BASE_URL).hostname == "api.deepseek.com"
# 本地兜底标题(取用户首句)不花任何请求,和「要不要向官方要标题」是两件事:
# 第三方网关下 CONVERSATION_TITLE 是 False,但会话列表里仍该有名字。
# 只有显式关掉(CONVERSATION_TITLE=0)时才连兜底一起关。
TITLE_FALLBACK = _title_switch not in ("0", "false", "off", "no", "否")
# 模型支持的上下文窗口大小
MAX_CONTEXT_TOKENS = int(os.environ.get("MAX_CONTEXT_TOKENS", "128000"))
# 自动压缩阈值。**别贴到 1.0**:压缩请求自己也要占位置(指令、tools、摘要输出),
# 留一成左右余量,才不会出现「该压了,但压缩请求自己超限」。
AUTO_COMPACT_RATIO = float(os.environ.get("AUTO_COMPACT_RATIO", "0.8"))
# 单条工具结果进上下文的字符上限。默认按窗口的 ~12% 字符算 —— 中文最坏是 1 字 1 token,
# 所以这也是 ~12% token;ASCII 只占 3% 左右。至少 8000;设 0 = 不截断。
# **这一条是硬护栏**:一条结果自己就比窗口大的话,之后连压缩请求都塞不下,只能 /new。
_TOOL_RESULT_ENV = os.environ.get("TOOL_RESULT_MAX_CHARS", "").strip()
TOOL_RESULT_MAX_CHARS = (int(_TOOL_RESULT_ENV) if _TOOL_RESULT_ENV
                         else max(8000, int(MAX_CONTEXT_TOKENS * 0.12)))
# 单轮会话中模型与工具之间往返的最大轮数
MAX_STEPS = int(os.environ.get("MAX_STEPS", "50"))
# 启动恢复会话时,把最近几条对话回显出来(0 = 不回显,只看"N 条消息");
# 每条最多显示多少字符 —— 都只是回显,不影响喂给模型的完整历史
SESSION_RESUME_MESSAGES = int(os.environ.get("SESSION_RESUME_MESSAGES", "10"))
SESSION_RESUME_CHARS = int(os.environ.get("SESSION_RESUME_CHARS", "400"))
# 护栏:单次写入的字节上限,防止模型一口气写爆磁盘
MAX_WRITE_BYTES = int(os.environ.get("MAX_WRITE_BYTES", str(3 * 1024 * 1024)))

# 注:待注入的图片、搜索配额、用量这些**轮次级状态**已经搬到 agent/ctx.py ——
# 它们得跟着"当前是哪个 agent"走,不能是进程级的一份(否则子 agent 会串味)。

# 项目根 = 本包(agent/)的上一级。拆分成包之后 __file__ 在 agent/ 里,
# 不能再直接用 Path(__file__).parent(那样会指到 agent/ 自己,提示词/工作区全找错);
# 可用 AGENT_PROJECT_DIR 覆盖,方便把包挪到别处。
PROJECT_DIR = Path(
    os.environ.get("AGENT_PROJECT_DIR") or Path(__file__).resolve().parent.parent
).resolve()
# 提示词目录:一个用途一个文件,由 agent/prompts.py 按名字读取。
# 跟着代码走、不放进沙箱 —— 模型不能读自己的提示词,更不能改
PROMPTS_DIR = PROJECT_DIR / "prompts"


def _resolve_workspace() -> Path:
    """确定沙箱目录:项目下的一个专用子目录,模型只能在里面活动。

    刻意不允许指向项目根或项目外 —— 否则 agent.py、.env 都会落进射程。
    """
    root = (PROJECT_DIR / os.environ.get("AGENT_WORKSPACE", "workspace")).resolve()
    if root == PROJECT_DIR or not root.is_relative_to(PROJECT_DIR):
        raise SystemExit(
            f"AGENT_WORKSPACE 必须是项目内的子目录,不能是项目根目录或外部路径。\n"
            f"  当前解析结果:{root}\n"
            f"  项目目录:    {PROJECT_DIR}"
        )
    root.mkdir(parents=True, exist_ok=True)  # 不存在就建一个,免得首次运行到处报错
    return root


# 沙箱:所有文件操作都被限制在这个目录内
ROOT = _resolve_workspace()


def _workspace_key() -> str:
    """工作区在状态根下的子目录名。用相对项目目录的路径拼,避免两个都叫
    workspace 的不同位置撞在同一份状态上。"""
    try:
        rel = ROOT.relative_to(PROJECT_DIR).as_posix()
    except ValueError:                 # 工作区将来可能被允许放到项目外
        rel = ROOT.name
    clean = "".join(c if (c.isalnum() or c in "-_") else "_" for c in rel.replace("/", "__"))
    return clean or "workspace"


# ---- agent 自己的运行状态目录:**不放进工作区** ----
# 工作区是用户的"成果树",agent 的实现细节(目前是容器的 pip 包库和缓存)混进去,
# 用户的备份/打包/git status 都会被污染。所以放这儿,和 sessions/ 同一个思路。
# 注意:**git 仓库不在这儿** —— 版本历史属于工作区,见下面的 GIT_DIR 说明。
# 默认 `项目/.agent-state/<工作区>/`;AGENT_STATE_DIR 可整体换位置。
STATE_BASE = Path(
    os.environ.get("AGENT_STATE_DIR") or (PROJECT_DIR / ".agent-state")
).resolve()
STATE_DIR = STATE_BASE / _workspace_key()

# 容器里装的第三方包和 pip 缓存。**宿主位置在状态目录**,容器里挂到
# /opt/agent/pylibs 和 /opt/agent/pip-cache。容器内的挂载点**不能在 /workspace 下**:
# /workspace 是宿主工作区的 bind mount,Docker 建挂载点时会把目录直接建到工作区里
# (2026-12-08 实测)。详见 tools/container.py 的 _PERSISTENT_MOUNTS。
PYLIBS_DIR = STATE_DIR / "pylibs"
PIP_CACHE_DIR = STATE_DIR / "pip-cache"
# 工作区在容器里的挂载点。集中定义一次 —— 提示词里要告诉模型"容器里这个路径叫什么",
# 挂载那边也要用,两处各写一个字符串迟早对不上。
CONTAINER_WORKSPACE = "/workspace"
TRASH_MAX_AGE_DAYS = int(os.environ.get("TRASH_MAX_AGE_DAYS", "7"))

# ---- 临时区:每个 agent 一块**永远可写**的草稿纸 ----
# **为什么必须有**:子 agent 的写权限是按范围划的,而技能脚本经常要产出中间文件
# (扫描的原始输出、临时的 csv、抽出来的一段样本)。没有指定的地方,它就只能往
# "唯一能写的地方"倒 —— 实测:一份 28KB 的 raw.json 落进了 .pylibs(那是容器里
# 唯一的可写口子,见 tools/container.py),和 45 个装好的包混在一起。
#
# 按 agent 分开(.tmp/<谁>/)而不是共用一块:几个子 agent 并排跑的时候,共用一块
# 就等于把它们又放回"改同一批文件"的处境 —— 那正是范围划分要解决的事。
SCRATCH_DIR = ROOT / ".tmp"
# 临时区留多久。它本来就是一次性的,但**不立刻删** —— 出了事要回头看当时产出的
# 中间文件,那正是排错时最想要的东西。所以和回收站同一个口径:按天清,默认 7 天。
SCRATCH_MAX_AGE_DAYS = int(os.environ.get("SCRATCH_MAX_AGE_DAYS", "7"))


def _seg(name: str) -> str:
    """把一段名字弄成能安全当目录名的东西。规则和 session._safe_name 一样,
    这儿再写一遍是因为 core 不能 import session(会成环)—— 差别只在本函数是防御性的:
    正常路径上这两个名字(会话 id、任务号)本来就是干净的。"""
    return "".join(c for c in (name or "") if c.isalnum() or c in "-_") or "x"


def scratch_scope(sid: str, who: str = "main") -> str:
    """某个 agent 的临时区在**授权范围**里的写法(末尾斜杠 = 这是目录)。

    **必须带上会话 id**:多个会话可以共用同一个工作区(那是支持的用法,见 session.py
    里认领占用那一套),而任务号是**每个进程各自从 t1 数起**的 —— 两个会话各自派的第一
    个活都是 t1,只按任务号分就是同一个目录:两边互相覆盖,而且是**必然撞**,不是偶发。
    """
    return f".tmp/{_seg(sid)}/{_seg(who)}/"


def scratch_dir(sid: str, who: str = "main") -> Path:
    """它的临时区路径(不建目录 —— 真写的时候自然会建)。"""
    return SCRATCH_DIR / _seg(sid) / _seg(who)


def purge_scratch(max_age_days: int = SCRATCH_MAX_AGE_DAYS) -> str:
    """清掉过期的临时区,返回一句给人看的说明(没清到东西就返回空串)。

    布局是 `.tmp/<会话>/<谁>/`,所以要走到**叶子**那一层去判:
    只看会话目录的 mtime 是错的 —— 一个跑了三天的会话,它的目录 mtime 停在建立那一刻,
    而里面的活一直在写。

    只按**目录的修改时间**判,不看里面单个文件:还在干活的临时区会不断被写,mtime 自然新。
    """
    if not SCRATCH_DIR.is_dir() or max_age_days <= 0:
        return ""
    cutoff = time.time() - max_age_days * 86400
    gone = 0
    for sdir in SCRATCH_DIR.iterdir():
        if not sdir.is_dir():
            continue
        try:
            leaves = [d for d in sdir.iterdir() if d.is_dir()]
        except OSError:
            continue
        for d in leaves:
            try:
                if d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    gone += 1
            except OSError:
                continue              # 删不掉(被占用)不该影响启动
        # 会话目录空了就一并收掉;还有东西(没过期的、或别人正在写)就留着
        try:
            if not any(sdir.iterdir()):
                sdir.rmdir()
        except OSError:
            pass
    return f"清理了 {gone} 个超过 {max_age_days} 天没动过的临时区" if gone else ""

# 回收站:删除的内容移到这里,不做真删除。目录本身由 trash 工具确保存在
TRASH_DIR = ROOT / ".trash"

# 长期记忆:agent 在这个文件里记录跨会话保留的关键事实,启动时注入系统提示词
# 放在 .agent/ 隐藏目录,避免出现在用户的日常浏览里(list_files 默认过滤点开头项)
MEMORY_FILE = ROOT / ".agent" / "memory.md"

# ---- git:工作区内容的版本管理 ----
# **仓库就在工作区里**(workspace/.git),不另开一个。理由:
#   · git 工具管的是**这个工作区**的版本历史,提交理应出现在用户能看见、能继续
#     使用的仓库里 —— 搬到一个隐藏的状态目录,用户 `git log` 看不到,毫无意义;
#   · 工作区本来就常常是用户自己的项目(甚至是仓库根目录),那时更该直接用它
#     已有的 .git,而不是在旁边造一个平行仓库;
#   · README 的钩子逃逸风险是这套设计**已知并接受**的代价(见「安全边界与已知风险」)。
# 每轮自动快照是另一回事:它绝不能动用户的仓库,所以影子仓库放在会话目录里
# (见 snapshot.py)。两套东西各管各的。
GIT_DIR = ROOT / ".git"
# 克隆进来的外部仓库不设固定目录:用户可能自己要用某个名字(比如 clones/),
# 位置由 clone 的目标参数决定,工具不再替用户占住一个目录。

# agent 赖以运作、绝不能删/挪的目录。比"只在递归时检查"严格 —— 任何时候都不许碰。
# 放在这里(而不是 trash 工具里)是因为 fs 的 move_file 和 trash 的删除类工具都要用,
# 让工具之间互相 import 会成环(core 谁都不依赖,是唯一安全的公共落点)。
# 2026-12-08 用户决定:**clones/ 和 .trash/ 不保护** —— 前者是克隆进来的内容,
# 后者清空/还原本来就走专用工具;把普通内容也挡死,agent 连整理都做不了。
# `.env` 同理只挡读/编辑,不挡删/移(用户明确不要)。
# STATE_DIR 在 safe_path 之外,列进来是纵深防御。
PROTECTED_DIRS = (ROOT, GIT_DIR, MEMORY_FILE.parent, STATE_DIR)


def is_system_dir(path: Path) -> bool:
    """判断一个路径是否是(或位于)agent 的系统目录内。

    注意不能拿 is_relative_to(ROOT) 来判 —— 工作区里每个普通文件都在 ROOT 下,
    那样会误挡。所以 ROOT 单独用相等判断,其余系统目录用"等于或位于其内"判断。
    """
    if path == ROOT:
        return True
    return any(path == p or path.is_relative_to(p) for p in PROTECTED_DIRS if p != ROOT)



# 兼容 OpenAI 协议的服务都走这一条客户端,换服务商只改 DEEPSEEK_BASE_URL。
# 默认 DeepSeek 官方;第三方网关通过配置接入,不在这里写死。
client = OpenAI(
    api_key=os.environ["DEEPSEEK_API_KEY"],
    base_url=BASE_URL,
    # 自报身份,不冒充通用 SDK/HTTP 库。会话标识不放在这里 —— 它会随 /switch 变,
    # 而且只有配了 SESSION_HEADER 的第三方网关才需要(见 llm.session_headers)。
    default_headers={"User-Agent": "task-ai-agent/1.0"},
)

# 负责终端渲染:Markdown 排版、代码高亮,以及 Windows 老控制台的 ANSI 支持
console = Console()


def _enable_dpi_awareness() -> None:
    """让本进程 DPI 感知,把整套屏幕坐标统一到物理像素。

    不感知时 Windows 会"虚拟化"坐标:GetSystemMetrics 返回缩放后的逻辑值
    (150% 缩放下 1920 的屏报 1280),而截屏给的是物理像素 —— 两套坐标混用会让
    点击整体偏移。pyautogui 导入时也会自己调一次,但 screen 可能先于它被调用,
    于是"先截屏还是先点击"会导致坐标系不同(这是真实踩到的坑)。
    在启动时统一定死,谁先谁后都一致。失败不影响其它功能,静默跳过。
    """
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # PROCESS_SYSTEM_DPI_AWARE
    except Exception:  # noqa: BLE001 - 老系统没有 shcore,退回旧 API
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


_enable_dpi_awareness()


def safe_path(path: str, mode: str) -> Path:
    """把模型给的路径解析为绝对路径,校验它没逃出 ROOT,**并且当前 agent 有权这么用**。

    相对路径基于 ROOT 解析;绝对路径经 resolve() 后一并校验。
    resolve() 会展开 .. 和符号链接,所以 "../../etc" 和指向外部的软链都会被挡下。

    **`mode` 是必填的,没有默认值 —— 这是故意的。** 它是"这次打算拿这个路径干什么"
    (`read` / `write` / `delete`)。给个默认值的话,漏写的那一处会静默按默认值放行,
    而漏写恰恰最容易发生在**新加的写工具**上 —— 那正是最需要拦的地方。不给默认值,
    漏写就是当场报错,跑一次就发现。
    """
    resolved = (ROOT / path).resolve()
    if not resolved.is_relative_to(ROOT):
        raise PermissionError(f"拒绝访问工作区 {ROOT} 之外的路径:{resolved}")

    from . import ctx
    me = ctx.current()
    rel = resolved.relative_to(ROOT).as_posix()
    if not me.fs.allows(rel, mode):
        raise PermissionError(me.fs.explain(rel, mode))

    # 主 agent 去改一块**正在被某个子 agent 写**的地方 —— 拦下来。这是"授权划范围"
    # 的另一半:不拦的话,范围只约束了子 agent 之间,主 agent 照样能把它们脚下的
    # 地板掀了,而且掀完谁也不知道。
    if mode in ("write", "delete"):
        from . import tasks
        holder = tasks.conflict_for(rel, exclude=me.task_id)
        if holder:
            raise PermissionError(
                f"`{rel}` 现在归子 agent {holder} 管(它正在写这块)。"
                f"要么等它回来,要么让它停下来 —— 你直接改会和它撞车,而且撞了不报错,"
                f"只是结果对不上。"
            )
    return resolved


def _rel(path: Path) -> str:
    """统一用相对工作区的 posix 路径回显:短、可跨平台、能直接再喂给别的工具。"""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def clip_text(text: str, limit: int) -> str:
    """按上限截断长文本,**并在末尾说明还藏了多少**。

    只切断、不说一句,读的人(尤其是模型)会以为看到的就是全部内容 —— 明明命令
    输出了 8 万字、只给了 1 万,却像"输出到此为止",据此判断很容易出错。
    说清楚"还有多少没显示",它才知道该换个方式(分页、过滤、写进文件)再看。
    """
    if limit <= 0 or len(text) <= limit:
        return text
    return f"{text[:limit]}\n…(输出过长已截断;另有 {len(text) - limit} 字未显示)"


def cap_tool_result(text):
    """把一条工具结果压到单条上限之内 —— **在它进历史之前**。

    工具自己的上限管不住所有来源(抓网页、读大文件),而一条超限结果进了历史之后,
    压缩请求带着它一样会超窗口,那时没有任何本地办法能把它「变回合法请求」。
    所以这里按字符截断并明说藏了多少,让模型改用分段读取/更精确的查询。
    """
    if not isinstance(text, str) or TOOL_RESULT_MAX_CHARS <= 0:
        return text
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    hidden = len(text) - TOOL_RESULT_MAX_CHARS
    return (text[:TOOL_RESULT_MAX_CHARS]
            + f"\n\n…(这条结果共 {len(text):,} 字,超过单条上限 "
              f"{TOOL_RESULT_MAX_CHARS:,};另有 {hidden:,} 字没有放进上下文。"
              "需要完整内容请分段读取、缩小查询范围或重新查询。)")


def _assert_public_url(url: str) -> None:
    """校验 URL 能否安全访问:协议受限,且解析出的每个 IP 都必须是公网地址。

    只比对主机名字符串是不够的 —— localtest.me 这类域名会解析到 127.0.0.1。
    必须先做 DNS 解析拿到真实 IP 再判断,否则内网和云元数据接口都是敞开的。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise PermissionError(
            f"只允许 http/https,收到 {parsed.scheme or '(空)'}。"
        )
    host = parsed.hostname
    if not host:
        raise ValueError(f"URL 里解析不出主机名:{url}")

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ConnectionError(f"域名解析失败:{host}({exc})") from None

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # is_global 一次覆盖回环、私有网段、链路本地(含云元数据 169.254.169.254)和保留地址
        if not ip.is_global:
            raise PermissionError(
                f"拒绝访问非公网地址:{host} 解析到 {ip}。"
                f"本机服务、内网主机和云元数据接口都不允许访问。"
            )
