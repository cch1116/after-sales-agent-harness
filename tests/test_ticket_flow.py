from concurrent.futures import ThreadPoolExecutor
import threading

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

import app as app_module
from database import create_db_engine, get_db, init_db
from db_models import (
    ApprovalRecord,
    AuditLogRecord,
    OrderRecord,
    RefundRecord,
    TicketRecord,
)
from model_client import ModelClientError, RefundDecision


def make_request(
    order_no: str,
    *,
    user_id: str = "u1",
    key: str = "key-1",
    message: str = "我想申请退款",
):
    return {
        "user_id": user_id,
        "order_no": order_no,
        "message": message,
        "idempotency_key": key,
    }


def row_count(db, model) -> int:
    return db.scalar(select(func.count()).select_from(model))


def test_small_refund_is_completed(client, database):
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-1001"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "COMPLETED"
    assert body["refund_id"] is not None
    assert body["policy_id"] == "REFUND-001"

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 1
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1001")
        )
        assert order is not None and order.refunded is True


def test_large_refund_needs_approval(client, database):
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-1002"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "PENDING_APPROVAL"
    assert body["refund_id"] is None

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1002")
        )
        assert order is not None and order.refunded is False


def test_duplicate_request_only_refunds_once(client, database):
    payload = make_request("ORD-1001", key="same-key")

    first = client.post("/api/tickets", json=payload).json()
    second = client.post("/api/tickets", json=payload).json()

    assert first["id"] == second["id"]
    with database["Session"]() as db:
        assert row_count(db, TicketRecord) == 1
        assert row_count(db, RefundRecord) == 1


def test_same_idempotency_key_with_different_payload_is_rejected(
    client, database
):
    first = client.post(
        "/api/tickets",
        json=make_request("ORD-1001", key="same-key"),
    )
    assert first.status_code == 200

    second = client.post(
        "/api/tickets",
        json=make_request(
            "ORD-1002",
            key="same-key",
            message="换一个退款请求",
        ),
    )

    assert second.status_code == 409
    assert second.json()["detail"] == "幂等键已用于其他请求"
    with database["Session"]() as db:
        assert row_count(db, TicketRecord) == 1


