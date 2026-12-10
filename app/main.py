"""智能工单系统后端入口。

启动：
    uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
文档：http://127.0.0.1:8000/docs
"""
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI

from app.api.router import api_router
from app.config import settings
from app.db import ping

log = logging.getLogger("gongdan")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not ping():
        raise RuntimeError("数据库连接失败，检查 .env 中的 DATABASE_URL")
    log.info("数据库连通")
    if settings.checkpointer_auto_setup:
        try:
            from app.graph.checkpointer import setup_checkpointer

            setup_checkpointer()
            log.info("PostgresSaver.setup() 完成（幂等）")
        except Exception as e:
            # 骨架阶段：checkpointer 依赖未装不阻断 B1 接口
            log.warning("跳过 checkpointer 初始化：%s", e)
    yield


app = FastAPI(
    title="制造业智能工单系统 API",
    version="0.2.0-B2",
    description="B1 基础闭环 + B2 知识库：认证 / 工单 / 审计 / 文档入库治理 / 向量检索拒答",
    lifespan=lifespan,
)

app.include_router(api_router)


@app.get("/health", tags=["运维"])
def health():
    return {"status": "ok", "db": ping()}
