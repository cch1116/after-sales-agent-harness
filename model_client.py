from __future__ import annotations

from dataclasses import dataclass
import json
import os
import time
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from tools import RefundToolBox


class ModelClientError(RuntimeError):
    """模型配置或调用失败。"""


@dataclass(frozen=True)
class RefundContext:
    """模型判断一笔退款时能看到的受控上下文。"""

    user_id: str
    order_no: str
    message: str
    amount: float
    order_status: str
    order_refunded: bool
    order_used: bool = False
    order_expired: bool = False
    skill_id: str = "refund_application"
    skill_version: str = "1.0"


class RefundDecision(BaseModel):
    """模型给出的结构化退款建议。"""

    model_config = ConfigDict(title="退款决策")

    action: Literal["approve", "reject", "manual_review"] = Field(
        description="处理建议：同意、拒绝或人工复核"
    )
    policy_id: str | None = Field(default=None, description="政策依据编号")
    reason: str = Field(description="判断原因")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0, description="置信度")


class ModelClient(Protocol):
    provider_name: str
    model_name: str
    requires_tool_calls: bool

    def assess(
        self,
        context: RefundContext,
        tools: "RefundToolBox | None" = None,
    ) -> RefundDecision:
        ...


class FakeModelClient:
    """固定规则模型，用于单元测试和离线演示。"""

    provider_name = "fake"
    model_name = "fake-rule"
    requires_tool_calls = False

    def assess(
        self,
        context: RefundContext,
        tools: "RefundToolBox | None" = None,
    ) -> RefundDecision:
        if "过期" in context.message:
            return RefundDecision(
                action="manual_review",
                reason="需要人工核对是否超过退款期限",
                confidence=0.99,
            )

        return RefundDecision(
            action="approve",
            policy_id="REFUND-001",
            reason="订单已支付且未退款，符合退款政策",
            confidence=0.99,
        )


SYSTEM_PROMPT = """
你是售后退款工单的辅助决策 Agent。你只能根据工具返回的真实订单事实和退款政策提出建议，
不得编造政策、订单状态、用户信息或工具执行结果。

在给出最终建议前，必须完成以下工具核验：
1. 调用 get_order 查询当前工单关联订单。
2. 调用 search_refund_policy，根据用户诉求检索候选退款政策。
3. 对准备引用的政策调用 check_refund_eligibility，核对当前订单是否符合条件。
4. 完成工具核验后，只输出一个合法 JSON 对象，不要输出 Markdown。

最终 JSON 必须包含：
{
  "action": "approve | reject | manual_review",
  "policy_id": "引用的政策编号，无法判断时为 null",
  "reason": "简洁的中文判断理由",
  "confidence": 0.0
}

判断要求：
1. 订单事实清楚、符合 REFUND-001 时，action 返回 approve，policy_id 返回 REFUND-001。
2. 明确不符合政策时，action 返回 reject，并引用对应政策。
3. 如果 check_refund_eligibility 返回 blocked_reason=AUTO_REFUND_LIMIT_EXCEEDED，说明订单和政策本身允许退款，只是金额超过自动退款阈值；这种情况下仍返回 action=approve、policy_id=REFUND-001，后端会自动转入 PENDING_APPROVAL，不要返回 manual_review。
4. 只有信息不足、涉及过期/已核销/无法确认、订单状态不允许、政策不支持自动退款、工具失败或无法找到明确政策时，才返回 action=manual_review。
5. 金额阈值、人工审批、幂等和退款执行由后端 Harness 控制，你不能直接执行退款。
""".strip()


