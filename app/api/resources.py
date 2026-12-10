"""主数据与配置资源接口：资产台账 / 备件库存 / 客户 / SLA / 工作流 / 表单 / 收件箱 / 沟通 / 评测。

需求出处：§3.2（资产与备件 P0）、§4.1、§4.2、§4.4、§5.7。
权限复用现有体系：查看=ticket:view，维护=config:edit，报表=ticket:report，
审计导出=audit:export。避免改动已授权的 31 个权限码。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.db import get_db
from app.deps import CurrentUser, require_permission
from app.models import (
    Asset, Customer, EvalDataset, EvalRun, EvalSample, FormSchema,
    InventoryTransaction, Notification, RoutingRule, SlaEscalation,
    SlaPolicy, SparePart, Ticket, TicketComment, WorkflowDefinition,
)
from app.services.audit import write_audit


def _ctx(request: Request):
    return (
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
    )


def _pick(obj, fields):
    return {f: getattr(obj, f) for f in fields}


# ===========================================================================
# 资产台账（需求 §3.2 / §4.1）
# ===========================================================================
assets_router = APIRouter(prefix="/assets", tags=["资产台账"])

ASSET_FIELDS = (
    "id", "asset_no", "parent_id", "name", "model", "serial_no",
    "status", "location", "org_unit_id", "installed_at", "created_at", "updated_at",
)


class AssetCreate(BaseModel):
    asset_no: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=128)
    parent_id: int | None = None
    model: str | None = Field(default=None, max_length=64)
    serial_no: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=128)
    org_unit_id: int | None = None


class AssetUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    model: str | None = None
    serial_no: str | None = None
    location: str | None = None
    status: str | None = Field(default=None, max_length=32)
    org_unit_id: int | None = None


@assets_router.get("")
def list_assets(
    keyword: str | None = None,
    status: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    q = select(Asset).where(Asset.tenant_id == user.tenant_id)
    if keyword:
        q = q.where(
            (Asset.asset_no.ilike(f"%{keyword}%"))
            | (Asset.name.ilike(f"%{keyword}%"))
            | (Asset.model.ilike(f"%{keyword}%"))
        )
    if status:
        q = q.where(Asset.status == status)
    rows = db.execute(q.order_by(Asset.asset_no).limit(limit)).scalars().all()
    return {"total": len(rows), "items": [_pick(r, ASSET_FIELDS) for r in rows]}


@assets_router.post("", status_code=201)
def create_asset(
    payload: AssetCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    exists = db.execute(
        select(Asset).where(Asset.tenant_id == user.tenant_id, Asset.asset_no == payload.asset_no)
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(409, "资产编号已存在")
    row = Asset(tenant_id=user.tenant_id, **payload.model_dump())
    db.add(row)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="asset.create", actor_id=user.id,
                detail={"asset_no": row.asset_no}, ip=ip, user_agent=ua)
    db.commit()
    return _pick(row, ASSET_FIELDS)


@assets_router.patch("/{asset_id}")
def update_asset(
    asset_id: int,
    payload: AssetUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    row = db.execute(
        select(Asset).where(Asset.id == asset_id, Asset.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "资产不存在")
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(row, k, v)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="asset.update", actor_id=user.id,
                detail={"asset_id": asset_id, "changes": payload.model_dump(exclude_unset=True)},
                ip=ip, user_agent=ua)
    db.commit()
    return _pick(row, ASSET_FIELDS)


@assets_router.get("/{asset_id}/history")
def asset_history(
    asset_id: int,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """故障历史：该资产关联的全部工单（需求 §3.2 资产台账故障历史）。"""
    rows = db.execute(
        select(Ticket).where(Ticket.tenant_id == user.tenant_id, Ticket.asset_id == asset_id)
        .order_by(Ticket.created_at.desc()).limit(200)
    ).scalars().all()
    return {
        "total": len(rows),
        "items": [
            {
                "ticket_no": t.ticket_no, "ticket_type": t.ticket_type,
                "fault_phenomenon": t.fault_phenomenon, "priority": t.priority,
                "status": t.status, "root_cause": t.root_cause,
                "created_at": t.created_at, "closed_at": t.closed_at,
            }
            for t in rows
        ],
    }


# ===========================================================================
# 备件库存与出入库（需求 §3.2 / §4.1 P0）
# ===========================================================================
spare_router = APIRouter(prefix="/spare-parts", tags=["备件库存"])

PART_FIELDS = (
    "id", "part_no", "name", "compatible_models", "stock_qty",
    "safety_stock", "unit_cost", "created_at", "updated_at",
)


class PartCreate(BaseModel):
    part_no: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    compatible_models: list[str] = Field(default_factory=list)
    stock_qty: int = Field(default=0, ge=0)
    safety_stock: int = Field(default=0, ge=0)
    unit_cost: float | None = Field(default=None, ge=0)


class PartUpdate(BaseModel):
    name: str | None = None
    compatible_models: list[str] | None = None
    safety_stock: int | None = Field(default=None, ge=0)
    unit_cost: float | None = Field(default=None, ge=0)


class StockMoveRequest(BaseModel):
    direction: str = Field(pattern="^(in|out|return)$", description="in=入库 out=领用 return=退库")
    qty: int = Field(gt=0)
    ticket_id: int | None = None
    note: str | None = Field(default=None, max_length=200)


@spare_router.get("")
def list_parts(
    keyword: str | None = None,
    low_stock: bool = False,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    q = select(SparePart).where(SparePart.tenant_id == user.tenant_id)
    if keyword:
        q = q.where(
            (SparePart.part_no.ilike(f"%{keyword}%")) | (SparePart.name.ilike(f"%{keyword}%"))
        )
    if low_stock:
        q = q.where(SparePart.stock_qty < SparePart.safety_stock)
    rows = db.execute(q.order_by(SparePart.part_no)).scalars().all()
    items = []
    for r in rows:
        d = _pick(r, PART_FIELDS)
        d["unit_cost"] = float(r.unit_cost) if r.unit_cost is not None else None
        items.append(d)
    return {"total": len(items), "items": items}


@spare_router.post("", status_code=201)
def create_part(
    payload: PartCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    exists = db.execute(
        select(SparePart).where(SparePart.tenant_id == user.tenant_id, SparePart.part_no == payload.part_no)
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(409, "备件编号已存在")
    data = payload.model_dump()
    # 初始库存同时写主表与入库流水，保证账实一致
    initial_qty = data.pop("stock_qty")
    row = SparePart(tenant_id=user.tenant_id, stock_qty=initial_qty, **data)
    db.add(row)
    db.flush()
    if initial_qty:
        db.add(InventoryTransaction(
            tenant_id=user.tenant_id, part_id=row.id, direction="in",
            qty=initial_qty, operator_id=user.id,
        ))
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="spare.create", actor_id=user.id,
                detail={"part_no": row.part_no, "initial_qty": initial_qty}, ip=ip, user_agent=ua)
    db.commit()
    d = _pick(row, PART_FIELDS)
    d["unit_cost"] = float(row.unit_cost) if row.unit_cost is not None else None
    return d


@spare_router.patch("/{part_id}")
def update_part(
    part_id: int,
    payload: PartUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    row = db.execute(
        select(SparePart).where(SparePart.id == part_id, SparePart.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "备件不存在")
    changes = payload.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(row, k, v)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="spare.update", actor_id=user.id,
                detail={"part_id": part_id, "changes": changes}, ip=ip, user_agent=ua)
    db.commit()
    d = _pick(row, PART_FIELDS)
    d["unit_cost"] = float(row.unit_cost) if row.unit_cost is not None else None
    return d


@spare_router.post("/{part_id}/moves")
def move_stock(
    part_id: int,
    payload: StockMoveRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    """领用/入库/退库：库存变动与流水同一事务，out 超领直接拒绝（需求 §4.1 备件出入库）。"""
    row = db.execute(
        select(SparePart).where(SparePart.id == part_id, SparePart.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "备件不存在")
    if payload.direction == "out" and (row.stock_qty or 0) < payload.qty:
        raise HTTPException(400, f"库存不足：当前 {row.stock_qty}，本次领用 {payload.qty}")
    if payload.direction == "return":
        # 退库不得超过该备件累计领用量，防止凭空把库存退高
        total_out = db.execute(
            select(func.coalesce(func.sum(InventoryTransaction.qty), 0)).where(
                InventoryTransaction.tenant_id == user.tenant_id,
                InventoryTransaction.part_id == part_id,
                InventoryTransaction.direction == "out",
            )
        ).scalar() or 0
        total_returned = db.execute(
            select(func.coalesce(func.sum(InventoryTransaction.qty), 0)).where(
                InventoryTransaction.tenant_id == user.tenant_id,
                InventoryTransaction.part_id == part_id,
                InventoryTransaction.direction == "return",
            )
        ).scalar() or 0
        if int(total_returned) + payload.qty > int(total_out):
            raise HTTPException(
                400,
                f"退库数量超过累计领用量：累计领用 {int(total_out)}，已退 {int(total_returned)}，"
                f"本次退 {payload.qty}。若历史流水已不一致，请先盘点校正后再退库",
            )
    delta = payload.qty if payload.direction in ("in", "return") else -payload.qty
    row.stock_qty = (row.stock_qty or 0) + delta
    mv = InventoryTransaction(
        tenant_id=user.tenant_id, part_id=part_id, ticket_id=payload.ticket_id,
        direction=payload.direction, qty=payload.qty, operator_id=user.id,
    )
    db.add(mv)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="inventory.move", actor_id=user.id,
                detail={"part_no": row.part_no, "direction": payload.direction,
                        "qty": payload.qty, "ticket_id": payload.ticket_id, "note": payload.note},
                ip=ip, user_agent=ua)
    db.commit()
    return {"ok": True, "stock_qty": row.stock_qty, "transaction_id": int(mv.id)}


@spare_router.get("/{part_id}/moves")
def list_moves(
    part_id: int,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(InventoryTransaction)
        .where(InventoryTransaction.tenant_id == user.tenant_id, InventoryTransaction.part_id == part_id)
        .order_by(InventoryTransaction.occurred_at.desc()).limit(200)
    ).scalars().all()
    # 流水里显示可读工单号而不是裸 ID
    tids = {int(r.ticket_id) for r in rows if r.ticket_id}
    ticket_nos: dict[int, str] = {}
    if tids:
        ts = db.execute(select(Ticket.id, Ticket.ticket_no).where(Ticket.id.in_(tids))).all()
        ticket_nos = {int(i): n for i, n in ts}
    return {
        "total": len(rows),
        "items": [
            {
                "id": int(r.id), "direction": r.direction, "qty": int(r.qty),
                "ticket_id": int(r.ticket_id) if r.ticket_id else None,
                "ticket_no": ticket_nos.get(int(r.ticket_id)) if r.ticket_id else None,
                "operator_id": int(r.operator_id) if r.operator_id else None,
                "occurred_at": r.occurred_at,
            }
            for r in rows
        ],
    }


# ===========================================================================
# 客户主数据（需求 §4.1）
# ===========================================================================
customers_router = APIRouter(prefix="/customers", tags=["客户主数据"])

CUSTOMER_FIELDS = (
    "id", "customer_no", "name", "level", "contract_no",
    "sla_tier", "contact_masked", "created_at", "updated_at",
)


class CustomerCreate(BaseModel):
    customer_no: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    level: str | None = Field(default=None, max_length=32)
    contract_no: str | None = Field(default=None, max_length=64)
    sla_tier: str | None = Field(default=None, max_length=32)
    contact_masked: str | None = Field(default=None, max_length=128)


class CustomerUpdate(BaseModel):
    name: str | None = None
    level: str | None = None
    contract_no: str | None = None
    sla_tier: str | None = None
    contact_masked: str | None = None


@customers_router.get("")
def list_customers(
    keyword: str | None = None,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    q = select(Customer).where(Customer.tenant_id == user.tenant_id)
    if keyword:
        q = q.where(
            (Customer.customer_no.ilike(f"%{keyword}%")) | (Customer.name.ilike(f"%{keyword}%"))
        )
    rows = db.execute(q.order_by(Customer.customer_no).limit(500)).scalars().all()
    return {"total": len(rows), "items": [_pick(r, CUSTOMER_FIELDS) for r in rows]}


@customers_router.post("", status_code=201)
def create_customer(
    payload: CustomerCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    if db.execute(
        select(Customer).where(Customer.tenant_id == user.tenant_id, Customer.customer_no == payload.customer_no)
    ).scalar_one_or_none():
        raise HTTPException(409, "客户编号已存在")
    row = Customer(tenant_id=user.tenant_id, **payload.model_dump())
    db.add(row)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="customer.create", actor_id=user.id,
                detail={"customer_no": row.customer_no}, ip=ip, user_agent=ua)
    db.commit()
    return _pick(row, CUSTOMER_FIELDS)


@customers_router.patch("/{customer_id}")
def update_customer(
    customer_id: int,
    payload: CustomerUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    row = db.execute(
        select(Customer).where(Customer.id == customer_id, Customer.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "客户不存在")
    changes = payload.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(row, k, v)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="customer.update", actor_id=user.id,
                detail={"customer_id": customer_id, "changes": changes}, ip=ip, user_agent=ua)
    db.commit()
    return _pick(row, CUSTOMER_FIELDS)


# ===========================================================================
# SLA / 工作流 / 表单 / 派单规则配置（需求 §4.2）
# ===========================================================================
configs_router = APIRouter(prefix="/configs", tags=["流程与规则配置"])


class SlaPolicyCreate(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=128)
    priority: str = Field(pattern="^P[1-4]$")
    ticket_type: str = Field(default="*", max_length=32)
    response_minutes: int = Field(gt=0)
    resolve_minutes: int = Field(gt=0)
    work_hours_only: bool = True
    calendar_id: int | None = None
    active: bool = True


class SlaPolicyUpdate(BaseModel):
    name: str | None = None
    response_minutes: int | None = Field(default=None, gt=0)
    resolve_minutes: int | None = Field(default=None, gt=0)
    work_hours_only: bool | None = None
    calendar_id: int | None = None
    active: bool | None = None


@configs_router.get("/sla")
def list_sla_policies(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(SlaPolicy).where(SlaPolicy.tenant_id == user.tenant_id)
        .order_by(SlaPolicy.priority, SlaPolicy.code)
    ).scalars().all()
    items = []
    for r in rows:
        escalations = db.execute(
            select(SlaEscalation).where(
                SlaEscalation.tenant_id == user.tenant_id, SlaEscalation.policy_id == r.id
            ).order_by(SlaEscalation.level)
        ).scalars().all()
        items.append({
            "id": int(r.id), "code": r.code, "name": r.name, "priority": r.priority,
            "ticket_type": r.ticket_type, "response_minutes": r.response_minutes,
            "resolve_minutes": r.resolve_minutes, "work_hours_only": bool(r.work_hours_only),
            "calendar_id": int(r.calendar_id) if r.calendar_id else None,
            "active": bool(r.active),
            "escalations": [
                {"id": int(e.id), "level": int(e.level), "trigger_minutes": e.trigger_minutes,
                 "notify_roles": e.notify_roles or [], "attach_impact": bool(e.attach_impact),
                 "action": e.action}
                for e in escalations
            ],
        })
    return {"total": len(items), "items": items}


@configs_router.post("/sla", status_code=201)
def create_sla_policy(
    payload: SlaPolicyCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    if db.execute(
        select(SlaPolicy).where(SlaPolicy.tenant_id == user.tenant_id, SlaPolicy.code == payload.code)
    ).scalar_one_or_none():
        raise HTTPException(409, "SLA 策略编码已存在")
    row = SlaPolicy(tenant_id=user.tenant_id, **payload.model_dump())
    db.add(row)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="sla.create", actor_id=user.id,
                detail={"code": row.code, "priority": row.priority}, ip=ip, user_agent=ua)
    db.commit()
    return {"id": int(row.id), "code": row.code, "priority": row.priority, "active": bool(row.active)}


@configs_router.patch("/sla/{policy_id}")
def update_sla_policy(
    policy_id: int,
    payload: SlaPolicyUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    row = db.execute(
        select(SlaPolicy).where(SlaPolicy.id == policy_id, SlaPolicy.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "SLA 策略不存在")
    changes = payload.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(row, k, v)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="sla.update", actor_id=user.id,
                detail={"policy_id": policy_id, "changes": changes}, ip=ip, user_agent=ua)
    db.commit()
    return {"id": int(row.id), "active": bool(row.active), "changes": changes}


class WorkflowCreate(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    ticket_type: str | None = Field(default=None, max_length=32)
    definition: dict[str, Any] = Field(default_factory=dict)
    active: bool = False


class WorkflowUpdate(BaseModel):
    name: str | None = None
    definition: dict[str, Any] | None = None
    active: bool | None = None


@configs_router.get("/workflows")
def list_workflows(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(WorkflowDefinition).where(WorkflowDefinition.tenant_id == user.tenant_id)
        .order_by(WorkflowDefinition.code, WorkflowDefinition.version.desc())
    ).scalars().all()
    return {
        "total": len(rows),
        "items": [
            {
                "id": int(r.id), "code": r.code, "name": r.name, "version": int(r.version),
                "ticket_type": r.ticket_type, "active": bool(r.active),
                "definition": r.definition or {}, "created_at": r.created_at,
            }
            for r in rows
        ],
    }


@configs_router.post("/workflows", status_code=201)
def create_workflow(
    payload: WorkflowCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    max_v = db.execute(
        select(func.max(WorkflowDefinition.version)).where(
            WorkflowDefinition.tenant_id == user.tenant_id, WorkflowDefinition.code == payload.code
        )
    ).scalar() or 0
    row = WorkflowDefinition(
        tenant_id=user.tenant_id, version=int(max_v) + 1,
        **payload.model_dump(),
    )
    db.add(row)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="workflow.create", actor_id=user.id,
                detail={"code": row.code, "version": row.version}, ip=ip, user_agent=ua)
    db.commit()
    return {"id": int(row.id), "code": row.code, "version": int(row.version)}


@configs_router.patch("/workflows/{workflow_id}")
def update_workflow(
    workflow_id: int,
    payload: WorkflowUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    row = db.execute(
        select(WorkflowDefinition).where(
            WorkflowDefinition.id == workflow_id, WorkflowDefinition.tenant_id == user.tenant_id
        )
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "工作流定义不存在")
    changes = payload.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(row, k, v)
    # 同类工单只允许一个 active 版本
    if payload.active is True:
        db.execute(
            update(WorkflowDefinition).where(
                WorkflowDefinition.tenant_id == user.tenant_id,
                WorkflowDefinition.ticket_type == row.ticket_type,
                WorkflowDefinition.id != row.id,
            ).values(active=False)
        )
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="workflow.update", actor_id=user.id,
                detail={"workflow_id": workflow_id, "changes": changes}, ip=ip, user_agent=ua)
    db.commit()
    return {"id": int(row.id), "active": bool(row.active), "version": int(row.version)}


class FormSchemaCreate(BaseModel):
    ticket_type: str = Field(min_length=1, max_length=32)
    form_schema: dict[str, Any] = Field(default_factory=dict, alias="schema")
    active: bool = False


@configs_router.get("/forms")
def list_form_schemas(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(FormSchema).where(FormSchema.tenant_id == user.tenant_id)
        .order_by(FormSchema.ticket_type, FormSchema.version.desc())
    ).scalars().all()
    return {
        "total": len(rows),
        "items": [
            {"id": int(r.id), "ticket_type": r.ticket_type, "version": int(r.version),
             "active": bool(r.active), "schema": r.schema or {}, "created_at": r.created_at}
            for r in rows
        ],
    }


@configs_router.post("/forms", status_code=201)
def create_form_schema(
    payload: FormSchemaCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("config:edit")),
    db=Depends(get_db),
):
    max_v = db.execute(
        select(func.max(FormSchema.version)).where(
            FormSchema.tenant_id == user.tenant_id, FormSchema.ticket_type == payload.ticket_type
        )
    ).scalar() or 0
    # 注意：不能用 by_alias=True —— 那样键已变成 "schema"，再 pop("form_schema") 只能拿到空字典，
    # 会把用户提交的表单定义覆盖成 {}。这里用字段名取值，再映射到模型列名。
    data = payload.model_dump()
    data["schema"] = data.pop("form_schema", {})
    row = FormSchema(tenant_id=user.tenant_id, version=int(max_v) + 1, **data)
    db.add(row)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="form.create", actor_id=user.id,
                detail={"ticket_type": row.ticket_type, "version": row.version}, ip=ip, user_agent=ua)
    db.commit()
    return {"id": int(row.id), "ticket_type": row.ticket_type, "version": int(row.version)}


@configs_router.get("/routing-rules")
def list_routing_rules(
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """派单权重只读视图：与 .env 的实际生效权重并列展示，便于核对。"""
    from app.config import settings
    rows = db.execute(
        select(RoutingRule).where(RoutingRule.tenant_id == user.tenant_id)
        .order_by(RoutingRule.priority)
    ).scalars().all()
    return {
        "effective_weights": {
            "skill": settings.dispatch_w_skill, "load": settings.dispatch_w_load,
            "near": settings.dispatch_w_near, "sla": settings.dispatch_w_sla,
        },
        "total": len(rows),
        "items": [
            {"id": int(r.id), "code": r.code, "name": r.name, "strategy": r.strategy,
             "conditions": r.conditions or {}, "weights": r.weights or {},
             "priority": r.priority, "active": bool(r.active)}
            for r in rows
        ],
    }


# ===========================================================================
# 站内消息中心与工单沟通记录（需求 §4.4）
# ===========================================================================
inbox_router = APIRouter(prefix="/inbox", tags=["消息中心"])


@inbox_router.get("")
def list_inbox(
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    """当前用户的站内通知（按 recipient_id 隔离，非管理员看不到他人通知）。"""
    q = select(Notification).where(
        Notification.tenant_id == user.tenant_id, Notification.recipient_id == user.id
    )
    if status:
        q = q.where(Notification.status == status)
    rows = db.execute(
        q.order_by(Notification.created_at.desc()).limit(limit)
    ).scalars().all()
    ticket_nos: dict[int, str] = {}
    ids = [r.ticket_id for r in rows if r.ticket_id]
    if ids:
        ts = db.execute(
            select(Ticket.id, Ticket.ticket_no).where(Ticket.id.in_(set(ids)))
        ).all()
        ticket_nos = {int(i): n for i, n in ts}
    return {
        "total": len(rows),
        "items": [
            {
                "id": int(r.id), "channel": r.channel, "title": r.title,
                "content": r.content, "status": r.status, "sent_at": r.sent_at,
                "created_at": r.created_at,
                "ticket_id": int(r.ticket_id) if r.ticket_id else None,
                "ticket_no": ticket_nos.get(int(r.ticket_id)) if r.ticket_id else None,
            }
            for r in rows
        ],
    }


comments_router = APIRouter(prefix="/comments", tags=["工单沟通"])


class CommentCreate(BaseModel):
    ticket_no: str
    content: str = Field(min_length=1, max_length=4000)
    visibility: str = Field(default="internal", pattern="^(internal|public)$")
    is_draft: bool = False


@comments_router.get("")
def list_comments(
    ticket_no: str,
    user: CurrentUser = Depends(require_permission("ticket:view")),
    db=Depends(get_db),
):
    t = db.execute(
        select(Ticket).where(Ticket.tenant_id == user.tenant_id, Ticket.ticket_no == ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")
    rows = db.execute(
        select(TicketComment).where(
            TicketComment.tenant_id == user.tenant_id, TicketComment.ticket_id == t.id
        ).order_by(TicketComment.created_at).limit(300)
    ).scalars().all()
    return {
        "total": len(rows),
        "items": [
            {"id": int(r.id), "author_id": int(r.author_id) if r.author_id else None,
             "author_type": r.author_type, "content": r.content,
             "visibility": r.visibility, "is_draft": bool(r.is_draft),
             "created_at": r.created_at}
            for r in rows
        ],
    }


@comments_router.post("", status_code=201)
def create_comment(
    payload: CommentCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("ticket:edit")),
    db=Depends(get_db),
):
    t = db.execute(
        select(Ticket).where(Ticket.tenant_id == user.tenant_id, Ticket.ticket_no == payload.ticket_no)
    ).scalar_one_or_none()
    if not t:
        raise HTTPException(404, "工单不存在")
    row = TicketComment(
        tenant_id=user.tenant_id, ticket_id=t.id, author_id=user.id,
        author_type="agent", content=payload.content,
        visibility=payload.visibility, is_draft=payload.is_draft,
    )
    db.add(row)
    db.flush()
    ip, ua = _ctx(request)
    write_audit(db, tenant_id=user.tenant_id, action="comment.create", actor_id=user.id,
                ticket_id=t.id, detail={"ticket_no": payload.ticket_no, "visibility": payload.visibility},
                ip=ip, user_agent=ua)
    db.commit()
    return {"id": int(row.id), "created_at": row.created_at}


# ===========================================================================
# 评测管理（需求 §5.7）
# ===========================================================================
evaluation_router = APIRouter(prefix="/evaluation", tags=["评测管理"])


@evaluation_router.get("/datasets")
def list_datasets(
    user: CurrentUser = Depends(require_permission("ticket:report")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(EvalDataset).where(EvalDataset.tenant_id == user.tenant_id)
        .order_by(EvalDataset.code, EvalDataset.version.desc())
    ).scalars().all()
    items = []
    for r in rows:
        n = db.execute(
            select(func.count(EvalSample.id)).where(EvalSample.dataset_id == r.id)
        ).scalar() or 0
        items.append({
            "id": int(r.id), "code": r.code, "name": r.name, "domain": r.domain,
            "version": int(r.version), "description": r.description,
            "sample_count": int(n), "created_at": r.created_at,
        })
    return {"total": len(items), "items": items}


@evaluation_router.get("/datasets/{dataset_id}/samples")
def list_samples(
    dataset_id: int,
    user: CurrentUser = Depends(require_permission("ticket:report")),
    db=Depends(get_db),
):
    ds = db.execute(
        select(EvalDataset).where(EvalDataset.id == dataset_id, EvalDataset.tenant_id == user.tenant_id)
    ).scalar_one_or_none()
    if not ds:
        raise HTTPException(404, "标注集不存在")
    rows = db.execute(
        select(EvalSample).where(EvalSample.dataset_id == ds.id)
        .order_by(EvalSample.id).limit(500)
    ).scalars().all()
    return {
        "dataset": {"code": ds.code, "name": ds.name, "version": int(ds.version)},
        "total": len(rows),
        "items": [
            {"id": int(r.id), "input_payload": r.input_payload or {},
             "expected": r.expected or {}, "tags": r.tags or [], "source": r.source}
            for r in rows
        ],
    }


@evaluation_router.get("/runs")
def list_eval_runs(
    user: CurrentUser = Depends(require_permission("ticket:report")),
    db=Depends(get_db),
):
    rows = db.execute(
        select(EvalRun).where(EvalRun.tenant_id == user.tenant_id)
        .order_by(EvalRun.started_at.desc()).limit(200)
    ).scalars().all()
    names = {}
    ds_ids = {int(r.dataset_id) for r in rows}
    if ds_ids:
        ds = db.execute(
            select(EvalDataset.id, EvalDataset.name).where(EvalDataset.id.in_(ds_ids))
        ).all()
        names = {int(i): n for i, n in ds}
    return {
        "total": len(rows),
        "items": [
            {"id": int(r.id), "run_no": r.run_no,
             "dataset_name": names.get(int(r.dataset_id), "—"),
             "model_version": r.model_version, "prompt_version": r.prompt_version,
             "metrics": r.metrics or {}, "status": r.status,
             "started_at": r.started_at, "finished_at": r.finished_at}
            for r in rows
        ],
    }
