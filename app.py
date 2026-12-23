from __future__ import annotations

from contextlib import asynccontextmanager
from enum import Enum
import hashlib
import json
import os
from pathlib import Path as FilePath
import time
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import (
    CurrentUser,
    authenticate_user,
    create_access_token,
    get_current_user,
    require_staff,
)
from database import SessionLocal, get_db, init_db
from db_models import (
    ApprovalRecord,
    AuditLogRecord,
    OrderRecord,
    TicketRecord,
    utc_now,
)
from docs_ui import DOCS_ZH_SCRIPT, DOCS_ZH_STYLE
from model_client import RefundDecision, build_model_client
from skills import SkillNotFoundError, skill_registry
from ticket_service import (
    add_audit,
    claim_manual_review_ticket,
    claim_pending_ticket,
    finish_ticket,
    refund_block_reason,
)
from workflow import RefundWorkflow, create_sqlite_checkpointer


BASE_DIR = FilePath(__file__).resolve().parent


class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        response.headers["Pragma"] = "no-cache"
        return response


class TicketStatus(str, Enum):
    """工单处理状态。"""

    RECEIVED = "RECEIVED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    AUTO_CLOSED = "AUTO_CLOSED"
    FAILED = "FAILED"


class TicketRequest(BaseModel):
    """提交退款工单时需要填写的信息。"""

    model_config = ConfigDict(title="退款工单请求")

    user_id: str | None = Field(default=None, description="用户编号")
    order_no: str = Field(description="订单编号，例如 ORD-1001")
    message: str = Field(description="用户的退款诉求")
    idempotency_key: str = Field(description="幂等键，重复提交同一请求时保持不变")
    skill_id: str = Field(
        default="refund_application",
        description="要执行的 Skill 编号，退款工单办理默认为 refund_application",
    )


class Ticket(BaseModel):
    """工单处理结果。"""

    model_config = ConfigDict(title="工单处理结果")

    id: str = Field(description="工单编号")
    user_id: str = Field(description="用户编号")
    order_no: str = Field(description="订单编号")
    message: str = Field(description="用户的退款诉求")
    status: TicketStatus = Field(description="当前工单状态")
    reason: str = Field(default="", description="处理原因")
    policy_id: str | None = Field(default=None, description="引用的退款政策编号")
    refund_id: str | None = Field(default=None, description="退款记录编号")
    order_amount: float | None = Field(default=None, description="订单金额")
    order_status: str | None = Field(default=None, description="订单支付状态")
    order_refunded: bool | None = Field(default=None, description="订单是否已经退款")
    order_used: bool | None = Field(default=None, description="订单是否已经使用")
    order_expired: bool | None = Field(default=None, description="订单是否已经过期")
    skill_id: str = Field(default="refund_application", description="执行的 Skill 编号")
    skill_version: str = Field(default="1.0", description="执行的 Skill 版本")
    created_at: str | None = Field(default=None, description="工单创建时间")
    audit: list[str] = Field(default_factory=list, description="处理过程审计记录")


class OrderItem(BaseModel):
    """用户订单列表中的订单信息。"""

    model_config = ConfigDict(title="用户订单")

    order_no: str = Field(description="订单编号")
    title: str = Field(description="商品或套餐名称")
    shop_name: str = Field(description="商家名称")
    amount: float = Field(description="订单金额")
    status: str = Field(description="支付状态")
    refunded: bool = Field(description="是否已经退款")
    used: bool = Field(description="是否已经使用")
    expired: bool = Field(description="是否已经过期")
    can_submit: bool = Field(description="当前是否可以发起退款申请")
    requires_manual_review: bool = Field(description="是否属于已使用/已过期等人工复核情形")


class ApprovalRequest(BaseModel):
    """人工审批请求。"""

    model_config = ConfigDict(title="人工审批请求")

    approver: str = Field(
        default="",
        description="审批人（由登录身份自动确定，此字段仅为兼容保留）",
    )
    comment: str = Field(default="", description="审批意见")


class ManualReviewRequest(BaseModel):
    """人工复核请求。"""

    model_config = ConfigDict(title="人工复核请求")

    decision: Literal["approve", "reject"] = Field(
        description="复核决定：approve 复核通过并退款，reject 复核拒绝"
    )
    comment: str = Field(min_length=1, description="复核意见")


