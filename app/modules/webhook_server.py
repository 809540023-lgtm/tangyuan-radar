"""FastAPI Webhook 接收端：支援 Meta Muse 巡檢回傳、手動貼文進件與即時驗收報表。"""

from __future__ import annotations

import os
import secrets
import time
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app.modules.storage import RadarRepository, get_default_repo

app = FastAPI(
    title="湯圓二手雷達｜第 1 條採集驗證服務",
    version="1.0.0",
)


def get_repo() -> RadarRepository:
    return get_default_repo()


def verify_webhook_token(x_radar_token: str | None = Header(default=None)) -> None:
    expected = os.getenv("RADAR_WEBHOOK_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=500, detail="Server missing RADAR_WEBHOOK_TOKEN configuration.")
    if not x_radar_token or not secrets.compare_digest(x_radar_token, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Radar-Token header.")


class PostItem(BaseModel):
    post_url: str = ""
    author_name: str = ""
    posted_at: str = ""
    raw_text: str = Field(..., min_length=1)
    image_urls: list[str] = Field(default_factory=list)


class MuseIngestPayload(BaseModel):
    source_id: str = Field(..., min_length=1)
    group_name: str = ""
    status: Literal["ok", "rate_limited", "checkpoint", "error"] = "ok"
    error_message: str = ""
    posts: list[PostItem] = Field(default_factory=list)


class ManualIngestPayload(BaseModel):
    source_label: str = "manual_paste"
    post_url: str = ""
    author_name: str = ""
    raw_text: str = Field(..., min_length=1)
    image_urls: list[str] = Field(default_factory=list)


class ManualAuditPayload(BaseModel):
    source_id: str = Field(..., min_length=1)
    audit_slot: str = Field(..., description="例如 2026-12-16_12:00")
    actual_relevant_posts: int = Field(..., ge=0)
    captured_relevant_posts: int = Field(..., ge=0)
    notes: str = ""


@app.get("/health")
def health_check(repo: RadarRepository = Depends(get_repo)) -> dict:
    sources = repo.list_sources()
    tripped = [s["source_id"] for s in sources if s["status"] == "tripped"]
    return {
        "status": "degraded" if tripped else "ok",
        "sources_count": len(sources),
        "tripped_sources": tripped,
    }


@app.post("/api/v1/ingest/muse", dependencies=[Depends(verify_webhook_token)])
def ingest_from_muse(
    payload: MuseIngestPayload,
    repo: RadarRepository = Depends(get_repo),
) -> dict:
    """接收 Meta Muse 背景巡檢結果；若回報 checkpoint 或限流立即熔斷停止。"""
    t0 = time.perf_counter()

    if payload.status in {"checkpoint", "rate_limited", "error"}:
        is_account_alert = payload.status == "checkpoint"
        immediate_trip = payload.status in {"checkpoint", "rate_limited"}
        state = repo.record_failure(
            source_id=payload.source_id,
            track="muse_webhook",
            error_message=payload.error_message or f"Muse reported {payload.status}",
            http_status=429 if payload.status == "rate_limited" else 403,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            immediate_trip=immediate_trip,
            account_alert=is_account_alert,
        )
        return {
            "accepted": False,
            "action": "circuit_breaker_updated",
            "source_state": state,
        }

    if repo.is_source_tripped(payload.source_id):
        raise HTTPException(
            status_code=423,
            detail=f"Source '{payload.source_id}' is tripped. Inspect and reset before resuming.",
        )

    result = repo.ingest_posts(
        source_id=payload.source_id,
        track="muse_webhook",
        group_name=payload.group_name or payload.source_id,
        posts=[p.model_dump() for p in payload.posts],
        latency_ms=int((time.perf_counter() - t0) * 1000),
        http_status=200,
    )
    return {"accepted": True, **result}


@app.post("/api/v1/ingest/manual", dependencies=[Depends(verify_webhook_token)])
def ingest_manual(
    payload: ManualIngestPayload,
    repo: RadarRepository = Depends(get_repo),
) -> dict:
    """正式手動貼文／連結進件入口（零封號風險）。"""
    t0 = time.perf_counter()
    result = repo.ingest_posts(
        source_id="manual_entry",
        track="manual",
        group_name=payload.source_label,
        posts=[
            {
                "post_url": payload.post_url,
                "author_name": payload.author_name,
                "posted_at": "",
                "raw_text": payload.raw_text,
                "image_urls": payload.image_urls,
            }
        ],
        latency_ms=int((time.perf_counter() - t0) * 1000),
        http_status=200,
    )
    return {"accepted": True, **result}


@app.post("/api/v1/audit/manual-check", dependencies=[Depends(verify_webhook_token)])
def submit_manual_audit(
    payload: ManualAuditPayload,
    repo: RadarRepository = Depends(get_repo),
) -> dict:
    """記錄每日 12:00 / 20:00 人工抽查基準，用於計算真實漏抓率。"""
    if payload.captured_relevant_posts > payload.actual_relevant_posts:
        raise HTTPException(
            status_code=422,
            detail="captured_relevant_posts cannot exceed actual_relevant_posts.",
        )
    audit_id = repo.record_manual_audit(
        source_id=payload.source_id,
        audit_slot=payload.audit_slot,
        actual_relevant_posts=payload.actual_relevant_posts,
        captured_relevant_posts=payload.captured_relevant_posts,
        notes=payload.notes,
    )
    return {"recorded": True, "audit_id": audit_id}


@app.get("/api/v1/reports/phase1", dependencies=[Depends(verify_webhook_token)])
def get_phase1_report(
    hours: int = Query(default=72, ge=1, le=720),
    repo: RadarRepository = Depends(get_repo),
) -> dict:
    return repo.build_phase1_report(hours=hours)
