"""AC1：模拟 lead.created 事件后 1 分钟内生成 lead_assess 任务（集成测试，FakeLLM）。

用例名：tests/test_ac1_event_trigger.py::test_lead_created_event_creates_task_within_one_minute
"""

from __future__ import annotations

import time


def test_lead_created_event_creates_task_within_one_minute(ctx):
    lead_id = ctx.lead("alpha")
    started = time.perf_counter()
    response = ctx.post_event("alpha", event_id="evt-ac1-0001")
    elapsed = time.perf_counter() - started

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "task_created"
    assert body["task_id"]
    assert elapsed < 60, f"事件到建任务耗时 {elapsed:.3f}s，超过 1 分钟"

    tasks = ctx.tasks(lead_id)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.trigger == "event_lead_created"
    assert task.status == "succeeded"
    assert task.scorecard_version == "SAI-LEAD-V1"
    # 进 L1 复核队列，复核人为线索负责人（alpha 已分配 owner）
    assert task.review_queue == "sai_review_l1"
    assert task.review_status == "pending"
    assert str(task.assigned_reviewer_id) == "33333333-3333-4333-8333-333333333333"
    assert task.reviewer_role == "线索负责人"

    outputs = ctx.outputs(lead_id)
    assert len(outputs) == 1
    output = outputs[0]
    assert output.source == "ai"
    assert output.llm_model == "fake-llm/v1"
    assert len(output.dimensions) == 5
    assert all(dim["evidence"] for dim in output.dimensions)
    assert output.is_current is True


def test_fake_llm_is_used_for_scores(ctx):
    ctx.post_event("alpha", event_id="evt-ac1-0002")
    # 智能制造 / 决策人 / 高紧迫 / 680 万分预算 / 长需求描述 -> 程序算分 100 分 A 档
    output = ctx.current_output(ctx.lead("alpha"))
    assert output.grade == "A"
    assert output.score == 100
    assert ctx.llm.calls, "FakeLLM 必须被调用过"


def test_duplicate_event_is_deduplicated(ctx):
    lead_id = ctx.lead("alpha")
    first = ctx.post_event("alpha", event_id="evt-ac1-dupe")
    second = ctx.post_event("alpha", event_id="evt-ac1-dupe")

    assert first.status_code == 202 and second.status_code == 202
    assert second.json()["deduped"] is True
    assert second.json()["task_id"] == first.json()["task_id"]
    assert len(ctx.tasks(lead_id)) == 1, "同一 event_id 重复投递不能产生第二个任务"
    assert len(ctx.outputs(lead_id)) == 1

    # 配额只被真正入队的那次消耗
    state = ctx.client.get(f"/api/sai/leads/{lead_id}/assessment").json()["auto_limit"]
    assert state["used"] == 1


def test_enrichment_accepted_event_runs_again(ctx):
    lead_id = ctx.lead("alpha")
    created = ctx.post_event("alpha", event_id="evt-ac1-created")
    enriched = ctx.post_event("alpha", event_type="lead.enriched.accepted", event_id="evt-ac1-enrich")

    assert created.status_code == 202 and enriched.status_code == 202
    assert enriched.json()["task"]["trigger"] == "event_enrichment_accepted"
    tasks = ctx.tasks(lead_id)
    assert [t.trigger for t in tasks] == ["event_lead_created", "event_enrichment_accepted"]
    # 补全采纳后再跑一次 -> 第二个输出版本，仍只有一版 current
    outputs = ctx.outputs(lead_id)
    assert [o.version for o in outputs] == [1, 2]
    assert [o.is_current for o in outputs] == [False, True]


def test_unknown_event_type_is_rejected(ctx):
    response = ctx.client.post(
        "/api/sai/events/crm",
        json={
            "event_id": "evt-ac1-bad",
            "event_type": "lead.deleted",
            "org_id": "11111111-1111-4111-8111-111111111111",
            "lead_id": str(ctx.lead("alpha")),
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_failed"
    assert ctx.tasks() == []