class LoginRequest(BaseModel):
    """登录请求。"""

    model_config = ConfigDict(title="登录请求")

    username: str = Field(min_length=1, description="用户名")
    password: str = Field(min_length=1, description="密码")


class UserInfo(BaseModel):
    """当前登录用户信息。"""

    model_config = ConfigDict(title="用户信息")

    id: int
    username: str
    display_name: str
    role: str
    user_id: str | None = None


class TokenResponse(BaseModel):
    """登录成功响应。"""

    model_config = ConfigDict(title="登录响应")

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserInfo


class SkillInfo(BaseModel):
    """Skill 定义信息。"""

    model_config = ConfigDict(title="Skill 信息")

    skill_id: str
    name: str
    version: str
    mode: str
    description: str
    allowed_tools: list[str]
    allowed_policy_ids: list[str]


class PolicyConsultRequest(BaseModel):
    """政策咨询请求。"""

    model_config = ConfigDict(title="政策咨询请求")

    question: str = Field(min_length=1, description="用户想咨询的退款政策问题")


class PolicyReference(BaseModel):
    """命中的政策原文依据。"""

    model_config = ConfigDict(title="政策依据")

    policy_id: str
    title: str
    content: str
    score: int


class PolicyConsultResponse(BaseModel):
    """政策咨询响应。"""

    model_config = ConfigDict(title="政策咨询响应")

    skill_id: str
    skill_version: str
    answer: str
    references: list[PolicyReference]


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="售后工单智能处理平台",
    description="用于提交退款工单、执行受控处理流程、人工审批和查询结果的接口文档。",
    version="0.3.0",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
    openapi_tags=[
        {
            "name": "售后工单",
            "description": "退款工单的提交、查询和人工审批接口。",
        },
        {
            "name": "身份认证",
            "description": "用户和客服登录、获取当前登录身份。",
        },
        {
            "name": "Skill 能力",
            "description": "查询已注册 Skill，执行只读 Skill 能力。",
        },
    ],
)
app.mount(
    "/static",
    NoCacheStaticFiles(directory=str(BASE_DIR / "static")),
    name="static",
)


@app.get("/", include_in_schema=False)
def user_home() -> FileResponse:
    return FileResponse(
        BASE_DIR / "templates" / "index.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin", include_in_schema=False)
def admin_home() -> FileResponse:
    return FileResponse(
        BASE_DIR / "templates" / "admin.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/login", include_in_schema=False)
def login_page() -> FileResponse:
    return FileResponse(
        BASE_DIR / "templates" / "login.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/docs", include_in_schema=False)
async def chinese_docs() -> HTMLResponse:
    response = get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{app.title} - 接口文档",
        swagger_ui_parameters={
            "docExpansion": "list",
            "defaultModelsExpandDepth": 1,
            "defaultModelExpandDepth": 1,
            "displayRequestDuration": True,
            "showExtensions": False,
            "showCommonExtensions": False,
        },
    )
    html = response.body.decode("utf-8")
    html = html.replace("</head>", DOCS_ZH_STYLE + "\n</head>")
    html = html.replace("</body>", DOCS_ZH_SCRIPT + "\n</body>")
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store"},
    )


model = build_model_client()
CHECKPOINT_DB_PATH = os.getenv(
    "LANGGRAPH_CHECKPOINT_DB",
    "langgraph_checkpoints.db",
)
workflow_checkpointer, workflow_checkpointer_connection = (
    create_sqlite_checkpointer(CHECKPOINT_DB_PATH)
)
workflow = RefundWorkflow(
    session_factory=SessionLocal,
    model_getter=lambda: model,
    checkpointer=workflow_checkpointer,
)


def get_workflow() -> RefundWorkflow:
    return workflow


def _user_info(user) -> UserInfo:
    return UserInfo(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        user_id=user.user_id,
    )


@app.post(
    "/api/auth/login",
    response_model=TokenResponse,
    summary="用户登录",
    description="使用用户名和密码登录，返回 Bearer Token 和当前用户信息。",
    tags=["身份认证"],
)
def login(
    request: LoginRequest,
    db: Session = Depends(get_db),
) -> TokenResponse:
    user = authenticate_user(db, request.username, request.password)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="用户名或密码错误",
        )
    token, expires_in = create_access_token(user)
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=_user_info(user),
    )


