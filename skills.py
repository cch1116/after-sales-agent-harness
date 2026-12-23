from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from policies import search_policies


@dataclass(frozen=True)
class SkillDefinition:
    skill_id: str
    name: str
    version: str
    mode: Literal["write", "read_only"]
    description: str
    allowed_tools: tuple[str, ...]
    allowed_policy_ids: tuple[str, ...]


class SkillNotFoundError(KeyError):
    pass


SKILLS: dict[str, SkillDefinition] = {
    "refund_application": SkillDefinition(
        skill_id="refund_application",
        name="退款申请办理",
        version="1.0",
        mode="write",
        description=(
            "受理售后退款申请，完成订单核验、政策检索、退款资格检查，"
            "按规则自动退款或转人工审批/复核。"
        ),
        allowed_tools=(
            "get_order",
            "search_refund_policy",
            "check_refund_eligibility",
        ),
        allowed_policy_ids=("REFUND-001", "REFUND-002"),
    ),
    "policy_consultation": SkillDefinition(
        skill_id="policy_consultation",
        name="退款政策咨询",
        version="1.0",
        mode="read_only",
        description=(
            "只读解答退款政策相关问题，返回政策原文依据，"
            "不创建工单、不修改订单、不执行退款。"
        ),
        allowed_tools=("search_refund_policy",),
        allowed_policy_ids=("REFUND-001", "REFUND-002"),
    ),
}


class SkillRegistry:
    def list(self) -> list[SkillDefinition]:
        return list(SKILLS.values())

    def get(self, skill_id: str) -> SkillDefinition:
        try:
            return SKILLS[skill_id]
        except KeyError as exc:
            raise SkillNotFoundError(f"未知 Skill：{skill_id}") from exc

    def run_policy_consultation(
        self,
        question: str,
        *,
        top_k: int = 3,
    ) -> dict:
        skill = self.get("policy_consultation")
        matches = [
            item
            for item in search_policies(
                question,
                top_k=max(top_k, 1),
                allowed_policy_ids=skill.allowed_policy_ids,
            )
            if item["score"] > 0
        ]
        if not matches:
            return {
                "skill": skill,
                "answer": "暂时没有检索到明确的退款政策，请联系人工客服进一步确认。",
                "references": [],
            }

        top_match = matches[0]
        parts = [
            f"根据 {top_match['policy_id']}（{top_match['title']}）：{top_match['content']}"
        ]
        for extra in matches[1:]:
            parts.append(
                f"也可参考 {extra['policy_id']}（{extra['title']}）：{extra['content']}"
            )
        parts.append("以上为政策说明，具体退款结果以订单核验和人工审批为准。")
        return {
            "skill": skill,
            "answer": "\n".join(parts),
            "references": matches,
        }


skill_registry = SkillRegistry()
