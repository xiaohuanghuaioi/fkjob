from app.domain.contact_status import contact_reply_error


def snapshot(completed=104, uncertain=0, failed=1):
    return {
        "asOf": "2026-11-24T23:01:00+08:00",
        "records": [
            {
                "tool": "get_application_status",
                "period": "today",
                "scope": "account",
                "asOf": "2026-11-24T23:01:00+08:00",
                "counts": {
                    "greet": {
                        "completed": completed,
                        "uncertain": uncertain,
                        "failed": failed,
                        "queued": 0,
                        "leased": 0,
                        "canceled": 0,
                    },
                    "resume": {
                        "completed": 0,
                        "uncertain": 0,
                        "failed": 0,
                        "queued": 0,
                        "leased": 0,
                        "canceled": 0,
                    },
                },
            },
            {
                "tool": "get_contact_batch",
                "asOf": "2026-11-24T23:01:00+08:00",
                "counts": {"completed": 26, "failed": 1, "uncertain": 0, "total": 27, "skipped": 0},
            },
        ],
        "unavailable": "",
    }


def test_rejects_old_daily_total_and_wrong_batch_relationship():
    current = snapshot()
    error = contact_reply_error("今天成功78个。最近一批成功26个，已经包含在78里。", current, [])
    assert "当天招呼「成功 78」与本轮记录不符" in error
    assert "completed=104" in error


def test_accepts_current_daily_total_and_separately_reported_batch():
    assert not contact_reply_error(
        "今天已确认成功104条。最近一批成功26条，失败1条。", snapshot(), []
    )


def test_checks_uncertain_failure_and_resume_counts_independently():
    current = snapshot(completed=78, uncertain=2, failed=1)
    assert "uncertain=2" in contact_reply_error("待核实0条", current, [])
    assert "failed=1" in contact_reply_error("失败0个", current, [])
    assert not contact_reply_error("简历附件投递成功0条", current, [])


def test_does_not_correct_explicit_historical_counts_or_search_totals():
    current = snapshot()
    assert not contact_reply_error("截至21:26，当时成功78个。", current, [])
    assert not contact_reply_error("搜索找到了30个岗位，成功率较高。", current, [])
    assert not contact_reply_error("产品累计1w+用户，已有5个用例。", current, [])
    assert not contact_reply_error("总共3个建议，构建失败3次。", current, [])


def test_missing_live_snapshot_does_not_allow_definite_count():
    current = {"asOf": "2026-11-24T23:01:00+08:00", "records": [], "unavailable": "账号未识别"}
    assert "不能给出确定的发送数量" in contact_reply_error("今天成功104个", current, [])


def test_recent_batch_count_uses_batch_and_not_daily_total():
    current = snapshot()
    assert not contact_reply_error("最近一批共27个，成功26个，失败1个", current, [])
    error = contact_reply_error("最近一批成功78个", current, [])
    assert "最近批次招呼「成功 78」与本轮记录不符" in error
