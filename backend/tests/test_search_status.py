import pytest

from app.domain.search_status import resumable_search, search_reply_error


@pytest.mark.parametrize(
    "text",
    [
        "新搜索已建立，任务号 run_fabricated，目标150个。",
        "继续找已经触发了，任务号还是 run_old，没有新建任务。",
        "刚才已经触发继续了，任务现在排队中。",
    ],
)
def test_claims_need_an_actual_successful_operation_receipt(text):
    assert search_reply_error(text, {"id": "run_old"}, [])


def test_unknown_task_number_is_not_evidence_even_after_a_real_operation():
    assert search_reply_error(
        "任务号 run_fake", None, [{"tool": "search_jobs", "ok": True, "task": {"id": "run_real"}}]
    )


def test_failed_tool_cannot_justify_an_execution_claim():
    assert search_reply_error("已启动搜索", None, [{"tool": "search_jobs", "ok": False}])


def test_read_only_status_cannot_justify_a_resume_claim():
    assert search_reply_error(
        "已触发继续", None, [{"tool": "get_task_status", "tasks": [{"id": "run_old"}]}]
    )


def test_paused_task_cannot_be_described_as_queued_from_old_history():
    assert search_reply_error(
        "目前任务还在排队，已找到0个。", {"id": "run_old", "status": "required_action"}, []
    )


def test_truthful_tool_result_and_error_corrections_remain_allowed():
    assert not search_reply_error(
        "已建立搜索，任务号 run_real",
        None,
        [{"tool": "search_jobs", "ok": True, "task": {"id": "run_real"}}],
    )
    assert not search_reply_error("此前的任务号 run_fake 不存在，尚未创建搜索。", None, [])
    assert not search_reply_error("当前任务 run_old 仍处于暂停状态。", {"id": "run_old"}, [])


def test_continue_does_not_fall_back_to_an_old_unrelated_paused_search():
    old = {"id": "old", "createdAt": "2026-11-27", "status": "required_action"}
    latest = {"id": "new", "createdAt": "2026-11-28", "status": "completed"}
    assert resumable_search([old, latest]) is None
    latest["status"] = "required_action"
    assert resumable_search([latest, old]) == latest
