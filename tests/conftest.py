"""测试夹具：每个用例独立 SQLite 文件库、独立 app、独立会话工厂。

不依赖 Docker / 云账号：同一套 ORM 元数据在 SQLite 上跑功能测试，
`scripts/pg_live_check.py` 再把同一套代码放到真 PostgreSQL 16 上跑
（含 alembic 建表 + 配额行锁并发），证据见 evidence/pg-live.txt。
"""

from __future__ import annotations

import datetime as dt
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.crm_stub import CrmEventPublisher, CrmStub  # noqa: E402
from app.db import Base, build_session_factory, create_engine_from_url  # noqa: E402
from app.iam_stub import IamStub  # noqa: E402
from app.llm import FakeLLM  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AssessOutput, AssessTask, Lead, OpsLog, WritebackLog  # noqa: E402
from app.seed import ORG_ID, OWNER_ID, SITE_ID, seed  # noqa: E402


@dataclass
class Ctx:
    client: TestClient
    session_factory: object
    settings: Settings
    llm: FakeLLM
    crm: CrmStub
    leads: dict[str, uuid.UUID]
    clock_value: dt.datetime = field(
        default_factory=lambda: dt.datetime(2026, 12, 4, 6, 30, tzinfo=dt.timezone.utc)
    )

    # ---- 基础工具 -----------------------------------------------------
    def lead(self, key: str = "alpha") -> uuid.UUID:
        return self.leads[key]

    @contextmanager
    def db(self):
        session = self.session_factory()
        try:
            yield session
        finally:
            session.close()

    def get_lead(self, key: str = "alpha") -> Lead:
        with self.db() as session:
            return session.get(Lead, self.lead(key))

    def tasks(self, lead_id: uuid.UUID | None = None) -> list[AssessTask]:
        with self.db() as session:
            stmt = select(AssessTask).order_by(AssessTask.created_at, AssessTask.id)
            if lead_id is not None:
                stmt = stmt.where(AssessTask.lead_id == lead_id)
            return list(session.execute(stmt).scalars().all())

    def outputs(self, lead_id: uuid.UUID | None = None) -> list[AssessOutput]:
        with self.db() as session:
            stmt = select(AssessOutput).order_by(AssessOutput.version)
            if lead_id is not None:
                stmt = stmt.where(AssessOutput.lead_id == lead_id)
            return list(session.execute(stmt).scalars().all())

    def current_output(self, lead_id: uuid.UUID) -> AssessOutput | None:
        rows = [o for o in self.outputs(lead_id) if o.is_current]
        return rows[-1] if rows else None

    def ops(self, code: str | None = None) -> list[OpsLog]:
        with self.db() as session:
            stmt = select(OpsLog).order_by(OpsLog.created_at, OpsLog.id)
            if code is not None:
                stmt = stmt.where(OpsLog.event_code == code)
            return list(session.execute(stmt).scalars().all())

    def writebacks(self) -> list[WritebackLog]:
        with self.db() as session:
            return list(session.execute(select(WritebackLog)).scalars().all())

    # ---- 事件桩 -------------------------------------------------------
    def event_payload(
        self,
        key: str = "alpha",
        event_type: str = "lead.created",
        event_id: str | None = None,
    ) -> dict:
        publisher = CrmEventPublisher(org_id=ORG_ID, site_id=SITE_ID)
        lead = self.get_lead(key)
        if event_type == "lead.enriched.accepted":
            return publisher.enrichment_accepted(lead, event_id=event_id)
        return publisher.lead_created(lead, event_id=event_id)

    def post_event(
        self,
        key: str = "alpha",
        event_type: str = "lead.created",
        event_id: str | None = None,
    ):
        return self.client.post(
            "/api/sai/events/crm", json=self.event_payload(key, event_type, event_id)
        )


def _build(tmp_path: Path, *, daily_limit: int = 300, llm: FakeLLM | None = None,
           crm: CrmStub | None = None, clock=None) -> Ctx:
    db_url = f"sqlite+pysqlite:///{tmp_path / 'sai-test.db'}"
    engine = create_engine_from_url(db_url)
    Base.metadata.create_all(engine)
    factory = build_session_factory(engine)

    clock_value = dt.datetime(2026, 12, 4, 6, 30, tzinfo=dt.timezone.utc)
    settings = Settings(
        database_url=db_url,
        daily_auto_limit=daily_limit,
        duty_manager_id=uuid.UUID("9f0d1c2a-0000-4000-8000-0000000000a1"),
        duty_manager_role="招商主管",
        writeback_max_attempts=3,
    )
    llm = llm if llm is not None else FakeLLM()
    crm = crm if crm is not None else CrmStub()
    app = create_app(
        settings=settings,
        engine=engine,
        session_factory=factory,
        llm=llm,
        crm=crm,
        iam=IamStub(settings.duty_manager_id, settings.duty_manager_role),
        clock=clock or (lambda: clock_value),
    )
    with factory() as session:
        leads = seed(session, settings, org_id=ORG_ID, site_id=SITE_ID)
    client = TestClient(app)
    client.headers.update(
        {"X-Org-Id": str(ORG_ID), "X-Actor": "qa.reviewer", "X-Site-Id": str(SITE_ID)}
    )
    return Ctx(
        client=client,
        session_factory=factory,
        settings=settings,
        llm=llm,
        crm=crm,
        leads=leads,
        clock_value=clock_value,
    )


@pytest.fixture()
def make_ctx(tmp_path):
    def _make(**kwargs) -> Ctx:
        return _build(tmp_path, **kwargs)

    return _make


@pytest.fixture()
def ctx(make_ctx) -> Ctx:
    return make_ctx()


@pytest.fixture()
def assigned_owner_id() -> uuid.UUID:
    return OWNER_ID
