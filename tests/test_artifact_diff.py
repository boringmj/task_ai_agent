"""子 agent 交接时的文件变动核对:授权写范围内的新增/修改/删除直接附在报告里。"""
from __future__ import annotations

import hashlib

import helpers
from agent import core, tasks


def _touch(rel: str, text: str) -> None:
    p = helpers.WS / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_handoff_report_lists_added_modified_deleted_files(model):
    _touch("reports/old.md", "旧内容")
    _touch("reports/gone.md", "会被删掉")
    model.set(
        ("写一份新的。", [model.call(
            "write_file", path="reports/new.md", content="新内容")], ""),
        ("改一下旧的。", [model.call(
            "write_file", path="reports/old.md", content="改过的内容",
            overwrite=True)], ""),
        ("把旧文件挪个名字。", [model.call(
            "move_file", source="reports/gone.md",
            destination="reports/moved.md")], ""),
        ("写完了。", [], ""),
    )
    tid = tasks.dispatch(
        "整理报告", fs=helpers.grant(write=["reports/"], delete=True),
        wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed", "truncated"))
    assert t.status == "done", f"实际 {t.status}, error={t.error!r}"

    msg = tasks.report(t)["message"]
    assert "文件变动核对" in msg and "reports/" in msg
    assert "+ reports/new.md" in msg
    assert "~ reports/old.md" in msg
    assert "- reports/gone.md" in msg
    assert "+ reports/moved.md" in msg
    assert t.artifacts["added"] == 2
    assert t.artifacts["modified"] == 1
    assert t.artifacts["deleted"] == 1


def test_handoff_report_says_when_nothing_was_written(model):
    model.reply("我写好了 reports/out.md。")       # 声称写了,其实没有
    tid = tasks.dispatch("写报告", fs=helpers.grant(write=["reports/"]),
                         wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"

    msg = tasks.report(t)["message"]
    assert "没有文件变动" in msg, "报告声称的产出没落盘时,主 agent 要能直接看出来"


def test_no_write_scope_means_no_artifact_section(model):
    model.reply("只读活,看完了。")
    tid = tasks.dispatch("读一下", fs=helpers.grant(), wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    assert "文件变动核对" not in tasks.report(t)["message"]


def test_scratch_files_are_not_reported_as_deliverables(model):
    scratch = core.scratch_scope(tasks._sid(), "t1")
    model.set(
        ("先写草稿。", [model.call(
            "write_file", path=scratch + "raw.json", content="{}")], ""),
        ("干完了。", [], ""),
    )
    tid = tasks.dispatch("干活", fs=helpers.grant(write=[]), wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    assert t.fs.scratch == (scratch,)
    # 临时区不是交付范围:没有 write 就不该出现核对段
    assert "文件变动核对" not in tasks.report(t)["message"]


def test_baseline_is_kept_across_resume_and_diff_is_cumulative(model):
    model.set(
        ("先写第一份。", [model.call(
            "write_file", path="reports/a.md", content="A")], ""),
        ("第一轮写完。", [], ""),
    )
    tid = tasks.dispatch("写两轮", fs=helpers.grant(write=["reports/"]),
                         wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    assert "+ reports/a.md" in tasks.report(t)["message"]

    model.set(
        ("再写第二份。", [model.call(
            "write_file", path="reports/b.md", content="B")], ""),
        ("第二轮写完。", [], ""),
    )
    tasks.tell(tid, "再写一份")
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    msg = tasks.report(t)["message"]
    assert "+ reports/a.md" in msg and "+ reports/b.md" in msg, \
        "续跑沿用同一基线,交接看到的是本任务累计改动"


def test_file_scope_reports_placeholder_baseline_sha256_and_lines(model):
    _touch("reports/subagent-test.md", "")       # 授权时预建的空占位
    content = "第一行\n第二行\n"
    model.set(
        ("写内容。", [model.call(
            "write_file", path="reports/subagent-test.md", content=content,
            overwrite=True)], ""),
        ("完。", [], ""),
    )
    tid = tasks.dispatch(
        "写单文件", fs=helpers.grant(write=["reports/subagent-test.md"]),
        wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"

    arts = t.artifacts
    assert arts["modified"] == 1
    item = arts["items"][0]
    assert item["baseline_size"] == 0
    assert item["lines"] == 2
    assert item["sha256"] == hashlib.sha256(content.encode("utf-8")).hexdigest()

    msg = tasks.report(t)["message"]
    assert "修改文件" in msg
    assert "基线:" in msg
    assert "原为空占位" in msg
    assert "2 行" in msg
    assert hashlib.sha256(content.encode("utf-8")).hexdigest() in msg


def test_same_size_content_change_is_detected_by_sha256(model):
    _touch("reports/same.md", "AAAA")
    model.set(
        ("改内容。", [model.call(
            "write_file", path="reports/same.md", content="BBBB",
            overwrite=True)], ""),
        ("完。", [], ""),
    )
    tid = tasks.dispatch("改", fs=helpers.grant(write=["reports/same.md"]),
                         wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    assert t.artifacts["modified"] == 1
    assert "BBBB" not in tasks.report(t)["message"]
    assert "sha256:" in tasks.report(t)["message"]


def test_new_directories_are_reported(model):
    _touch("reports/keep.md", "x")
    model.set(
        ("建子目录。", [model.call(
            "write_file", path="reports/sub/a.md", content="a")], ""),
        ("完。", [], ""),
    )
    tid = tasks.dispatch("写", fs=helpers.grant(write=["reports/"]),
                         wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    msg = tasks.report(t)["message"]
    assert "新增目录" in msg
    assert "+ reports/sub/ (目录)" in msg


def test_file_scope_reports_newly_created_parent_dirs(model):
    model.set(
        ("写嵌套文件。", [model.call(
            "write_file", path="notes/deep/plan.md", content="p")], ""),
        ("完。", [], ""),
    )
    tid = tasks.dispatch(
        "写", fs=helpers.grant(write=["notes/deep/plan.md"]),
        wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    msg = tasks.report(t)["message"]
    assert "notes/deep/ (目录)" in msg


def test_old_baseline_without_dirs_does_not_fake_directory_changes(tmp_path):
    from agent import artifacts
    base = {"files": {"reports/a.md": [1, 1]}}
    cur = {"files": {"reports/a.md": [1, 1, None, None]},
           "dirs": ["reports", "reports/sub"], "truncated": False}
    d = artifacts._diff(base, cur)
    assert d["dirs_added"] == 0 and d["dirs_deleted"] == 0


def test_artifact_summary_survives_saving_and_loading(model):
    model.set(
        ("写。", [model.call("write_file", path="reports/x.md", content="x")], ""),
        ("完。", [], ""),
    )
    tid = tasks.dispatch("写", fs=helpers.grant(write=["reports/"]),
                         wait=False)["task_id"]
    t = helpers.wait_status(tid, ("done", "failed"))
    assert t.status == "done"
    loaded = tasks._load(tid)
    assert loaded is not None
    assert loaded.artifacts.get("added") == 1
    assert "reports/x.md" in tasks.report(loaded)["message"]
