"""判斷層｜結合歷史行情基準的價格異常與商業價值評分器（附完整理由與建議出價）。"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

# 各分類預設二手行情中位數參考（當資料庫該分類樣本 < 3 筆時作為保底基準）
DEFAULT_CATEGORY_MEDIANS: dict[str, int] = {
    "冷藏冷凍設備": 15000,
    "製冰機與冰品設備": 22000,
    "咖啡與茶飲設備": 28000,
    "烹飪與加熱爐具": 8000,
    "烤箱與蒸烤箱": 35000,
    "油炸與煎台設備": 7500,
    "不鏽鋼工作台與水槽": 4000,
    "排油煙與靜電除油煙機": 12000,
    "洗碗機與清潔殺菌設備": 25000,
    "食品加工與攪拌設備": 10000,
    "展示櫃與保溫櫃": 12000,
    "POS 收銀與出單系統": 7000,
    "桌椅與內用家具": 3000,
    "餐車攤車與招牌設備": 25000,
    "其他生財器具": 6000,
}

# 商業毛利高的重點設備加分（雙北／宜蘭周轉最快）
HIGH_DEMAND_CATEGORIES = {
    "冷藏冷凍設備",
    "製冰機與冰品設備",
    "咖啡與茶飲設備",
    "烤箱與蒸烤箱",
    "洗碗機與清潔殺菌設備",
}


@dataclass
class PriceAnalysis:
    anomaly_score: float       # 0–100 分
    market_median_price: int
    discount_ratio: float | None
    suggested_bid: int | None
    priority_tier: str         # S (立即搶), A (值得追), B (普通觀察), C (過貴或待修)
    score_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "anomaly_score": self.anomaly_score,
            "market_median_price": self.market_median_price,
            "discount_ratio": self.discount_ratio,
            "suggested_bid": self.suggested_bid,
            "priority_tier": self.priority_tier,
            "score_reason": self.score_reason,
        }


def compute_market_median(category: str, historical_prices: list[int] | None = None) -> int:
    if historical_prices and len(historical_prices) >= 3:
        return int(statistics.median(historical_prices))
    return DEFAULT_CATEGORY_MEDIANS.get(category, 8000)


def score_listing_value(
    category: str,
    intent_type: str,
    asking_price: int | None,
    regions: list[str],
    brand: str = "待確認",
    condition_grade: str = "待確認",
    historical_prices: list[int] | None = None,
) -> PriceAnalysis:
    """依歷史行情、急售／免費／歇業訊號、地區運費與品相綜合評分並產出理由。"""
    median = compute_market_median(category, historical_prices)
    reasons: list[str] = []
    score = 45.0  # 基礎分

    # 1. 免費贈送或低價異常判斷
    discount_ratio: float | None = None
    suggested_bid: int | None = None

    if intent_type == "free" or asking_price == 0:
        score += 42.0
        discount_ratio = 0.0
        suggested_bid = 0
        reasons.append("免費贈送／0 元自取，幾乎無進貨成本")
    elif asking_price is not None and median > 0:
        discount_ratio = round(asking_price / median, 2)
        if discount_ratio <= 0.45:
            score += 36.0
            suggested_bid = max(500, int(asking_price * 0.9))
            reasons.append(f"開價 NT${asking_price:,} 僅為同類行情中位數（NT${median:,}）的 {int(discount_ratio * 100)}%，具極大價差套利空間")
        elif discount_ratio <= 0.68:
            score += 24.0
            suggested_bid = max(500, int(asking_price * 0.85))
            reasons.append(f"開價 NT${asking_price:,} 低於行情中位數（NT${median:,}）約 {int((1 - discount_ratio) * 100)}%，適合議價收購")
        elif discount_ratio <= 0.90:
            score += 10.0
            suggested_bid = max(500, int(asking_price * 0.78))
            reasons.append(f"開價 NT${asking_price:,} 略低於行情（NT${median:,}），需視現場砍價空間")
        else:
            score -= 18.0
            suggested_bid = int(median * 0.65)
            reasons.append(f"開價 NT${asking_price:,} 高於或接近市場行情（NT${median:,}），利潤過薄")
    else:
        # 未標價（常見於整店歇業出清）
        suggested_bid = int(median * 0.55)
        reasons.append(f"貼文未標價，暫以同類行情 55 折（NT${suggested_bid:,}）作為現場看貨試探出價")

    # 2. 急售與歇業整批訊號
    if intent_type == "closure":
        score += 14.0
        reasons.append("偵測到歇業／收店／頂讓訊號，有機會整批打包談低價")
    elif intent_type == "urgent_sell":
        score += 10.0
        reasons.append("賣家急售清場，成交彈性高")

    # 3. 地區與回頭車成本優勢（宜蘭倉庫地利＋雙北近距離）
    if "宜蘭" in regions:
        score += 8.0
        reasons.append("位於宜蘭本地，免跨縣市回頭車成本")
    elif any(r in regions for r in ("台北", "新北")):
        score += 4.0
        reasons.append("位於雙北生活圈，派車收貨快")

    # 4. 周轉率與品相修正
    if category in HIGH_DEMAND_CATEGORIES:
        score += 5.0
        reasons.append(f"「{category}」屬高周轉熱門品項")

    if brand != "待確認":
        score += 3.0
        reasons.append(f"已知品牌（{brand}）易於估價與轉售")

    if "故障" in condition_grade or "待修" in condition_grade:
        score -= 22.0
        reasons.append("賣家提及故障或待修，需扣除維修風險成本")

    final_score = round(max(0.0, min(100.0, score)), 1)
    if final_score >= 82:
        tier = "S"
    elif final_score >= 68:
        tier = "A"
    elif final_score >= 50:
        tier = "B"
    else:
        tier = "C"

    return PriceAnalysis(
        anomaly_score=final_score,
        market_median_price=median,
        discount_ratio=discount_ratio,
        suggested_bid=suggested_bid,
        priority_tier=tier,
        score_reason="；".join(reasons),
    )
