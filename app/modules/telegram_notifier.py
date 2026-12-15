"""推播層｜Telegram 即時推播與 7 天去重防漏守衛（僅推給老闆確認，絕不自動聯絡賣家）。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx

from app.modules.matcher import MatchReport


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_alert_dedup_hash(canonical_url: str, listing_id: str) -> str:
    basis = canonical_url.strip() or listing_id.strip()
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def format_telegram_message(
    listing: dict[str, Any],
    spec: dict[str, Any],
    price_analysis: dict[str, Any],
    match_report: MatchReport,
) -> dict[str, Any]:
    """組合附原文連結、評分理由、建議出價、買家媒合與互動按鈕的 Telegram 推播訊息。"""
    tier = price_analysis.get("priority_tier", "A")
    score = price_analysis.get("anomaly_score", 0)
    asking = listing.get("asking_price")
    asking_str = "免費贈送" if asking == 0 else (f"NT${asking:,}" if asking is not None else "未標價")
    bid = price_analysis.get("suggested_bid")
    bid_str = f"NT${bid:,}" if bid is not None else "現場議價"

    buyers_lines = (
        "\n".join(
            f"  • {b['buyer_name']}（{b['contact_channel']}｜{b['match_reason']}）"
            for b in match_report.matched_buyers
        )
        if match_report.matched_buyers
        else "  • 暫無完全符合之買家，建議先收貨進宜蘭倉庫"
    )

    bundle_line = (
        f"\n🧩 套餐補件：{', '.join(match_report.bundle_opportunities)}"
        if match_report.bundle_opportunities
        else ""
    )

    text = (
        f"🚨 【{tier} 級情報｜{score} 分】{spec.get('equipment_name', '餐飲設備')}\n"
        f"📍 地區：{'、'.join(listing.get('regions', ['待確認']))}｜社團：{listing.get('group_name', '-')}\n"
        f"💰 開價：{asking_str}｜建議出價：{bid_str}\n"
        f"🏷️ 銘牌：品牌 {spec.get('brand', '待確認')} / 型號 {spec.get('model', '待確認')} / 電壓 {spec.get('voltage', '待確認')}\n"
        f"📦 庫存：{match_report.inventory_gap['gap_status']}{bundle_line}\n"
        f"💡 評分理由：{price_analysis.get('score_reason', '')}\n"
        f"👥 潛在買家媒合：\n{buyers_lines}\n"
        f"🔗 原文連結：{listing.get('post_url') or '（手動截圖／無連結）'}"
    )

    listing_id = str(listing.get("listing_id", "unknown"))
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ 已人工聯絡", "callback_data": f"contacted:{listing_id}"},
                {"text": "💬 複製回覆範本", "callback_data": f"template:{listing_id}"},
            ],
            [
                {"text": "🏪 加入收店線索", "callback_data": f"lead:{listing_id}"},
                {"text": "🚫 標記誤報", "callback_data": f"fp:{listing_id}"},
            ],
        ]
    }
    return {"text": text, "reply_markup": reply_markup}


class AlertDispatcher:
    """確保高價值情報不漏推、7 天內不重複推播，並記錄互動狀態。"""

    def __init__(self, db_path: str | Path = "data/phase5_alerts.db", score_threshold: float = 68.0) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.score_threshold = score_threshold
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    listing_id TEXT NOT NULL,
                    dedup_hash TEXT NOT NULL UNIQUE,
                    score REAL NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'telegram',
                    delivery_status TEXT NOT NULL,
                    action_status TEXT NOT NULL DEFAULT 'pending',
                    payload_json TEXT NOT NULL,
                    sent_at TEXT NOT NULL
                );
                """
            )

    def _already_sent_within_days(self, dedup_hash: str, days: int = 7) -> bool:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM alerts WHERE dedup_hash = ? AND sent_at >= ?",
                (dedup_hash, cutoff),
            ).fetchone()
            return row is not None

    def dispatch(
        self,
        listing: dict[str, Any],
        spec: dict[str, Any],
        price_analysis: dict[str, Any],
        match_report: MatchReport,
        dry_run: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        score = float(price_analysis.get("anomaly_score", 0.0))
        if score < self.score_threshold:
            return {"sent": False, "reason": "below_threshold", "score": score}

        dedup_hash = build_alert_dedup_hash(
            listing.get("canonical_url") or listing.get("post_url", ""),
            str(listing.get("listing_id", "")),
        )
        if self._already_sent_within_days(dedup_hash, days=7):
            return {"sent": False, "reason": "duplicate_within_7_days", "dedup_hash": dedup_hash}

        msg = format_telegram_message(listing, spec, price_analysis, match_report)
        delivery_status = "dry_run_recorded"

        bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        if not dry_run and bot_token and chat_id:
            resp = httpx.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": msg["text"],
                    "reply_markup": msg["reply_markup"],
                    "disable_web_page_preview": False,
                },
                timeout=10.0,
            )
            resp.raise_for_status()
            delivery_status = "telegram_sent"

        sent_at = now_iso or utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO alerts (
                    listing_id, dedup_hash, score, channel, delivery_status, payload_json, sent_at
                ) VALUES (?, ?, ?, 'telegram', ?, ?, ?)
                """,
                (
                    str(listing.get("listing_id", "")),
                    dedup_hash,
                    score,
                    delivery_status,
                    json.dumps(msg, ensure_ascii=False),
                    sent_at,
                ),
            )

        return {"sent": True, "delivery_status": delivery_status, "dedup_hash": dedup_hash, "message": msg}

    def handle_callback(self, callback_data: str) -> dict[str, str]:
        action, _, listing_id = callback_data.partition(":")
        with self._connect() as conn:
            conn.execute(
                "UPDATE alerts SET action_status = ? WHERE listing_id = ?",
                (action, listing_id),
            )
        return {"listing_id": listing_id, "action_status": action}