class DeepSeekModelClient:
    """DeepSeek OpenAI 兼容工具调用适配器。"""

    provider_name = "deepseek"
    requires_tool_calls = True

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout_seconds: float = 20.0,
        max_retries: int = 2,
        max_tool_rounds: int = 4,
        client: httpx.Client | None = None,
        sleep_func: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key.strip():
            raise ModelClientError("DEEPSEEK_API_KEY 未配置")
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model_name = model
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(0, max_retries)
        self.max_tool_rounds = max(0, max_tool_rounds)
        self._client = client or httpx.Client(timeout=timeout_seconds)
        self._sleep = sleep_func

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    @staticmethod
    def _initial_messages(context: RefundContext) -> list[dict[str, Any]]:
        order_and_request = {
            "user_id": context.user_id,
            "order_no": context.order_no,
            "message": context.message,
            "ticket_order_amount_hint": context.amount,
            "ticket_order_status_hint": context.order_status,
            "ticket_order_refunded_hint": context.order_refunded,
            "ticket_order_used_hint": context.order_used,
            "ticket_order_expired_hint": context.order_expired,
            "skill_id": context.skill_id,
            "skill_version": context.skill_version,
        }
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(order_and_request, ensure_ascii=False),
            },
        ]

    def _build_payload(
        self,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": 768,
            "stream": False,
        }
        if tool_schemas:
            payload["tools"] = tool_schemas
            payload["tool_choice"] = "auto"
        else:
            payload["response_format"] = {"type": "json_object"}
        return payload

    @staticmethod
    def _extract_json(content: str) -> str:
        text = (content or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines:
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()

        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end < start:
            raise ValueError("模型没有返回 JSON 对象")
        return text[start : end + 1]

    @staticmethod
    def _is_retryable_status(status_code: int) -> bool:
        return status_code == 429 or status_code >= 500

    def _post_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.post(
                    self.endpoint,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout_seconds,
                )
                if self._is_retryable_status(response.status_code):
                    raise httpx.HTTPStatusError(
                        f"DeepSeek 返回可重试状态码 {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                data = response.json()
                message = data["choices"][0]["message"]
                if not isinstance(message, dict):
                    raise TypeError("DeepSeek 响应缺少 message 对象")
                return message
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.HTTPStatusError,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
            ) as exc:
                last_error = exc
                if isinstance(exc, httpx.HTTPStatusError):
                    status_code = exc.response.status_code
                    if not self._is_retryable_status(status_code):
                        break
                if attempt < self.max_retries:
                    self._sleep(0.5 * (2**attempt))

        raise ModelClientError(
            f"DeepSeek 模型调用失败：{last_error}"
        ) from last_error

    def _execute_tool_call(
        self,
        tools: "RefundToolBox",
        tool_call: dict[str, Any],
        fallback_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        normalized_call = dict(tool_call)
        normalized_call["id"] = normalized_call.get("id") or fallback_id
        function = normalized_call.get("function") or {}
        name = str(function.get("name") or "")
        raw_arguments = function.get("arguments")
        if raw_arguments is None or raw_arguments == "":
            raw_arguments = "{}"

        if isinstance(raw_arguments, str):
            try:
                arguments = json.loads(raw_arguments)
                if not isinstance(arguments, dict):
                    raise ValueError("参数必须是 JSON 对象")
            except (json.JSONDecodeError, ValueError):
                result = tools.record_invalid_arguments(
                    name,
                    raw_arguments,
                    "工具参数不是合法 JSON 对象",
                )
            else:
                result = tools.execute(name, arguments)
        elif isinstance(raw_arguments, dict):
            result = tools.execute(name, raw_arguments)
        else:
            result = tools.record_invalid_arguments(
                name,
                str(raw_arguments),
                "工具参数类型不合法",
            )

        return normalized_call, result

    def assess(
        self,
        context: RefundContext,
        tools: "RefundToolBox | None" = None,
    ) -> RefundDecision:
        messages = self._initial_messages(context)
        tool_schemas = tools.schemas() if tools is not None else None
        tool_rounds = 0

        while True:
            payload = self._build_payload(messages, tool_schemas)
            message = self._post_message(payload)
            tool_calls = message.get("tool_calls") or []

            if tool_calls:
                if tools is None or not tool_schemas:
                    raise ModelClientError("模型请求调用工具，但当前未授权任何工具")
                if tool_rounds >= self.max_tool_rounds:
                    raise ModelClientError(
                        f"工具调用超过最大轮次 {self.max_tool_rounds}"
                    )

                normalized_calls: list[dict[str, Any]] = []
                tool_results: list[dict[str, Any]] = []
                for index, tool_call in enumerate(tool_calls):
                    normalized_call, result = self._execute_tool_call(
                        tools,
                        tool_call,
                        fallback_id=f"call_{tool_rounds}_{index}",
                    )
                    normalized_calls.append(normalized_call)
                    tool_results.append(result)

                messages.append(
                    {
                        "role": "assistant",
                        "content": message.get("content") or "",
                        "tool_calls": normalized_calls,
                    }
                )
                for call, result in zip(normalized_calls, tool_results):
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                tool_rounds += 1
                continue

            content = message.get("content") or ""
            try:
                json_text = self._extract_json(content)
                return RefundDecision.model_validate_json(json_text)
            except (ValueError, TypeError) as exc:
                raise ModelClientError(
                    f"DeepSeek 模型输出解析失败：{exc}"
                ) from exc


def build_model_client() -> ModelClient:
    """根据环境变量创建模型适配器，默认使用 FakeModelClient。"""
    load_dotenv()
    provider = os.getenv("MODEL_PROVIDER", "fake").strip().lower()
    if provider == "fake":
        return FakeModelClient()
    if provider == "deepseek":
        api_key = os.getenv("DEEPSEEK_API_KEY", "")
        if not api_key.strip():
            raise ModelClientError(
                "已选择 DeepSeek，但 DEEPSEEK_API_KEY 未配置，请检查项目根目录 .env 文件"
            )
        return DeepSeekModelClient(
            api_key=api_key,
            base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
            timeout_seconds=float(os.getenv("DEEPSEEK_TIMEOUT_SECONDS", "20")),
            max_retries=int(os.getenv("DEEPSEEK_MAX_RETRIES", "2")),
            max_tool_rounds=int(os.getenv("DEEPSEEK_MAX_TOOL_ROUNDS", "4")),
        )
    raise ModelClientError(
        f"不支持的 MODEL_PROVIDER={provider!r}，可选值：fake、deepseek"
    )
