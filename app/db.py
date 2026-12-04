"""数据库装配：可注入 SQLite（测试）或 PostgreSQL 16（生产/联调）。"""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

__all__ = ["Base", "create_engine_from_url", "build_session_factory"]


def create_engine_from_url(database_url: str, *, echo: bool = False):
    kwargs: dict = {"echo": echo, "future": True, "pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(database_url, **kwargs)


def build_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)
