"""第 6 條統一營運後台服務：徹底移除 localStorage，所有操作直接讀寫資料庫。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
DRIVE_CATALOG_FOLDER_ID = "1CETucRvT5d0zAMIDxO_VPeXDTVZ6k1y2"

DEFAULT_TEMPLATES = [
    ("tpl_01", "詢問賣家銘牌與現況", "您好，請問這台設備目前正常運作嗎？方便拍一張機身銘牌（型號、年份、電壓）嗎？北部／宜蘭可配合時間現場看貨自取。"),
    ("tpl_02", "急售／歇業整批收購", "老闆您好，我們專收北部與宜蘭二手餐飲設備，若店面急著交屋清場，我們可直接現場估價、現金結清並派車載走。"),
    ("tpl_03", "買家報價（宜蘭自取優先）", "您好！這台目前在宜蘭倉庫現貨，公開售價 NT$ {asking_price}（宜蘭自取價，現場可通電測試）；如需回頭車派送，運費實支實付。"),
    ("tpl_04", "規格待確認誠實回覆", "這台的電壓／精確尺寸目前標記「待確認」，我們倉庫現場實測確認後再拍照回傳給您，確定符合配置再下單！"),
    ("tpl_05", "冷藏冷凍設備通電試機說明", "這台冷藏／冷凍設備我們都會在宜蘭倉庫現場插電測試壓縮機運轉與降溫狀況，您來看貨時也能現場確認溫度沒問題再帶走。"),
    ("tpl_06", "瓦斯爐／熱食設備氣別確認", "請問您店內使用的是天然氣還是桶裝瓦斯？這台爐具的氣別與點火狀況我們會先幫您確認清楚，避免買回去不能接管。"),
    ("tpl_07", "不鏽鋼水槽／工作台尺寸丈量", "這組不鏽鋼水槽／工作台因為現場空間常差幾公分就放不下，建議您先量好門寬與擺放位置尺寸，我們倉庫幫您實際拉捲尺拍照確認！"),
    ("tpl_08", "咖啡機／飲品設備水電提醒", "吧台飲品機與蒸烤箱類設備需要特別留意 220V 電源與進排水管線配置，確認現場水電條件符合後我們再安排交機。"),
    ("tpl_09", "全台回頭車／專車運費說明", "我們位於宜蘭倉庫，自取免運；雙北與外縣市可協助媒合回頭車或專車運送，運費依距離與樓層由買家實支實付。"),
    ("tpl_10", "預約宜蘭倉庫現場看貨", "歡迎預約來宜蘭倉庫現場看貨！請先告訴我您方便來的日期時段，以及想看哪幾台設備，我幫您先留位置並準備插電測試。"),
    ("tpl_11", "同行調貨詢價話術", "老闆您好，看到您那邊有【設備名稱】預售 NT$ {asking_price}，我這邊有確定買家在找這台，請問目前還有貨嗎？方便確認銘牌與自取地點嗎？"),
    ("tpl_12", "二手設備現況點交約定", "二手餐飲設備以現場看貨測試現況點交為主，確認外觀、功能與附件無誤後再付款載走，買賣雙方都安心！"),
]


def infer_equipment_category(name: str) -> str:
    """依檔名或品名關鍵字自動分類，不推測未寫出的品牌/型號/電壓。"""
    n = (name or "").lower()
    if any(k in n for k in ("冰箱", "冷凍", "冷藏", "冰櫃", "製冰", "冷凍展示櫃")):
        return "冷藏冷凍設備"
    if any(k in n for k in ("瓦斯爐", "快速爐", "煎台", "烤爐", "蒸烤箱", "烤箱", "油炸", "電炸", "煮飯鍋", "壓餅", "烤地瓜")):
        return "烹飪加熱設備"
    if any(k in n for k in ("水槽", "工作台", "料理台", "流理台", "攤車", "餐車", "吊櫃", "拉籃")):
        return "不鏽鋼調理台與水槽"
    if any(k in n for k in ("洗碗機", "烘碗機", "微波爐", "電鍋", "電子鍋", "切肉機", "烘乾機", "熱水器", "保溫台", "保溫", "打熱機", "開水機", "洗衣機", "湯茶桶", "電湯鍋")):
        return "餐飲機械與電器"
    if any(k in n for k in ("冷氣", "抽風", "靜電", "抽油煙", "立扇")):
        return "空調與排煙設備"
    return "其他生財器具"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PortalDB:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path or os.getenv("PORTAL_DB_PATH", "data/portal_phase6.db"))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS inventory (
                    sku TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    brand TEXT DEFAULT '待確認',
                    model TEXT DEFAULT '待確認',
                    voltage TEXT DEFAULT '待確認',
                    asking_price INTEGER,
                    floor_price INTEGER,
                    status TEXT NOT NULL DEFAULT 'pending_pricing',
                    drive_folder_id TEXT NOT NULL DEFAULT '{DRIVE_CATALOG_FOLDER_ID}',
                    drive_file_id TEXT DEFAULT '',
                    drive_view_url TEXT DEFAULT '',
                    thumbnail_url TEXT DEFAULT '',
                    internal_notes TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                DROP VIEW IF EXISTS public_inventory_catalog;
                CREATE VIEW public_inventory_catalog AS
                SELECT sku, name, category, brand, model, voltage, asking_price, status, drive_file_id, drive_view_url, thumbnail_url, updated_at
                FROM inventory
                WHERE status != 'sold';

                CREATE TABLE IF NOT EXISTS buyers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    contact TEXT NOT NULL,
                    category TEXT NOT NULL,
                    max_budget INTEGER,
                    region TEXT DEFAULT '宜蘭',
                    photo_url TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    region TEXT NOT NULL,
                    signal_type TEXT DEFAULT 'closure',
                    source_url TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS radar_inbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_text TEXT NOT NULL,
                    region TEXT DEFAULT '待確認',
                    category TEXT DEFAULT '其他生財器具',
                    asking_price INTEGER,
                    score REAL DEFAULT 75.0,
                    status TEXT NOT NULL DEFAULT 'new',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS templates (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deleted_drive_files (
                    drive_file_id TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL
                );
                """
            )
            buyer_cols = {r["name"] for r in conn.execute("PRAGMA table_info(buyers)").fetchall()}
            if "photo_url" not in buyer_cols:
                conn.execute("ALTER TABLE buyers ADD COLUMN photo_url TEXT DEFAULT ''")
            if "notes" not in buyer_cols:
                conn.execute("ALTER TABLE buyers ADD COLUMN notes TEXT DEFAULT ''")

            for tid, title, content in DEFAULT_TEMPLATES:
                conn.execute(
                    "INSERT OR IGNORE INTO templates (id, title, content) VALUES (?, ?, ?)",
                    (tid, title, content),
                )

            # 自動幫既有未分類商品補齊分類
            rows = conn.execute("SELECT sku, name, category FROM inventory").fetchall()
            for r in rows:
                if r["category"] == "其他生財器具":
                    inferred = infer_equipment_category(r["name"])
                    if inferred != "其他生財器具":
                        conn.execute("UPDATE inventory SET category = ? WHERE sku = ?", (inferred, r["sku"]))


