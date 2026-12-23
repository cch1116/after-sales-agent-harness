from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from db_models import OrderRecord
from model_client import RefundContext
from policies import (
    AUTO_REFUND_POLICY_IDS,
    AUTO_REFUND_LIMIT,
    REFUND_POLICIES,
    search_policies,
)


class ToolError(RuntimeError):
    """工具参数、权限或执行错误。"""


class GetOrderArgs(BaseModel):
    order_no: str = Field(min_length=1, description="订单编号")


class SearchPolicyArgs(BaseModel):
    query: str = Field(min_length=1, description="检索关键词或用户退款诉求")
    top_k: int = Field(default=3, ge=1, le=5, description="最多返回多少条政策")


class CheckEligibilityArgs(BaseModel):
    policy_id: str = Field(min_length=1, description="政策编号")


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_order",
            "description": "查询当前售后工单关联订单的金额、支付状态和退款状态。只能查询本工单订单。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_no": {
                        "type": "string",
                        "description": "当前工单关联的订单编号",
                    }
                },
                "required": ["order_no"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_refund_policy",
            "description": "根据用户退款诉求检索候选退款政策，返回政策编号、标题、原文和匹配分数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "用户退款诉求或检索关键词",
                    },
                    "top_k": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5,
                        "default": 3,
                        "description": "最多返回的政策条数",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_refund_eligibility",
            "description": "根据当前订单事实和指定退款政策，检查是否符合自动退款条件或是否需要人工审批。",
            "parameters": {
                "type": "object",
                "properties": {
                    "policy_id": {
                        "type": "string",
                        "description": "从退款政策中选出的政策编号",
                    }
                },
                "required": ["policy_id"],
                "additionalProperties": False,
            },
        },
    },
]


