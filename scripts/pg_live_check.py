"""PostgreSQL 16 实机校验（证据见 evidence/pg-live.txt）。

1) 用 alembic 在真库上建表，核对 8 张表（含 alembic_version）；
2) 并发投递 12 个 lead.created 事件（2 线程），阈值 6：行锁保证只入队 6 个、
   其余 6 个只落 limit_reached 日志，配额计数恰好等于阈值；
3) 在真库上跑一遍「事件 -> 任务 -> 人工改等级 -> 重算 -> 回写 CRM 桩」全链路；
4) 校验事件幂等（同 event_id 二次投递只算一次）与 writeback 唯一键。

用法：
    set DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5522/sai2558
    python scripts/pg_live_check.py
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.crm_stub import CrmStub  # noqa: E402
from app.db import build_session_factory, create_engine_from_url  # noqa: E402
from app.iam_stub import IamStub  # noqa: E402
from app.llm import FakeLLM  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import (  # noqa: E402
    AssessOutput,
    AssessQuota,
    AssessTask,
    CrmEvent,
    Lead,
    OpsLog,
    WritebackLog,
)
from app.seed import ORG_ID, SITE_ID  # noqa: E402

URL = os.environ.get("DATABASE_URL")
if not URL:
    print("请先设置 DATABASE_URL，例如 postgresql+psycopg://postgres@127.0.0.1:5522/sai2558")
    raise SystemExit(2)

DAILY_LIMIT = 6
LEAD_COUNT = 12
OTHER_ORG = uuid.UUID("44444444-4444-4444-8444-444444444444")
FIXED_NOW = dt.datetime(2026, 12, 4, 6, 30, tzinfo=dt.timezone.utc)
EXPECTED_TABLES = {
    "leads",
    "crm_events",
    "assess_tasks",
    "assess_outputs",
    "writeback_logs",
    "ops_logs",
    "assess_quota",
    "alembic_version",
}
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}{(' — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def main() -> int:
    print(f"PostgreSQL live check\n  url = {URL}")
    print(f"  daily limit = {DAILY_LIMIT}, events = {LEAD_COUNT}, threads = 2")

    # ---------------------------------------------------------------- 1. 迁移
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    engine = create_engine_from_url(URL)
    tables = set(inspect(engine).get_table_names())
    missing = EXPECTED_TABLES - tables
    check("alembic upgrade head 建出全部表", not missing,
          f"tables={len(tables)} missing={sorted(missing) or 'none'}")

    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE leads, crm_events, assess_tasks, assess_outputs, "
                "writeback_logs, ops_logs, assess_quota RESTART IDENTITY CASCADE"
            )
        )

    factory = build_session_factory(engine)
    settings = Settings(database_url=URL, daily_auto_limit=DAILY_LIMIT)
    crm = CrmStub()
    llm = FakeLLM()
    app = create_app(
        settings=settings,
        engine=engine,
        session_factory=factory,
        llm=llm,
        crm=crm,
        iam=IamStub(settings.duty_manager_id, settings.duty_manager_role),
        clock=lambda: FIXED_NOW,
    )
    headers = {"X-Org-Id": str(ORG_ID), "X-Site-Id": str(SITE_ID), "X-Actor": "pg.check"}

    def client() -> TestClient:
        c = TestClient(app)
        c.headers.update(headers)
        return c

    # ---------------------------------------------------------------- 线索
    lead_ids: list[uuid.UUID] = []
    with factory() as session:
        for idx in range(LEAD_COUNT):
            lead = Lead(
                id=uuid.uuid4(),
                org_id=ORG_ID,
                site_id=SITE_ID,
                external_ref=f"pg-{idx}",
                company_name=f"示例并发企业{idx:02d}（虚构）",
                industry="智能制造" if idx % 2 == 0 else "商务服务",
                region="华东",
                scale_band="200-500人",
                contact_role="决策人" if idx % 3 == 0 else "市场负责人",
                source_channel="老会员推荐",
                demand_note="虚构线索：计划办产业链对接会，需要场地、嘉宾与传播打包服务。" if idx % 2 == 0 else "",
                urgency="高" if idx % 2 == 0 else "中",
                budget_cents=6_800_000 if idx % 2 == 0 else 1_200_000,
                owner_id=None,
            )
            session.add(lead)
            session.flush()
            lead_ids.append(lead.id)
        # 另一个 org 的线索：验证幂等与配额按 org 隔离
        other_lead = Lead(
            id=uuid.uuid4(),
            org_id=OTHER_ORG,
            site_id=SITE_ID,
            external_ref="pg-other-org",
            company_name="示例其他租户企业（虚构）",
            industry="新能源",
            region="华北",
            scale_band="500人以上",
            contact_role="决策人",
            source_channel="伙伴推荐",
            demand_note="虚构线索：希望把年度会员与产业对接打包采购，预算已立项。",
            urgency="高",
            budget_cents=8_000_000,
            owner_id=None,
        )
        session.add(other_lead)
        session.flush()
        other_lead_id = other_lead.id
        session.commit()

    # ---------------------------------------------------------------- 2. 幂等
    def post_event(payload: dict, org: uuid.UUID) -> dict:
        c = TestClient(app)
        c.headers.update({"X-Org-Id": str(org), "X-Site-Id": str(SITE_ID), "X-Actor": "pg.check"})
        return c.post("/api/sai/events/crm", json=payload).json()

    dedupe_payload = {
        "event_id": "pg-evt-idem",
        "event_type": "lead.created",
        "org_id": str(OTHER_ORG),
        "site_id": str(SITE_ID),
        "lead_id": str(other_lead_id),
    }
    first = post_event(dedupe_payload, OTHER_ORG)
    second = post_event(dedupe_payload, OTHER_ORG)
    check("重复 event_id 被幂等去重",
          first["status"] == "task_created" and second["deduped"] is True
          and second["task_id"] == first["task_id"],
          f"first={first['status']} second=deduped")

    # ---------------------------------------------------------------- 3. 并发配额
    payloads = [
        {
            "event_id": f"pg-evt-{i:03d}",
            "event_type": "lead.created",
            "org_id": str(ORG_ID),
            "site_id": str(SITE_ID),
            "lead_id": str(lead_ids[i]),
        }
        for i in range(LEAD_COUNT)
    ]

    def fire(payload: dict) -> str:
        return post_event(payload, ORG_ID)["status"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(fire, payloads))
    accepted = statuses.count("task_created")
    rejected = statuses.count("limit_reached")
    check("并发事件只放行阈值内的任务", accepted == DAILY_LIMIT and rejected == LEAD_COUNT - DAILY_LIMIT,
          f"accepted={accepted} limit_reached={rejected}")

    with factory() as session:
        task_count = session.execute(
            select(func.count()).select_from(AssessTask).where(AssessTask.org_id == ORG_ID)
        ).scalar_one()
        event_count = session.execute(
            select(func.count()).select_from(CrmEvent).where(CrmEvent.org_id == ORG_ID)
        ).scalar_one()
        limit_logs = session.execute(
            select(func.count()).select_from(OpsLog).where(OpsLog.event_code == "limit_reached")
        ).scalar_one()
        quota = session.execute(
            select(AssessQuota).where(
                AssessQuota.org_id == ORG_ID, AssessQuota.quota_date == FIXED_NOW.date()
            )
        ).scalar_one()
    check("任务数等于阈值（无超发）", task_count == DAILY_LIMIT, f"tasks={task_count}")
    check("事件全部落收件箱（含被拦的）", event_count == LEAD_COUNT, f"events={event_count}")
    check("limit_reached 日志条数正确", limit_logs == LEAD_COUNT - DAILY_LIMIT, f"logs={limit_logs}")
    check("配额计数只按入队递增", quota.auto_triggered == DAILY_LIMIT,
          f"auto_triggered={quota.auto_triggered}")

    # ---------------------------------------------------------------- 4. 确认链路
    target = lead_ids[0]
    assess = client().post(f"/api/sai/leads/{target}/assess")
    check("手动触发成功", assess.status_code == 201,
          f"status={assess.status_code} score={assess.json().get('output', {}).get('score')}")
    task_id = assess.json()["task"]["id"]
    confirm = client().post(
        f"/api/sai/leads/{target}/assessment/{task_id}/confirm",
        json={"edits": [{"dimension": "timing", "level": "D", "reason": "客户明确推迟到明年一季度"}]},
    )
    body = confirm.json()
    check("人工改等级生成 human_edit 新版本",
          confirm.status_code == 200 and body["output"]["source"] == "human_edit",
          f"version={body['output']['version']} score={body['output']['score']} grade={body['output']['grade']}")
    check("回写字段只有 ai_grade/ai_score",
          set(body["writeback"]["fields"]) == {"ai_grade", "ai_score"},
          f"fields={body['writeback']['fields']}")

    with factory() as session:
        versions = session.execute(
            select(func.count()).select_from(AssessOutput).where(AssessOutput.lead_id == target)
        ).scalar_one()
        led = session.get(Lead, target)
        led_grade, led_score = led.ai_grade, led.ai_score
        wb = session.execute(
            select(func.count()).select_from(WritebackLog).where(WritebackLog.lead_id == target)
        ).scalar_one()
    check("版本历史保留 AI 版与人工版", versions >= 2, f"versions={versions}")
    check("线索镜像已写回 ai_grade/ai_score", led_grade is not None and led_score is not None,
          f"ai_grade={led_grade} ai_score={led_score}")
    check("回写日志落库", wb >= 1, f"rows={wb}")

    # 唯一键：用一条重复 request_id 直接写库，必须被数据库拒绝
    unique_violation = None
    with factory() as session:
        try:
            session.add(
                WritebackLog(
                    id=uuid.uuid4(),
                    org_id=ORG_ID,
                    site_id=SITE_ID,
                    lead_id=target,
                    task_id=uuid.UUID(task_id),
                    output_id=uuid.UUID(body["output"]["id"]),
                    request_id=f"wb:{task_id}:{body['output']['id']}",
                    fields={"ai_grade": "X"},
                    status="ok",
                )
            )
            session.flush()
            session.rollback()
        except Exception as exc:  # noqa: BLE001 - 就是要在真库上验证唯一键
            unique_violation = type(exc).__name__
            session.rollback()
    check("writeback_logs.request_id 唯一键生效", unique_violation is not None,
          f"violation={unique_violation}")

    # ---------------------------------------------------------------- 结果
    print()
    if failures:
        print(f"FAILED {len(failures)} 项：{failures}")
        return 1
    print("全部通过：PostgreSQL 16 实机建表、并发配额、幂等与确认回写均符合预期")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
