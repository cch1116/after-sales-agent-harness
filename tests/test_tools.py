from model_client import RefundContext
from tools import RefundToolBox


def make_context(order_no: str = "ORD-1001", amount: float = 32.0):
    return RefundContext(
        user_id="u1",
        order_no=order_no,
        message="还没有使用，想申请退款",
        amount=amount,
        order_status="PAID",
        order_refunded=False,
    )


def test_get_order_returns_current_order_and_records_audit(database):
    with database["Session"]() as db:
        toolbox = RefundToolBox(db, make_context())
        result = toolbox.execute("get_order", {"order_no": "ORD-1001"})

    assert result["ok"] is True
    assert result["amount"] == 32.0
    assert result["status"] == "PAID"
    assert result["refunded"] is False
    assert "get_order" in toolbox.successful_tools
    assert any("工具调用 get_order" in event for event in toolbox.audit_events)


def test_get_order_rejects_other_ticket_order(database):
    with database["Session"]() as db:
        toolbox = RefundToolBox(db, make_context())
        result = toolbox.execute("get_order", {"order_no": "ORD-1002"})

    assert result["ok"] is False
    assert result["error"] == "只能查询当前工单关联的订单"
    assert "get_order" not in toolbox.successful_tools
    assert any("失败：只能查询当前工单关联的订单" in e for e in toolbox.audit_events)


def test_search_refund_policy_ranks_unused_order_policy_first(database):
    with database["Session"]() as db:
        toolbox = RefundToolBox(db, make_context())
        result = toolbox.execute(
            "search_refund_policy",
            {"query": "商品还没有使用，想申请退款", "top_k": 2},
        )

    assert result["ok"] is True
    matches = result["matches"]
    assert matches[0]["policy_id"] == "REFUND-001"
    assert matches[0]["score"] > 0
    assert "content" in matches[0]
    assert "search_refund_policy" in toolbox.successful_tools


def test_search_refund_policy_ranks_expired_order_policy_first(database):
    with database["Session"]() as db:
        toolbox = RefundToolBox(db, make_context())
        result = toolbox.execute(
            "search_refund_policy",
            {"query": "订单已经过期，情况无法确认", "top_k": 2},
        )

    assert result["ok"] is True
    assert result["matches"][0]["policy_id"] == "REFUND-002"


def test_check_refund_eligibility_handles_small_large_and_unknown_policy(
    database,
):
    with database["Session"]() as db:
        small = RefundToolBox(db, make_context("ORD-1001", 32.0))
        small_result = small.execute(
            "check_refund_eligibility",
            {"policy_id": "REFUND-001"},
        )
        large = RefundToolBox(db, make_context("ORD-1002", 88.0))
        large_result = large.execute(
            "check_refund_eligibility",
            {"policy_id": "REFUND-001"},
        )
        manual = RefundToolBox(db, make_context("ORD-1001", 32.0))
        manual_result = manual.execute(
            "check_refund_eligibility",
            {"policy_id": "REFUND-002"},
        )
        unknown = RefundToolBox(db, make_context("ORD-1001", 32.0))
        unknown_result = unknown.execute(
            "check_refund_eligibility",
            {"policy_id": "REFUND-NOT-EXIST"},
        )

    assert small_result["eligible_for_auto_refund"] is True
    assert small_result["requires_human_approval"] is False
    assert large_result["eligible_for_auto_refund"] is False
    assert large_result["requires_human_approval"] is True
    assert manual_result["requires_human_approval"] is True
    assert unknown_result["policy_exists"] is False


def test_execute_refund_is_not_an_exposed_or_allowed_tool(database):
    with database["Session"]() as db:
        toolbox = RefundToolBox(db, make_context())
        exposed_names = {
            item["function"]["name"] for item in toolbox.schemas()
        }
        result = toolbox.execute(
            "execute_refund",
            {"ticket_id": "T-ANY"},
        )

    assert "execute_refund" not in exposed_names
    assert exposed_names == {
        "get_order",
        "search_refund_policy",
        "check_refund_eligibility",
    }
    assert result["ok"] is False
    assert "未授权工具" in result["error"]
    assert "execute_refund" not in toolbox.successful_tools


def test_invalid_tool_arguments_return_error(database):
    with database["Session"]() as db:
        toolbox = RefundToolBox(db, make_context())
        result = toolbox.execute("get_order", {})

    assert result["ok"] is False
    assert "工具参数校验失败" in result["error"]