class RefundToolBox:
    """给模型使用的受控只读工具集合，所有调用都会生成审计记录。"""

    def __init__(
        self,
        db: Session,
        context: RefundContext,
        *,
        allowed_tools: tuple[str, ...] | list[str] | None = None,
        allowed_policy_ids: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        self.db = db
        self.context = context
        all_tool_names = {
            item["function"]["name"] for item in TOOL_SCHEMAS
        }
        self.allowed_tools = frozenset(
            all_tool_names if allowed_tools is None else allowed_tools
        )
        self.allowed_policy_ids = tuple(
            REFUND_POLICIES
            if allowed_policy_ids is None
            else allowed_policy_ids
        )
        self.audit_events: list[str] = []
        self.successful_tools: set[str] = set()
        self.tool_results: dict[str, dict[str, Any]] = {}

    def schemas(self) -> list[dict[str, Any]]:
        return [
            item
            for item in TOOL_SCHEMAS
            if item["function"]["name"] in self.allowed_tools
        ]

    def _record(
        self,
        name: str,
        args: dict[str, Any] | str,
        result: dict[str, Any],
    ) -> None:
        args_text = json.dumps(args, ensure_ascii=False, sort_keys=True)
        if result.get("ok"):
            self.successful_tools.add(name)
            summary = result.get("summary") or "执行成功"
            self.audit_events.append(
                f"工具调用 {name}({args_text}) 成功：{summary}"
            )
        else:
            error = result.get("error") or "执行失败"
            self.audit_events.append(
                f"工具调用 {name}({args_text}) 失败：{error}"
            )

    def record_invalid_arguments(
        self,
        name: str,
        raw_arguments: str | dict[str, Any],
        error: str,
    ) -> dict[str, Any]:
        result = {"ok": False, "error": error}
        self._record(name, raw_arguments, result)
        return result

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if name not in self.allowed_tools:
            result = {"ok": False, "error": f"未授权工具：{name}"}
            self._record(name, arguments, result)
            return result
        try:
            if name == "get_order":
                result = self._get_order(GetOrderArgs.model_validate(arguments))
            elif name == "search_refund_policy":
                result = self._search_refund_policy(
                    SearchPolicyArgs.model_validate(arguments)
                )
            elif name == "check_refund_eligibility":
                result = self._check_refund_eligibility(
                    CheckEligibilityArgs.model_validate(arguments)
                )
            else:
                raise ToolError(f"未授权工具：{name}")
        except ValidationError as exc:
            result = {"ok": False, "error": f"工具参数校验失败：{exc}"}
        except ToolError as exc:
            result = {"ok": False, "error": str(exc)}
        except Exception as exc:
            result = {"ok": False, "error": f"工具执行异常：{exc}"}

        self._record(name, arguments, result)
        if result.get("ok"):
            self.tool_results[name] = result
        return result

    def _get_order(self, args: GetOrderArgs) -> dict[str, Any]:
        if args.order_no != self.context.order_no:
            raise ToolError("只能查询当前工单关联的订单")

        order = self.db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == args.order_no)
        )
        if order is None:
            return {"ok": False, "error": "订单不存在"}
        if order.user_id != self.context.user_id:
            raise ToolError("无权查询其他用户的订单")

        result = {
            "ok": True,
            "order_no": order.order_no,
            "amount": order.amount,
            "status": order.status,
            "refunded": order.refunded,
            "used": order.used,
            "expired": order.expired,
            "summary": (
                f"订单金额 {order.amount:g} 元，状态 {order.status}，"
                f"退款状态 {'已退款' if order.refunded else '未退款'}，"
                f"使用状态 {'已使用' if order.used else '未使用'}，"
                f"有效期状态 {'已过期' if order.expired else '未过期'}"
            ),
        }
        return result

    def _search_refund_policy(
        self,
        args: SearchPolicyArgs,
    ) -> dict[str, Any]:
        query = args.query.strip()
        matches = search_policies(
            query,
            top_k=args.top_k,
            allowed_policy_ids=self.allowed_policy_ids,
        )

        return {
            "ok": True,
            "query": query,
            "matches": matches,
            "summary": (
                f"返回 {len(matches)} 条政策，"
                f"首位 {matches[0]['policy_id'] if matches else '无'}"
            ),
        }

    def _check_refund_eligibility(
        self,
        args: CheckEligibilityArgs,
    ) -> dict[str, Any]:
        policy_id = args.policy_id.strip()
        if policy_id not in self.allowed_policy_ids:
            return {
                "ok": True,
                "policy_exists": False,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "reason": "退款政策不存在或不在当前 Skill 允许范围内",
                "summary": "政策不在当前 Skill 允许范围内",
            }

        order = self.db.scalar(
            select(OrderRecord).where(
                OrderRecord.order_no == self.context.order_no
            )
        )
        if order is None:
            return {
                "ok": True,
                "policy_exists": True,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "reason": "订单不存在",
                "summary": "订单不存在",
            }
        if order.user_id != self.context.user_id:
            return {
                "ok": True,
                "policy_exists": True,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "reason": "订单不属于当前用户",
                "summary": "订单归属校验失败",
            }
        if order.status != "PAID" or order.refunded:
            return {
                "ok": True,
                "policy_exists": True,
                "policy_id": policy_id,
                "order_status": order.status,
                "order_refunded": order.refunded,
                "order_used": order.used,
                "order_expired": order.expired,
                "eligible_for_auto_refund": False,
                "requires_human_approval": False,
                "blocked_reason": "ORDER_STATUS_NOT_REFUNDABLE",
                "reason": "订单状态不允许退款",
                "summary": "订单状态不允许退款",
            }
        if order.used:
            return {
                "ok": True,
                "policy_exists": True,
                "policy_id": policy_id,
                "order_status": order.status,
                "order_refunded": order.refunded,
                "order_used": True,
                "order_expired": order.expired,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "blocked_reason": "ORDER_ALREADY_USED",
                "reason": "订单已使用，需要人工复核",
                "summary": "订单已使用，需要人工复核",
            }
        if order.expired:
            return {
                "ok": True,
                "policy_exists": True,
                "policy_id": policy_id,
                "order_status": order.status,
                "order_refunded": order.refunded,
                "order_used": order.used,
                "order_expired": True,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "blocked_reason": "ORDER_EXPIRED",
                "reason": "订单已过期，需要人工复核",
                "summary": "订单已过期，需要人工复核",
            }
        if policy_id not in AUTO_REFUND_POLICY_IDS:
            return {
                "ok": True,
                "policy_exists": True,
                "policy_id": policy_id,
                "order_status": order.status,
                "order_refunded": order.refunded,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "blocked_reason": "POLICY_REQUIRES_MANUAL_REVIEW",
                "reason": "该政策不支持自动退款，需要人工复核",
                "summary": "需要人工复核",
            }
        if order.amount > AUTO_REFUND_LIMIT:
            return {
                "ok": True,
                "policy_exists": True,
                "policy_id": policy_id,
                "order_status": order.status,
                "order_refunded": order.refunded,
                "order_used": order.used,
                "order_expired": order.expired,
                "amount": order.amount,
                "eligible_for_auto_refund": False,
                "requires_human_approval": True,
                "blocked_reason": "AUTO_REFUND_LIMIT_EXCEEDED",
                "reason": "退款金额超过自动退款阈值，需要人工审批",
                "summary": "需要人工审批",
            }

        return {
            "ok": True,
            "policy_exists": True,
            "policy_id": policy_id,
            "order_status": order.status,
            "order_refunded": order.refunded,
            "order_used": order.used,
            "order_expired": order.expired,
            "amount": order.amount,
            "eligible_for_auto_refund": True,
            "requires_human_approval": False,
            "blocked_reason": None,
            "reason": "符合自动退款条件",
            "summary": "符合自动退款条件",
        }
