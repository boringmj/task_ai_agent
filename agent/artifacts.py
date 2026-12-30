"""子 agent 交接时的文件变动核对。

**为什么要有它**:主 agent 收到子 agent 报告后,常要再花一串工具调用去确认「报告里说的
产出到底有没有、改了哪些文件」。把这些重复确认换成一次授权范围内、基于文件系统的
前后快照 diff,报告里直接给出新增/修改/删除清单。

口径:
  · 只看该子 agent 被授权的**写范围**(`FsGrant.write`),临时区草稿不算交付物;
  · 文件系统比对,不依赖具体工具 —— 容器里写的、脚本写的、download 写的都算;
  · 文件记录大小、修改时间、sha256、行数(超大/二进制文件不强行算哈希和行数),
    用来区分真正的内容改动,也能省掉主 agent 自己再算一次哈希/行数的调用;
  · 同时记录范围内的目录新增/删除(含为写入授权文件而新建的父目录);
  · 基线在任务第一次开始跑时拍下,存到任务目录,恢复/续跑继续沿用同一基线,
    所以交接时给的是「本任务开始以来相对基线」的累计变动;
  · 只做文件系统侧核对,不判断业务内容对不对。
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime
from pathlib import Path

from .ctx import FS_ANY, FsGrant
from .core import ROOT

BASELINE_FILE = "artifacts.baseline.json"
MAX_FILES = 20000
MAX_DIRS = 20000
MAX_STORED_ITEMS = 200
MAX_REPORT_ITEMS = 30
# 哈希/行数读取上限:默认写范围是 reports/ 这类交付目录,正常远小于此;
# 超大文件(或视频/镜像)不强行读,只比大小与修改时间,并在报告里注明。
MAX_HASH_FILE_BYTES = 64 * 1024 * 1024
MAX_HASH_TOTAL_BYTES = 256 * 1024 * 1024
_READ_CHUNK = 1024 * 1024

# 不把版本库元数据算进产出变化(尤其 write=["*"] 时)。
_SKIP_DIRS = {".git"}


def _scope_roots(fs: FsGrant) -> list[tuple[Path, bool]]:
    """把授权写范围展开成 (绝对路径, 是否目录) 列表。"""
    out: list[tuple[Path, bool]] = []
    seen: set[tuple[str, bool]] = set()
    for rel in fs.write:
        if rel == FS_ANY:
            root = ROOT.resolve()
            item = (str(root), True)
            if item not in seen:
                seen.add(item)
                out.append((root, True))
            continue
        is_dir = rel.endswith("/")
        p = (ROOT / rel).resolve()
        if not p.is_relative_to(ROOT):
            continue
        item = (str(p), is_dir)
        if item in seen:
            continue
        seen.add(item)
        out.append((p, is_dir))
    return out


def _rel_dir(path: Path) -> str:
    try:
        rel = path.relative_to(ROOT).as_posix()
    except ValueError:
        return ""
    return "" if rel == "." else rel


def _ancestor_dirs(path: Path) -> list[Path]:
    """path 的祖先目录(不含工作区根目录自身)。"""
    out = []
    cur = path
    while cur != ROOT and cur.is_relative_to(ROOT):
        out.append(cur)
        cur = cur.parent
    return out


def _capture(fs: FsGrant, placeholders=()) -> dict:
    """拍下当前授权写范围内的文件与目录信息。"""
    files: dict[str, list] = {}
    dirs: set[str] = set()
    placeholder_set = set(placeholders or ())
    truncated = False
    hash_skipped = 0
    hash_used = 0

    def _record_dir(path: Path) -> bool:
        nonlocal truncated
        if not path.is_dir():
            return True
        rel = _rel_dir(path)
        if rel:
            if len(dirs) >= MAX_DIRS and rel not in dirs:
                truncated = True
                return False
            dirs.add(rel)
        return True

    def _record_file(path: Path) -> bool:
        nonlocal truncated, hash_skipped, hash_used
        if len(files) >= MAX_FILES:
            truncated = True
            return False
        try:
            st = os.lstat(path)
        except OSError:
            return True
        try:
            rel = path.relative_to(ROOT).as_posix()
        except ValueError:
            return True
        if rel in placeholder_set and int(st.st_size) == 0:
            # 程序预建的空占位不算任务产出,也不算基线里的已有文件。
            return True
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        sha: str | None = None
        lines: int | None = None
        if stat.S_ISREG(st.st_mode):
            if size <= MAX_HASH_FILE_BYTES and hash_used + size <= MAX_HASH_TOTAL_BYTES:
                try:
                    h = hashlib.sha256()
                    newlines = 0
                    has_nul = False
                    last_byte = b""
                    with path.open("rb") as fh:
                        while True:
                            chunk = fh.read(_READ_CHUNK)
                            if not chunk:
                                break
                            h.update(chunk)
                            newlines += chunk.count(b"\n")
                            if b"\x00" in chunk:
                                has_nul = True
                            last_byte = chunk[-1:]
                    sha = h.hexdigest()
                    if not has_nul:
                        lines = newlines + (1 if size > 0 and last_byte != b"\n" else 0)
                    hash_used += size
                except OSError:
                    sha = None
                    lines = None
            else:
                hash_skipped += 1
        files[rel] = [size, mtime_ns, sha, lines]
        return True

    for root, is_dir in _scope_roots(fs):
        # 记录文件范围的祖先目录:这次写入顺带新建的目录也能在交接里看到。
        for anc in _ancestor_dirs(root if is_dir else root.parent):
            if anc.is_dir():
                _record_dir(anc)
        if not is_dir:
            if root.exists() and not root.is_dir():
                _record_file(root)
            continue
        if not root.is_dir():
            continue
        for cur, subdirs, names in os.walk(root, followlinks=False):
            cur_path = Path(cur)
            _record_dir(cur_path)
            subdirs[:] = sorted(d for d in subdirs if d not in _SKIP_DIRS)
            for name in sorted(names):
                if not _record_file(cur_path / name):
                    break
            if truncated:
                break
        if truncated:
            break
    return {
        "version": 2,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "files": files,
        "dirs": sorted(dirs),
        "hash_skipped": hash_skipped,
        "truncated": truncated,
    }


def _baseline_path(task_dir: Path) -> Path:
    return Path(task_dir) / BASELINE_FILE


def ensure_baseline(task_dir: Path, fs: FsGrant, placeholders=()) -> None:
    """任务第一次开始前拍基线;已有基线(续跑/恢复)就保留,不覆盖。"""
    path = _baseline_path(task_dir)
    if path.is_file():
        return
    data = _capture(fs, placeholders)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def reset_baseline(task_dir: Path, fs: FsGrant, placeholders=()) -> None:
    """给一个全新任务重拍基线(覆盖同目录里可能残留的旧基线)。"""
    path = _baseline_path(task_dir)
    try:
        path.unlink()
    except OSError:
        pass
    ensure_baseline(task_dir, fs, placeholders)


def _load_baseline(task_dir: Path) -> dict | None:
    try:
        raw = _baseline_path(task_dir).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            return None
        return data
    except (OSError, ValueError):
        return None


def _file_meta(value) -> list:
    """兼容旧版基线的 [size, mtime] 和新版的 [size, mtime, sha256, lines]。"""
    if isinstance(value, dict):
        return [value.get("size", 0), value.get("mtime_ns", 0),
                value.get("sha256"), value.get("lines")]
    if isinstance(value, (list, tuple)):
        if len(value) >= 4:
            return list(value[:4])
        if len(value) >= 2:
            return [value[0], value[1], None, None]
    return [0, 0, None, None]


def _changed(base: list, cur: list) -> bool:
    base_sha, cur_sha = base[2], cur[2]
    if base_sha and cur_sha:
        return base_sha != cur_sha
    return base[0] != cur[0] or base[1] != cur[1]


def _diff(base: dict, current: dict) -> dict:
    base_files = {p: _file_meta(v) for p, v in (base.get("files") or {}).items()}
    cur_files = {p: _file_meta(v) for p, v in (current.get("files") or {}).items()}
    added = sorted(set(cur_files) - set(base_files))
    deleted = sorted(set(base_files) - set(cur_files))
    modified = sorted(
        p for p in (set(base_files) & set(cur_files))
        if _changed(base_files[p], cur_files[p]))

    base_dirs = set(base.get("dirs") or [])
    cur_dirs = set(current.get("dirs") or [])
    if "dirs" not in base:
        # 旧版基线没记目录:不能把当前所有目录都当成这次新增的。
        base_dirs = set(cur_dirs)
    dirs_added = sorted(cur_dirs - base_dirs)
    dirs_deleted = sorted(base_dirs - cur_dirs)

    def _item(status: str, p: str, meta: list, base_meta: list | None = None) -> dict:
        item = {"status": status, "path": p, "size": int(meta[0])}
        if meta[2]:
            item["sha256"] = meta[2]
        if meta[3] is not None:
            item["lines"] = int(meta[3])
        if base_meta is not None:
            item["baseline_size"] = int(base_meta[0])
            if base_meta[2]:
                item["baseline_sha256"] = base_meta[2]
        return item

    file_items = (
        [_item("added", p, cur_files[p]) for p in added]
        + [_item("modified", p, cur_files[p], base_files[p]) for p in modified]
        + [_item("deleted", p, base_files[p]) for p in deleted]
    )
    dir_items = (
        [{"status": "dir_added", "path": p} for p in dirs_added]
        + [{"status": "dir_deleted", "path": p} for p in dirs_deleted]
    )
    all_items = file_items + dir_items
    total = len(all_items)
    return {
        "baseline_at": str(base.get("captured_at") or ""),
        "added": len(added),
        "modified": len(modified),
        "deleted": len(deleted),
        "dirs_added": len(dirs_added),
        "dirs_deleted": len(dirs_deleted),
        "items": all_items[:MAX_STORED_ITEMS],
        "items_truncated": total > MAX_STORED_ITEMS,
        "scan_truncated": bool(base.get("truncated") or current.get("truncated")),
        "hash_skipped": int(current.get("hash_skipped") or 0),
    }


def refresh(task_dir: Path, fs: FsGrant, placeholders=()) -> dict:
    """按基线算当前累计变动,返回可落盘、可进报告的结构。"""
    base = _load_baseline(task_dir)
    if base is None:
        return {"error": "找不到任务基线,没能核对文件变动"}
    current = _capture(fs, placeholders)
    data = _diff(base, current)
    data["scopes"] = list(fs.write)
    return data


def _file_details(item: dict, status: str) -> str:
    parts = [f"{int(item.get('size') or 0):,} 字节"]
    if item.get("lines") is not None:
        parts.append(f"{int(item['lines']):,} 行")
    if item.get("sha256"):
        parts.append(f"sha256:{item['sha256']}")
    desc = ", ".join(parts)
    if status == "modified":
        base_size = int(item.get("baseline_size") or 0)
        if base_size == 0:
            desc += ";基线:0 字节(原为空占位)"
        else:
            desc += f";基线:{base_size:,} 字节"
    return desc


def format_report(artifacts: dict, scopes: tuple) -> str:
    """把变动清单格式化成给主 agent 的一段话;没授权写范围时返回空串。"""
    if not scopes:
        return ""
    scope_text = "、".join("整个工作区" if s == FS_ANY else s for s in scopes)
    header = f"--- 文件变动核对(授权写范围:{scope_text}"
    if artifacts.get("baseline_at"):
        header += f";基线:{str(artifacts['baseline_at']).replace('T', ' ')}"
    header += ") ---"
    lines = ["", "", header]
    if artifacts.get("error"):
        lines.append(f"! 文件核对没做成:{artifacts['error']}")
        return "\n".join(lines)
    if not artifacts:
        return ""
    items = artifacts.get("items") or []
    total = (artifacts.get("added", 0) + artifacts.get("modified", 0)
             + artifacts.get("deleted", 0) + artifacts.get("dirs_added", 0)
             + artifacts.get("dirs_deleted", 0))
    if total == 0:
        lines.append("授权写范围内没有文件变动 —— 如果它报告里声称写出了文件,"
                     "说明并没有真的落到授权范围里。")
    else:
        lines.append(
            f"本任务开始以来相对基线:新增文件 {artifacts.get('added', 0)} / "
            f"修改文件 {artifacts.get('modified', 0)} / "
            f"删除文件 {artifacts.get('deleted', 0)} / "
            f"新增目录 {artifacts.get('dirs_added', 0)}"
            + (f" / 删除目录 {artifacts.get('dirs_deleted', 0)}"
               if artifacts.get("dirs_deleted") else "") + "。")
        labels = (
            ("added", "新增文件", "+"),
            ("modified", "修改文件", "~"),
            ("deleted", "删除文件", "-"),
            ("dir_added", "新增目录", "+"),
            ("dir_deleted", "删除目录", "-"),
        )
        shown = 0
        for status, label, mark in labels:
            rows = [it for it in items if it.get("status") == status]
            if not rows:
                continue
            lines.append(f"{label}:")
            for it in rows:
                if shown >= MAX_REPORT_ITEMS:
                    break
                path = str(it.get("path") or "")
                if status in ("dir_added", "dir_deleted"):
                    shown_path = path.rstrip("/") + "/"
                    lines.append(f"  {mark} {shown_path} (目录)")
                else:
                    lines.append(
                        f"  {mark} {path}({_file_details(it, status)})")
                shown += 1
            if shown >= MAX_REPORT_ITEMS:
                break
        hidden = total - shown
        if hidden > 0:
            lines.append(f"...另有 {hidden} 项未列出。")
    if artifacts.get("hash_skipped"):
        lines.append(f"! 有 {artifacts['hash_skipped']} 个文件超过哈希/行数读取上限,"
                     "只比了大小和修改时间,未计算 sha256。")
    if artifacts.get("scan_truncated"):
        lines.append(f"! 范围内文件/目录超过扫描上限,清单可能不全。")
    lines.append("以上为文件系统侧核对(大小/行数/sha256/修改时间),不代表业务内容正确;"
                 "关键产出仍请按验收标准抽查。")
    return "\n".join(lines)