@app.get(
    "/api/auth/me",
    response_model=UserInfo,
    summary="获取当前登录用户",
    description="根据请求头中的 Bearer Token 返回当前登录身份。",
    tags=["身份认证"],
)
def current_user_info(
    current_user: CurrentUser = Depends(get_current_user),
) -> UserInfo:
    return UserInfo(
        id=current_user.id,
        username=current_user.username,
        display_name=current_user.display_name,
        role=current_user.role,
        user_id=current_user.user_id,
    )


@app.get(
    "/api/skills",
    response_model=list[SkillInfo],
    summary="查询 Skill 列表",
    description="返回当前项目已注册的 Skill、版本、工具权限和政策范围。",
    tags=["Skill 能力"],
)
def list_skills(
    _: CurrentUser = Depends(get_current_user),
) -> list[SkillInfo]:
    return [
        SkillInfo(
            skill_id=skill.skill_id,
            name=skill.name,
            version=skill.version,
            mode=skill.mode,
            description=skill.description,
            allowed_tools=list(skill.allowed_tools),
            allowed_policy_ids=list(skill.allowed_policy_ids),
        )
        for skill in skill_registry.list()
    ]


@app.post(
    "/api/skills/policy-consultation",
    response_model=PolicyConsultResponse,
    summary="退款政策咨询",
    description="执行只读政策咨询 Skill：只检索并解释退款政策，不创建工单、不执行退款。",
    tags=["Skill 能力"],
)
def policy_consultation(
    request: PolicyConsultRequest,
    _: CurrentUser = Depends(get_current_user),
) -> PolicyConsultResponse:
    question = request.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="咨询问题不能为空")
    result = skill_registry.run_policy_consultation(question, top_k=3)
    skill = result["skill"]
    return PolicyConsultResponse(
        skill_id=skill.skill_id,
        skill_version=skill.version,
        answer=result["answer"],
        references=[
            PolicyReference(**item) for item in result["references"]
        ],
    )


