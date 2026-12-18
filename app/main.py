"""湯圓二手雷達｜單一入口雲端服務（整合第 1–6 期、同行調貨串接、買家需求圖與後台 Basic Auth 保護）。"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from PIL import Image, ImageOps
from pydantic import ValidationError

from app.modules import portal_server, supabase_storage, webhook_server
from app.modules.dedup import DeduplicationEngine
from app.modules.matcher import match_listing_to_business
from app.modules.price_scorer import score_listing_value
from app.modules.telegram_notifier import AlertDispatcher
from app.modules.triage import TriageClassifier
from app.modules.vision_ocr import extract_specs_from_text_only
from app.scheduler import scheduler_loop

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("tangyuan.main")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
portal_server.STATIC_DIR = STATIC_DIR

basic_security = HTTPBasic(auto_error=False)

_dedup_engine = DeduplicationEngine()
_triage_clf = TriageClassifier()


def get_buyer_photo_dir() -> Path:
    db_dir = Path(os.getenv("PORTAL_DB_PATH", "data/portal_phase6.db")).parent
    p = db_dir / "buyer_photos"
    p.mkdir(parents=True, exist_ok=True)
    return p


def verify_admin_auth(credentials: HTTPBasicCredentials | None = Depends(basic_security)) -> None:
    """若已設定 PORTAL_ADMIN_PASS，則所有營運後台與修改 API 強制驗證帳密。"""
    expected_pass = os.getenv("PORTAL_ADMIN_PASS", "").strip()
    if not expected_pass:
        if os.getenv("RENDER") == "true":
            raise HTTPException(503, "尚未設定後台驗證")
        return
    expected_user = os.getenv("PORTAL_ADMIN_USER", "admin").strip()
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="需要管理者帳密驗證",
            headers={"WWW-Authenticate": "Basic"},
        )
    ok_user = secrets.compare_digest(credentials.username.encode("utf-8"), expected_user.encode("utf-8"))
    ok_pass = secrets.compare_digest(credentials.password.encode("utf-8"), expected_pass.encode("utf-8"))
    if not (ok_user and ok_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="帳號或密碼錯誤",
            headers={"WWW-Authenticate": "Basic"},
        )


def process_posts_through_pipeline(posts: list[dict[str, Any]], group_name: str = "") -> dict[str, Any]:
    """將進件貼文依序送入第 3→4→5→6 期管線處理。"""
    alerts_db_path = os.getenv("ALERTS_DB_PATH", "data/phase5_alerts.db")
    dispatcher = AlertDispatcher(db_path=alerts_db_path)

    buyers = portal_server.list_buyers()
    buyer_needs = [
        {
            "buyer_id": b.get("buyer_id", b.get("id", "")),
            "name": b.get("name", ""),
            "preferred_region": b.get("region", ""),
            "category": b.get("wanted_category", ""),
            "max_budget": b.get("max_budget"),
        }
        for b in buyers
    ]
    inv_items = portal_server.list_inventory()
    inv_counts: dict[str, int] = {}
    for item in inv_items:
        cat = item.get("category", "其他生財器具")
        inv_counts[cat] = inv_counts.get(cat, 0) + 1

    processed = []
    dedup_blocked = 0
    triage_rejected = 0

    for p in posts:
        post_url = p.get("post_url", "")
        raw_text = p.get("raw_text", "")
        lid = p.get("listing_id") or f"L-{abs(hash(post_url + raw_text)) % 10**8}"

        dedup_res = _dedup_engine.check_and_register(listing_id=lid, post_url=post_url, raw_text=raw_text)
        if dedup_res.get("is_duplicate"):
            dedup_blocked += 1
            continue

        tri = _triage_clf.classify(raw_text=raw_text, group_name=group_name)
        if not tri.passed:
            triage_rejected += 1
            continue

        spec = extract_specs_from_text_only(raw_text, category_hint=tri.equipment_category)
        analysis = score_listing_value(
            category=tri.equipment_category,
            intent_type=tri.intent_type,
            asking_price=tri.asking_price,
            regions=tri.regions,
            brand=spec.brand,
        )
        match_rep = match_listing_to_business(
            category=tri.equipment_category,
            raw_text=raw_text,
            asking_price=tri.asking_price,
            suggested_bid=analysis.suggested_bid,
            regions=tri.regions,
            buyer_needs=buyer_needs,
            inventory_counts_by_category=inv_counts,
        )

        dry_run = not bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))
        alert_res = dispatcher.dispatch(
            listing={
                "listing_id": lid,
                "canonical_url": post_url,
                "raw_text": raw_text,
                "regions": tri.regions,
                "category": tri.equipment_category,
                "intent_type": tri.intent_type,
                "asking_price": tri.asking_price,
            },
            spec=spec.to_dict(),
            price_analysis=analysis.to_dict(),
            match_report=match_rep,
            dry_run=dry_run,
        )

        portal_server.add_radar(
            portal_server.RadarManualIn(
                raw_text=raw_text,
                region=",".join(tri.regions) or "雙北／宜蘭",
                category=tri.equipment_category,
                asking_price=tri.asking_price,
            )
        )
        processed.append(
            {
                "listing_id": lid,
                "category": tri.equipment_category,
                "regions": tri.regions,
                "score": analysis.anomaly_score,
                "tier": analysis.priority_tier,
                "alert_sent": alert_res.get("sent", False),
            }
        )

    return {
        "processed_count": len(processed),
        "dedup_blocked": dedup_blocked,
        "triage_rejected": triage_rejected,
        "items": processed,
    }


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop_event = asyncio.Event()
    task = None
    if os.getenv("ENABLE_SCHEDULER", "false").lower() == "true":
        task = asyncio.create_task(scheduler_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        if task is not None:
            task.cancel()


app = FastAPI(title="湯圓二手雷達｜雲端整合服務", version="1.0.0", lifespan=lifespan)


@app.get("/health")
def health_check() -> dict[str, Any]:
    repo = webhook_server.get_repo()
    return {
        "status": "ok",
        "service": "tangyuan-radar-unified",
        "phase1_health": webhook_server.health_check(repo=repo),
    }


@app.post("/api/v1/ingest/muse", dependencies=[Depends(webhook_server.verify_webhook_token)])
def unified_ingest_muse(payload: webhook_server.MuseIngestPayload) -> dict[str, Any]:
    repo = webhook_server.get_repo()
    ingest_res = webhook_server.ingest_from_muse(payload=payload, repo=repo)
    raw_posts = [p.model_dump() for p in payload.posts]
    pipeline_res = process_posts_through_pipeline(raw_posts, group_name=payload.group_name)
    return {"ingest": ingest_res, "pipeline": pipeline_res}


@app.post("/api/v1/ingest/manual", dependencies=[Depends(webhook_server.verify_webhook_token)])
def unified_ingest_manual(payload: webhook_server.ManualIngestPayload) -> dict[str, Any]:
    repo = webhook_server.get_repo()
    ingest_res = webhook_server.ingest_manual(payload=payload, repo=repo)
    pipeline_res = process_posts_through_pipeline([payload.model_dump()], group_name="手動進件")
    return {"ingest": ingest_res, "pipeline": pipeline_res}


@app.post("/api/v1/audit/manual-check", dependencies=[Depends(webhook_server.verify_webhook_token)])
def unified_manual_check(payload: webhook_server.ManualAuditPayload) -> dict[str, Any]:
    return webhook_server.submit_manual_audit(payload=payload, repo=webhook_server.get_repo())


@app.get("/api/v1/reports/phase1", dependencies=[Depends(webhook_server.verify_webhook_token)])
def unified_phase1_report(hours: int = 72) -> dict[str, Any]:
    return webhook_server.get_phase1_report(hours=hours, repo=webhook_server.get_repo())


@app.get("/catalog", response_class=HTMLResponse)
def public_catalog_page() -> str:
    return portal_server.serve_public_catalog_preview()


@app.get("/api/v6/public-catalog")
def public_catalog_api() -> dict[str, Any]:
    return portal_server.list_public_catalog()


@app.get("/api/v6/public-wanted")
def public_wanted_api() -> dict[str, Any]:
    return portal_server.list_public_wanted()


BUYER_PHOTO_LIMIT = 10 * 1024 * 1024


def public_photo_bytes(content: bytes) -> bytes:
    """Publish only rendered pixels, never EXIF, GPS, comments or appended bytes."""
    if len(content) > BUYER_PHOTO_LIMIT:
        raise HTTPException(413, "參考相片不可超過 10 MB")
    try:
        with Image.open(BytesIO(content), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
            if image.width * image.height > 25_000_000:
                raise HTTPException(422, "參考相片請縮小至 2500 萬像素以內")
            image.thumbnail((2400, 2400))
            oriented = ImageOps.exif_transpose(image).convert("RGBA")
            pixels = Image.new("RGB", oriented.size, "white")
            pixels.paste(oriented, mask=oriented.getchannel("A"))
            output = BytesIO()
            pixels.save(output, format="JPEG", quality=90)
            return output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "無法讀取參考相片，請選擇 JPG、PNG、WebP 或 GIF") from exc


def get_buyer_bucket() -> str:
    return os.getenv("SUPABASE_BUYER_BUCKET", "buyer-photos").strip() or "buyer-photos"


@app.get("/api/v6/buyer-photos/{filename}")
def serve_buyer_photo(filename: str):
    safe_name = Path(filename).name
    if not portal_server.is_active_buyer_photo(safe_name):
        raise HTTPException(status_code=404, detail="找不到客戶需求相片")
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    target = get_buyer_photo_dir() / safe_name
    if not target.is_file():
        if supabase_storage.is_configured():
            data = supabase_storage.download_object(get_buyer_bucket(), safe_name)
            if data is None:
                raise HTTPException(status_code=404, detail="找不到客戶需求相片")
            if safe_name.startswith("public_"):
                return Response(data, media_type="image/jpeg", headers=headers)
            return Response(public_photo_bytes(data), media_type="image/jpeg", headers=headers)
        raise HTTPException(status_code=404, detail="找不到客戶需求相片")
    if safe_name.startswith("public_"):
        return FileResponse(target, media_type="image/jpeg", headers=headers)
    # Existing original photos stay untouched. Strip metadata before responding.
    with target.open("rb") as src:
        preview = public_photo_bytes(src.read(BUYER_PHOTO_LIMIT + 1))
    return Response(preview, media_type="image/jpeg", headers=headers)


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(verify_admin_auth)])
def admin_portal_page() -> str:
    return portal_server.serve_admin_portal()


@app.get("/api/v6/dashboard", dependencies=[Depends(verify_admin_auth)])
def admin_dashboard() -> dict[str, Any]:
    return portal_server.get_dashboard()


@app.get("/api/v6/inventory", dependencies=[Depends(verify_admin_auth)])
def admin_list_inventory() -> list[dict[str, Any]]:
    return portal_server.list_inventory()


@app.post("/api/v6/inventory", dependencies=[Depends(verify_admin_auth)])
def admin_upsert_inventory(item: portal_server.InventoryIn) -> dict[str, Any]:
    return portal_server.upsert_inventory(item)


@app.post("/api/v6/inventory/{sku}/sold", dependencies=[Depends(verify_admin_auth)])
def admin_mark_inventory_sold(sku: str) -> dict[str, Any]:
    return portal_server.mark_inventory_sold(sku)


@app.delete("/api/v6/inventory/{sku}", dependencies=[Depends(verify_admin_auth)])
def admin_delete_inventory(sku: str) -> dict[str, Any]:
    return portal_server.delete_inventory(sku)


@app.get("/api/v6/buyers", dependencies=[Depends(verify_admin_auth)])
def admin_list_buyers() -> list[dict[str, Any]]:
    return portal_server.list_buyers()


@app.post("/api/v6/buyers", dependencies=[Depends(verify_admin_auth)])
def admin_add_buyer(buyer: portal_server.BuyerIn) -> dict[str, Any]:
    return portal_server.add_buyer(buyer)


@app.post("/api/v6/buyers/upload", dependencies=[Depends(verify_admin_auth)])
def admin_add_buyer_with_photo(
    name: str = Form(...),
    contact: str = Form(...),
    equipment_name: str | None = Form(None),
    category: str = Form("冷藏冷凍設備"),
    max_budget: int | None = Form(None),
    region: str = Form("宜蘭"),
    notes: str = Form(""),
    photo: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    try:
        buyer = portal_server.BuyerIn(
            name=name, contact=contact, category=category, max_budget=max_budget,
            region=region, notes=notes,
            **({"equipment_name": equipment_name} if equipment_name is not None else {}),
        )
    except ValidationError as exc:
        raise HTTPException(422, "請確認買家稱呼、聯絡方式、設備名稱、分類和預算") from exc
    if not photo or not photo.filename:
        raise HTTPException(422, "請上傳客戶需求設備參考照片")

    content = public_photo_bytes(photo.file.read(BUYER_PHOTO_LIMIT + 1))
    fname = f"public_{uuid.uuid4().hex}.jpg"
    buyer.photo_url = f"/api/v6/buyer-photos/{fname}"
    if supabase_storage.is_configured():
        bucket = get_buyer_bucket()
        try:
            supabase_storage.upload_object(bucket, fname, content, content_type="image/jpeg")
            return portal_server.add_buyer(buyer)
        except Exception:
            supabase_storage.delete_object(bucket, fname)
            raise
    path = get_buyer_photo_dir() / fname
    try:
        path.write_bytes(content)
        return portal_server.add_buyer(buyer)
    except Exception:
        path.unlink(missing_ok=True)
        raise


@app.get("/api/v6/peers/config", dependencies=[Depends(verify_admin_auth)])
def admin_peer_config() -> dict[str, Any]:
    return {"peer_portal_url": os.getenv("PEER_PORTAL_URL", "https://tangyuan-peers.onrender.com").rstrip("/")}


@app.get("/api/v6/peers/listings", dependencies=[Depends(verify_admin_auth)])
def admin_fetch_peer_listings(category: str = "") -> dict[str, Any]:
    peer_url = os.getenv("PEER_PORTAL_URL", "https://tangyuan-peers.onrender.com").rstrip("/")
    token = os.getenv("RADAR_WEBHOOK_TOKEN", "").strip()
    headers = {"X-Radar-Token": token} if token else {}
    try:
        r = httpx.get(
            f"{peer_url}/api/peers/listings",
            params={"category": category} if category else {},
            headers=headers,
            timeout=8.0,
        )
        if r.status_code != 200:
            return {"peer_portal_url": peer_url, "items": [], "error": f"HTTP {r.status_code}"}
        rows = r.json()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid listings")
        return {"peer_portal_url": peer_url, "items": rows}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return {"peer_portal_url": peer_url, "items": [], "error": "無法讀取同行站資料"}


@app.get("/api/v6/leads", dependencies=[Depends(verify_admin_auth)])
def admin_list_leads() -> list[dict[str, Any]]:
    return portal_server.list_leads()


@app.post("/api/v6/leads", dependencies=[Depends(verify_admin_auth)])
def admin_add_lead(lead: portal_server.LeadIn) -> dict[str, Any]:
    return portal_server.add_lead(lead)


@app.get("/api/v6/radar", dependencies=[Depends(verify_admin_auth)])
def admin_list_radar() -> list[dict[str, Any]]:
    return portal_server.list_radar()


@app.post("/api/v6/radar", dependencies=[Depends(verify_admin_auth)])
def admin_add_radar(item: portal_server.RadarManualIn) -> dict[str, Any]:
    return portal_server.add_radar(item)


@app.get("/api/v6/templates", dependencies=[Depends(verify_admin_auth)])
def admin_list_templates() -> list[dict[str, Any]]:
    return portal_server.list_templates()


@app.post("/api/v6/drive/sync", dependencies=[Depends(verify_admin_auth)])
def admin_sync_drive(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.modules.drive_sync import sync_drive_catalog_from_env, sync_drive_files_to_portal

    if payload and isinstance(payload.get("files"), list):
        return sync_drive_files_to_portal(files=payload["files"])
    res = sync_drive_catalog_from_env()
    if not res.get("enabled"):
        raise HTTPException(status_code=400, detail="尚未設定 GOOGLE_DRIVE_API_KEY，請先於 Render Environment 補入")
    return res


@app.get("/api/v6/drive/status", dependencies=[Depends(verify_admin_auth)])
def admin_drive_status() -> dict[str, Any]:
    from app.modules.drive_sync import ensure_drive_columns

    db = portal_server.get_portal_db()
    ensure_drive_columns(db)
    with db._connect() as conn:
        synced_cnt = portal_server._scalar(
            conn,
            "SELECT COUNT(*) AS cnt FROM inventory WHERE drive_file_id IS NOT NULL AND drive_file_id != ''",
        )
        pending_cnt = portal_server._scalar(
            conn,
            "SELECT COUNT(*) AS cnt FROM inventory WHERE drive_file_id != '' AND asking_price IS NULL AND status != 'sold'",
        )
    return {
        "folder_id": portal_server.DRIVE_CATALOG_FOLDER_ID,
        "api_key_configured": bool(os.getenv("GOOGLE_DRIVE_API_KEY", "").strip()),
        "synced_count": synced_cnt,
        "pending_pricing_count": pending_cnt,
    }