def test_pending_ticket_can_be_approved(client, database):
    created = client.post(
        "/api/tickets",
        json=make_request("ORD-1002", key="approve-1"),
    )
    ticket_id = created.json()["id"]

    response = client.post(
        f"/api/tickets/{ticket_id}/approve",
        json={"approver": "manager-1", "comment": "同意退款"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "COMPLETED"
    assert body["refund_id"] is not None
    assert any("人工审批：系统管理员 批准" in line for line in body["audit"])

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 1
        assert row_count(db, ApprovalRecord) == 1
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1002")
        )
        assert order is not None and order.refunded is True


def test_repeated_approval_does_not_refund_twice(client, database):
    created = client.post(
        "/api/tickets",
        json=make_request("ORD-1002", key="approve-once"),
    ).json()
    ticket_id = created["id"]
    payload = {"approver": "manager-1", "comment": "同意退款"}

    first = client.post(
        f"/api/tickets/{ticket_id}/approve",
        json=payload,
    ).json()
    second = client.post(
        f"/api/tickets/{ticket_id}/approve",
        json=payload,
    ).json()

    assert first["status"] == "COMPLETED"
    assert second["refund_id"] == first["refund_id"]
    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 1
        assert row_count(db, ApprovalRecord) == 1


def test_pending_ticket_can_be_rejected(client, database):
    created = client.post(
        "/api/tickets",
        json=make_request("ORD-1002", key="reject-1"),
    ).json()
    ticket_id = created["id"]

    response = client.post(
        f"/api/tickets/{ticket_id}/reject",
        json={
            "approver": "manager-1",
            "comment": "订单已核销，不符合退款政策",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "REJECTED"
    assert body["refund_id"] is None
    assert any("人工审批：系统管理员 驳回" in line for line in body["audit"])

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0
        assert row_count(db, ApprovalRecord) == 1
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1002")
        )
        assert order is not None and order.refunded is False


def test_manual_review_ticket_cannot_be_approved(client):
    created = client.post(
        "/api/tickets",
        json=make_request(
            "ORD-1001",
            key="manual-1",
            message="这张券已经过期，还能退吗",
        ),
    ).json()
    assert created["status"] == "MANUAL_REVIEW"

    response = client.post(
        f"/api/tickets/{created['id']}/approve",
        json={"approver": "manager-1", "comment": "尝试批准"},
    )

    assert response.status_code == 409


def test_unknown_order_is_rejected_and_unknown_ticket_returns_404(
    client, database
):
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-NOT-EXIST", key="unknown-order-1"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "REJECTED"
    assert body["reason"] == "订单不存在"
    assert body["refund_id"] is None

    missing = client.get("/api/tickets/T-NOT-EXIST")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "工单不存在"

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0


def test_second_ticket_for_refunded_order_is_rejected(client, database):
    first = client.post(
        "/api/tickets",
        json=make_request("ORD-1001", key="refund-first"),
    )
    assert first.json()["status"] == "COMPLETED"

    second = client.post(
        "/api/tickets",
        json=make_request("ORD-1001", key="refund-second"),
    )

    assert second.status_code == 200
    assert second.json()["status"] == "REJECTED"
    assert second.json()["reason"] == "订单状态不允许退款"
    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 1


def test_ticket_persists_after_database_engine_restart(client, database):
    created = client.post(
        "/api/tickets",
        json=make_request("ORD-1002", key="restart-1"),
    ).json()
    ticket_id = created["id"]

    # 模拟服务重启：销毁旧引擎，重新创建引擎和会话工厂。
    database["engine"].dispose()
    restarted_engine = create_db_engine(database["url"])
    init_db(bind=restarted_engine)
    restarted_session = sessionmaker(
        bind=restarted_engine,
        autoflush=False,
        expire_on_commit=False,
    )

    def restarted_get_db():
        db = restarted_session()
        try:
            yield db
        finally:
            db.close()

    app_module.app.dependency_overrides[get_db] = restarted_get_db
    restarted_client = TestClient(app_module.app)
    restarted_client.headers.update(dict(client.headers))
    response = restarted_client.get(f"/api/tickets/{ticket_id}")

    assert response.status_code == 200
    assert response.json()["id"] == ticket_id
    assert response.json()["status"] == "PENDING_APPROVAL"
    restarted_engine.dispose()


def test_concurrent_approval_only_creates_one_refund(client, database):
    created = client.post(
        "/api/tickets",
        json=make_request("ORD-1002", key="concurrent-approve"),
    ).json()
    ticket_id = created["id"]
    barrier = threading.Barrier(2)

    def approve_once(approver: str):
        local_client = TestClient(app_module.app)
        local_client.headers.update(dict(client.headers))
        barrier.wait()
        return local_client.post(
            f"/api/tickets/{ticket_id}/approve",
            json={"approver": approver, "comment": "并发审批测试"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(approve_once, "manager-1"),
            pool.submit(approve_once, "manager-2"),
        ]
        responses = [future.result(timeout=15) for future in futures]

    assert all(response.status_code == 200 for response in responses)
    bodies = [response.json() for response in responses]
    assert all(body["status"] == "COMPLETED" for body in bodies)
    assert bodies[0]["refund_id"] == bodies[1]["refund_id"]

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 1
        assert row_count(db, ApprovalRecord) == 1
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1002")
        )
        assert order is not None and order.refunded is True
        assert row_count(db, AuditLogRecord) >= 5


def test_model_failure_falls_back_to_manual_review(
    client, database, monkeypatch
):
    class FailingModel:
        provider_name = "deepseek"
        model_name = "deepseek-chat"

        def assess(self, context, tools=None):
            raise ModelClientError("模拟 DeepSeek 超时")

    monkeypatch.setattr(app_module, "model", FailingModel())
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-1001", key="model-failure"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MANUAL_REVIEW"
    assert body["reason"] == "模型调用失败，转人工复核"
    assert any("模拟 DeepSeek 超时" in line for line in body["audit"])

    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1001")
        )
        assert order is not None and order.refunded is False


def test_model_unknown_policy_falls_back_to_manual_review(
    client, database, monkeypatch
):
    class UnknownPolicyModel:
        provider_name = "deepseek"
        model_name = "deepseek-chat"

        def assess(self, context, tools=None):
            return RefundDecision(
                action="approve",
                policy_id="REFUND-NOT-EXIST",
                reason="模型编造了一个政策",
                confidence=0.95,
            )

    monkeypatch.setattr(app_module, "model", UnknownPolicyModel())
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-1001", key="unknown-policy"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MANUAL_REVIEW"
    assert body["reason"] == "模型引用了不存在的退款政策"
    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0


def test_model_policy_that_does_not_allow_auto_refund_is_downgraded(
    client, database, monkeypatch
):
    class WrongPolicyModel:
        provider_name = "deepseek"
        model_name = "deepseek-chat"

        def assess(self, context, tools=None):
            return RefundDecision(
                action="approve",
                policy_id="REFUND-002",
                reason="模型选择了不支持自动退款的政策",
                confidence=0.90,
            )

    monkeypatch.setattr(app_module, "model", WrongPolicyModel())
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-1001", key="wrong-policy"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MANUAL_REVIEW"
    assert body["reason"] == "模型引用的政策不支持自动退款"
    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0


def test_backend_threshold_overrides_model_approval(
    client, database, monkeypatch
):
    class ApprovingModel:
        provider_name = "deepseek"
        model_name = "deepseek-chat"

        def assess(self, context, tools=None):
            return RefundDecision(
                action="approve",
                policy_id="REFUND-001",
                reason="模型建议同意退款",
                confidence=0.99,
            )

    monkeypatch.setattr(app_module, "model", ApprovingModel())
    response = client.post(
        "/api/tickets",
        json=make_request("ORD-1002", key="large-model-approve"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "PENDING_APPROVAL"
    assert body["refund_id"] is None
    assert body["policy_id"] == "REFUND-001"
    with database["Session"]() as db:
        assert row_count(db, RefundRecord) == 0