def _request_fingerprint(request: TicketRequest) -> str:
    payload = json.dumps(
        request.model_dump(mode="json", exclude_defaults=True),
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


INTERNAL_AUDIT_EVENTS = frozenset(
    {
        "TOOL_CALL",
        "ROUTING_NORMALIZED",
        "WORKFLOW_ERROR",
        "STALE_PROCESSING_RECOVERED",
        "SKILL_SELECTED",
    }
)


def _ticket_to_dto(
    db: Session,
    ticket: TicketRecord,
    *,
    include_internal: bool = True,
) -> Ticket:
    audit_records = db.scalars(
        select(AuditLogRecord)
        .where(AuditLogRecord.ticket_id == ticket.id)
        .order_by(AuditLogRecord.id)
    ).all()
    if not include_internal:
        audit_records = [
            record
            for record in audit_records
            if record.event not in INTERNAL_AUDIT_EVENTS
        ]
    order = db.scalar(
        select(OrderRecord).where(OrderRecord.order_no == ticket.order_no)
    )
    return Ticket(
        id=ticket.id,
        user_id=ticket.user_id,
        order_no=ticket.order_no,
        message=ticket.message,
        status=TicketStatus(ticket.status),
        reason=ticket.reason,
        policy_id=ticket.policy_id,
        refund_id=ticket.refund_id,
        order_amount=order.amount if order is not None else None,
        order_status=order.status if order is not None else None,
        order_refunded=order.refunded if order is not None else None,
        order_used=order.used if order is not None else None,
        order_expired=order.expired if order is not None else None,
        skill_id=ticket.skill_id,
        skill_version=ticket.skill_version,
        created_at=ticket.created_at.isoformat() if ticket.created_at else None,
        audit=[record.message for record in audit_records],
    )


def _get_ticket_or_404(db: Session, ticket_id: str) -> TicketRecord:
    ticket = db.get(TicketRecord, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    return ticket


def _manual_review_outcome_matches(
    db: Session,
    ticket: TicketRecord,
    decision: str,
) -> bool:
    expected_status = "COMPLETED" if decision == "approve" else "REJECTED"
    expected_decision = (
        "manual_approve" if decision == "approve" else "manual_reject"
    )
    if ticket.status != expected_status:
        return False
    approval = db.scalar(
        select(ApprovalRecord).where(
            ApprovalRecord.ticket_id == ticket.id,
            ApprovalRecord.decision == expected_decision,
        )
    )
    return approval is not None


def _find_ticket_by_idempotency(
    db: Session,
    idempotency_key: str,
    request_hash: str,
    *,
    include_internal: bool = True,
) -> Ticket | None:
    existing = db.scalar(
        select(TicketRecord).where(
            TicketRecord.idempotency_key == idempotency_key
        )
    )
    if existing is None:
        return None
    if existing.request_hash != request_hash:
        raise HTTPException(status_code=409, detail="幂等键已用于其他请求")
    return _ticket_to_dto(
        db,
        existing,
        include_internal=include_internal,
    )


def _wait_for_terminal_status(
    db: Session,
    ticket_id: str,
    timeout_seconds: float = 3.0,
) -> TicketRecord | None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        db.rollback()
        ticket = db.get(TicketRecord, ticket_id)
        if ticket is None or ticket.status in {"COMPLETED", "REJECTED"}:
            return ticket
        time.sleep(0.05)
    db.rollback()
    return db.get(TicketRecord, ticket_id)


def _restore_pending_after_workflow_error(
    db: Session,
    ticket_id: str,
    error: Exception,
) -> None:
    db.rollback()
    db.expire_all()
    ticket = db.get(TicketRecord, ticket_id)
    if ticket is None or ticket.status != "PROCESSING":
        return
    ticket.status = TicketStatus.PENDING_APPROVAL.value
    ticket.updated_at = utc_now()
    ticket.version += 1
    add_audit(
        db,
        ticket_id,
        "WORKFLOW_ERROR",
        f"审批流程恢复失败，已退回待审批：{error}",
    )
    db.commit()


def _restore_manual_review_after_workflow_error(
    db: Session,
    ticket_id: str,
    error: Exception,
) -> None:
    db.rollback()
    db.expire_all()
    ticket = db.get(TicketRecord, ticket_id)
    if ticket is None or ticket.status != "PROCESSING":
        return
    ticket.status = TicketStatus.MANUAL_REVIEW.value
    ticket.updated_at = utc_now()
    ticket.version += 1
    add_audit(
        db,
        ticket_id,
        "WORKFLOW_ERROR",
        f"人工复核流程恢复失败，已退回人工复核：{error}",
    )
    db.commit()


@app.post(
    "/api/tickets",
    response_model=Ticket,
    summary="提交退款工单",
    description="提交退款诉求，由 LangGraph 状态图完成工具核验、模型判断、人工审批和受控退款。",
    tags=["售后工单"],
    responses={
        200: {"description": "退款工单已进入状态图并返回处理结果"},
        409: {"description": "幂等键已用于其他请求"},
    },
)
def create_ticket(
    request: TicketRequest,
    db: Session = Depends(get_db),
    active_workflow: RefundWorkflow = Depends(get_workflow),
    current_user: CurrentUser = Depends(get_current_user),
) -> Ticket:
    if current_user.role == "user":
        if request.user_id and request.user_id != current_user.user_id:
            raise HTTPException(status_code=403, detail="无权代其他用户提交申请")
        effective_user_id = current_user.user_id
    else:
        effective_user_id = request.user_id or current_user.user_id

    if not effective_user_id:
        raise HTTPException(status_code=422, detail="缺少有效的用户编号")

    try:
        skill = skill_registry.get(request.skill_id)
    except SkillNotFoundError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if skill.mode != "write":
        raise HTTPException(
            status_code=400,
            detail=f"Skill {skill.name} 是只读能力，不能创建退款工单",
        )

    request_hash = _request_fingerprint(request)
    include_internal = current_user.role != "user"
    existing = _find_ticket_by_idempotency(
        db,
        request.idempotency_key,
        request_hash,
        include_internal=include_internal,
    )
    if existing is not None:
        return existing

    ticket = TicketRecord(
        id=f"T-{uuid4().hex[:12]}",
        user_id=effective_user_id,
        order_no=request.order_no,
        message=request.message,
        idempotency_key=request.idempotency_key,
        request_hash=request_hash,
        skill_id=skill.skill_id,
        skill_version=skill.version,
        status=TicketStatus.RECEIVED.value,
        reason="",
    )

    try:
        db.add(ticket)
        db.flush()
        add_audit(db, ticket.id, "TICKET_RECEIVED", "工单已受理")
        add_audit(
            db,
            ticket.id,
            "SKILL_SELECTED",
            (
                f"命中 Skill：{skill.name}"
                f"（{skill.skill_id} v{skill.version}）"
            ),
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _find_ticket_by_idempotency(
            db,
            request.idempotency_key,
            request_hash,
            include_internal=include_internal,
        )
        if existing is not None:
            return existing
        raise

    try:
        active_workflow.start(ticket.id)
    except Exception as exc:
        db.rollback()
        db.expire_all()
        current = db.get(TicketRecord, ticket.id)
        if current is not None and current.status == "RECEIVED":
            add_audit(
                db,
                current.id,
                "WORKFLOW_ERROR",
                f"工作流执行异常：{exc}",
            )
            finish_ticket(
                db,
                current,
                TicketStatus.FAILED.value,
                "工作流执行异常，请人工处理",
            )
            db.commit()

    db.expire_all()
    ticket = _get_ticket_or_404(db, ticket.id)
    return _ticket_to_dto(
        db,
        ticket,
        include_internal=include_internal,
    )


@app.post(
    "/api/tickets/{ticket_id}/approve",
    response_model=Ticket,
    summary="批准退款工单",
    description="批准待审批工单，通过 LangGraph 检查点恢复工作流并执行幂等退款。",
    tags=["售后工单"],
    responses={
        200: {"description": "审批成功或重复审批返回原结果"},
        404: {"description": "工单不存在"},
        409: {"description": "当前工单状态不允许批准"},
        503: {"description": "工作流恢复暂时失败，工单已退回待审批"},
    },
)
def approve_ticket(
    request: ApprovalRequest,
    ticket_id: str = Path(description="工单编号"),
    db: Session = Depends(get_db),
    active_workflow: RefundWorkflow = Depends(get_workflow),
    current_user: CurrentUser = Depends(require_staff),
) -> Ticket:
    ticket = _get_ticket_or_404(db, ticket_id)
    if ticket.status == TicketStatus.COMPLETED.value:
        return _ticket_to_dto(db, ticket)

    if ticket.status == "PROCESSING":
        current = _wait_for_terminal_status(db, ticket_id)
        if current is not None and current.status == "COMPLETED":
            return _ticket_to_dto(db, current)
        raise HTTPException(status_code=409, detail="工单正在处理中")

    if ticket.status != TicketStatus.PENDING_APPROVAL.value:
        raise HTTPException(status_code=409, detail="只有待审批工单可以批准")

    block_reason = refund_block_reason(db, ticket)
    if block_reason is not None:
        raise HTTPException(
            status_code=409,
            detail=f"{block_reason}，不能批准退款",
        )

    if not claim_pending_ticket(db, ticket_id):
        db.rollback()
        db.expire_all()
        current = _get_ticket_or_404(db, ticket_id)
        if current.status == "PROCESSING":
            current = _wait_for_terminal_status(db, ticket_id)
        if current is not None and current.status == "COMPLETED":
            return _ticket_to_dto(db, current)
        if current is not None and current.status == "PROCESSING":
            raise HTTPException(status_code=409, detail="工单正在处理中")
        raise HTTPException(status_code=409, detail="只有待审批工单可以批准")

    db.commit()
    try:
        active_workflow.resume(
            ticket_id,
            {
                "decision": "approve",
                "approver": current_user.display_name or current_user.username,
                "comment": request.comment,
            },
        )
    except Exception as exc:
        _restore_pending_after_workflow_error(db, ticket_id, exc)
        db.expire_all()
        current = db.get(TicketRecord, ticket_id)
        if current is not None and current.status == "COMPLETED":
            return _ticket_to_dto(db, current)
        raise HTTPException(
            status_code=503,
            detail="审批恢复失败，工单已退回待审批",
        )

    db.expire_all()
    ticket = _get_ticket_or_404(db, ticket_id)
    return _ticket_to_dto(db, ticket)


@app.post(
    "/api/tickets/{ticket_id}/reject",
    response_model=Ticket,
    summary="驳回退款工单",
    description="人工驳回待审批工单，通过 LangGraph 恢复工作流且不会执行退款。",
    tags=["售后工单"],
    responses={
        200: {"description": "驳回成功或重复驳回返回原结果"},
        404: {"description": "工单不存在"},
        409: {"description": "当前工单状态不允许驳回"},
        503: {"description": "工作流恢复暂时失败，工单已退回待审批"},
    },
)
def reject_ticket(
    request: ApprovalRequest,
    ticket_id: str = Path(description="工单编号"),
    db: Session = Depends(get_db),
    active_workflow: RefundWorkflow = Depends(get_workflow),
    current_user: CurrentUser = Depends(require_staff),
) -> Ticket:
    ticket = _get_ticket_or_404(db, ticket_id)
    if ticket.status == TicketStatus.REJECTED.value:
        return _ticket_to_dto(db, ticket)

    if ticket.status == "PROCESSING":
        current = _wait_for_terminal_status(db, ticket_id)
        if current is not None and current.status == "REJECTED":
            return _ticket_to_dto(db, current)
        raise HTTPException(status_code=409, detail="工单正在处理中")

    if ticket.status != TicketStatus.PENDING_APPROVAL.value:
        raise HTTPException(status_code=409, detail="只有待审批工单可以驳回")

    if not claim_pending_ticket(db, ticket_id):
        db.rollback()
        db.expire_all()
        current = _get_ticket_or_404(db, ticket_id)
        if current.status == "PROCESSING":
            current = _wait_for_terminal_status(db, ticket_id)
        if current is not None and current.status == "REJECTED":
            return _ticket_to_dto(db, current)
        if current is not None and current.status == "PROCESSING":
            raise HTTPException(status_code=409, detail="工单正在处理中")
        raise HTTPException(status_code=409, detail="只有待审批工单可以驳回")

    db.commit()
    try:
        active_workflow.resume(
            ticket_id,
            {
                "decision": "reject",
                "approver": current_user.display_name or current_user.username,
                "comment": request.comment,
            },
        )
    except Exception as exc:
        _restore_pending_after_workflow_error(db, ticket_id, exc)
        db.expire_all()
        current = db.get(TicketRecord, ticket_id)
        if current is not None and current.status == "REJECTED":
            return _ticket_to_dto(db, current)
        raise HTTPException(
            status_code=503,
            detail="审批恢复失败，工单已退回待审批",
        )

    db.expire_all()
    ticket = _get_ticket_or_404(db, ticket_id)
    return _ticket_to_dto(db, ticket)


@app.post(
    "/api/tickets/{ticket_id}/manual-resolve",
    response_model=Ticket,
    summary="人工复核工单",
    description="客服对人工复核工单进行处理：复核通过并退款，或复核拒绝。",
    tags=["售后工单"],
)
def manual_resolve_ticket(
    request: ManualReviewRequest,
    ticket_id: str = Path(description="工单编号"),
    db: Session = Depends(get_db),
    active_workflow: RefundWorkflow = Depends(get_workflow),
    current_user: CurrentUser = Depends(require_staff),
) -> Ticket:
    if not request.comment.strip():
        raise HTTPException(status_code=422, detail="复核意见不能为空")

    ticket = _get_ticket_or_404(db, ticket_id)

    if _manual_review_outcome_matches(db, ticket, request.decision):
        return _ticket_to_dto(db, ticket)

    if ticket.status == "PROCESSING":
        current = _wait_for_terminal_status(db, ticket_id)
        if current is not None and _manual_review_outcome_matches(
            db, current, request.decision
        ):
            return _ticket_to_dto(db, current)
        raise HTTPException(status_code=409, detail="工单正在处理中")

    if ticket.status != TicketStatus.MANUAL_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有人工复核工单可以处理")

    if request.decision == "approve":
        block_reason = refund_block_reason(db, ticket)
        if block_reason is not None:
            raise HTTPException(
                status_code=409,
                detail=f"{block_reason}，不能复核通过退款",
            )

    if not claim_manual_review_ticket(db, ticket_id):
        db.rollback()
        db.expire_all()
        current = _get_ticket_or_404(db, ticket_id)
        if current.status == "PROCESSING":
            current = _wait_for_terminal_status(db, ticket_id)
        if current is not None and _manual_review_outcome_matches(
            db, current, request.decision
        ):
            return _ticket_to_dto(db, current)
        if current is not None and current.status == "PROCESSING":
            raise HTTPException(status_code=409, detail="工单正在处理中")
        raise HTTPException(status_code=409, detail="只有人工复核工单可以处理")

    db.commit()
    reviewer = current_user.display_name or current_user.username
    try:
        active_workflow.resume(
            ticket_id,
            {
                "decision": request.decision,
                "reviewer": reviewer,
                "comment": request.comment,
            },
        )
    except Exception as exc:
        _restore_manual_review_after_workflow_error(db, ticket_id, exc)
        db.expire_all()
        current = db.get(TicketRecord, ticket_id)
        if current is not None and _manual_review_outcome_matches(
            db, current, request.decision
        ):
            return _ticket_to_dto(db, current)
        raise HTTPException(
            status_code=503,
            detail="人工复核恢复失败，工单已退回人工复核",
        )

    db.expire_all()
    ticket = _get_ticket_or_404(db, ticket_id)
    return _ticket_to_dto(db, ticket)


@app.get(
    "/api/orders",
    response_model=list[OrderItem],
    summary="查询用户订单列表",
    description="查询指定用户的订单，供用户退款申请页面选择需要退款的订单。",
    tags=["售后工单"],
)
def list_orders(
    requested_user_id: str | None = Query(default=None, alias="user_id"),
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[OrderItem]:
    if current_user.role == "user":
        if (
            requested_user_id
            and requested_user_id != current_user.user_id
        ):
            raise HTTPException(status_code=403, detail="无权查看其他用户的订单")
        effective_user_id = current_user.user_id
    else:
        effective_user_id = requested_user_id or current_user.user_id

    if not effective_user_id:
        return []

    orders = db.scalars(
        select(OrderRecord)
        .where(OrderRecord.user_id == effective_user_id)
        .order_by(OrderRecord.order_no)
    ).all()
    return [
        OrderItem(
            order_no=order.order_no,
            title=order.title,
            shop_name=order.shop_name,
            amount=order.amount,
            status=order.status,
            refunded=order.refunded,
            used=order.used,
            expired=order.expired,
            can_submit=order.status == "PAID" and not order.refunded,
            requires_manual_review=order.used or order.expired,
        )
        for order in orders
    ]


@app.get(
    "/api/tickets",
    response_model=list[Ticket],
    summary="查询工单列表",
    description="按创建时间倒序查询工单，可按工单状态筛选。",
    tags=["售后工单"],
)
def list_tickets(
    status: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> list[Ticket]:
    safe_limit = max(1, min(limit, 100))
    statement = select(TicketRecord).order_by(TicketRecord.created_at.desc())
    if current_user.role == "user":
        statement = statement.where(
            TicketRecord.user_id == current_user.user_id
        )
    if status:
        statement = statement.where(TicketRecord.status == status.upper())
    statement = statement.limit(safe_limit)
    tickets = db.scalars(statement).all()
    include_internal = current_user.role != "user"
    return [
        _ticket_to_dto(
            db,
            ticket,
            include_internal=include_internal,
        )
        for ticket in tickets
    ]


@app.get(
    "/api/tickets/{ticket_id}",
    response_model=Ticket,
    summary="查询工单",
    description="根据工单编号查询当前状态、处理原因、退款编号和审计记录。",
    tags=["售后工单"],
    responses={
        200: {"description": "返回工单当前处理结果"},
        404: {"description": "工单不存在"},
    },
)
def get_ticket(
    ticket_id: str = Path(description="工单编号"),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> Ticket:
    ticket = _get_ticket_or_404(db, ticket_id)
    if (
        current_user.role == "user"
        and ticket.user_id != current_user.user_id
    ):
        raise HTTPException(status_code=403, detail="无权查看其他用户的工单")
    return _ticket_to_dto(
        db,
        ticket,
        include_internal=current_user.role != "user",
    )
