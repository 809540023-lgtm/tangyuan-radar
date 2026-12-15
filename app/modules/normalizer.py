"""URL 正規化、內容指紋去重與台灣地區關鍵字標記工具。"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Facebook 常見追蹤參數，正規化時移除以免同貼文產生不同網址
_STRIP_QUERY_KEYS = {
    "fbclid",
    "__tn__",
    "__xts__",
    "ref",
    "notif_id",
    "notif_t",
    "ref_notif_type",
    "mibextid",
    "rdid",
    "share_url",
}

_REGION_PATTERNS: dict[str, list[str]] = {
    "台北": ["台北", "臺北", "信義區", "大安區", "中山區", "松山區", "內湖", "士林", "北投", "萬華", "文山", "大同區", "中正區", "南港"],
    "新北": ["新北", "板橋", "三重", "中和", "永和", "新莊", "新店", "土城", "蘆洲", "汐止", "樹林", "淡水", "林口", "五股", "泰山", "鶯歌", "三峽"],
    "宜蘭": ["宜蘭", "羅東", "礁溪", "頭城", "蘇澳", "冬山", "五結", "員山", "壯圍", "三星"],
    "桃園": ["桃園", "中壢", "平鎮", "八德", "楊梅", "蘆竹", "龜山", "龍潭", "大溪", "大園"],
    "基隆": ["基隆", "七堵", "暖暖", "仁愛區", "安樂區"],
    "新竹": ["新竹", "竹北", "竹東", "新豐", "湖口"],
}


def canonicalize_fb_url(raw_url: str) -> str:
    """移除 Facebook 追蹤參數並統一主機與尾斜線，回傳標準化網址。"""
    url = (raw_url or "").strip()
    if not url:
        return ""

    parsed = urlparse(url)
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    if netloc in {"m.facebook.com", "mbasic.facebook.com", "mobile.facebook.com", "facebook.com"}:
        netloc = "www.facebook.com"

    clean_path = re.sub(r"/+", "/", parsed.path).rstrip("/")
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k not in _STRIP_QUERY_KEYS and not k.startswith("__cft__")
    ]
    kept_params.sort()
    clean_query = urlencode(kept_params)

    return urlunparse((scheme, netloc, clean_path, "", clean_query, ""))


def normalize_text(text: str) -> str:
    """壓縮空白與標點雜訊，便於內容指紋比對。"""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    return cleaned


def compute_dedup_key(post_url: str, raw_text: str) -> str:
    """以標準化網址優先，無網址時改以正規化內文計算 SHA-256 去重鍵。"""
    canon_url = canonicalize_fb_url(post_url)
    if canon_url:
        payload = f"url::{canon_url}"
    else:
        norm_text = normalize_text(raw_text)[:300]
        payload = f"text::{norm_text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def detect_regions(text: str) -> list[str]:
    """從貼文內文標記可能出現的北部與宜蘭縣市。"""
    content = text or ""
    matched: list[str] = []
    for region, keywords in _REGION_PATTERNS.items():
        if any(kw in content for kw in keywords):
            matched.append(region)
    return matched
