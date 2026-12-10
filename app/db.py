"""SQLAlchemy 2.x 会话工厂。

设计要点：
- 同步会话（psycopg 同步驱动），FastAPI 依赖注入按请求开关。
- 每个请求显式带 tenant_id 过滤（RLS 阶段一未启用，应用层收口）。
- audit_events 表有 RULE 禁 UPDATE/DELETE，审计只能 INSERT。
"""
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
    echo=False,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ping() -> bool:
    with engine.connect() as conn:
        return conn.execute(text("SELECT 1")).scalar_one() == 1
