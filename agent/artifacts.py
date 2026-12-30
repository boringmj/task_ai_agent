"""子 agent 交接时的文件变动核对。

**为什么要有它**:主 agent 收到子 agent 报告后,常要再花一串工具调用去确认「报告里说的
产出到底有没有、改了哪些文件」。把这些重复确认换成一次授权范围内、基于文件系统的
前后快照 diff,报告里直接给出新增/修改/删除清单。

口径:
  · 只看该子 agent 被授权的**写范围**(`FsGrant.write`),临时区草稿不算交付物;
  · 文件系统比对,不依赖具体工具 —— 容器里写的、脚本写的、download 写的都算;
  · 只比文件名/大小/修改时间,不读内容,也不改任何文件;
  · 基线在任务第一次开始跑时拍下,存到任务目录,恢复/续跑继续沿用同一基线,
    所以交接时给的是「本任务开始以来相对基线」的累计变动。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .ctx import FS_ANY, FsGrant
from .core import ROOT

BASELINE_FILE = "artifacts.baseline.json"
MAX_FILES = 20000
MAX_STORED_ITEMS = 200
MAX_REPORT_ITEMS = 30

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


def _capture(fs: FsGrant) -> dict:
    """拍下当前授权写范围内的文件元数据。"""
    files: dict[str, list[int]] = {}
    truncated = False

    def _record(path: Path) -> bool:
        nonlocal truncated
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
        files[rel] = [int(st.st_size), int(st.st_mtime_ns)]
        return True

    for root, is_dir in _scope_roots(fs):
        if not is_dir:
            if root.exists() and not root.is_dir():
                _record(root)
            continue
        if not root.is_dir():
            continue
        for cur, dirs, names in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            cur_path = Path(cur)
            for name in sorted(names):
                if not _record(cur_path / name):
                    break
            if truncated:
                break
        if truncated:
            break
    return {"files": files, "truncated": truncated}


def _baseline_path(task_dir: Path) -> Path:
    return Path(task_dir) / BASELINE_FILE


def reset_baseline(task_dir: Path, fs: FsGrant) -> None:
    """给一个全新任务重拍基线(覆盖同目录里可能残留的旧基线)。"""
    path = _baseline_path(task_dir)
    try:
        path.unlink()
    except OSError:
        pass
    ensure_baseline(task_dir, fs)


def ensure_baseline(task_dir: Path, fs: FsGrant) -> None:
    """任务第一次开始前拍基线;已有基线(续跑/恢复)就保留,不覆盖。"""
    path = _baseline_path(task_dir)
    if path.is_file():
        return
    data = _capture(fs)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _load_baseline(task_dir: Path) -> dict | None:
    try:
        raw = _baseline_path(task_dir).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            return None
        return data
    except (OSError, ValueError):
        return None


def _diff(base: dict, current: dict) -> dict:
    base_files: dict = base.get("files") or {}
    cur_files: dict = current.get("files") or {}
    added = sorted(set(cur_files) - set(base_files))
    deleted = sorted(set(base_files) - set(cur_files))
    modified = sorted(
        p for p in (set(base_files) & set(cur_files))
        if list(base_files[p]) != list(cur_files[p]))

    all_items = (
        [{"status": "added", "path": p, "size": int(cur_files[p][0])} for p in added]
        + [{"status": "modified", "path": p, "size": int(cur_files[p][0])} for p in modified]
        + [{"status": "deleted", "path": p, "size": int(base_files[p][0])} for p in deleted]
    )
    total = len(all_items)
    return {
        "added": len(added),
        "modified": len(modified),
        "deleted": len(deleted),
        "items": all_items[:MAX_STORED_ITEMS],
        "items_truncated": total > MAX_STORED_ITEMS,
        "scan_truncated": bool(base.get("truncated") or current.get("truncated")),
    }


def refresh(task_dir: Path, fs: FsGrant) -> dict:
    """按基线算当前累计变动,返回可落盘、可进报告的结构。"""
    base = _load_baseline(task_dir)
    if base is None:
        return {"error": "找不到任务基线,没能核对文件变动"}
    current = _capture(fs)
    data = _diff(base, current)
    data["scopes"] = list(fs.write)
    return data


def format_report(artifacts: dict, scopes: tuple) -> str:
    """把变动清单格式化成给主 agent 的一段话;没授权写范围时返回空串。"""
    if not scopes:
        return ""
    scope_text = "、".join("整个工作区" if s == FS_ANY else s for s in scopes)
    lines = ["", "", f"--- 文件变动核对(授权写范围:{scope_text}) ---"]
    if artifacts.get("error"):
        lines.append(f"! 文件核对没做成:{artifacts['error']}")
        return "\n".join(lines)
    if not artifacts:
        return ""
    items = artifacts.get("items") or []
    total = (artifacts.get("added", 0) + artifacts.get("modified", 0)
             + artifacts.get("deleted", 0))
    if total == 0:
        lines.append("授权写范围内没有文件变动 —— 如果它报告里声称写出了文件,"
                     "说明并没有真的落到授权范围里。")
    else:
        lines.append(f"本任务开始以来相对基线:新增 {artifacts.get('added', 0)} / "
                     f"修改 {artifacts.get('modified', 0)} / "
                     f"删除 {artifacts.get('deleted', 0)}。")
        labels = (("added", "新增", "+"), ("modified", "修改", "~"),
                  ("deleted", "删除", "-"))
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
                size = it.get("size")
                if status == "deleted":
                    lines.append(f"  {mark} {path}")
                else:
                    lines.append(f"  {mark} {path}({int(size or 0):,} 字节)")
                shown += 1
            if shown >= MAX_REPORT_ITEMS:
                break
        hidden = total - shown
        if hidden > 0:
            lines.append(f"...另有 {hidden} 项未列出。")
    if artifacts.get("scan_truncated"):
        lines.append(f"! 范围内文件超过 {MAX_FILES} 个,只扫描了前 {MAX_FILES} 个,清单可能不全。")
    lines.append("以上只按文件名/大小/修改时间比对,不代表内容正确;验收仍请抽查关键文件。")
    return "\n".join(lines)
