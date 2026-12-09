"""会话持久化:一个会话一个目录,id 随机生成、全局唯一。

会话是**隔离的单元**:每个会话有自己的对话历史、自己的虚拟机磁盘。目录在项目根下
(不在工作区里 —— 会话记录与 VM 磁盘都不该让 agent 读改删):

    sessions/
      index.json            索引:哪个工作区有哪些会话、最后跑的是哪个
      <随机 id>/
        messages.jsonl      对话历史,一行一条消息(第一行是元信息)
        usage.json          主会话累计用量(重启后仍能算这场会话花了多少)
        memory_seen.sha     上次冻结/通知时的记忆哈希(见 memory_history)
        owner.json          占用者(现在只用来提醒冲突,将来可升级成锁)
        work-<id>.qcow2     该会话专属的虚拟机磁盘(装过的软件、写过的文件都在这)
        qemu-<id>.log       QEMU 的输出,排查启动失败用

索引把"工作区"和"会话"关联起来,于是:**同一个工作区可以有多段互不干扰的会话**,
启动时默认接回**最后跑过的那一个**;将来要切换活跃会话,改索引里的 `last` 再重新
加载即可(见 set_current_session / list_sessions)。

为什么用 `.jsonl` 而不是 `.json`:会话是**每轮追加**的,而崩溃/强杀是常态。
`.json` 整个文件是一个文档,追加要读全文再整体重写,且**写一半被打断就全废**
(JSON 不完整 = 一个字符都解析不出来);`.jsonl` 一行一个对象,追加就是写一行,
崩了最多丢最后一行,前面照读。

设计上刻意**不设体积上限、不截断旧消息**:`messages` 已经被模型上下文上限和
80% 自动压缩约束住,文件天然有界;人为截断反而会丢历史、并把前缀缓存整段打掉。
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from .core import PROJECT_DIR, ROOT

# 会话根目录。默认在项目根(不在工作区里):会话记录与虚拟机磁盘既不该被 agent
# 读写,也不该混进工作区文件列表。多实例要用不同位置时用 AGENT_SESSIONS_DIR 覆盖。
SESSIONS_DIR = Path(
    os.environ.get("AGENT_SESSIONS_DIR") or (PROJECT_DIR / "sessions")
).resolve()
INDEX_FILE = SESSIONS_DIR / "index.json"
_INDEX_VERSION = 1
_FORMAT_VERSION = 1

# 写入用 UTF-8;消息里可能有中文与 base64 图片,别让编码出岔子
_ENCODING = "utf-8"

_current_session: str | None = None      # 本进程的活跃会话,首次解析后缓存
_resolve_note = ""                       # 它是怎么定下来的(见 _resolve_session)


def _persistable(messages: list[dict]) -> list[dict]:
    """落盘前过滤掉**开头连续的** system 消息。

    开头那几条(系统提示词、指令清单)每次启动都重新生成,存下来既是
    浪费(约 11KB)又会让过期版本一直跟着会话跑。**但中段的 system 消息要留下** ——
    那不是每次重生的模板,而是程序在某个时刻插进对话的真实内容(例如"本次会话
    是恢复的"这条提示)。这也和 load_session 只剥离开头 system 的做法对称。
    """
    start = 0
    while start < len(messages) and messages[start].get("role") == "system":
        start += 1
    return messages[start:]


# **程序自己插进对话的 user 消息,一律带这个前缀。**
#
# 为什么需要它:有些东西必须以 user 身份进对话(压缩摘要、子 agent 的通报)—— 用别的
# 角色模型要么不重视、要么当成背景资料。可一旦是 user,**重放的时候就和用户亲手打的字
# 长得一模一样**,屏幕上冒出一行"你 > (以上对话已压缩…",像是用户自己说了这句话。
#
# 所以给它们一个**统一的前缀**:既能让人一眼看出"这不是我打的",也让程序有个**可判的
# 标记**(见 is_system_message)去分别对待 —— 而不是靠人去比对措辞。
#
# 用纯文本前缀而不是消息里的额外字段:那个字段要发给 API,多半会被拒;而前缀在内容里,
# 存盘、重放、发给模型都天然跟着走。
SYSTEM_TAG = "[系统]"


def is_system_message(m: dict) -> bool:
    """这条 user 消息是不是程序插进去的(而不是用户打的)。"""
    return (m.get("role") == "user"
            and isinstance(m.get("content"), str)
            and m["content"].startswith(SYSTEM_TAG))


def repair_dangling(messages: list[dict], note: str = "") -> int:
    """把**悬空的工具调用**补上一条结果(原地改),返回补了几条。

    什么时候会悬空:模型已经发出了 tool_calls、但结果还没写回对话时被打断了 ——
    Ctrl+C、进程被杀、网络断。这时历史里留着一个没有配对结果的 assistant 消息,
    **直接发给 API 会 400**。

    原来的对策是**整轮回滚**(把这一轮的对话全丢掉)。那是"宁可丢掉也不出错",
    但代价太实在:用户等了半天的思考、跑完的工具调用,全没了。

    更好的做法是**补一条说明**,而不是删掉:
    - 已经跑完的工具调用,结果就在原地,一条都不会少
    - 那个被打断的,补一句"这步的结果未知"——**不编一个成功**,因为编了会让模型
      以为它做过了(而它可能连执行都没执行)

    `note` 用于**比"不知道"更具体**的情形:比如容器命令被取消时已经确认
    "容器已终止、没有结果"。有 note 就用它(它已经写清了状态),没有再退回到
    那段通用说明。**这段话会进对话历史**,模型下一轮能看到。
    """
    added = 0
    i = 0
    while i < len(messages):
        m = messages[i]
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            i += 1
            continue
        # 紧跟在后面的那串 tool 结果就是"已经答过的"
        have, j = set(), i + 1
        while j < len(messages) and messages[j].get("role") == "tool":
            have.add(messages[j].get("tool_call_id"))
            j += 1
        missing = [c for c in m["tool_calls"] if (c.get("id") or "") not in have]
        # **补在已有结果之后**(插在 i+1 会把真的结果挤到它后面,顺序就乱了):
        # 工具结果的顺序该和 tool_calls 一致。
        for k, c in enumerate(missing):
            content = note or (
                "（这一步被打断了:工具到底执行没执行、结果是什么,都未知。"
                "如果它可能有副作用(写文件、发请求、改状态),继续之前先确认"
                "实际发生了什么。)")
            messages.insert(j + k, {
                "role": "tool", "tool_call_id": c.get("id") or "",
                "content": content,
            })
            added += 1
        i = j + len(missing)
    return added


def _safe_name(sid: str) -> str:
    """会话 id 只允许简单字符,免得拼出目录之外的路径。"""
    return "".join(c for c in sid if c.isalnum() or c in "-_") or "invalid"


def new_session_id() -> str:
    """生成一个新的会话 id。随机、足够长,正常使用不会撞(48 位)。"""
    return uuid.uuid4().hex[:12]


def session_dir(sid: str) -> Path:
    """某个会话的目录 —— 它的历史、占用者、虚拟机磁盘都在这下面。

    虚拟机工具的磁盘路径也取自这里,所以"一个会话 = 一个目录 + 一台自己的 VM"。
    """
    return SESSIONS_DIR / _safe_name(sid)


def session_file(sid: str) -> Path:
    """对话历史文件。放在会话目录里,目录名已表明是哪个会话,所以文件名不用重复。"""
    return session_dir(sid) / "messages.jsonl"


# 主会话的累计用量。子 agent 的账在自己的 meta.json 里;主会话原来只活在内存,
# 重启后「这场会话花了多少」就只剩一半 —— 这里把它落到会话目录。
USAGE_FILE = "usage.json"
_USAGE_FIELDS = ("requests", "prompt", "completion", "cache_hit", "cache_miss")


def usage_file(sid: str) -> Path:
    return session_dir(sid) / USAGE_FILE


def empty_usage() -> dict:
    return {k: 0 for k in _USAGE_FIELDS}


def load_usage(sid: str) -> dict | None:
    """读回主会话累计用量。

    返回 None 表示**暂时读不了**(权限、被占用)—— 调用方不能拿全零去覆盖磁盘上那份
    旧账;文件不存在或内容坏掉则返回全零,那是真的没有可用的账。
    """
    try:
        text = usage_file(sid).read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_usage()
    except OSError:
        return None
    out = empty_usage()
    try:
        data = json.loads(text)
    except ValueError:
        return out                      # 内容坏了:没有可用数据
    if not isinstance(data, dict):
        return out
    for k in _USAGE_FIELDS:
        value = data.get(k)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        try:
            out[k] = int(value)         # NaN / Infinity 也要挡住:它们能过 json.loads
        except (ValueError, OverflowError):
            pass
    return out


def save_usage(sid: str, usage: dict) -> None:
    """把主会话累计用量原子地写回。写失败不抛 —— 存不下不该打断对话。"""
    try:
        payload = {k: int((usage or {}).get(k, 0) or 0) for k in _USAGE_FIELDS}
        path = usage_file(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError, OverflowError):
        pass


def clear_usage(sid: str) -> None:
    try:
        usage_file(sid).unlink(missing_ok=True)
    except OSError:
        pass


def owner_file(sid: str) -> Path:
    return session_dir(sid) / "owner.json"


# ---------------- 索引:工作区 ↔ 会话 ----------------


def _workspace_key() -> str:
    """标识"哪个工作区"。用工作区的绝对路径 —— 索引要回答的是
    「这个工作区里以前跑过哪几段会话」。"""
    return str(ROOT.resolve())


def _index_load() -> dict:
    """读索引。坏了或不存在都当成空索引,不能让一个坏文件挡住启动。"""
    try:
        data = json.loads(INDEX_FILE.read_text(encoding=_ENCODING) or "{}")
        if isinstance(data, dict) and isinstance(data.get("workspaces"), dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"version": _INDEX_VERSION, "workspaces": {}}


def _index_save(index: dict) -> None:
    """原子写索引(临时文件 + 替换),免得写一半崩掉把索引搞坏。"""
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = INDEX_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding=_ENCODING)
        os.replace(tmp, INDEX_FILE)
    except Exception:  # noqa: BLE001
        pass


def register_session(sid: str, set_last: bool = True) -> None:
    """把会话登记到当前工作区名下(幂等)。"""
    now = datetime.now().isoformat(timespec="seconds")
    index = _index_load()
    entry = index["workspaces"].setdefault(_workspace_key(), {"last": None, "sessions": {}})
    session = entry["sessions"].setdefault(sid, {"created": now})
    session["last_used"] = now
    if set_last:
        entry["last"] = sid
    _index_save(index)


def set_current_session(sid: str) -> None:
    """切换活跃会话(将来供指令使用)。只改内存与索引指向,不动历史内容。"""
    global _current_session
    _current_session = _safe_name(sid)
    register_session(_current_session)


def session_title(sid: str) -> str:
    """这个会话的标题。没有就返回空串(老索引里没有这个字段,是正常的)。"""
    entry = _index_load()["workspaces"].get(_workspace_key()) or {}
    meta = (entry.get("sessions") or {}).get(sid) or {}
    return str(meta.get("title") or "")


def set_session_title(sid: str, title: str) -> None:
    """记下会话标题(模型首轮回答时顺带生成)。

    空标题不写 —— 免得某次没拿到标题,反而把已有的擦掉。
    """
    title = " ".join((title or "").split())[:60]
    if not title:
        return
    try:
        index = _index_load()
        entry = index["workspaces"].get(_workspace_key())
        if not entry:
            return
        session = entry.get("sessions", {}).get(sid)
        if session is None or session.get("title") == title:
            return
        session["title"] = title
        _index_save(index)
    except Exception:  # noqa: BLE001 - 标题存不下不该影响对话
        pass


def clear_session_title(sid: str) -> None:
    """丢掉标题。`/reset` 之后是新对话,旧的标题不再代表它。"""
    try:
        index = _index_load()
        entry = index["workspaces"].get(_workspace_key()) or {}
        session = (entry.get("sessions") or {}).get(sid)
        if session and "title" in session:
            del session["title"]
            _index_save(index)
    except Exception:  # noqa: BLE001
        pass


def _owner_alive(sid: str) -> bool:
    """这个会话是不是正被**另一个活着的进程**占着。"""
    try:
        info = json.loads(owner_file(sid).read_text(encoding=_ENCODING) or "{}")
        pid = int(info.get("pid") or 0)
        return bool(pid) and pid != os.getpid() and pid_alive(pid)
    except Exception:  # noqa: BLE001 - 读不出占用者信息就当没人占
        return False


def _resolve_session() -> None:
    """定下本次的活跃会话,并记下"为什么是这个"供启动时告知用户。

    关键规则:**不去抢别人正在用的会话**。接回"最后一次运行的会话"之前先看它有没有
    被活着的进程占着 —— 占着就另开一个新的,而不是两边共用一个历史和一块虚拟机磁盘
    (那会互相覆盖、VM 也会互踩)。这是实测踩到的:同工作区开第二个 agent 时,它会
    直接接管第一个正在用的会话。
    """
    global _current_session, _resolve_note
    entry = _index_load()["workspaces"].get(_workspace_key()) or {}
    last = entry.get("last")

    # 直接**试着原子认领**:认领成功就说明这个会话没人用,接回它。
    # 不用"先查占用者再认领"——那两步之间照样有窗口,而 try_claim 一步到位。
    if last and session_dir(last).exists() and try_claim(last):
        _current_session = _safe_name(last)
        register_session(_current_session)          # 顺手更新 last_used
        _resolve_note = "继续上次会话"
        return

    _current_session = new_session_id()
    register_session(_current_session)
    try_claim(_current_session)                     # 新会话也立刻占住
    if last and session_dir(last).exists():
        _resolve_note = "上一个会话正被另一个 agent 占用,已另开新会话"
    else:
        _resolve_note = "新会话"


def current_session_id() -> str:
    """本进程的活跃会话 id。

    首次调用时解析并缓存 —— 会话 id 一旦定下来,整个进程都用它(虚拟机磁盘路径等
    都由它推导),中途换意味着连 VM 都要换,那是"切换会话"指令才做的事。

    **它会变(/switch),所以别把返回值长期存着用** —— 读一次、之后还接着用的地方,
    等 /switch 一发生那个值就过期了。这个坑踩过三次:落盘写错会话、退出时摘错占用
    标记、`_on_exit` 传了旧 id。判断标准很简单:**"读了立刻用"安全,"存下来以后再用"
    就得再想想**。要跨调用拿,就在用之前重新调一次。
    """
    if _current_session is None:
        _resolve_session()
    return _current_session


def session_note() -> str:
    """本次会话是怎么定下来的(接回旧的 / 因为被占用而新开 / 全新)。"""
    if _current_session is None:
        _resolve_session()
    return _resolve_note


def list_sessions() -> list[dict]:
    """本工作区名下的会话,最近使用的排在前面。供列表/切换类指令使用。"""
    entry = _index_load()["workspaces"].get(_workspace_key()) or {}
    sessions = entry.get("sessions") or {}
    out = []
    for sid, meta in sessions.items():
        exists = session_dir(sid).exists()
        out.append({
            "id": sid,
            "title": (meta or {}).get("title", ""),
            "created": (meta or {}).get("created", "?"),
            # 给人看的,把 ISO 的 "T" 换成空格(如 2026-09-14 16:29:19)。
            # 换的是同一个字符位,字典序不变 —— 下面按它排序仍然是对的。
            "last_used": ((meta or {}).get("last_used") or "?").replace("T", " "),
            "active": sid == _current_session,
            "missing": not exists,      # 目录被手工删了,但索引还记着
            # 被**别的活着的 agent** 占着 —— 列表里要标出来,不然用户会以为能切过去。
            # 当前这个会话返回 False(自己的 pid 不算冲突)。
            "busy": exists and _owner_alive(sid),
        })
    out.sort(key=lambda s: s["last_used"], reverse=True)
    return out


def _valid_prefix(messages: list[dict]) -> list[dict]:
    """截出"可以安全发给 API"的最长前缀。

    带 tool_calls 的 assistant 必须被后续 tool 消息**完整覆盖** —— 崩溃或中断可能
    正好留下半截,那种历史发给 API 会直接 400。发现不满足就从那条起截断。
    """
    out: list[dict] = []
    i, n = 0, len(messages)
    while i < n:
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            need = {tc.get("id") for tc in m["tool_calls"]}
            j = i + 1
            got = set()
            while j < n and messages[j].get("role") == "tool":
                got.add(messages[j].get("tool_call_id"))
                j += 1
            if not need <= got:          # 结果不全(或压根没写) → 到此为止
                break
            out.append(m)
            out.extend(messages[i + 1:j])
            i = j
        else:
            out.append(m)
            i += 1
    return out


def load_session(sid: str) -> tuple[list[dict], str]:
    """读回上次的对话。返回 (消息列表, 说明)。

    开头的 system 消息**不返回** —— 系统提示词每次启动都重新生成,
    沿用旧的那份等于把过期提示词冻在会话里。调用方自己补上最新的。
    长期记忆不在这里:它是历史里的一条 user 消息(带 `[系统]` 标记),原样读回,
    由 memory_history 负责判断要不要追加更新通知。
    """
    path = session_file(sid)
    if not path.exists():
        return [], "无历史会话"

    messages: list[dict] = []
    broken = 0
    try:
        with path.open("r", encoding=_ENCODING) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    broken += 1        # 崩溃留下的半行,跳过
                    continue
                if isinstance(obj, dict) and "_meta" in obj:
                    continue           # 元信息行
                if isinstance(obj, dict) and "role" in obj:
                    messages.append(obj)
    except OSError as exc:
        return [], f"读取会话失败({exc}), 会话将重置"

    # 去掉开头连续的 system 消息(由调用方用最新的提示词重新注入)
    start = 0
    while start < len(messages) and messages[start].get("role") == "system":
        start += 1
    convo = messages[start:]

    kept = _valid_prefix(convo)
    dropped = len(convo) - len(kept)
    note = f"已恢复 {len(kept)} 条消息"
    if dropped:
        note += f"(丢弃了 {dropped} 条不完整的历史)"
    if broken:
        note += f";另有 {broken} 行损坏已跳过"
    return kept, note


def append_messages(new_messages: list[dict], sid: str) -> None:
    """把新产生的消息追加到会话文件末尾。写失败不抛 —— 存不下不该打断对话。"""
    if not new_messages:
        return
    try:
        session_dir(sid).mkdir(parents=True, exist_ok=True)
        path = session_file(sid)
        fresh = not path.exists()
        with path.open("a", encoding=_ENCODING) as fh:
            if fresh:
                fh.write(json.dumps(
                    {"_meta": {"version": _FORMAT_VERSION,
                               "created": datetime.now().isoformat(timespec="seconds")}},
                    ensure_ascii=False) + "\n")
            for m in _persistable(new_messages):
                fh.write(json.dumps(m, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())      # 崩了也别丢这一轮
    except Exception:  # noqa: BLE001 - 持久化失败不该影响对话
        pass


def rewrite_session(all_messages: list[dict], sid: str) -> None:
    """整体重写会话(压缩把历史换掉之后用)。先写临时文件再原子替换,避免写一半崩掉。"""
    try:
        session_dir(sid).mkdir(parents=True, exist_ok=True)
        path = session_file(sid)
        tmp = path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding=_ENCODING) as fh:
            fh.write(json.dumps(
                {"_meta": {"version": _FORMAT_VERSION,
                           "rewritten": datetime.now().isoformat(timespec="seconds")}},
                ensure_ascii=False) + "\n")
            for m in _persistable(all_messages):
                fh.write(json.dumps(m, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass


# ---------------- 占用者(现在只用于提醒,将来可升级成锁)----------------


def pid_alive(pid: int) -> bool:
    """进程是否**还在运行**。Windows 上**不能**用 os.kill(pid, 0) —— 那会真的去杀进程。

    光看 OpenProcess 成不成功是不够的:进程被终止后,只要还有人握着它的句柄
    (比如我们自己 Popen 出来的对象没释放),这个 pid 就不会释放、OpenProcess
    照样成功 —— 于是"已被杀掉的进程"会被误报成活着(实测踩到)。
    所以再问一次 GetExitCodeProcess:还在跑的话退出码是 STILL_ACTIVE(259)。
    """
    if pid <= 0:
        return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k = ctypes.windll.kernel32
        handle = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True              # 问不出来,保守当它活着
            return code.value == STILL_ACTIVE
        finally:
            k.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return True          # 查不出来就当它活着,宁可多提醒一次


def try_claim(sid: str) -> bool:
    """**原子地**认领这个会话;被别人活着占着就返回 False。

    用独占创建(O_CREAT|O_EXCL)而不是"先读文件再写文件":后者在两个进程同时启动时
    会让双方都读到"没人占",于是双双认领成功、一起用同一个会话。独占创建由操作
    系统保证只有一个能成功,这是关闭那个竞态的关键。

    文件已存在时再分辨:是自己的(重复认领)算成功;占用者还活着算失败;
    占用者已死(上次崩溃/强杀留下的陈迹)就清掉重试一次。
    """
    path = owner_file(sid)
    try:
        session_dir(sid).mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    payload = json.dumps({
        "pid": os.getpid(),
        "instance": uuid.uuid4().hex[:8],
        "started": datetime.now().isoformat(timespec="seconds"),
        "workspace": str(ROOT),
    }, ensure_ascii=False).encode(_ENCODING)

    for _ in range(3):
        # 先把内容写进临时文件,再用**硬链接**原子地占住目标名(os.link 在目标已存在
        # 时失败)。这样目标文件一旦出现就是完整内容。
        #
        # 别改成"os.open(O_CREAT|O_EXCL) 再 write":那两步之间有窗口,并发的另一个
        # 进程会读到**空文件**、JSON 解析失败、误判成陈迹把它删掉,于是双双抢到
        # (实测 8 个进程抢到 2 个)。
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(payload)
            try:
                os.link(tmp, path)
                return True
            except FileExistsError:
                pass
            except OSError:
                return False
        except OSError:
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

        # 目标已存在,看看是谁占的
        try:
            pid = int(json.loads(path.read_text(encoding=_ENCODING) or "{}").get("pid") or 0)
        except Exception:  # noqa: BLE001
            pid = 0
        if pid == os.getpid():
            return True                     # 本来就是自己的
        if pid and pid_alive(pid):
            return False                    # 别人活着占着,让
        try:
            path.unlink()                   # 占用者已死 → 陈迹,清掉重试
        except OSError:
            return False
    return False


def claim_owner(sid: str) -> bool:
    """认领当前会话(启动时用)。返回是否拿到;拿不到说明正被别人用着。"""
    return try_claim(sid)


def touch_session(sid: str) -> None:
    """把索引里的 last 与 last_used 指向这个会话(退出时调)。

    为什么"关闭时"还要更新一次:`last` 原本只在**启动**和**切换**时设,于是它记的是
    "最后启动或切换的那个",不一定是"用户最后关掉的那个"。正常退出时再点一次才名副其实。

    但这**不能替代启动时的更新** —— 被强杀、崩溃时 atexit 根本不跑,那种情况只能靠下次
    启动兜底。两处都要有。
    """
    try:
        register_session(sid)
    except Exception:  # noqa: BLE001 - 退出路径上的失败不该挡住退出
        pass


def release_owner(sid: str, instance: str | None = None) -> None:
    """退出时摘掉占用者标记 —— 只摘自己那个,别把别人的顺手删了。"""
    try:
        path = owner_file(sid)
        if not path.exists():
            return
        info = json.loads(path.read_text(encoding=_ENCODING) or "{}")
        if int(info.get("pid") or 0) == os.getpid():
            path.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def clear_session(sid: str) -> None:
    """丢掉这个会话的历史(用户要开新会话时用)。标题也一并清掉 ——

    标题描述的是那段对话,对话没了,旧的标题只会让 `/sessions` 误导人。
    """
    try:
        session_file(sid).unlink(missing_ok=True)
    except OSError:
        pass
    clear_session_title(sid)
