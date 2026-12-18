"""Google Drive「202612月新修好二手圖」唯一圖庫增量同步模組。"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from app.modules.portal_server import (
    DRIVE_CATALOG_FOLDER_ID,
    PortalDB,
    get_portal_db,
    infer_equipment_category,
    is_postgres,
    utc_now_iso,
)

logger = logging.getLogger("tangyuan.drive_sync")


def ensure_drive_columns(db: PortalDB) -> None:
    """確保 inventory 資料表具備 Drive 同步欄位（相容 SQLite 與 PostgreSQL）。"""
    with db._connect() as conn:
        if is_postgres():
            rows = conn.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'inventory'
                """
            ).fetchall()
            cols = {r["column_name"] for r in rows}
            if "drive_file_id" not in cols:
                conn.execute("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS drive_file_id TEXT NOT NULL DEFAULT ''")
            if "drive_view_url" not in cols:
                conn.execute("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS drive_view_url TEXT NOT NULL DEFAULT ''")
            if "thumbnail_url" not in cols:
                conn.execute("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS thumbnail_url TEXT NOT NULL DEFAULT ''")
            return
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(inventory)").fetchall()}
        if "drive_file_id" not in cols:
            conn.execute("ALTER TABLE inventory ADD COLUMN drive_file_id TEXT DEFAULT ''")
        if "drive_view_url" not in cols:
            conn.execute("ALTER TABLE inventory ADD COLUMN drive_view_url TEXT DEFAULT ''")
        if "thumbnail_url" not in cols:
            conn.execute("ALTER TABLE inventory ADD COLUMN thumbnail_url TEXT DEFAULT ''")


def list_drive_folder_images(
    folder_id: str = DRIVE_CATALOG_FOLDER_ID,
    api_key: str | None = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """透過 Google Drive API v3 列出指定資料夾內未刪除之圖片檔案。"""
    key = (api_key or os.getenv("GOOGLE_DRIVE_API_KEY", "")).strip()
    if not key:
        raise ValueError("尚未設定 GOOGLE_DRIVE_API_KEY，無法讀取 Google Drive 圖庫")

    params = {
        "q": f"'{folder_id}' in parents and trashed = false and mimeType contains 'image/'",
        "fields": "files(id,name,mimeType,webViewLink,thumbnailLink,createdTime)",
        "orderBy": "createdTime desc",
        "pageSize": "100",
        "key": key,
    }
    url = f"https://www.googleapis.com/drive/v3/files?{urlencode(params)}"
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url)
        resp.raise_for_status()
        data = resp.json()
    return list(data.get("files", []))


def sync_drive_files_to_portal(
    files: list[dict[str, Any]],
    db: PortalDB | None = None,
    folder_id: str = DRIVE_CATALOG_FOLDER_ID,
) -> dict[str, Any]:
    """增量同步 Drive 圖片至 portal inventory（已存在或已刪除之 drive_file_id 自動跳過）。"""
    target_db = db or get_portal_db()
    ensure_drive_columns(target_db)

    with target_db._connect() as conn:
        if is_postgres():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deleted_drive_files (
                    drive_file_id TEXT PRIMARY KEY,
                    sku TEXT NOT NULL DEFAULT '',
                    deleted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        else:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deleted_drive_files (
                    drive_file_id TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL
                )
                """
            )
        existing_rows = conn.execute(
            "SELECT drive_file_id FROM inventory WHERE drive_file_id IS NOT NULL AND drive_file_id != ''"
        ).fetchall()
        deleted_rows = conn.execute("SELECT drive_file_id FROM deleted_drive_files").fetchall()
        existing_ids = {r["drive_file_id"] for r in existing_rows} | {r["drive_file_id"] for r in deleted_rows}

        inserted = 0
        skipped = 0
        new_skus: list[str] = []

        for f in files:
            fid = str(f.get("id", "")).strip()
            if not fid:
                continue
            if fid in existing_ids:
                skipped += 1
                continue

            raw_name = str(f.get("name", "")).strip() or f"待補品名_{fid[:8]}"
            clean_name = Path(raw_name).stem or raw_name
            category = infer_equipment_category(clean_name)
            sku = f"DRV-{hashlib.sha1(fid.encode('utf-8')).hexdigest()[:10].upper()}"
            view_url = str(f.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view")
            thumb_url = str(f.get("thumbnailLink") or f"https://drive.google.com/thumbnail?id={fid}&sz=w600")

            insert_sql = (
                """
                INSERT INTO inventory (
                    sku, name, category, brand, model, voltage,
                    asking_price, floor_price, status, drive_folder_id,
                    drive_file_id, drive_view_url, thumbnail_url, internal_notes, updated_at
                )
                VALUES (?, ?, ?, '待確認', '待確認', '待確認', NULL, NULL, 'pending_pricing', ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sku) DO NOTHING
                """
                if is_postgres()
                else """
                INSERT OR IGNORE INTO inventory (
                    sku, name, category, brand, model, voltage,
                    asking_price, floor_price, status, drive_folder_id,
                    drive_file_id, drive_view_url, thumbnail_url, internal_notes, updated_at
                )
                VALUES (?, ?, ?, '待確認', '待確認', '待確認', NULL, NULL, 'pending_pricing', ?, ?, ?, ?, ?, ?)
                """
            )
            conn.execute(
                insert_sql,
                (
                    sku,
                    clean_name,
                    category,
                    folder_id,
                    fid,
                    view_url,
                    thumb_url,
                    f"由 Drive 圖庫自動同步（{raw_name}）",
                    utc_now_iso(),
                ),
            )
            existing_ids.add(fid)
            inserted += 1
            new_skus.append(sku)

    return {
        "folder_id": folder_id,
        "fetched": len(files),
        "inserted": inserted,
        "skipped": skipped,
        "new_skus": new_skus,
    }


def sync_drive_catalog_from_env(db: PortalDB | None = None) -> dict[str, Any]:
    """從環境變數讀取 GOOGLE_DRIVE_API_KEY 並執行一次增量同步。"""
    key = os.getenv("GOOGLE_DRIVE_API_KEY", "").strip()
    if not key:
        return {"enabled": False, "reason": "GOOGLE_DRIVE_API_KEY_NOT_SET"}
    folder_id = os.getenv("DRIVE_CATALOG_FOLDER_ID", DRIVE_CATALOG_FOLDER_ID).strip() or DRIVE_CATALOG_FOLDER_ID
    files = list_drive_folder_images(folder_id=folder_id, api_key=key)
    res = sync_drive_files_to_portal(files=files, db=db, folder_id=folder_id)
    res["enabled"] = True
    return res
