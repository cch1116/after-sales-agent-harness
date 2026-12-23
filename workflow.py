from __future__ import annotations

from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from db_models import OrderRecord, TicketRecord
from model_client import ModelClient, RefundContext
from policies import (
    AUTO_REFUND_LIMIT,
    AUTO_REFUND_POLICY_IDS,
    REFUND_POLICIES,
)
from skills import SkillNotFoundError, skill_registry
from ticket_service import (
    add_audit,
    auto_close_sibling_tickets,
    claim_manual_review_ticket,
    claim_pending_ticket,
    execute_refund,
    finish_ticket,
    record_approval,
    refund_block_reason,
)
from tools import RefundToolBox


class RefundState(TypedDict, total=False):
    ticket_id: str
    skill_id: str
    skill_version: str
    user_id: str
    order_no: str
    message: str
    order_amount: float
    order_status: str
    order_refunded: bool
    order_used: bool
    order_expired: bool
    direct_reject_reason: str | None
    decision: dict[str, Any] | None
    decision_error: str | None
    requires_tool_calls: bool
    tool_successes: list[str]
    tool_results: dict[str, dict[str, Any]]
    approval: dict[str, Any]
    manual_review: dict[str, Any]
    result_status: str
    result_reason: str


class RefundWorkflow:
    """LangGraph 售后状态机，负责人工审批中断与恢复。"""

    def __init__(
        self,
        *,
        session_factory: sessionmaker,
        model_getter: Callable[[], ModelClient],
        checkpointer: SqliteSaver,
    ) -> None:
        self.session_factory = session_factory
        self.model_getter = model_getter
        self.checkpointer = checkpointer
        self._lock = threading.RLock()
        self.graph = self._build_graph()

    @staticmethod
    def _config(ticket_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": ticket_id}}

    def start(self, ticket_id: str) -> dict[str, Any]:
        with self._lock:
            return self.graph.invoke(
                {"ticket_id": ticket_id},
                config=self._config(ticket_id),
            )

    def resume(
        self,
        ticket_id: str,
        approval: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            return self.graph.invoke(
                Command(resume=approval),
                config=self._config(ticket_id),
            )

    def get_state(self, ticket_id: str) -> Any:
        return self.graph.get_state(self._config(ticket_id))

    def _prepare_node(self, state: RefundState) -> RefundState:
        ticket_id = state["ticket_id"]
        with self.session_factory() as db:
            ticket = db.get(TicketRecord, ticket_id)
            if ticket is None:
                return {"direct_reject_reason": "工单不存在"}

            order = db.scalar(
                select(OrderRecord).where(
                    OrderRecord.order_no == ticket.order_no
                )
            )
            if order is None:
                return {"direct_reject_reason": "订单不存在"}
            if order.user_id != ticket.user_id:
                return {"direct_reject_reason": "无权操作该订单"}
            if order.status != "PAID" or order.refunded:
                return {"direct_reject_reason": "订单状态不允许退款"}

            return {
                "skill_id": ticket.skill_id or "refund_application",
                "skill_version": ticket.skill_version or "1.0",
                "user_id": ticket.user_id,
                "order_no": ticket.order_no,
                "message": ticket.message,
                "order_amount": order.amount,
                "order_status": order.status,
                "order_refunded": order.refunded,
                "order_used": order.used,
                "order_expired": order.expired,
                "direct_reject_reason": None,
            }

    @staticmethod
    def _route_after_prepare(state: RefundState) -> str:
        if state.get("direct_reject_reason"):
            return "rejected"
        return "agent"

    def _agent_node(self, state: RefundState) -> RefundState:
        with self.session_factory() as db:
            ticket = db.get(TicketRecord, state["ticket_id"])
            if ticket is None:
                return {
                    "decision": None,
                    "decision_error": "工单不存在",
                    "requires_tool_calls": False,
                    "tool_successes": [],
                }

            context = RefundContext(
                user_id=state["user_id"],
                order_no=state["order_no"],
                message=state["message"],
                amount=float(state["order_amount"]),
                order_status=state["order_status"],
                order_refunded=bool(state["order_refunded"]),
                order_used=bool(state.get("order_used")),
                order_expired=bool(state.get("order_expired")),
                skill_id=state.get("skill_id", "refund_application"),
                skill_version=state.get("skill_version", "1.0"),
            )
            try:
                skill = skill_registry.get(
                    state.get("skill_id", "refund_application")
                )
            except SkillNotFoundError as exc:
                add_audit(
                    db,
                    ticket.id,
                    "SKILL_ERROR",
                    f"Skill 校验失败：{exc}",
                )
                db.commit()
                return {
                    "decision": None,
                    "decision_error": str(exc),
                    "requires_tool_calls": False,
                    "tool_successes": [],
                    "tool_results": {},
                }
            toolbox = RefundToolBox(
                db,
                context,
                allowed_tools=skill.allowed_tools,
                allowed_policy_ids=skill.allowed_policy_ids,
            )
            active_model = self.model_getter()
            requires_tool_calls = bool(
                getattr(active_model, "requires_tool_calls", False)
            )

            try:
                decision = active_model.assess(context, tools=toolbox)
            except Exception as exc:
                for event in toolbox.audit_events:
                    add_audit(db, ticket.id, "TOOL_CALL", event)
                add_audit(
                    db,
                    ticket.id,
                    "MODEL_FALLBACK",
                    f"模型调用失败，已转人工复核：{exc}",
                )
                db.commit()
                return {
                    "decision": None,
                    "decision_error": str(exc),
                    "requires_tool_calls": requires_tool_calls,
                    "tool_successes": sorted(toolbox.successful_tools),
                    "tool_results": toolbox.tool_results,
                }

            for event in toolbox.audit_events:
                add_audit(db, ticket.id, "TOOL_CALL", event)
            provider = getattr(active_model, "provider_name", "unknown")
            model_name = getattr(active_model, "model_name", "unknown")
            add_audit(
                db,
                ticket.id,
                "MODEL_DECISION",
                (
                    f"模型建议：{decision.action}，"
                    f"置信度：{decision.confidence:.2f}，"
                    f"模型：{provider}/{model_name}，"
                    f"原因：{decision.reason}"
                ),
            )
            db.commit()
            return {
                "decision": decision.model_dump(mode="json"),
                "decision_error": None,
                "requires_tool_calls": requires_tool_calls,
                "tool_successes": sorted(toolbox.successful_tools),
                "tool_results": toolbox.tool_results,
            }

    @staticmethod
    def _evaluate_decision(state: RefundState) -> tuple[str, str]:
        if state.get("decision_error"):
            return "manual_review", "模型调用失败，转人工复核"

        decision = state.get("decision") or {}
        required_tools = {"get_order", "search_refund_policy"}
        if state.get("requires_tool_calls") and not required_tools.issubset(
            set(state.get("tool_successes") or [])
        ):
            return "manual_review", "模型未完成必要的工具核验"

        eligibility = (state.get("tool_results") or {}).get(
            "check_refund_eligibility"
        ) or {}
        if eligibility.get("blocked_reason") == "ORDER_ALREADY_USED" or state.get(
            "order_used"
        ):
            return "manual_review", "订单已使用，需要人工复核"
        if eligibility.get("blocked_reason") == "ORDER_EXPIRED" or state.get(
            "order_expired"
        ):
            return "manual_review", "订单已过期，需要人工复核"

        action = decision.get("action")
        reason = str(decision.get("reason") or "模型未给出原因")
        policy_id = decision.get("policy_id")

        if action == "reject":
            return "rejected", reason
        if action == "manual_review":
            amount = float(state.get("order_amount") or 0.0)
            if (
                eligibility.get("ok") is True
                and eligibility.get("blocked_reason")
                == "AUTO_REFUND_LIMIT_EXCEEDED"
                and eligibility.get("policy_id")
                in AUTO_REFUND_POLICY_IDS
                and eligibility.get("order_status") == "PAID"
                and eligibility.get("order_refunded") is False
                and amount > AUTO_REFUND_LIMIT
            ):
                return (
                    "pending_approval",
                    f"退款金额 {amount:g} 元超过自动处理阈值",
                )
            return "manual_review", reason
        if action != "approve":
            return "manual_review", "模型返回了无法识别的处理建议"
        if not policy_id:
            return "manual_review", "缺少明确的政策依据"
        if policy_id not in REFUND_POLICIES:
            return "manual_review", "模型引用了不存在的退款政策"
        if policy_id not in AUTO_REFUND_POLICY_IDS:
            return "manual_review", "模型引用的政策不支持自动退款"

        amount = float(state.get("order_amount") or 0.0)
        if amount > AUTO_REFUND_LIMIT:
            return (
                "pending_approval",
                f"退款金额 {amount:g} 元超过自动处理阈值",
            )
        return "execute_refund", reason

    def _route_after_agent(self, state: RefundState) -> str:
        return self._evaluate_decision(state)[0]

    def _finalize_rejected_node(self, state: RefundState) -> RefundState:
        reason = state.get("direct_reject_reason")
        if not reason:
            _, reason = self._evaluate_decision(state)
        with self.session_factory() as db:
            ticket = db.get(TicketRecord, state["ticket_id"])
            if ticket is None:
                return {"result_status": "REJECTED", "result_reason": reason}
            if ticket.status == "RECEIVED":
                finish_ticket(db, ticket, "REJECTED", reason)
                auto_close_sibling_tickets(db, ticket)
                db.commit()
            return {
                "result_status": ticket.status,
                "result_reason": ticket.reason,
            }

    def _mark_manual_review_node(
        self, state: RefundState
    ) -> RefundState:
        _, reason = self._evaluate_decision(state)
        with self.session_factory() as db:
            ticket = db.get(TicketRecord, state["ticket_id"])
            if ticket is None:
                return {
                    "result_status": "MANUAL_REVIEW",
                    "result_reason": reason,
                }
            if ticket.status == "RECEIVED":
                finish_ticket(
                    db,
                    ticket,
                    "MANUAL_REVIEW",
                    reason,
                )
                db.commit()
            return {
                "result_status": ticket.status,
                "result_reason": ticket.reason,
            }

    @staticmethod
    def _await_manual_review_node(state: RefundState) -> RefundState:
        manual_review = interrupt(
            {
                "ticket_id": state["ticket_id"],
                "message": "工单等待客服人工复核",
                "order_no": state.get("order_no"),
                "amount": state.get("order_amount"),
                "reason": state.get("result_reason"),
            }
        )
        return {"manual_review": manual_review}

    def _auto_refund_node(self, state: RefundState) -> RefundState:
        decision = state.get("decision") or {}
        reason = str(decision.get("reason") or "符合自动退款条件")
        with self.session_factory() as db:
            ticket = db.get(TicketRecord, state["ticket_id"])
            if ticket is None:
                return {
                    "result_status": "FAILED",
                    "result_reason": "工单不存在",
                }
            if ticket.status == "RECEIVED":
                ticket.policy_id = decision.get("policy_id")
                execute_refund(db, ticket, reason)
                auto_close_sibling_tickets(db, ticket)
                db.commit()
            return {
                "result_status": ticket.status,
                "result_reason": ticket.reason,
            }

    def _mark_pending_node(self, state: RefundState) -> RefundState:
        decision = state.get("decision") or {}
        _, reason = self._evaluate_decision(state)
        eligibility = (state.get("tool_results") or {}).get(
            "check_refund_eligibility"
        ) or {}
        policy_id = decision.get("policy_id") or eligibility.get("policy_id")
        normalized_from_manual = (
            decision.get("action") == "manual_review"
            and eligibility.get("blocked_reason")
            == "AUTO_REFUND_LIMIT_EXCEEDED"
        )
        with self.session_factory() as db:
            ticket = db.get(TicketRecord, state["ticket_id"])
            if ticket is None:
                return {
                    "result_status": "FAILED",
                    "result_reason": "工单不存在",
                }
            if ticket.status == "RECEIVED":
                ticket.policy_id = policy_id
                if normalized_from_manual:
                    add_audit(
                        db,
                        ticket.id,
                        "ROUTING_NORMALIZED",
                        (
                            "路由校准：模型原始建议为 manual_review，"
                            "但工具结果显示仅因金额超过自动阈值，已转为待人工审批"
                        ),
                    )
                finish_ticket(
                    db,
                    ticket,
                    "PENDING_APPROVAL",
                    reason,
                )
                db.commit()
            return {
                "result_status": ticket.status,
                "result_reason": ticket.reason,
            }

    @staticmethod
    def _await_approval_node(state: RefundState) -> RefundState:
        approval = interrupt(
            {
                "ticket_id": state["ticket_id"],
                "message": "大额退款工单等待人工审批",
                "order_no": state.get("order_no"),
                "amount": state.get("order_amount"),
                "reason": state.get("result_reason"),
            }
        )
        return {"approval": approval}

    def _apply_approval_node(self, state: RefundState) -> RefundState:
        approval = state.get("approval") or {}
        choice = str(approval.get("decision") or "").strip().lower()
        approver = str(approval.get("approver") or "").strip()
        comment = str(approval.get("comment") or "")
        ticket_id = state["ticket_id"]

        with self.session_factory() as db:
            ticket = db.get(TicketRecord, ticket_id)
            if ticket is None:
                return {
                    "result_status": "FAILED",
                    "result_reason": "工单不存在",
                }

            if ticket.status == "COMPLETED":
                return {
                    "result_status": ticket.status,
                    "result_reason": ticket.reason,
                }
            if choice == "reject" and ticket.status == "REJECTED":
                return {
                    "result_status": ticket.status,
                    "result_reason": ticket.reason,
                }

            if ticket.status == "PENDING_APPROVAL":
                if not claim_pending_ticket(db, ticket_id):
                    db.rollback()
                    db.expire_all()
                    ticket = db.get(TicketRecord, ticket_id)
                else:
                    db.commit()
                    db.expire_all()
                    ticket = db.get(TicketRecord, ticket_id)

            if ticket is None or ticket.status != "PROCESSING":
                raise RuntimeError(
                    f"工单状态不允许应用审批结果：{ticket.status if ticket else '不存在'}"
                )

            if choice == "approve":
                block_reason = refund_block_reason(db, ticket)
                if block_reason is not None:
                    add_audit(
                        db,
                        ticket_id,
                        "APPROVAL_BLOCKED",
                        (
                            f"人工审批：{approver} 无法批准退款，"
                            f"系统校验结果：{block_reason}"
                        ),
                    )
                    record_approval(
                        db,
                        ticket_id=ticket_id,
                        approver=approver,
                        decision="approve_blocked",
                        comment=block_reason,
                    )
                    finish_ticket(db, ticket, "REJECTED", block_reason)
                else:
                    add_audit(
                        db,
                        ticket_id,
                        "APPROVAL_APPROVED",
                        f"人工审批：{approver} 批准，意见：{comment or '无'}",
                    )
                    record_approval(
                        db,
                        ticket_id=ticket_id,
                        approver=approver,
                        decision="approve",
                        comment=comment,
                    )
                    execute_refund(db, ticket, "人工审批通过，退款完成")
            elif choice == "reject":
                reason = comment or "人工审批驳回"
                add_audit(
                    db,
                    ticket_id,
                    "APPROVAL_REJECTED",
                    f"人工审批：{approver} 驳回，意见：{reason}",
                )
                record_approval(
                    db,
                    ticket_id=ticket_id,
                    approver=approver,
                    decision="reject",
                    comment=reason,
                )
                finish_ticket(db, ticket, "REJECTED", reason)
            else:
                raise RuntimeError(f"不支持的审批决定：{choice!r}")

            auto_close_sibling_tickets(db, ticket)
            db.commit()
            return {
                "result_status": ticket.status,
                "result_reason": ticket.reason,
            }

    def _apply_manual_review_node(self, state: RefundState) -> RefundState:
        manual_review = state.get("manual_review") or {}
        choice = str(manual_review.get("decision") or "").strip().lower()
        reviewer = str(manual_review.get("reviewer") or "").strip()
        comment = str(manual_review.get("comment") or "").strip()
        ticket_id = state["ticket_id"]

        with self.session_factory() as db:
            ticket = db.get(TicketRecord, ticket_id)
            if ticket is None:
                return {
                    "result_status": "FAILED",
                    "result_reason": "工单不存在",
                }

            if ticket.status == "COMPLETED":
                return {
                    "result_status": ticket.status,
                    "result_reason": ticket.reason,
                }
            if choice == "reject" and ticket.status == "REJECTED":
                return {
                    "result_status": ticket.status,
                    "result_reason": ticket.reason,
                }

            if ticket.status == "MANUAL_REVIEW":
                if not claim_manual_review_ticket(db, ticket_id):
                    db.rollback()
                    db.expire_all()
                    ticket = db.get(TicketRecord, ticket_id)
                else:
                    db.commit()
                    db.expire_all()
                    ticket = db.get(TicketRecord, ticket_id)

            if ticket is None or ticket.status != "PROCESSING":
                raise RuntimeError(
                    f"工单状态不允许应用人工复核结果：{ticket.status if ticket else '不存在'}"
                )

            if choice == "approve":
                block_reason = refund_block_reason(db, ticket)
                if block_reason is not None:
                    add_audit(
                        db,
                        ticket_id,
                        "MANUAL_REVIEW_BLOCKED",
                        (
                            f"人工复核：{reviewer} 无法复核通过，"
                            f"系统校验结果：{block_reason}"
                        ),
                    )
                    record_approval(
                        db,
                        ticket_id=ticket_id,
                        approver=reviewer,
                        decision="manual_approve_blocked",
                        comment=block_reason,
                    )
                    finish_ticket(db, ticket, "REJECTED", block_reason)
                else:
                    add_audit(
                        db,
                        ticket_id,
                        "MANUAL_REVIEW_APPROVED",
                        f"人工复核：{reviewer} 复核通过，意见：{comment}",
                    )
                    record_approval(
                        db,
                        ticket_id=ticket_id,
                        approver=reviewer,
                        decision="manual_approve",
                        comment=comment,
                    )
                    execute_refund(db, ticket, "人工复核通过，退款完成")
            elif choice == "reject":
                reason = comment or "人工复核拒绝"
                add_audit(
                    db,
                    ticket_id,
                    "MANUAL_REVIEW_REJECTED",
                    f"人工复核：{reviewer} 复核拒绝，意见：{reason}",
                )
                record_approval(
                    db,
                    ticket_id=ticket_id,
                    approver=reviewer,
                    decision="manual_reject",
                    comment=reason,
                )
                finish_ticket(db, ticket, "REJECTED", reason)
            else:
                raise RuntimeError(f"不支持的人工复核决定：{choice!r}")

            auto_close_sibling_tickets(db, ticket)
            db.commit()
            return {
                "result_status": ticket.status,
                "result_reason": ticket.reason,
            }

    def _build_graph(self):
        builder = StateGraph(RefundState)
        builder.add_node("prepare", self._prepare_node)
        builder.add_node("agent", self._agent_node)
        builder.add_node("finalize_rejected", self._finalize_rejected_node)
        builder.add_node("mark_manual_review", self._mark_manual_review_node)
        builder.add_node("await_manual_review", self._await_manual_review_node)
        builder.add_node("apply_manual_review", self._apply_manual_review_node)
        builder.add_node("auto_refund", self._auto_refund_node)
        builder.add_node("mark_pending", self._mark_pending_node)
        builder.add_node("await_approval", self._await_approval_node)
        builder.add_node("apply_approval", self._apply_approval_node)

        builder.add_edge(START, "prepare")
        builder.add_conditional_edges(
            "prepare",
            self._route_after_prepare,
            {
                "agent": "agent",
                "rejected": "finalize_rejected",
            },
        )
        builder.add_conditional_edges(
            "agent",
            self._route_after_agent,
            {
                "rejected": "finalize_rejected",
                "manual_review": "mark_manual_review",
                "pending_approval": "mark_pending",
                "execute_refund": "auto_refund",
            },
        )
        builder.add_edge("finalize_rejected", END)
        builder.add_edge("mark_manual_review", "await_manual_review")
        builder.add_edge("await_manual_review", "apply_manual_review")
        builder.add_edge("apply_manual_review", END)
        builder.add_edge("auto_refund", END)
        builder.add_edge("mark_pending", "await_approval")
        builder.add_edge("await_approval", "apply_approval")
        builder.add_edge("apply_approval", END)
        return builder.compile(checkpointer=self.checkpointer)


def create_sqlite_checkpointer(
    path: str | Path,
) -> tuple[SqliteSaver, sqlite3.Connection]:
    connection = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(connection), connection
