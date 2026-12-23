from concurrent.futures import ThreadPoolExecutor
import threading

from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app as app_module
from db_models import (
    ApprovalRecord,
    OrderRecord,
    RefundRecord,
)


def login_as(username: str, password: str) -> TestClient:
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    client.headers.update(
        {
            "Authorization": (
                f"Bearer {response.json()['access_token']}"
            )
        }
    )
    return client


def create_manual_review_ticket(
    user_client: TestClient,
    order_no: str,
    key: str,
) -> dict:
    response = user_client.post(
        "/api/tickets",
        json={
            "order_no": order_no,
            "message": "申请退款，请人工核对",
            "idempotency_key": key,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MANUAL_REVIEW"
    return body


def test_manual_review_interrupts_and_staff_approval_refunds(
    database,
):
    user_client = login_as("user1", "user123")
    staff_client = login_as("manager", "manager123")
    created = create_manual_review_ticket(
        user_client,
        "ORD-1003",
        "manual-review-approve-1",
    )
    ticket_id = created["id"]

    assert database["workflow"].get_state(ticket_id).next == (
        "await_manual_review",
    )

    forbidden = user_client.post(
        f"/api/tickets/{ticket_id}/manual-resolve",
        json={"decision": "approve", "comment": "普通用户尝试复核"},
    )
    assert forbidden.status_code == 403

    approved = staff_client.post(
        f"/api/tickets/{ticket_id}/manual-resolve",
        json={
            "decision": "approve",
            "comment": "已人工核对，用户未实际核销，同意退款",
        },
    )
    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "COMPLETED"
    assert body["refund_id"] is not None
    audit = "\n".join(body["audit"])
    assert "人工复核：客服小周 复核通过" in audit
    assert "模拟退款成功" in audit

    repeated = staff_client.post(
        f"/api/tickets/{ticket_id}/manual-resolve",
        json={
            "decision": "approve",
            "comment": "重复提交",
        },
    )
    assert repeated.status_code == 200
    assert repeated.json()["refund_id"] == body["refund_id"]

    state = database["workflow"].get_state(ticket_id)
    assert state.next == ()
    assert state.values["manual_review"]["decision"] == "approve"

    with database["Session"]() as db:
        refund_count = db.scalar(
            select(func.count()).select_from(RefundRecord)
        )
        manual_approvals = db.scalar(
            select(func.count())
            .select_from(ApprovalRecord)
            .where(ApprovalRecord.decision == "manual_approve")
        )
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1003")
        )
        assert refund_count == 1
        assert manual_approvals == 1
        assert order is not None and order.refunded is True


def test_manual_review_reject_does_not_refund(database):
    user_client = login_as("user1", "user123")
    staff_client = login_as("manager", "manager123")
    created = create_manual_review_ticket(
        user_client,
        "ORD-1004",
        "manual-review-reject-1",
    )
    ticket_id = created["id"]

    rejected = staff_client.post(
        f"/api/tickets/{ticket_id}/manual-resolve",
        json={
            "decision": "reject",
            "comment": "订单已过期且不符合退款政策",
        },
    )
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["status"] == "REJECTED"
    assert body["refund_id"] is None
    assert "人工复核：客服小周 复核拒绝" in "\n".join(body["audit"])

    repeated = staff_client.post(
        f"/api/tickets/{ticket_id}/manual-resolve",
        json={
            "decision": "reject",
            "comment": "重复驳回",
        },
    )
    assert repeated.status_code == 200
    assert repeated.json()["status"] == "REJECTED"

    with database["Session"]() as db:
        assert db.scalar(
            select(func.count()).select_from(RefundRecord)
        ) == 0
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1004")
        )
        assert order is not None and order.refunded is False
        manual_rejects = db.scalar(
            select(func.count())
            .select_from(ApprovalRecord)
            .where(ApprovalRecord.decision == "manual_reject")
        )
        assert manual_rejects == 1


def test_manual_review_requires_comment_and_valid_status(database):
    user_client = login_as("user1", "user123")
    staff_client = login_as("manager", "manager123")
    created = create_manual_review_ticket(
        user_client,
        "ORD-1003",
        "manual-review-validation-1",
    )

    blank_comment = staff_client.post(
        f"/api/tickets/{created['id']}/manual-resolve",
        json={"decision": "approve", "comment": "   "},
    )
    assert blank_comment.status_code == 422
    assert blank_comment.json()["detail"] == "复核意见不能为空"

    completed = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1001",
            "message": "未使用申请退款",
            "idempotency_key": "manual-review-not-needed-1",
        },
    ).json()
    assert completed["status"] == "COMPLETED"
    invalid = staff_client.post(
        f"/api/tickets/{completed['id']}/manual-resolve",
        json={"decision": "approve", "comment": "工单已完成不能再复核"},
    )
    assert invalid.status_code == 409
    assert invalid.json()["detail"] == "只有人工复核工单可以处理"


