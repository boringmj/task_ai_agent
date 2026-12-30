"""子 agent 交接时的文件变动核对:授权写范围内的新增/修改/删除直接附在报告里。"""
from __future__ import annotations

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
