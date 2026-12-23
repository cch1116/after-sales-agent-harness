from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app as app_module
from db_models import TicketRecord
from model_client import RefundContext
from tools import RefundToolBox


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


def test_list_skills_exposes_write_and_readonly_boundaries(database):
    raw = TestClient(app_module.app)
    assert raw.get("/api/skills").status_code == 401

    client = login_as("user1", "user123")
    skills = client.get("/api/skills").json()
    by_id = {item["skill_id"]: item for item in skills}
    assert set(by_id) == {"refund_application", "policy_consultation"}
    assert by_id["refund_application"]["mode"] == "write"
    assert set(by_id["refund_application"]["allowed_tools"]) == {
        "get_order",
        "search_refund_policy",
        "check_refund_eligibility",
    }
    assert by_id["policy_consultation"]["mode"] == "read_only"
    assert by_id["policy_consultation"]["allowed_tools"] == [
        "search_refund_policy"
    ]


def test_policy_consultation_skill_is_read_only_and_returns_references(
    database,
):
    user_client = login_as("user1", "user123")

    unused = user_client.post(
        "/api/skills/policy-consultation",
        json={"question": "商品还没有使用，想申请退款"},
    )
    assert unused.status_code == 200
    body = unused.json()
    assert body["skill_id"] == "policy_consultation"
    assert body["skill_version"] == "1.0"
    assert body["references"][0]["policy_id"] == "REFUND-001"
    assert "REFUND-001" in body["answer"]

    expired = user_client.post(
        "/api/skills/policy-consultation",
        json={"question": "订单已经过期，情况无法确认"},
    )
    assert expired.status_code == 200
    assert expired.json()["references"][0]["policy_id"] == "REFUND-002"

    unknown = user_client.post(
        "/api/skills/policy-consultation",
        json={"question": "今天天气怎么样"},
    )
    assert unknown.status_code == 200
    assert unknown.json()["references"] == []
    assert "没有检索到明确的退款政策" in unknown.json()["answer"]

    with database["Session"]() as db:
        # 只读 Skill 不应创建任何工单。
        assert db.scalar(
            select(func.count()).select_from(TicketRecord)
        ) == 0


def test_ticket_records_skill_version_and_rejects_readonly_skill(database):
    user_client = login_as("user1", "user123")
    created = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1001",
            "message": "还没有使用，申请退款",
            "idempotency_key": "skill-ticket-1",
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["skill_id"] == "refund_application"
    assert body["skill_version"] == "1.0"

    staff_client = login_as("manager", "manager123")
    detail = staff_client.get(
        f"/api/tickets/{body['id']}"
    ).json()
    assert any(
        "命中 Skill：退款申请办理（refund_application v1.0）" in line
        for line in detail["audit"]
    )

    readonly_attempt = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1001",
            "message": "用只读 Skill 创建工单",
            "idempotency_key": "skill-ticket-readonly",
            "skill_id": "policy_consultation",
        },
    )
    assert readonly_attempt.status_code == 400
    assert "只读能力" in readonly_attempt.json()["detail"]

    unknown_skill = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1001",
            "message": "未知 Skill",
            "idempotency_key": "skill-ticket-unknown",
            "skill_id": "not-exists",
        },
    )
    assert unknown_skill.status_code == 422


def test_toolbox_enforces_skill_tool_and_policy_whitelist(database):
    context = RefundContext(
        user_id="u1",
        order_no="ORD-1001",
        message="未使用申请退款",
        amount=32.0,
        order_status="PAID",
        order_refunded=False,
    )
    with database["Session"]() as db:
        toolbox = RefundToolBox(
            db,
            context,
            allowed_tools=("search_refund_policy",),
            allowed_policy_ids=("REFUND-001",),
        )
        assert [
            item["function"]["name"] for item in toolbox.schemas()
        ] == ["search_refund_policy"]

        denied = toolbox.execute("get_order", {"order_no": "ORD-1001"})
        assert denied["ok"] is False
        assert "未授权工具" in denied["error"]

        searched = toolbox.execute(
            "search_refund_policy",
            {"query": "已经过期，无法确认", "top_k": 5},
        )
        assert [
            item["policy_id"] for item in searched["matches"]
        ] == ["REFUND-001"]

        out_of_scope = toolbox.execute(
            "check_refund_eligibility",
            {"policy_id": "REFUND-002"},
        )
        assert out_of_scope["ok"] is False
        assert "未授权工具" in out_of_scope["error"]
