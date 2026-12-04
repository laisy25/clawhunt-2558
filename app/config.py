"""运行配置：一律从环境变量读取，不落配置文件、不写死密钥。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from uuid import UUID

DEFAULT_ORG_ID = UUID("11111111-1111-4111-8111-111111111111")
DEFAULT_SITE_ID = UUID("22222222-2222-4222-8222-222222222222")
# 线索未分配时的复核人：招商主管（S2-IAM 角色桩给出的固定用户）
DUTY_MANAGER_ID = UUID("9f0d1c2a-0000-4000-8000-0000000000a1")
DEFAULT_ACTOR = "svc.sai"


@dataclass(frozen=True)
class Settings:
    """服务配置。所有字段都能被同名环境变量覆盖（见 from_env）。"""

    database_url: str = "sqlite+pysqlite:///:memory:"
    default_org_id: UUID = DEFAULT_ORG_ID
    default_site_id: UUID = DEFAULT_SITE_ID
    default_actor: str = DEFAULT_ACTOR
    # 每个 org 每日自动触发上限（手动触发不计入）
    daily_auto_limit: int = 300
    scorecard_version: str = "SAI-LEAD-V1"
    duty_manager_id: UUID = DUTY_MANAGER_ID
    duty_manager_role: str = "招商主管"
    review_queue: str = "sai_review_l1"
    llm_mode: str = "fake"
    llm_timeout_seconds: float = 8.0
    writeback_max_attempts: int = 3

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        env = os.environ
        values = {
            "database_url": env.get("DATABASE_URL", cls.database_url),
            "default_org_id": _as_uuid(env.get("SAI_DEFAULT_ORG_ID"), cls.default_org_id),
            "default_site_id": _as_uuid(env.get("SAI_DEFAULT_SITE_ID"), cls.default_site_id),
            "default_actor": env.get("SAI_DEFAULT_ACTOR", cls.default_actor),
            "daily_auto_limit": _as_int(env.get("SAI_ASSESS_DAILY_LIMIT"), cls.daily_auto_limit),
            "scorecard_version": env.get("SAI_SCORECARD_VERSION", cls.scorecard_version),
            "duty_manager_id": _as_uuid(env.get("SAI_DUTY_MANAGER_ID"), cls.duty_manager_id),
            "duty_manager_role": env.get("SAI_DUTY_MANAGER_ROLE", cls.duty_manager_role),
            "review_queue": env.get("SAI_REVIEW_QUEUE", cls.review_queue),
            "llm_mode": env.get("SAI_LLM_MODE", cls.llm_mode),
            "llm_timeout_seconds": _as_float(
                env.get("SAI_LLM_TIMEOUT_SECONDS"), cls.llm_timeout_seconds
            ),
            "writeback_max_attempts": _as_int(
                env.get("SAI_WRITEBACK_MAX_ATTEMPTS"), cls.writeback_max_attempts
            ),
        }
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)


def _as_uuid(raw: str | None, default: UUID) -> UUID:
    if not raw:
        return default
    return UUID(raw)


def _as_int(raw: str | None, default: int) -> int:
    if raw is None or raw == "":
        return default
    return int(raw)


def _as_float(raw: str | None, default: float) -> float:
    if raw is None or raw == "":
        return default
    return float(raw)