app = FastAPI(title="湯圓二手雷達｜營運後台與公開型錄預覽", version="6.0.0")


def get_portal_db() -> PortalDB:
    return PortalDB()


class InventoryIn(BaseModel):
    sku: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    category: str = "冷藏冷凍設備"
    brand: str = "待確認"
    model: str = "待確認"
    voltage: str = "待確認"
    asking_price: int | None = Field(default=None, ge=0)
    floor_price: int | None = Field(default=None, ge=0)
    status: str | None = None
    internal_notes: str = ""


class BuyerIn(BaseModel):
    name: str = Field(..., min_length=1)
    contact: str = Field(..., min_length=1)
    category: str = "冷藏冷凍設備"
    max_budget: int | None = Field(default=None, ge=0)
    region: str = "宜蘭"
    photo_url: str = ""
    notes: str = ""


class LeadIn(BaseModel):
    title: str = Field(..., min_length=1)
    region: str = "宜蘭"
    signal_type: str = "closure"
    source_url: str = ""


class RadarManualIn(BaseModel):
    raw_text: str = Field(..., min_length=1)
    region: str = "雙北／宜蘭"
    category: str = "冷藏冷凍設備"
    asking_price: int | None = None


@app.get("/", response_class=HTMLResponse)
def serve_admin_portal() -> str:
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/catalog", response_class=HTMLResponse)
def serve_public_catalog_preview() -> str:
    return (STATIC_DIR / "catalog.html").read_text(encoding="utf-8")


@app.get("/api/v6/dashboard")
def get_dashboard() -> dict[str, Any]:
    db = get_portal_db()
    with db._connect() as conn:
        inv_total = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
        inv_pending = conn.execute("SELECT COUNT(*) FROM inventory WHERE asking_price IS NULL AND status != 'sold'").fetchone()[0]
        buyers_cnt = conn.execute("SELECT COUNT(*) FROM buyers WHERE status = 'active'").fetchone()[0]
        leads_cnt = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        radar_cnt = conn.execute("SELECT COUNT(*) FROM radar_inbox").fetchone()[0]
    return {
        "inventory_total": inv_total,
        "inventory_pending_pricing": inv_pending,
        "active_buyers": buyers_cnt,
        "leads_count": leads_cnt,
        "radar_inbox_count": radar_cnt,
        "drive_catalog_folder_id": DRIVE_CATALOG_FOLDER_ID,
        "public_release_status": "internal_preview_only",
    }


@app.get("/api/v6/inventory")
def list_inventory() -> list[dict[str, Any]]:
    db = get_portal_db()
    with db._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM inventory ORDER BY updated_at DESC").fetchall()]


