REFUND_POLICIES: dict[str, str] = {
    "REFUND-001": (
        "订单已支付且尚未退款，商品或服务未使用、未核销，用户提出退款申请时，"
        "属于可申请退款情形。金额是否可自动退款仍由后端阈值规则决定；"
        "超过自动退款阈值的，必须转人工审批。"
    ),
    "REFUND-002": (
        "订单已经使用、已经核销、超过退款期限，或者用户描述与订单事实不足以判断"
        "是否符合退款条件时，不自动退款，应转人工复核。"
    ),
}

# 只有明确引用这条政策时，后端才允许进入自动退款路径。
AUTO_REFUND_POLICY_IDS = frozenset({"REFUND-001"})
AUTO_REFUND_LIMIT = 50.0

REFUND_POLICY_TITLES: dict[str, str] = {
    "REFUND-001": "未使用订单退款政策",
    "REFUND-002": "已使用或异常订单人工复核政策",
}

REFUND_POLICY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "REFUND-001": (
        "未使用",
        "没有使用",
        "未核销",
        "申请退款",
        "已支付",
        "退款",
    ),
    "REFUND-002": (
        "已使用",
        "已经使用",
        "已核销",
        "过期",
        "超过期限",
        "信息不足",
        "无法确认",
        "人工复核",
    ),
}


def search_policies(
    query: str,
    *,
    top_k: int = 3,
    allowed_policy_ids: tuple[str, ...] | list[str] | None = None,
) -> list[dict]:
    """按关键词匹配退款政策，供政策工具和只读咨询 Skill 共用。"""
    text = query.strip()
    policy_ids = (
        list(REFUND_POLICIES)
        if allowed_policy_ids is None
        else [item for item in allowed_policy_ids if item in REFUND_POLICIES]
    )
    scored: list[tuple[int, str]] = []
    for policy_id in policy_ids:
        keywords = REFUND_POLICY_KEYWORDS.get(policy_id, ())
        score = sum(1 for keyword in keywords if keyword in text)
        scored.append((score, policy_id))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {
            "policy_id": policy_id,
            "title": REFUND_POLICY_TITLES.get(policy_id, policy_id),
            "content": REFUND_POLICIES[policy_id],
            "score": score,
        }
        for score, policy_id in scored[:top_k]
    ]
