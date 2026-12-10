"""SQLAlchemy ORM 导出（47 表，由 scripts/gen_models.py 从 V2 DDL 生成）。"""
from app.models.generated import *  # noqa: F401,F403
from app.models.generated import TABLE_MAP

__all__ = ["TABLE_MAP"] + list(TABLE_MAP.values())