@app.post("/api/v6/inventory")
def upsert_inventory(item: InventoryIn) -> dict[str, Any]:
    if item.floor_price is not None and item.asking_price is not None and item.floor_price > item.asking_price:
        raise HTTPException(status_code=422, detail="底價不可高於公開售價")
    if item.status == "sold":
        status = "sold"
    else:
        status = "ready" if item.asking_price is not None else "pending_pricing"
    db = get_portal_db()
    with db._connect() as conn:
        conn.execute(
            """
            INSERT INTO inventory (sku, name, category, brand, model, voltage, asking_price, floor_price, status, internal_notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sku) DO UPDATE SET
                name=excluded.name, category=excluded.category, brand=excluded.brand,
                model=excluded.model, voltage=excluded.voltage, asking_price=excluded.asking_price,
                floor_price=excluded.floor_price, status=excluded.status,
                internal_notes=excluded.internal_notes, updated_at=excluded.updated_at
            """,
            (
                item.sku, item.name, item.category, item.brand or "待確認",
                item.model or "待確認", item.voltage or "待確認",
                item.asking_price, item.floor_price, status, item.internal_notes, utc_now_iso(),
            ),
        )
    return {"saved": True, "sku": item.sku, "status": status}


@app.post("/api/v6/inventory/{sku}/sold")
def mark_inventory_sold(sku: str) -> dict[str, Any]:
    db = get_portal_db()
    with db._connect() as conn:
        cur = conn.execute(
            "UPDATE inventory SET status = 'sold', updated_at = ? WHERE sku = ?",
            (utc_now_iso(), sku),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"找不到商品 {sku}")
    return {"saved": True, "sku": sku, "status": "sold"}


@app.delete("/api/v6/inventory/{sku}")
def delete_inventory(sku: str) -> dict[str, Any]:
    db = get_portal_db()
    with db._connect() as conn:
        row = conn.execute("SELECT drive_file_id FROM inventory WHERE sku = ?", (sku,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"找不到商品 {sku}")
        fid = str(row["drive_file_id"] or "").strip()
        if fid:
            conn.execute(
                "INSERT OR IGNORE INTO deleted_drive_files (drive_file_id, deleted_at) VALUES (?, ?)",
                (fid, utc_now_iso()),
            )
        conn.execute("DELETE FROM inventory WHERE sku = ?", (sku,))
    return {"deleted": True, "sku": sku}


@app.get("/api/v6/public-catalog")
def list_public_catalog() -> dict[str, Any]:
    """公開型錄資料端點：顯示所有未售出設備，嚴格隔離 floor_price 與 internal_notes。"""
    db = get_portal_db()
    with db._connect() as conn:
        items = [dict(r) for r in conn.execute("SELECT * FROM public_inventory_catalog ORDER BY updated_at DESC").fetchall()]
    return {"release_mode": "public_full_inventory", "items": items}


@app.get("/api/v6/public-wanted")
def list_public_wanted() -> dict[str, Any]:
    """對同行公開的買家徵求清單（含需求參考圖，嚴格隱藏買家姓名與聯絡方式）。"""
    db = get_portal_db()
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT id, category, max_budget, region, photo_url, notes, created_at FROM buyers WHERE status = 'active' ORDER BY id DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/api/v6/buyers")
def list_buyers() -> list[dict[str, Any]]:
    db = get_portal_db()
    with db._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM buyers ORDER BY id DESC").fetchall()]


@app.post("/api/v6/buyers")
def add_buyer(b: BuyerIn) -> dict[str, Any]:
    db = get_portal_db()
    with db._connect() as conn:
        cur = conn.execute(
            "INSERT INTO buyers (name, contact, category, max_budget, region, photo_url, notes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (b.name, b.contact, b.category, b.max_budget, b.region, b.photo_url, b.notes, utc_now_iso()),
        )
    return {"saved": True, "id": cur.lastrowid, "photo_url": b.photo_url}


@app.get("/api/v6/leads")
def list_leads() -> list[dict[str, Any]]:
    db = get_portal_db()
    with db._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY id DESC").fetchall()]


@app.post("/api/v6/leads")
def add_lead(lead: LeadIn) -> dict[str, Any]:
    db = get_portal_db()
    with db._connect() as conn:
        cur = conn.execute(
            "INSERT INTO leads (title, region, signal_type, source_url, created_at) VALUES (?, ?, ?, ?, ?)",
            (lead.title, lead.region, lead.signal_type, lead.source_url, utc_now_iso()),
        )
    return {"saved": True, "id": cur.lastrowid}


@app.get("/api/v6/radar")
def list_radar() -> list[dict[str, Any]]:
    db = get_portal_db()
    with db._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM radar_inbox ORDER BY id DESC").fetchall()]


@app.post("/api/v6/radar")
def add_radar(item: RadarManualIn) -> dict[str, Any]:
    score = 88.0 if any(k in item.raw_text for k in ("急售", "免費", "歇業", "頂讓")) else 74.0
    db = get_portal_db()
    with db._connect() as conn:
        cur = conn.execute(
            "INSERT INTO radar_inbox (raw_text, region, category, asking_price, score, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (item.raw_text, item.region, item.category, item.asking_price, score, utc_now_iso()),
        )
    return {"saved": True, "id": cur.lastrowid, "score": score}


@app.get("/api/v6/templates")
def list_templates() -> list[dict[str, Any]]:
    db = get_portal_db()
    with db._connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM templates ORDER BY id ASC").fetchall()]
