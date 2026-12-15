-- 湯圓二手雷達｜Supabase (PostgreSQL) 統一資料庫 Schema
-- 涵蓋：sources, listings, listing_analysis, inventory, buyers, buyer_needs, leads, price_history, alerts, templates

CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    track TEXT NOT NULL,
    url TEXT NOT NULL,
    category TEXT DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'private',
    tier INTEGER NOT NULL DEFAULT 1,
    interval_minutes INTEGER NOT NULL DEFAULT 45,
    status TEXT NOT NULL DEFAULT 'healthy',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_success_at TIMESTAMPTZ,
    last_failure_at TIMESTAMPTZ,
    last_error TEXT,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS listings (
    id BIGSERIAL PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE RESTRICT,
    track TEXT NOT NULL,
    group_name TEXT DEFAULT '',
    post_url TEXT DEFAULT '',
    canonical_url TEXT DEFAULT '',
    author_name TEXT DEFAULT '',
    posted_at TIMESTAMPTZ,
    raw_text TEXT NOT NULL,
    image_urls_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    detected_regions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    asking_price INTEGER,
    status TEXT NOT NULL DEFAULT 'new',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS listing_analysis (
    id BIGSERIAL PRIMARY KEY,
    listing_id BIGINT NOT NULL UNIQUE REFERENCES listings(id) ON DELETE CASCADE,
    intent_type TEXT NOT NULL DEFAULT 'unknown', -- sell, urgent_sell, free, closure, want_to_buy, ad
    equipment_category TEXT DEFAULT '待確認',
    brand TEXT DEFAULT '待確認',
    model TEXT DEFAULT '待確認',
    voltage TEXT DEFAULT '待確認',
    condition_grade TEXT DEFAULT '待確認',
    region TEXT DEFAULT '待確認',
    anomaly_score NUMERIC(5,2) DEFAULT 0,
    suggested_bid INTEGER,
    score_reason TEXT DEFAULT '',
    model_used TEXT DEFAULT '',
    analyzed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS inventory (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    brand TEXT DEFAULT '待確認',
    model TEXT DEFAULT '待確認',
    voltage TEXT DEFAULT '待確認',
    dimensions TEXT DEFAULT '待確認',
    condition_note TEXT DEFAULT '',
    asking_price INTEGER,          -- 公開售價（未定價則為 NULL）
    floor_price INTEGER,           -- 內部底價（嚴禁對外公開）
    status TEXT NOT NULL DEFAULT 'pending_pricing', -- pending_pricing, ready, reserved, sold, hold
    photo_status TEXT NOT NULL DEFAULT 'pending_drive_sync', -- pending_drive_sync, synced
    drive_folder_id TEXT NOT NULL DEFAULT '1my5XqKlbuFWBz2zUbc9kn1k26eU8PIpF',
    drive_file_id TEXT DEFAULT '',
    drive_view_url TEXT DEFAULT '',
    warehouse_location TEXT DEFAULT '宜蘭倉庫',
    internal_notes TEXT DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 對外安全視圖：公開型錄永遠只從此視圖讀取，徹底隔離 floor_price 與 internal_notes
CREATE OR REPLACE VIEW public_inventory_catalog AS
SELECT
    sku,
    name,
    category,
    brand,
    model,
    voltage,
    dimensions,
    condition_note,
    asking_price,
    status,
    photo_status,
    drive_view_url,
    warehouse_location,
    updated_at
FROM inventory
WHERE status IN ('ready', 'reserved')
  AND asking_price IS NOT NULL;

CREATE TABLE IF NOT EXISTS buyers (
    buyer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    contact_channel TEXT DEFAULT 'LINE',
    contact_handle TEXT DEFAULT '',
    region TEXT DEFAULT '',
    business_type TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS buyer_needs (
    id BIGSERIAL PRIMARY KEY,
    buyer_id TEXT NOT NULL REFERENCES buyers(buyer_id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    keywords TEXT NOT NULL,
    max_budget INTEGER,
    preferred_region TEXT DEFAULT '',
    urgency TEXT DEFAULT 'normal', -- high, normal, low
    status TEXT NOT NULL DEFAULT 'active', -- active, fulfilled, cancelled
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS leads (
    lead_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    region TEXT DEFAULT '',
    address_hint TEXT DEFAULT '',
    source_url TEXT DEFAULT '',
    signal_type TEXT DEFAULT 'closure', -- closure, transfer, renovation
    estimated_items TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new', -- new, contacting, inspected, closed, dropped
    notes TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS price_history (
    id BIGSERIAL PRIMARY KEY,
    external_id TEXT UNIQUE,
    source_platform TEXT NOT NULL DEFAULT 'fb_marketplace',
    title TEXT NOT NULL,
    category TEXT DEFAULT '未分類',
    brand TEXT DEFAULT '待確認',
    model TEXT DEFAULT '待確認',
    price INTEGER NOT NULL,
    region TEXT DEFAULT '',
    condition_note TEXT DEFAULT '',
    listing_url TEXT DEFAULT '',
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS alerts (
    id BIGSERIAL PRIMARY KEY,
    listing_id BIGINT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'telegram',
    target_chat_id TEXT DEFAULT '',
    alert_type TEXT NOT NULL DEFAULT 'high_value',
    dedup_hash TEXT NOT NULL UNIQUE,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS templates (
    template_id TEXT PRIMARY KEY,
    template_type TEXT NOT NULL, -- reply_template, sop, startup_bundle, post_copy
    title TEXT NOT NULL,
    category TEXT DEFAULT '',
    content TEXT NOT NULL,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status);
CREATE INDEX IF NOT EXISTS idx_listings_ingested_at ON listings(ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_inventory_category_status ON inventory(category, status);
CREATE INDEX IF NOT EXISTS idx_price_history_category ON price_history(category);
CREATE INDEX IF NOT EXISTS idx_buyer_needs_status ON buyer_needs(status);
