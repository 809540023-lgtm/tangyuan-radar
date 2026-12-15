"""第 3 條雙階段初篩引擎：零成本規則分類 + 邊界案件小模型複判（附每日費用熔斷）。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

REGION_KEYWORDS: dict[str, list[str]] = {
    "台北": ["台北", "臺北", "信義區", "大安區", "中山區", "松山區", "內湖", "士林", "北投", "萬華", "文山", "大同區", "中正區", "南港", "木柵", "景美", "天母"],
    "新北": ["新北", "板橋", "三重", "中和", "永和", "新莊", "新店", "土城", "蘆洲", "汐止", "樹林", "淡水", "林口", "五股", "泰山", "鶯歌", "三峽", "瑞芳", "深坑"],
    "宜蘭": ["宜蘭", "羅東", "礁溪", "頭城", "蘇澳", "冬山", "五結", "員山", "壯圍", "三星"],
    "桃園": ["桃園", "中壢", "平鎮", "八德", "楊梅", "蘆竹", "龜山", "龍潭", "大溪", "大園"],
    "基隆": ["基隆", "七堵", "暖暖", "安樂區", "信義區基隆"],
    "新竹": ["新竹", "竹北", "竹東", "新豐", "湖口"],
    "中南部": ["台中", "臺中", "彰化", "南投", "雲林", "嘉義", "台南", "臺南", "高雄", "屏東", "花蓮", "台東", "臺東", "苗栗"],
}

EQUIPMENT_KEYWORDS: dict[str, list[str]] = {
    "冷藏冷凍設備": ["冰箱", "冷凍櫃", "冷藏櫃", "凍藏", "工作台冰箱", "四門", "二門", "兩門", "玻璃門冰箱", "卧式冷凍", "臥式冷凍", "急速冷凍", "瑞興", "星崎", "企鵝"],
    "製冰機與冰品設備": ["製冰機", "雪花冰", "刨冰機", "綿綿冰", "冰沙機", "企鵝牌", "hoshizaki"],
    "咖啡與茶飲設備": ["咖啡機", "磨豆機", "封口機", "萃茶機", "果糖機", "熱水機", "開水機", "雪克機", "奶泡機", "義式"],
    "烹飪與加熱爐具": ["快速爐", "海產爐", "西餐爐", "砲爐", "煮麵機", "湯鍋爐", "電磁爐", "IH爐", "蒸籠", "滷味台", "關東煮"],
    "烤箱與蒸烤箱": ["烤箱", "旋風烤箱", "蒸烤箱", "rational", "萊欣", "烘焙爐", "發酵箱", "披薩爐"],
    "油炸與煎台設備": ["油炸機", "炸鍋", "電炸鍋", "瓦斯炸鍋", "煎台", "平煎台", "扒爐", "章魚燒台", "雞蛋糕"],
    "不鏽鋼工作台與水槽": ["不鏽鋼", "白鐵", "工作台", "水槽", "洗滌台", "置物架", "層架", "殘渣台", "截油槽"],
    "排油煙與靜電除油煙機": ["抽油煙", "排油煙", "靜電機", "靜電除油煙", "風車", "風管", "水洗機"],
    "洗碗機與清潔殺菌設備": ["洗碗機", "烘碗機", "殺菌櫃", "紫外線消毒"],
    "食品加工與攪拌設備": ["攪拌機", "打蛋機", "壓麵機", "切肉機", "絞肉機", "封口", "真空包裝機", "包餡機", "豆漿機"],
    "展示櫃與保溫櫃": ["展示櫃", "蛋糕櫃", "滷味櫃", "保溫櫃", "熱狗機", "關東煮機", "壽司櫃"],
    "POS 收銀與出單系統": ["pos機", "pos系統", "出單機", "錢櫃", "點餐機"],
    "桌椅與內用家具": ["餐桌", "餐椅", "吧台椅", "卡座", "沙發", "摺疊桌", "折疊桌"],
    "餐具器皿與耗材": ["餐具", "碗盤", "不鏽鋼鍋", "營業用鍋", "餐盤"],
    "餐車攤車與招牌設備": ["攤車", "餐車", "三輪車", "行動餐車", "招牌", "燈箱"],
}

WANT_TO_BUY_PATTERNS = ("求購", "徵求", "想買", "急徵", "收購二手", "請問哪裡有賣", "有人要賣嗎", "徵一台", "收一台")
AD_PATTERNS = ("代辦貸款", "線上娛樂", "高薪誠徵", "徵早晚班", "廠房出租", "全新工廠直營", "批發零售歡迎私訊批價", "免費領取體驗", "加盟說明會")
URGENT_PATTERNS = ("急售", "急出清", "急讓", "限時自取", "這週清空", "月底交屋", "撤櫃", "搬家出清", "低價出清", "賠本賣")
CLOSURE_PATTERNS = ("歇業", "結束營業", "收店", "頂讓", "停業", "不做了", "店面出清", "整店出清", "退租清空")
FREE_PATTERNS = ("免費贈送", "免費自取", "免費送", "無償贈送", "0元自取", "不用錢")


def extract_asking_price(text: str) -> int | None:
    content = text or ""
    if any(p in content for p in FREE_PATTERNS):
        return 0
    # 1.2萬 / 1.5萬元
    wan_match = re.search(r"(\d+(?:\.\d+)?)\s*萬(?:元)?", content)
    if wan_match:
        return int(float(wan_match.group(1)) * 10000)
    # 明確價格標記：$12,000 / NT$8,500 / 售 8,500 元 / 12000元
    price_match = re.search(
        r"(?:NT\$|\$|售價|售|賣|價格[:：]?)\s*([1-9]\d{0,2}(?:,\d{3})+|[1-9]\d{2,6})|([1-9]\d{0,2}(?:,\d{3})+|[1-9]\d{2,6})\s*元",
        content,
        re.IGNORECASE,
    )
    if price_match:
        raw_num = price_match.group(1) or price_match.group(2)
        return int(raw_num.replace(",", ""))
    return None


@dataclass
class TriageResult:
    passed: bool
    intent_type: str  # sell, urgent_sell, free, closure, want_to_buy, ad, non_catering, out_of_region
    equipment_category: str
    regions: list[str]
    in_active_region: bool
    asking_price: int | None
    confidence: float
    reason: str
    used_small_llm: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "intent_type": self.intent_type,
            "equipment_category": self.equipment_category,
            "regions": self.regions,
            "in_active_region": self.in_active_region,
            "asking_price": self.asking_price,
            "confidence": self.confidence,
            "reason": self.reason,
            "used_small_llm": self.used_small_llm,
        }


class TriageClassifier:
    """結合規則引擎與可選小模型複判的初篩分類器。"""

    def __init__(self, active_regions: list[str] | None = None, daily_budget_twd: float = 15.0) -> None:
        env_regions = os.getenv("RADAR_ACTIVE_REGIONS", "")
        if active_regions is not None:
            self.active_regions = active_regions
        elif env_regions:
            self.active_regions = [r.strip() for r in env_regions.split(",") if r.strip()]
        else:
            self.active_regions = ["台北", "新北", "宜蘭"]
        self.daily_budget_twd = daily_budget_twd
        self.spent_today_twd = 0.0

    def _detect_regions(self, text: str) -> tuple[list[str], bool]:
        found: list[str] = []
        for region, kws in REGION_KEYWORDS.items():
            if any(kw in text for kw in kws):
                found.append(region)
        has_active = any(r in self.active_regions for r in found)
        return found, has_active

    def _detect_category(self, text: str) -> str:
        lowered = text.lower()
        for category, kws in EQUIPMENT_KEYWORDS.items():
            if any(kw.lower() in lowered for kw in kws):
                return category
        return "待確認"

    def classify_by_rules(self, raw_text: str, group_name: str = "") -> TriageResult:
        text_regions, text_has_active = self._detect_regions(raw_text)
        if text_regions:
            regions, has_active = text_regions, text_has_active
        else:
            regions, has_active = self._detect_regions(group_name)
        category = self._detect_category(raw_text)
        price = extract_asking_price(raw_text)

        # 1. 先擋純廣告與求購文
        if any(p in raw_text for p in AD_PATTERNS):
            return TriageResult(
                passed=False,
                intent_type="ad",
                equipment_category=category,
                regions=regions,
                in_active_region=has_active,
                asking_price=price,
                confidence=0.95,
                reason="命中純廣告／招募關鍵字",
            )

        if any(p in raw_text for p in WANT_TO_BUY_PATTERNS) and not any(
            k in raw_text for k in ("出售", "割愛", "急售", "讓出", "自取價")
        ):
            return TriageResult(
                passed=False,
                intent_type="want_to_buy",
                equipment_category=category,
                regions=regions,
                in_active_region=has_active,
                asking_price=price,
                confidence=0.92,
                reason="判斷為買家求購／徵求文，非賣貨供給",
            )

        # 2. 明確落在中南部且完全無雙北宜蘭交集 → 排除
        if "中南部" in regions and not has_active:
            return TriageResult(
                passed=False,
                intent_type="out_of_region",
                equipment_category=category,
                regions=regions,
                in_active_region=False,
                asking_price=price,
                confidence=0.90,
                reason="地區位於中南部，不在目前監測範圍（雙北＋宜蘭）",
            )

        # 3. 判定訊號類型
        is_free = any(p in raw_text for p in FREE_PATTERNS)
        is_closure = any(p in raw_text for p in CLOSURE_PATTERNS)
        is_urgent = any(p in raw_text for p in URGENT_PATTERNS)

        if is_free:
            intent = "free"
        elif is_closure:
            intent = "closure"
        elif is_urgent:
            intent = "urgent_sell"
        else:
            intent = "sell"

        # 4. 非餐飲設備過濾（完全沒命中任何設備詞且也不是整店歇業頂讓）
        if category == "待確認" and intent not in {"closure"}:
            return TriageResult(
                passed=False,
                intent_type="non_catering",
                equipment_category="待確認",
                regions=regions,
                in_active_region=has_active,
                asking_price=price,
                confidence=0.60,  # 邊界案件：可交給小模型複判
                reason="未偵測到餐飲設備關鍵字，暫判非目標設備",
            )

        # 地區完全未寫明，且無明確出售詞彙 → 給較低信心度（邊界可複判，但有設備先保留）
        conf = 0.90 if (has_active or not regions) else 0.78
        if not has_active and regions and not any(r in self.active_regions for r in regions):
            return TriageResult(
                passed=False,
                intent_type="out_of_region",
                equipment_category=category,
                regions=regions,
                in_active_region=False,
                asking_price=price,
                confidence=0.85,
                reason=f"地區 {regions} 不在目前啟用地區內",
            )

        return TriageResult(
            passed=True,
            intent_type=intent,
            equipment_category=category,
            regions=regions if regions else ["待確認"],
            in_active_region=has_active,
            asking_price=price,
            confidence=conf,
            reason=f"規則通過：{intent} / {category}",
        )

    def _small_llm_tiebreak(self, raw_text: str, rule_res: TriageResult) -> TriageResult:
        """僅在規則信心度 < 0.75 且未超出每日預算時呼叫小模型複判。"""
        api_key = os.getenv("GEMINI_API_KEY", "")
        if not api_key or self.spent_today_twd >= self.daily_budget_twd:
            return rule_res

        prompt = (
            "你是台灣二手餐飲設備初篩助理。請判斷以下貼文是否屬於「雙北或宜蘭（或未明寫但可能是北部）」的"
            "二手餐飲／商用設備出售、急售、免費贈送或歇業出清。請只回傳 JSON："
            '{"passed": true/false, "intent_type": "sell|urgent_sell|free|closure|want_to_buy|ad|non_catering", '
            '"equipment_category": "分類名稱或待確認", "reason": "簡短理由"}\n'
            f"貼文內容：{raw_text[:800]}"
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
        try:
            resp = httpx.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=10.0,
            )
            resp.raise_for_status()
            self.spent_today_twd += 0.02  # 估算單次輕量呼叫約 NT$0.02
            text_out = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            json_match = re.search(r"\{.*\}", text_out, re.DOTALL)
            if not json_match:
                return rule_res
            parsed = json.loads(json_match.group(0))
            return TriageResult(
                passed=bool(parsed.get("passed", rule_res.passed)),
                intent_type=str(parsed.get("intent_type", rule_res.intent_type)),
                equipment_category=str(parsed.get("equipment_category", rule_res.equipment_category)),
                regions=rule_res.regions,
                in_active_region=rule_res.in_active_region,
                asking_price=rule_res.asking_price,
                confidence=0.85,
                reason=f"小模型複判：{parsed.get('reason', '')}",
                used_small_llm=True,
            )
        except Exception:
            return rule_res

    def classify(self, raw_text: str, group_name: str = "", allow_llm: bool = True) -> TriageResult:
        res = self.classify_by_rules(raw_text=raw_text, group_name=group_name)
        if allow_llm and res.confidence < 0.75:
            return self._small_llm_tiebreak(raw_text, res)
        return res