def test_concurrent_manual_review_approval_only_refunds_once(
    database,
):
    user_client = login_as("user1", "user123")
    staff_client = login_as("manager", "manager123")
    created = create_manual_review_ticket(
        user_client,
        "ORD-1003",
        "manual-review-concurrent-1",
    )
    ticket_id = created["id"]
    token_headers = {
        "Authorization": staff_client.headers["Authorization"]
    }
    barrier = threading.Barrier(2)

    def resolve_once(comment: str):
        local = TestClient(app_module.app, headers=token_headers)
        barrier.wait()
        return local.post(
            f"/api/tickets/{ticket_id}/manual-resolve",
            json={"decision": "approve", "comment": comment},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(resolve_once, "并发复核请求一"),
            pool.submit(resolve_once, "并发复核请求二"),
        ]
        responses = [future.result(timeout=20) for future in futures]

    assert all(response.status_code == 200 for response in responses)
    bodies = [response.json() for response in responses]
    assert all(body["status"] == "COMPLETED" for body in bodies)
    assert bodies[0]["refund_id"] == bodies[1]["refund_id"]
    with database["Session"]() as db:
        assert db.scalar(
            select(func.count()).select_from(RefundRecord)
        ) == 1


def test_same_order_manual_tickets_auto_close_after_first_resolved(
    database,
):
    user_client = login_as("user1", "user123")
    staff_client = login_as("manager", "manager123")
    first = create_manual_review_ticket(
        user_client,
        "ORD-1003",
        "manual-duplicate-first",
    )
    second = create_manual_review_ticket(
        user_client,
        "ORD-1003",
        "manual-duplicate-second",
    )

    approved_first = staff_client.post(
        f"/api/tickets/{first['id']}/manual-resolve",
        json={"decision": "approve", "comment": "第一张工单已人工核对退款"},
    )
    assert approved_first.status_code == 200
    assert approved_first.json()["status"] == "COMPLETED"

    second_detail = staff_client.get(
        f"/api/tickets/{second['id']}"
    ).json()
    assert second_detail["status"] == "AUTO_CLOSED"
    assert second_detail["order_refunded"] is True
    assert first["id"] in second_detail["reason"]
    assert any(
        "原状态 MANUAL_REVIEW 自动关闭" in line
        for line in second_detail["audit"]
    )

    blocked = staff_client.post(
        f"/api/tickets/{second['id']}/manual-resolve",
        json={"decision": "approve", "comment": "尝试再次同意退款"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "只有人工复核工单可以处理"

    still_pending = staff_client.get(
        f"/api/tickets/{second['id']}"
    ).json()
    assert still_pending["status"] == "AUTO_CLOSED"

    closed = staff_client.post(
        f"/api/tickets/{second['id']}/manual-resolve",
        json={"decision": "reject", "comment": "订单已经退款，关闭重复工单"},
    )
    assert closed.status_code == 409
    assert closed.json()["detail"] == "只有人工复核工单可以处理"

    with database["Session"]() as db:
        assert db.scalar(
            select(func.count()).select_from(RefundRecord)
        ) == 1


def test_rejecting_one_ticket_auto_closes_other_pending_ticket(
    database,
):
    user_client = login_as("user1", "user123")
    staff_client = login_as("manager", "manager123")
    first = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1008",
            "message": "第一张大额退款申请",
            "idempotency_key": "pending-duplicate-first",
        },
    ).json()
    second = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1008",
            "message": "第二张大额退款申请",
            "idempotency_key": "pending-duplicate-second",
        },
    ).json()
    assert first["status"] == "PENDING_APPROVAL"
    assert second["status"] == "PENDING_APPROVAL"

    rejected = staff_client.post(
        f"/api/tickets/{first['id']}/reject",
        json={"comment": "综合评估不符合退款条件"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "REJECTED"

    second_after = staff_client.get(
        f"/api/tickets/{second['id']}"
    ).json()
    assert second_after["status"] == "AUTO_CLOSED"
    assert first["id"] in second_after["reason"]
    assert any(
        "原状态 PENDING_APPROVAL 自动关闭" in line
        for line in second_after["audit"]
    )

    cannot_approve = staff_client.post(
        f"/api/tickets/{second['id']}/approve",
        json={"comment": "重复审批"},
    )
    assert cannot_approve.status_code == 409
    cannot_reject = staff_client.post(
        f"/api/tickets/{second['id']}/reject",
        json={"comment": "重复驳回"},
    )
    assert cannot_reject.status_code == 409
