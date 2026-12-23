from fastapi.testclient import TestClient

import app as app_module
from db_models import AuditLogRecord


def login_as(username: str, password: str) -> TestClient:
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    body = response.json()
    client.headers.update(
        {"Authorization": f"Bearer {body['access_token']}"}
    )
    return client


def test_login_page_and_protected_endpoints_require_authentication(
    database,
):
    raw = TestClient(app_module.app)
    page = raw.get("/login")
    assert page.status_code == 200
    assert "欢迎登录" in page.text
    assert "user1 / user123" in page.text
    assert "manager / manager123" in page.text

    assert raw.get("/api/orders").status_code == 401
    assert raw.get("/api/tickets").status_code == 401
    assert (
        raw.post(
            "/api/tickets",
            json={
                "order_no": "ORD-1001",
                "message": "我想退款",
                "idempotency_key": "no-auth-1",
            },
        ).status_code
        == 401
    )

    bad_login = raw.post(
        "/api/auth/login",
        json={"username": "user1", "password": "wrong-password"},
    )
    assert bad_login.status_code == 401
    assert bad_login.json()["detail"] == "用户名或密码错误"


def test_user_can_only_submit_and_cannot_approve(database):
    user_client = login_as("user1", "user123")
    me = user_client.get("/api/auth/me").json()
    assert me["username"] == "user1"
    assert me["role"] == "user"
    assert me["user_id"] == "u1"

    orders = user_client.get("/api/orders")
    assert orders.status_code == 200
    assert len(orders.json()) == 8
    assert user_client.get("/api/orders?user_id=u2").status_code == 403

    created = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1002",
            "message": "我想申请退款",
            "idempotency_key": "user-role-ticket-1",
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["user_id"] == "u1"
    assert body["status"] == "PENDING_APPROVAL"

    forbidden = user_client.post(
        f"/api/tickets/{body['id']}/approve",
        json={"comment": "普通用户尝试审批"},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "只有客服或管理员可以执行审批操作"


def test_staff_identity_is_used_for_approval_and_can_see_all_tickets(
    database,
):
    user_client = login_as("user1", "user123")
    created = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1005",
            "message": "大额订单申请退款",
            "idempotency_key": "staff-role-ticket-1",
        },
    ).json()
    assert created["status"] == "PENDING_APPROVAL"

    staff_client = login_as("manager", "manager123")
    staff = staff_client.get("/api/auth/me").json()
    assert staff["role"] == "staff"
    assert staff["display_name"] == "客服小周"

    listed = staff_client.get("/api/tickets").json()
    assert any(ticket["id"] == created["id"] for ticket in listed)

    approved = staff_client.post(
        f"/api/tickets/{created['id']}/approve",
        json={
            "approver": "伪造审批人",
            "comment": "客服确认可以退款",
        },
    )
    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "COMPLETED"
    audit = "\n".join(body["audit"])
    assert "人工审批：客服小周 批准" in audit
    assert "伪造审批人" not in audit


def test_user_audit_hides_internal_tool_events_but_staff_sees_them(
    database,
):
    user_client = login_as("user1", "user123")
    created = user_client.post(
        "/api/tickets",
        json={
            "order_no": "ORD-1001",
            "message": "未使用申请退款",
            "idempotency_key": "audit-visibility-1",
        },
    ).json()
    with database["Session"]() as db:
        db.add(
            AuditLogRecord(
                ticket_id=created["id"],
                event="TOOL_CALL",
                message="工具调用 get_order({'order_no': 'ORD-1001'}) 成功",
            )
        )
        db.add(
            AuditLogRecord(
                ticket_id=created["id"],
                event="ROUTING_NORMALIZED",
                message="路由校准：内部路由说明",
            )
        )
        db.commit()

    user_detail = user_client.get(
        f"/api/tickets/{created['id']}"
    ).json()
    user_audit = "\n".join(user_detail["audit"])
    assert "工单已受理" in user_audit
    assert "工具调用" not in user_audit
    assert "路由校准" not in user_audit

    user_list_audit = "\n".join(
        line
        for ticket in user_client.get("/api/tickets").json()
        for line in ticket["audit"]
    )
    assert "工具调用" not in user_list_audit
    assert "路由校准" not in user_list_audit

    admin_client = login_as("admin", "admin123")
    admin_detail = admin_client.get(
        f"/api/tickets/{created['id']}"
    ).json()
    admin_audit = "\n".join(admin_detail["audit"])
    assert "工具调用 get_order" in admin_audit
    assert "路由校准" in admin_audit
