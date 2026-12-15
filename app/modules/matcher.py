"""媒合層｜比對買家名單需求、自有倉庫庫存缺口與開店套餐缺件。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# 各分類倉庫安全庫存水位（低於此數量即視為庫存缺口，優先收貨補齊）
DEFAULT_SAFETY_STOCK: dict[str, int] = {
    "冷藏冷凍設備": 4,
    "製冰機與冰品設備": 3,
    "咖啡與茶飲設備": 2,
    "烤箱與蒸烤箱": 2,
    "不鏽鋼工作台與水槽": 4,
    "油炸與煎台設備": 2,
    "洗碗機與清潔殺菌設備": 2,
}

STARTUP_BUNDLES: dict[str, list[str]] = {
    "手搖飲／咖啡外帶吧基礎組": ["製冰機與冰品設備", "冷藏冷凍設備", "咖啡與茶飲設備", "不鏽鋼工作台與水槽", "POS 收銀與出單系統"],
    "早午餐／簡餐熱廚基礎組": ["油炸與煎台設備", "烹飪與加熱爐具", "冷藏冷凍設備", "排油煙與靜電除油煙機", "不鏽鋼工作台與水槽"],
    "烘焙甜點工作室基礎組": ["烤箱與蒸烤箱", "食品加工與攪拌設備", "冷藏冷凍設備", "不鏽鋼工作台與水槽"],
}


@dataclass
class MatchReport:
    matched_buyers: list[dict[str, Any]]
    inventory_gap: dict[str, Any]
    bundle_opportunities: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched_buyers": self.matched_buyers,
            "inventory_gap": self.inventory_gap,
            "bundle_opportunities": self.bundle_opportunities,
        }


def match_listing_to_business(
    category: str,
    raw_text: str,
    asking_price: int | None,
    suggested_bid: int | None,
    regions: list[str],
    buyer_needs: list[dict[str, Any]],
    inventory_counts_by_category: dict[str, int],
) -> MatchReport:
    """執行三維媒合：買家名單、倉庫庫存缺口、開店套餐組裝。"""
    text_lower = (raw_text or "").lower()
    effective_price = asking_price if asking_price is not None else (suggested_bid or 0)

    # 1. 買家名單配對
    matched_buyers: list[dict[str, Any]] = []
    for need in buyer_needs:
        if need.get("status", "active") != "active":
            continue
        score = 0
        reasons: list[str] = []

        if need.get("category") == category:
            score += 50
            reasons.append("分類完全吻合")

        kws = [k.strip().lower() for k in str(need.get("keywords", "")).split(",") if k.strip()]
        hit_kws = [k for k in kws if k in text_lower]
        if hit_kws:
            score += min(30, len(hit_kws) * 15)
            reasons.append(f"命中關鍵字：{','.join(hit_kws)}")

        max_budget = need.get("max_budget")
        if max_budget is not None and effective_price <= int(max_budget):
            score += 15
            reasons.append(f"價格在預算 NT${int(max_budget):,} 內")
        elif max_budget is not None and effective_price > int(max_budget) * 1.25:
            score -= 20

        pref_region = need.get("preferred_region", "")
        if pref_region and pref_region in regions:
            score += 10
            reasons.append(f"符合偏好地區（{pref_region}）")

        if score >= 50:
            matched_buyers.append(
                {
                    "buyer_id": need.get("buyer_id"),
                    "buyer_name": need.get("buyer_name", need.get("buyer_id")),
                    "contact_channel": need.get("contact_channel", "LINE"),
                    "urgency": need.get("urgency", "normal"),
                    "match_score": min(100, score),
                    "match_reason": "；".join(reasons),
                }
            )

    matched_buyers.sort(key=lambda x: x["match_score"], reverse=True)

    # 2. 自有庫存缺口判斷
    current_stock = int(inventory_counts_by_category.get(category, 0))
    safety = DEFAULT_SAFETY_STOCK.get(category, 2)
    is_shortage = current_stock < safety
    inventory_gap = {
        "category": category,
        "current_stock": current_stock,
        "safety_stock": safety,
        "is_shortage": is_shortage,
        "gap_status": f"急缺補貨（現貨 {current_stock} / 安全水位 {safety}）" if is_shortage else f"現貨充足（{current_stock} 台）",
    }

    # 3. 開店套餐組裝機會（若倉庫該類現貨為 0 且屬於套餐核心設備）
    bundles: list[str] = []
    for bundle_name, req_cats in STARTUP_BUNDLES.items():
        if category in req_cats and current_stock == 0:
            bundles.append(f"可補齊「{bundle_name}」缺件（{category}）")

    return MatchReport(
        matched_buyers=matched_buyers[:5],
        inventory_gap=inventory_gap,
        bundle_opportunities=bundles,
    )
