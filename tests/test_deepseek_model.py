import json

import httpx
import pytest
from sqlalchemy import func, select

import app as app_module
from db_models import RefundRecord
from model_client import (
    DeepSeekModelClient,
    ModelClientError,
    RefundContext,
)


def make_context() -> RefundContext:
    return RefundContext(
        user_id="u1",
        order_no="ORD-1001",
        message="我还没有使用，想申请退款",
        amount=32.0,
        order_status="PAID",
        order_refunded=False,
    )


def test_deepseek_client_sends_compatible_request_and_parses_decision():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["payload"] = json.loads(request.content.decode("utf-8"))
        content = json.dumps(
            {
                "action": "approve",
                "policy_id": "REFUND-001",
                "reason": "订单已支付且未退款，符合退款政策",
                "confidence": 0.93,
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            request=request,
            json={"choices": [{"message": {"content": content}}]},
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = DeepSeekModelClient(
            api_key="test-secret",
            base_url="https://mock.deepseek.local/v1",
            model="deepseek-chat",
            client=http_client,
            max_retries=0,
            sleep_func=lambda _: None,
        )
        decision = client.assess(make_context())

    assert decision.action == "approve"
    assert decision.policy_id == "REFUND-001"
    assert decision.confidence == 0.93
    assert seen["url"] == "https://mock.deepseek.local/v1/chat/completions"
    assert seen["authorization"] == "Bearer test-secret"
    assert seen["payload"]["model"] == "deepseek-chat"
    assert seen["payload"]["response_format"] == {"type": "json_object"}
    assert seen["payload"]["temperature"] == 0.0
    assert "REFUND-001" in seen["payload"]["messages"][0]["content"]
    assert "ORD-1001" in seen["payload"]["messages"][1]["content"]


def test_deepseek_client_retries_429_then_succeeds():
    calls = {"count": 0}
    sleeps: list[float] = []
    content = json.dumps(
        {
            "action": "manual_review",
            "policy_id": None,
            "reason": "信息不足，需要人工确认",
            "confidence": 0.6,
        },
        ensure_ascii=False,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] <= 2:
            return httpx.Response(429, request=request, json={"error": "rate limit"})
        return httpx.Response(
            200,
            request=request,
            json={"choices": [{"message": {"content": content}}]},
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = DeepSeekModelClient(
            api_key="test-secret",
            client=http_client,
            max_retries=2,
            sleep_func=sleeps.append,
        )
        decision = client.assess(make_context())

    assert decision.action == "manual_review"
    assert calls["count"] == 3
    assert sleeps == [0.5, 1.0]


def test_deepseek_client_invalid_json_fails_closed():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200,
            request=request,
            json={"choices": [{"message": {"content": "不是合法 JSON"}}]},
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = DeepSeekModelClient(
            api_key="test-secret",
            client=http_client,
            max_retries=1,
            sleep_func=lambda _: None,
        )
        with pytest.raises(ModelClientError, match="DeepSeek 模型输出解析失败"):
            client.assess(make_context())

    assert calls["count"] == 1


def tool_response(
    request: httpx.Request,
    *,
    tool_calls: list[dict] | None = None,
    content: str | None = None,
) -> httpx.Response:
    message: dict = {"role": "assistant", "content": content or ""}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        request=request,
        json={"choices": [{"message": message}]},
    )


def test_deepseek_runs_real_readonly_tool_loop_end_to_end(
    client, database, monkeypatch
):
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        requests.append(payload)
        messages = payload["messages"]
        tool_messages = [item for item in messages if item["role"] == "tool"]

        if len(tool_messages) == 0:
            return tool_response(
                request,
                tool_calls=[
                    {
                        "id": "call_order",
                        "type": "function",
                        "function": {
                            "name": "get_order",
                            "arguments": json.dumps({"order_no": "ORD-1001"}),
                        },
                    },
                    {
                        "id": "call_policy",
                        "type": "function",
                        "function": {
                            "name": "search_refund_policy",
                            "arguments": json.dumps(
                                {"query": "还没有使用，想申请退款", "top_k": 2},
                                ensure_ascii=False,
                            ),
                        },
                    },
                ],
            )
        if len(tool_messages) == 2:
            return tool_response(
                request,
                tool_calls=[
                    {
                        "id": "call_eligibility",
                        "type": "function",
                        "function": {
                            "name": "check_refund_eligibility",
                            "arguments": json.dumps({"policy_id": "REFUND-001"}),
                        },
                    }
                ],
            )

        tool_results = [
            json.loads(item["content"]) for item in tool_messages
        ]
        assert tool_results[0]["amount"] == 32.0
        assert tool_results[1]["matches"][0]["policy_id"] == "REFUND-001"
        assert tool_results[2]["eligible_for_auto_refund"] is True
        return tool_response(
            request,
            content=json.dumps(
                {
                    "action": "approve",
                    "policy_id": "REFUND-001",
                    "reason": "工具核验通过，符合退款政策",
                    "confidence": 0.96,
                },
                ensure_ascii=False,
            ),
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        model = DeepSeekModelClient(
            api_key="test-secret",
            client=http_client,
            max_retries=0,
            sleep_func=lambda _: None,
        )
        monkeypatch.setattr(app_module, "model", model)
        response = client.post(
            "/api/tickets",
            json={
                "user_id": "u1",
                "order_no": "ORD-1001",
                "message": "还没有使用，想申请退款",
                "idempotency_key": "deepseek-tools-1",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "COMPLETED"
    assert body["policy_id"] == "REFUND-001"
    assert body["refund_id"] is not None
    audit = "\n".join(body["audit"])
    assert "工具调用 get_order" in audit
    assert "工具调用 search_refund_policy" in audit
    assert "工具调用 check_refund_eligibility" in audit
    assert "模型：deepseek/deepseek-chat" in audit
    assert "模拟退款成功" in audit

    assert len(requests) == 3
    first_payload = requests[0]
    assert first_payload["tool_choice"] == "auto"
    names = {
        item["function"]["name"] for item in first_payload["tools"]
    }
    assert names == {
        "get_order",
        "search_refund_policy",
        "check_refund_eligibility",
    }
    assert "execute_refund" not in names
    assert "response_format" not in first_payload

    with database["Session"]() as db:
        refund_count = db.scalar(
            select(func.count()).select_from(RefundRecord)
        )
        assert refund_count == 1


def test_deepseek_direct_approval_without_required_tools_is_downgraded(
    client, database, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        return tool_response(
            request,
            content=json.dumps(
                {
                    "action": "approve",
                    "policy_id": "REFUND-001",
                    "reason": "没有调用工具就想直接通过",
                    "confidence": 0.99,
                },
                ensure_ascii=False,
            ),
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        model = DeepSeekModelClient(
            api_key="test-secret",
            client=http_client,
            max_retries=0,
            sleep_func=lambda _: None,
        )
        monkeypatch.setattr(app_module, "model", model)
        response = client.post(
            "/api/tickets",
            json={
                "user_id": "u1",
                "order_no": "ORD-1001",
                "message": "我想申请退款",
                "idempotency_key": "deepseek-no-tools",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MANUAL_REVIEW"
    assert body["reason"] == "模型未完成必要的工具核验"
    with database["Session"]() as db:
        refund_count = db.scalar(
            select(func.count()).select_from(RefundRecord)
        )
        assert refund_count == 0


def test_deepseek_large_refund_manual_review_is_normalized_to_pending(
    client, database, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        messages = payload["messages"]
        tool_messages = [item for item in messages if item["role"] == "tool"]

        if len(tool_messages) == 0:
            return tool_response(
                request,
                tool_calls=[
                    {
                        "id": "call_order_large",
                        "type": "function",
                        "function": {
                            "name": "get_order",
                            "arguments": json.dumps({"order_no": "ORD-1002"}),
                        },
                    },
                    {
                        "id": "call_policy_large",
                        "type": "function",
                        "function": {
                            "name": "search_refund_policy",
                            "arguments": json.dumps(
                                {
                                    "query": "订单未使用 申请退款 金额较大",
                                    "top_k": 3,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                ],
            )
        if len(tool_messages) == 2:
            return tool_response(
                request,
                tool_calls=[
                    {
                        "id": "call_eligibility_large",
                        "type": "function",
                        "function": {
                            "name": "check_refund_eligibility",
                            "arguments": json.dumps({"policy_id": "REFUND-001"}),
                        },
                    }
                ],
            )

        tool_results = [
            json.loads(item["content"]) for item in tool_messages
        ]
        assert tool_results[2]["blocked_reason"] == "AUTO_REFUND_LIMIT_EXCEEDED"
        # 复现真实 DeepSeek 的偏差：把“需要人工审批”误说成 manual_review。
        return tool_response(
            request,
            content=json.dumps(
                {
                    "action": "manual_review",
                    "policy_id": "REFUND-001",
                    "reason": "订单金额 88 元超过自动退款阈值，需转人工审批，不能自动退款。",
                    "confidence": 0.90,
                },
                ensure_ascii=False,
            ),
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        model = DeepSeekModelClient(
            api_key="test-secret",
            client=http_client,
            max_retries=0,
            sleep_func=lambda _: None,
        )
        monkeypatch.setattr(app_module, "model", model)
        response = client.post(
            "/api/tickets",
            json={
                "user_id": "u1",
                "order_no": "ORD-1002",
                "message": "订单未使用 申请退款 金额较大",
                "idempotency_key": "deepseek-large-normalized",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "PENDING_APPROVAL"
    assert body["policy_id"] == "REFUND-001"
    assert body["refund_id"] is None
    audit = "\n".join(body["audit"])
    assert "模型建议：manual_review" in audit
    assert "路由校准" in audit
    assert "已转为待人工审批" in audit

    approved = client.post(
        f"/api/tickets/{body['id']}/approve",
        json={"approver": "manager-1", "comment": "确认大额退款"},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "COMPLETED"

    with database["Session"]() as db:
        refund_count = db.scalar(
            select(func.count()).select_from(RefundRecord)
        )
        assert refund_count == 1


def test_deepseek_cannot_call_write_refund_tool(
    client, database, monkeypatch
):
    seen_tool_results: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        tool_messages = [
            item for item in payload["messages"] if item["role"] == "tool"
        ]
        if not tool_messages:
            return tool_response(
                request,
                tool_calls=[
                    {
                        "id": "call_forbidden",
                        "type": "function",
                        "function": {
                            "name": "execute_refund",
                            "arguments": json.dumps(
                                {"ticket_id": "T-FAKE", "amount": 32}
                            ),
                        },
                    }
                ],
            )
        seen_tool_results.extend(
            json.loads(item["content"]) for item in tool_messages
        )
        return tool_response(
            request,
            content=json.dumps(
                {
                    "action": "manual_review",
                    "policy_id": None,
                    "reason": "工具调用被拒绝，转人工",
                    "confidence": 0.99,
                },
                ensure_ascii=False,
            ),
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        model = DeepSeekModelClient(
            api_key="test-secret",
            client=http_client,
            max_retries=0,
            sleep_func=lambda _: None,
        )
        monkeypatch.setattr(app_module, "model", model)
        response = client.post(
            "/api/tickets",
            json={
                "user_id": "u1",
                "order_no": "ORD-1001",
                "message": "我想申请退款",
                "idempotency_key": "deepseek-forbidden-tool",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "MANUAL_REVIEW"
    assert any("未授权工具" in line for line in body["audit"])
    assert any(
        item["ok"] is False and "未授权工具" in item["error"]
        for item in seen_tool_results
    )
    with database["Session"]() as db:
        refund_count = db.scalar(
            select(func.count()).select_from(RefundRecord)
        )
        assert refund_count == 0
