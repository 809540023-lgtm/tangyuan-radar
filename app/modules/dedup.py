"""三層去重引擎：標準化網址、跨社團文字 Jaccard 相似度、圖片 dHash 漢明距離。"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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


def canonicalize_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    if netloc in {"m.facebook.com", "mbasic.facebook.com", "mobile.facebook.com", "facebook.com"}:
        netloc = "www.facebook.com"
    clean_path = re.sub(r"/+", "/", parsed.path).rstrip("/")
    kept = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k not in _STRIP_QUERY_KEYS and not k.startswith("__cft__")
    ]
    kept.sort()
    return urlunparse((scheme, netloc, clean_path, "", urlencode(kept), ""))


def normalize_for_similarity(text: str) -> str:
    """移除常見寒暄、表情符號與多餘空白，保留設備與價格關鍵資訊。"""
    cleaned = re.sub(r"https?://\S+", "", text or "")
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "", cleaned)
    return cleaned.lower()


def char_ngrams(text: str, n: int = 3) -> set[str]:
    norm = normalize_for_similarity(text)
    if not norm:
        return set()
    if len(norm) <= n:
        return {norm}
    return {norm[i : i + n] for i in range(len(norm) - n + 1)}


def text_jaccard_similarity(text_a: str, text_b: str, n: int = 3) -> float:
    set_a = char_ngrams(text_a, n=n)
    set_b = char_ngrams(text_b, n=n)
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    union = len(set_a | set_b)
    return round(inter / union, 4)


def compute_image_dhash(image_bytes: bytes, hash_size: int = 8) -> str:
    """計算圖片 64-bit 差異雜湊（dHash）；若無 Pillow 則退回 SHA-256 前 16 碼。"""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("L").resize((hash_size + 1, hash_size))
        pixels = list(img.getdata())
        bits = []
        for row in range(hash_size):
            offset = row * (hash_size + 1)
            for col in range(hash_size):
                bits.append("1" if pixels[offset + col] > pixels[offset + col + 1] else "0")
        return f"{int(''.join(bits), 2):016x}"
    except Exception:
        return hashlib.sha256(image_bytes).hexdigest()[:16]


def hamming_distance_hex(hex_a: str, hex_b: str) -> int:
    if not hex_a or not hex_b or len(hex_a) != len(hex_b):
        return 64
    xor_val = int(hex_a, 16) ^ int(hex_b, 16)
    return xor_val.bit_count()


@dataclass
class DedupCandidate:
    listing_id: str
    post_url: str
    raw_text: str
    image_dhash: str = ""


class DeduplicationEngine:
    """維護近期貼文索引，判斷新進件是否為 URL 重複、跨社團文字重複或同圖重複。"""

    def __init__(self, text_threshold: float = 0.72, image_hamming_threshold: int = 6) -> None:
        self.text_threshold = text_threshold
        self.image_hamming_threshold = image_hamming_threshold
        self._url_index: dict[str, str] = {}
        self._candidates: list[DedupCandidate] = []

    def check_and_register(
        self,
        listing_id: str,
        post_url: str,
        raw_text: str,
        image_dhash: str = "",
    ) -> dict[str, object]:
        canon = canonicalize_url(post_url)
        if canon and canon in self._url_index:
            return {
                "is_duplicate": True,
                "reason": "exact_canonical_url",
                "matched_listing_id": self._url_index[canon],
                "similarity": 1.0,
            }

        for prev in self._candidates:
            if image_dhash and prev.image_dhash:
                dist = hamming_distance_hex(image_dhash, prev.image_dhash)
                if dist <= self.image_hamming_threshold:
                    return {
                        "is_duplicate": True,
                        "reason": "image_dhash_match",
                        "matched_listing_id": prev.listing_id,
                        "similarity": round(1.0 - dist / 64.0, 4),
                    }

            sim = text_jaccard_similarity(raw_text, prev.raw_text)
            if sim >= self.text_threshold:
                return {
                    "is_duplicate": True,
                    "reason": "cross_group_text_similarity",
                    "matched_listing_id": prev.listing_id,
                    "similarity": sim,
                }

        if canon:
            self._url_index[canon] = listing_id
        self._candidates.append(
            DedupCandidate(
                listing_id=listing_id,
                post_url=canon,
                raw_text=raw_text,
                image_dhash=image_dhash,
            )
        )
        return {"is_duplicate": False, "reason": "unique", "matched_listing_id": None, "similarity": 0.0}
