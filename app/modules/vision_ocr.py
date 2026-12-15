"""圖片層｜設備辨識與銘牌 OCR（嚴格規則：未知規格一律標記「待確認」，絕不自動補齊）。"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

PENDING = "待確認"

KNOWN_BRANDS = (
    "瑞興",
    "星崎",
    "HOSHIZAKI",
    "企鵝",
    "RATIONAL",
    "萊欣",
    "大新",
    "上新",
    "三麥",
    "中部電機",
    "士邦",
    "添碩",
    "La Marzocco",
    "Nuova Simonelli",
    "Faema",
    "飛馬",
    "安本素",
)


@dataclass
class NameplateSpec:
    equipment_name: str
    brand: str
    model: str
    voltage: str
    year: str
    condition_grade: str
    confidence_note: str
    used_vision_llm: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "equipment_name": self.equipment_name,
            "brand": self.brand,
            "model": self.model,
            "voltage": self.voltage,
            "year": self.year,
            "condition_grade": self.condition_grade,
            "confidence_note": self.confidence_note,
            "used_vision_llm": self.used_vision_llm,
        }


def extract_specs_from_text_only(raw_text: str, category_hint: str = PENDING) -> NameplateSpec:
    """從貼文文字提取明確提到的品牌／型號／電壓／年份；沒寫的一律填「待確認」。"""
    text = raw_text or ""

    brand = PENDING
    for b in KNOWN_BRANDS:
        if b.lower() in text.lower():
            brand = b
            break

    # 僅擷取明確寫出的電壓（110V / 220V / 380V / 三相220V）
    volt_match = re.search(r"(?:三相\s*)?(110|220|380)\s*[vV伏]", text)
    voltage = volt_match.group(0).upper().replace("伏", "V") if volt_match else PENDING

    # 僅擷取明確寫出的型號（例如 RS-S1004、IM-45M、SCC61 等英數夾雜連字號格式）
    model_match = re.search(r"\b([A-Z]{1,4}(?:-[A-Z0-9]{1,8}|[0-9]{2,4}[A-Z0-9-]{0,6}))\b", text)
    if model_match and not re.match(r"^(110|220|380)V$", model_match.group(1), re.I):
        model = model_match.group(1)
    else:
        model = PENDING

    # 僅擷取明確年份（2015–2026 年）
    year_match = re.search(r"\b(201[5-9]|202[0-6])\s*年?", text)
    year = f"{year_match.group(1)}年" if year_match else PENDING

    # 外觀狀況
    if any(k in text for k in ("九成新", "9成新", "近全新", "幾乎全新")):
        condition = "九成新（賣家自述）"
    elif any(k in text for k in ("八成新", "8成新", "狀況良好", "正常使用")):
        condition = "八成新／正常運作（賣家自述）"
    elif any(k in text for k in ("故障", "不冷", "待修", "零件機", "報修")):
        condition = "疑似故障／待修"
    else:
        condition = PENDING

    return NameplateSpec(
        equipment_name=category_hint if category_hint != PENDING else "餐飲設備（待確認細項）",
        brand=brand,
        model=model,
        voltage=voltage,
        year=year,
        condition_grade=condition,
        confidence_note="未附銘牌圖或未呼叫視覺模型，未寫出之規格嚴格標記為「待確認」",
        used_vision_llm=False,
    )


def analyze_nameplate_with_vision(
    raw_text: str,
    image_bytes_list: list[bytes] | None = None,
    category_hint: str = PENDING,
) -> NameplateSpec:
    """若有附圖片與 GEMINI_API_KEY，呼叫視覺模型做銘牌 OCR；若辨識不出仍強制填「待確認」。"""
    fallback = extract_specs_from_text_only(raw_text, category_hint=category_hint)
    api_key = os.getenv("GEMINI_API_KEY", "")
    if not api_key or not image_bytes_list:
        return fallback

    parts: list[dict[str, Any]] = [
        {
            "text": (
                "你是台灣二手餐飲設備銘牌辨識專家。請根據貼文與圖片中的設備外觀或銘牌標籤，"
                "萃取以下 JSON 欄位。**絕對原則：圖片模糊或未拍到銘牌時，該欄位必須填「待確認」，嚴禁猜測或補齊！**\n"
                '回傳格式：{"equipment_name": "...", "brand": "...", "model": "...", '
                '"voltage": "...", "year": "...", "condition_grade": "...", "confidence_note": "..."}\n'
                f"貼文輔助文字：{raw_text[:600]}"
            )
        }
    ]
    for img_bytes in image_bytes_list[:3]:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg",
                    "data": base64.b64encode(img_bytes).decode("ascii"),
                }
            }
        )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    try:
        resp = httpx.post(url, json={"contents": [{"parts": parts}]}, timeout=20.0)
        resp.raise_for_status()
        out = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        m = re.search(r"\{.*\}", out, re.DOTALL)
        if not m:
            return fallback
        parsed = json.loads(m.group(0))

        def _val(key: str, fb: str) -> str:
            v = str(parsed.get(key) or "").strip()
            return v if v and v.lower() not in {"unknown", "n/a", "null", "none"} else fb

        return NameplateSpec(
            equipment_name=_val("equipment_name", fallback.equipment_name),
            brand=_val("brand", fallback.brand),
            model=_val("model", fallback.model),
            voltage=_val("voltage", fallback.voltage),
            year=_val("year", fallback.year),
            condition_grade=_val("condition_grade", fallback.condition_grade),
            confidence_note=_val("confidence_note", "視覺模型 OCR 完成"),
            used_vision_llm=True,
        )
    except Exception:
        return fallback
