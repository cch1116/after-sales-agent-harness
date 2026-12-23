from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from db_models import (
    ApprovalRecord,
    AuditLogRecord,
    OrderRecord,
    RefundRecord,
    TicketRecord,
    utc_now,
)


def add_audit(
    db: Session,
    ticket_id: str,
    event: str,
    message: str,
) -> None:
    db.add(
        AuditLogRecord(
            ticket_id=ticket_id,
            event=event,
            message=message,
        )
    )


def finish_ticket(
    db: Session,
    ticket: TicketRecord,
    status: str,
    reason: str,
    *,
    event: str = "STATUS_CHANGED",
    audit_message: str | None = None,
) -> None:
    ticket.status = status
    ticket.reason = reason
    ticket.updated_at = utc_now()
    ticket.version += 1
    add_audit(
        db,
        ticket.id,
        event,
        audit_message or f"状态变更为 {status}：{reason}",
    )


def refund_block_reason(db: Session, ticket: TicketRecord) -> str | None:
    order = db.scalar(
        select(OrderRecord).where(OrderRecord.order_no == ticket.order_no)
    )
    if order is None:
        return "订单不存在"
    if order.user_id != ticket.user_id:
        return "无权操作该订单"
    if order.refunded:
        return "订单已经退款"
    if order.status != "PAID":
        return "订单状态不允许退款"
    return None


def recover_stale_processing_tickets(db: Session) -> int:
    """服务启动时恢复上次异常中断在 PROCESSING 的工单。"""
    processing_tickets = db.scalars(
        select(TicketRecord).where(TicketRecord.status == "PROCESSING")
    ).all()
    recovered = 0
    for ticket in processing_tickets:
        last_status = db.scalar(
            select(AuditLogRecord)
            .where(
                AuditLogRecord.ticket_id == ticket.id,
                AuditLogRecord.event == "STATUS_CHANGED",
            )
            .order_by(AuditLogRecord.id.desc())
            .limit(1)
        )
        last_message = last_status.message if last_status is not None else ""
        if "PENDING_APPROVAL" in last_message:
            restored_status = "PENDING_APPROVAL"
        else:
            restored_status = "MANUAL_REVIEW"
        ticket.status = restored_status
        ticket.updated_at = utc_now()
        ticket.version += 1
        add_audit(
            db,
            ticket.id,
            "STALE_PROCESSING_RECOVERED",
            f"检测到异常中断的处理中状态，已恢复到 {restored_status}",
        )
        recovered += 1
    return recovered


OPEN_SIBLING_STATUSES = (
    "RECEIVED",
    "PENDING_APPROVAL",
    "MANUAL_REVIEW",
)


def auto_close_sibling_tickets(
    db: Session,
    source_ticket: TicketRecord,
) -> list[str]:
    """同订单已有工单处理结束后，自动关闭其余未处理工单。"""
    siblings = db.scalars(
        select(TicketRecord).where(
            TicketRecord.order_no == source_ticket.order_no,
            TicketRecord.id != source_ticket.id,
            TicketRecord.status.in_(OPEN_SIBLING_STATUSES),
        )
    ).all()
    closed_ids: list[str] = []
    for sibling in siblings:
        previous_status = sibling.status
        reason = (
            f"同一订单已由工单 {source_ticket.id} 处理，本工单自动关闭"
        )
        sibling.status = "AUTO_CLOSED"
        sibling.reason = reason
        sibling.updated_at = utc_now()
        sibling.version += 1
        add_audit(
            db,
            sibling.id,
            "AUTO_CLOSED_DUPLICATE",
            (
                f"同一订单已由工单 {source_ticket.id} 处理，"
                f"原状态 {previous_status} 自动关闭"
            ),
        )
        closed_ids.append(sibling.id)
    return closed_ids


