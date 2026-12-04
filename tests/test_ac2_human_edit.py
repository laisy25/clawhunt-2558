"""AC2：修改维度 level 必须填原因（422）；填了生成 source=human_edit 新版本并重算分数。

用例名：tests/test_ac2_human_edit.py::test_confirm_without_reason_returns_422
        tests/test_ac2_human_edit.py::test_confirm_with_reason_creates_human_edit_version
"""

from __future__ import annotations


def _assess(ctx, key: str = "beta") -> tuple[str, dict]:
    response = ctx.client.post(f"/api/sai/leads/{ctx.lead(key)}/assess")
    assert response.status_code == 201, response.text
    body = response.json()
    return body["task"]["id"], body


def test_confirm_without_reason_returns_422(ctx):
    task_id, body = _assess(ctx)
    lead_id = ctx.lead("beta")
    before = body["output"]["score"]

    response = ctx.client.post(
        f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "company_fit", "level": "A"}]},
    )
    assert response.status_code == 422, response.text
    payload = response.json()["error"]
    assert payload["code"] == "validation_failed"
    details = payload["details"]
    assert details[0]["field"] == "reason"
    assert "修改原因" in details[0]["message"]

    # 拒绝后不产生新版本、不改分数、不改复核状态
    assert len(ctx.outputs(lead_id)) == 1
    assert ctx.current_output(lead_id).score == before
    assert ctx.tasks(lead_id)[0].review_status == "pending"


def test_blank_reason_is_treated_as_missing(ctx):
    task_id, _ = _assess(ctx)
    response = ctx.client.post(
        f"/api/sai/leads/{ctx.lead('beta')}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "timing", "level": "A", "reason": "   "}]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "reason"


def test_reason_longer_than_100_chars_returns_422(ctx):
    task_id, _ = _assess(ctx)
    response = ctx.client.post(
        f"/api/sai/leads/{ctx.lead('beta')}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "timing", "level": "A", "reason": "补" * 101}]},
    )
    assert response.status_code == 422
    detail = response.json()["error"]["details"][0]
    assert detail["field"] == "reason"
    assert detail["length"] == 101


def test_unknown_dimension_returns_422(ctx):
    task_id, _ = _assess(ctx)
    response = ctx.client.post(
        f"/api/sai/leads/{ctx.lead('beta')}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "unknown_dim", "level": "A", "reason": "测试"}]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "dimension"


def test_confirm_with_reason_creates_human_edit_version(ctx):
    lead_id = ctx.lead("beta")
    task_id, body = _assess(ctx)
    ai_output = body["output"]
    assert ai_output["source"] == "ai"
    assert ai_output["version"] == 1
    # beta：供应链 B / 需求描述短 B / 120 万分 B / 市场负责人 B / 中 B -> 75 分 B 档
    assert ai_output["score"] == 75 and ai_output["grade"] == "B"

    response = ctx.client.post(
        f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm",
        json={
            "edits": [
                {
                    "dimension": "company_fit",
                    "level": "A",
                    "reason": "已电话核实该企业今年新增两条产线，采购规模被低估",
                }
            ]
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    output = result["output"]
    assert output["version"] == 2
    assert output["source"] == "human_edit"
    assert output["edited_by"] == "qa.reviewer"
    assert "已电话核实" in output["edit_reason"]
    # 重算：company_fit 权重 0.30 从 75 分升到 100 分 -> 75 + 0.30*25 = 82.5 -> 82 分、A 档
    assert output["score"] == 82
    assert output["grade"] == "A"
    assert output["grade_band"].startswith("A 档")

    company_fit = next(d for d in output["dimensions"] if d["code"] == "company_fit")
    assert company_fit["level"] == "A"
    assert company_fit["edited"] is True
    assert company_fit["edit_reason"].startswith("已电话核实")

    # 版本收敛：只有最新一版是 current，历史版本保留 AI 原判定
    versions = ctx.outputs(lead_id)
    assert [(o.version, o.source, o.is_current) for o in versions] == [
        (1, "ai", False),
        (2, "human_edit", True),
    ]
    # 复核状态与 L1 复核人写入
    task = ctx.tasks(lead_id)[0]
    assert task.review_status == "confirmed"
    assert task.reviewed_by == "qa.reviewer"
    assert task.confirmed_at is not None

    # GET 返回确认后的当前版本
    fetched = ctx.client.get(f"/api/sai/leads/{lead_id}/assessment").json()
    assert fetched["assessment"]["source"] == "human_edit"
    assert fetched["assessment"]["score"] == 82
    assert fetched["review"]["status"] == "confirmed"


def test_multiple_dimension_edits_rescore_together(ctx):
    lead_id = ctx.lead("gamma")
    task_id, body = _assess(ctx, "gamma")
    # gamma：文旅 C / 空需求 C / 无预算 D / 行政专员 C / 低 C -> 45 分 D 档
    assert body["output"]["score"] == 45 and body["output"]["grade"] == "D"

    response = ctx.client.post(
        f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm",
        json={
            "edits": [
                {"dimension": "budget_signal", "level": "B", "reason": "预算尚未立项，年框 30 万"},
                {"dimension": "demand_clarity", "level": "A", "reason": "补全后需求已明确到场地场次"},
            ]
        },
    )
    assert response.status_code == 200, response.text
    output = response.json()["output"]
    # 45 + 0.20*(75-25) + 0.25*(100-50) = 45 + 10 + 12.5 -> 67.5 -> 68 分 B 档
    assert output["score"] == 68
    assert output["grade"] == "B"
    changed = {d["code"]: d for d in output["dimensions"] if d["edited"]}
    assert set(changed) == {"budget_signal", "demand_clarity"}


def test_confirm_is_idempotent_for_writeback(ctx):
    lead_id = ctx.lead("beta")
    task_id, _ = _assess(ctx)
    payload = {"edits": [{"dimension": "timing", "level": "A", "reason": "客户本月就要定场地"}]}

    first = ctx.client.post(f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm", json=payload)
    assert first.status_code == 200
    assert first.json()["writeback"]["status"] == "ok"

    # 原样重放：不再生成第三版，也不重复写 CRM
    second = ctx.client.post(f"/api/sai/leads/{lead_id}/assessment/{task_id}/confirm", json=payload)
    assert second.status_code in (200, 422)
    assert len(ctx.outputs(lead_id)) == 2
    assert len(ctx.crm.calls) == 1
    assert len(ctx.writebacks()) == 1
