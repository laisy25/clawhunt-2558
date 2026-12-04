"""AC4：确认后 CRM 桩收到 ai_grade、ai_score 两个字段的更新。

用例名：tests/test_ac4_writeback.py::test_crm_stub_receives_ai_grade_and_ai_score
"""

from __future__ import annotations


def _assess_and_confirm(ctx, key: str = "alpha", edits=None):
    lead_id = ctx.lead(key)
    assess = ctx.client.post(f"/api/sai/leads/{lead_id}/assess")
    assert assess.status_code == 201, assess.text
    task_id = assess.json()["task"]["id"]
    body = {"edits": edits} if edits else {}
    confirm = ctx.client.post(f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm", json=body)
    assert confirm.status_code == 200, confirm.text
    return task_id, confirm.json()


def test_crm_stub_receives_ai_grade_and_ai_score(ctx):
    task_id, result = _assess_and_confirm(ctx)
    output = result["output"]
    writeback = result["writeback"]

    assert writeback["status"] == "ok"
    assert writeback["attempts"] == 1
    assert set(writeback["fields"]) == {"ai_grade", "ai_score"}
    assert writeback["fields"]["ai_grade"] == output["grade"]
    assert writeback["fields"]["ai_score"] == output["score"]

    # CRM 桩实际收到的就是这两个字段
    assert len(ctx.crm.calls) == 1
    call = ctx.crm.calls[0]
    assert call.lead_id == ctx.lead("alpha")
    assert set(call.fields) == {"ai_grade", "ai_score"}
    assert call.fields == {"ai_grade": "A", "ai_score": 100}
    assert call.request_id == f"wb:{task_id}:{output['id']}"

    # 本地线索镜像同步（CRM ack 后写回）
    lead = ctx.get_lead("alpha")
    assert lead.ai_grade == "A"
    assert lead.ai_score == 100
    assert lead.crm_version == 1

    # 回写日志落库
    logs = ctx.writebacks()
    assert len(logs) == 1
    assert logs[0].status == "ok"
    assert logs[0].fields == {"ai_grade": "A", "ai_score": 100}
    assert logs[0].target == "crm"


def test_writeback_uses_edited_grade_and_score(ctx):
    _, result = _assess_and_confirm(
        ctx,
        "gamma",
        edits=[{"dimension": "budget_signal", "level": "A", "reason": "年框预算已确认"}],
    )
    output = result["output"]
    assert output["source"] == "human_edit"
    # gamma 45 分 + budget_signal 0.20*(100-25) = 60 分 C 档
    assert output["score"] == 60 and output["grade"] == "C"
    assert ctx.crm.last_fields() == {"ai_grade": "C", "ai_score": 60}
    lead = ctx.get_lead("gamma")
    assert (lead.ai_grade, lead.ai_score) == ("C", 60)


def test_crm_unavailable_retries_then_fails_without_partial_write(make_ctx):
    from app.crm_stub import CrmStub

    ctx = make_ctx(crm=CrmStub(fail_times=99))
    lead_id = ctx.lead("beta")
    assess = ctx.client.post(f"/api/sai/leads/{lead_id}/assess")
    task_id = assess.json()["task"]["id"]

    response = ctx.client.post(
        f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "timing", "level": "D", "reason": "客户已明确推迟到明年"}]},
    )
    assert response.status_code == 502
    payload = response.json()["error"]
    assert payload["code"] == "upstream_failed"
    # beta 75 分，timing 由 B 降到 D：75 + 0.10*(25-75) = 70 分 B 档
    assert payload["details"][0]["fields"] == {"ai_grade": "B", "ai_score": 70}

    # 失败即整体回滚：复核状态未确认、线索 ai_grade 仍为空，可原样重试
    lead = ctx.get_lead("beta")
    assert lead.ai_grade is None and lead.ai_score is None
    assert ctx.tasks(lead_id)[0].review_status == "pending"
    assert ctx.writebacks() == []


def test_crm_recovers_on_second_attempt(make_ctx):
    from app.crm_stub import CrmStub

    stub = CrmStub(fail_times=1)
    ctx = make_ctx(crm=stub)
    lead_id = ctx.lead("beta")
    task_id = ctx.client.post(f"/api/sai/leads/{lead_id}/assess").json()["task"]["id"]

    response = ctx.client.post(
        f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "budget_signal", "level": "A", "reason": "预算已批"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["writeback"]["attempts"] == 2
    assert len(stub.calls) == 1
    # 75 + 0.20*(100-75) = 80 分 A 档
    assert stub.last_fields() == {"ai_grade": "A", "ai_score": 80}
