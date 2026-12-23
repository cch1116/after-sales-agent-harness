def test_user_and_admin_pages_are_served(client):
    login = client.get("/login")
    assert login.status_code == 200
    assert "欢迎登录" in login.text
    assert "/static/auth.js" in login.text

    home = client.get("/")
    assert home.status_code == 200
    assert "售后退款中心" in home.text
    assert "申请售后退款" in home.text
    assert "/static/user.js" in home.text

    admin = client.get("/admin")
    assert admin.status_code == 200
    assert "客服审批台" in admin.text
    assert "退款工单审批" in admin.text
    assert "/static/admin.js" in admin.text

    assert client.get("/static/styles.css").status_code == 200
    user_js = client.get("/static/user.js")
    assert user_js.status_code == 200
    assert "no-store" in user_js.headers["cache-control"]
    admin_js = client.get("/static/admin.js")
    assert admin_js.status_code == 200
    assert "no-store" in admin_js.headers["cache-control"]


def test_ticket_list_supports_status_filter(client):
    small = client.post(
        "/api/tickets",
        json={
            "user_id": "u1",
            "order_no": "ORD-1001",
            "message": "还没有使用，想申请退款",
            "idempotency_key": "web-small-1",
        },
    ).json()
    large = client.post(
        "/api/tickets",
        json={
            "user_id": "u1",
            "order_no": "ORD-1002",
            "message": "我想申请退款",
            "idempotency_key": "web-large-1",
        },
    ).json()

    all_tickets = client.get("/api/tickets").json()
    assert {item["id"] for item in all_tickets} == {
        small["id"],
        large["id"],
    }
    assert all(item["created_at"] for item in all_tickets)
    assert all(item["order_amount"] is not None for item in all_tickets)

    pending = client.get(
        "/api/tickets?status=PENDING_APPROVAL"
    ).json()
    assert [item["id"] for item in pending] == [large["id"]]

    completed = client.get("/api/tickets?status=COMPLETED").json()
    assert [item["id"] for item in completed] == [small["id"]]


def test_orders_api_returns_realistic_demo_orders(client):
    response = client.get("/api/orders?user_id=u1")
    assert response.status_code == 200
    orders = response.json()
    assert len(orders) == 8
    by_no = {item["order_no"]: item for item in orders}

    assert by_no["ORD-1001"]["title"] == "双人火锅套餐"
    assert by_no["ORD-1001"]["shop_name"] == "沸腾里火锅"
    assert by_no["ORD-1001"]["can_submit"] is True
    assert by_no["ORD-1003"]["used"] is True
    assert by_no["ORD-1003"]["requires_manual_review"] is True
    assert by_no["ORD-1004"]["expired"] is True
    assert by_no["ORD-1004"]["requires_manual_review"] is True
    assert by_no["ORD-1006"]["refunded"] is True
    assert by_no["ORD-1006"]["can_submit"] is False
    assert by_no["ORD-1005"]["amount"] == 128.0
    assert by_no["ORD-1008"]["amount"] == 168.0

    assert client.get("/api/orders?user_id=nobody").json() == []


def test_used_and_expired_orders_always_go_to_manual_review(client):
    used = client.post(
        "/api/tickets",
        json={
            "user_id": "u1",
            "order_no": "ORD-1003",
            "message": "我使用了，但是想申请退款",
            "idempotency_key": "used-order-1",
        },
    ).json()
    expired = client.post(
        "/api/tickets",
        json={
            "user_id": "u1",
            "order_no": "ORD-1004",
            "message": "这张票已经过期了，还能退吗",
            "idempotency_key": "expired-order-1",
        },
    ).json()

    assert used["status"] == "MANUAL_REVIEW"
    assert used["reason"] == "订单已使用，需要人工复核"
    assert used["refund_id"] is None
    assert expired["status"] == "MANUAL_REVIEW"
    assert expired["reason"] == "订单已过期，需要人工复核"
    assert expired["refund_id"] is None

    refunded_orders = client.post(
        "/api/tickets",
        json={
            "user_id": "u1",
            "order_no": "ORD-1006",
            "message": "我想再次申请退款",
            "idempotency_key": "refunded-order-1",
        },
    ).json()
    assert refunded_orders["status"] == "REJECTED"
    assert refunded_orders["reason"] == "订单状态不允许退款"