def reconcile_duplicate_open_tickets(db: Session) -> int:
    """启动时清理历史遗留：已有终态工单的订单，其未处理重复工单自动关闭。"""
    order_numbers = db.scalars(
        select(TicketRecord.order_no)
        .where(TicketRecord.status.in_(("COMPLETED", "REJECTED")))
        .distinct()
    ).all()
    closed_count = 0
    for order_no in order_numbers:
        handled = db.scalar(
            select(TicketRecord)
            .where(
                TicketRecord.order_no == order_no,
                TicketRecord.status == "COMPLETED",
            )
            .order_by(
                TicketRecord.updated_at.desc(),
                TicketRecord.created_at.desc(),
            )
            .limit(1)
        )
        if handled is None:
            handled = db.scalar(
                select(TicketRecord)
                .where(
                    TicketRecord.order_no == order_no,
                    TicketRecord.status == "REJECTED",
                )
                .order_by(
                    TicketRecord.updated_at.desc(),
                    TicketRecord.created_at.desc(),
                )
                .limit(1)
            )
        if handled is None:
            continue
        closed_count += len(auto_close_sibling_tickets(db, handled))
    return closed_count


def execute_refund(
    db: Session,
    ticket: TicketRecord,
    success_reason: str,
) -> None:
    order = db.scalar(
        select(OrderRecord).where(OrderRecord.order_no == ticket.order_no)
    )
    if order is None:
        finish_ticket(db, ticket, "REJECTED", "订单不存在")
        return
    if order.user_id != ticket.user_id:
        finish_ticket(db, ticket, "REJECTED", "无权操作该订单")
        return

    refund = db.scalar(
        select(RefundRecord).where(RefundRecord.ticket_id == ticket.id)
    )
    if refund is not None:
        ticket.refund_id = refund.refund_id
        finish_ticket(db, ticket, "COMPLETED", success_reason)
        return

    if order.status != "PAID":
        finish_ticket(db, ticket, "REJECTED", "订单状态不允许退款")
        return

    claim_order = db.execute(
        update(OrderRecord)
        .where(
            OrderRecord.id == order.id,
            OrderRecord.status == "PAID",
            OrderRecord.refunded.is_(False),
        )
        .values(
            refunded=True,
            version=OrderRecord.version + 1,
        )
        .execution_options(synchronize_session=False)
    )
    if claim_order.rowcount != 1:
        db.expire(order)
        db.refresh(order)
        reason = "订单已经退款" if order.refunded else "订单状态不允许退款"
        finish_ticket(db, ticket, "REJECTED", reason)
        return

    refund_id = f"R-{uuid4().hex[:12]}"
    refund = RefundRecord(
        refund_id=refund_id,
        ticket_id=ticket.id,
        order_no=order.order_no,
        amount=order.amount,
        refund_key=f"refund:{ticket.id}",
    )
    db.add(refund)
    db.flush()
    add_audit(
        db,
        ticket.id,
        "REFUND_SUCCEEDED",
        f"模拟退款成功：{refund_id}，金额 {order.amount:g} 元",
    )
    ticket.refund_id = refund_id
    finish_ticket(db, ticket, "COMPLETED", success_reason)


def claim_pending_ticket(db: Session, ticket_id: str) -> bool:
    result = db.execute(
        update(TicketRecord)
        .where(
            TicketRecord.id == ticket_id,
            TicketRecord.status == "PENDING_APPROVAL",
        )
        .values(
            status="PROCESSING",
            updated_at=utc_now(),
            version=TicketRecord.version + 1,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def claim_manual_review_ticket(db: Session, ticket_id: str) -> bool:
    result = db.execute(
        update(TicketRecord)
        .where(
            TicketRecord.id == ticket_id,
            TicketRecord.status == "MANUAL_REVIEW",
        )
        .values(
            status="PROCESSING",
            updated_at=utc_now(),
            version=TicketRecord.version + 1,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def record_approval(
    db: Session,
    *,
    ticket_id: str,
    approver: str,
    decision: str,
    comment: str,
) -> None:
    db.add(
        ApprovalRecord(
            ticket_id=ticket_id,
            approver=approver,
            decision=decision,
            comment=comment,
        )
    )
