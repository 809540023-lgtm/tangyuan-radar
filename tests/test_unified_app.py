"""湯圓二手雷達｜單一入口雲端整合服務測試。"""

from __future__ import annotations

import base64
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from app import main as app_main


class UnifiedAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmp.name)
        os.environ["RADAR_DB_PATH"] = str(tmp_path / "phase1.db")
        os.environ["PORTAL_DB_PATH"] = str(tmp_path / "portal.db")
        os.environ["ALERTS_DB_PATH"] = str(tmp_path / "alerts.db")
        os.environ["RADAR_WEBHOOK_TOKEN"] = "unit-test-token"
        os.environ["PORTAL_ADMIN_USER"] = "admin"
        os.environ["PORTAL_ADMIN_PASS"] = "secret-pass"
        os.environ["ENABLE_SCHEDULER"] = "false"
        app_main._dedup_engine = app_main.DeduplicationEngine()
        self.client = TestClient(app_main.app)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _auth_header(self) -> dict[str, str]:
        token = base64.b64encode(b"admin:secret-pass").decode("ascii")
        return {"Authorization": f"Basic {token}"}

    def test_health_and_admin_basic_auth(self) -> None:
        r_health = self.client.get("/health")
        self.assertEqual(r_health.status_code, 200)
        self.assertEqual(r_health.json()["status"], "ok")

        r_unauth = self.client.get("/")
        self.assertEqual(r_unauth.status_code, 401)

        r_auth = self.client.get("/", headers=self._auth_header())
        self.assertEqual(r_auth.status_code, 200)

    def test_public_catalog_shows_unpriced_and_hides_floor_price(self) -> None:
        r_inv1 = self.client.post(
            "/api/v6/inventory",
            headers=self._auth_header(),
            json={
                "sku": "INV-UNI-01",
                "name": "瑞興四門冷藏冰箱",
                "category": "冷藏冷凍設備",
                "brand": "瑞興",
                "model": "待確認",
                "voltage": "待確認",
                "floor_price": 6800,
                "asking_price": 14800,
                "internal_notes": "機密底價不可外洩",
            },
        )
        self.assertEqual(r_inv1.status_code, 200)

        r_inv2 = self.client.post(
            "/api/v6/inventory",
            headers=self._auth_header(),
            json={
                "sku": "INV-UNI-02",
                "name": "雙口快速爐",
                "category": "烹飪加熱設備",
                "floor_price": 2500,
                "internal_notes": "待整理底價",
            },
        )
        self.assertEqual(r_inv2.status_code, 200)

        r_cat_page = self.client.get("/catalog")
        self.assertEqual(r_cat_page.status_code, 200)

        r_cat_api = self.client.get("/api/v6/public-catalog")
        self.assertEqual(r_cat_api.status_code, 200)
        items = r_cat_api.json()["items"]
        self.assertEqual(len(items), 2)
        body = str(r_cat_api.json())
        self.assertIn("14800", body)
        self.assertIn("雙口快速爐", body)
        self.assertNotIn("6800", body)
        self.assertNotIn("2500", body)
        self.assertNotIn("機密底價", body)
        self.assertNotIn("待整理底價", body)

    def test_ingest_muse_runs_full_pipeline(self) -> None:
        payload = {
            "source_id": "fb_t1_1641120622830102",
            "group_name": "二手生財器具買賣、餐飲設備交流買賣、頂讓、中古",
            "posts": [
                {
                    "post_url": "https://fb.local/groups/1641120622830102/posts/9001",
                    "author_name": "林老闆",
                    "posted_at": "2026-12-15T12:00:00+08:00",
                    "raw_text": "台北內湖咖啡店歇業急售瑞興四門冰箱，正常使用，售 9,000 元",
                    "image_urls": [],
                },
                {
                    "post_url": "https://fb.local/groups/1641120622830102/posts/9002",
                    "author_name": "張先生",
                    "posted_at": "2026-12-15T12:05:00+08:00",
                    "raw_text": "高雄左營二手冰箱出售 11000 元",
                    "image_urls": [],
                },
            ],
        }
        r = self.client.post(
            "/api/v1/ingest/muse",
            headers={"X-Radar-Token": "unit-test-token"},
            json=payload,
        )
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["pipeline"]["processed_count"], 1)
        self.assertEqual(data["pipeline"]["triage_rejected"], 1)

        r_radar = self.client.get("/api/v6/radar", headers=self._auth_header())
        self.assertEqual(r_radar.status_code, 200)
        self.assertGreaterEqual(len(r_radar.json()), 1)

    def test_incremental_drive_sync_and_auto_categorize(self) -> None:
        r1 = self.client.post(
            "/api/v6/drive/sync",
            headers=self._auth_header(),
            json={
                "files": [
                    {"id": "file_abc_001", "name": "瑞興四門冷藏冰箱.jpg"},
                    {"id": "file_abc_002", "name": "雙口快速爐.png"},
                ]
            },
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()["inserted"], 2)
        self.assertEqual(r1.json()["skipped"], 0)

        inv_map = {x["name"]: x for x in self.client.get("/api/v6/inventory", headers=self._auth_header()).json()}
        self.assertEqual(inv_map["瑞興四門冷藏冰箱"]["category"], "冷藏冷凍設備")
        self.assertEqual(inv_map["雙口快速爐"]["category"], "烹飪加熱設備")

        r2 = self.client.post(
            "/api/v6/drive/sync",
            headers=self._auth_header(),
            json={
                "files": [
                    {"id": "file_abc_001", "name": "瑞興四門冷藏冰箱.jpg"},
                    {"id": "file_abc_002", "name": "雙口快速爐.png"},
                    {"id": "file_abc_003", "name": "工作台冷凍櫃.jpg"},
                ]
            },
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["inserted"], 1)
        self.assertEqual(r2.json()["skipped"], 2)

        r_status = self.client.get("/api/v6/drive/status", headers=self._auth_header())
        self.assertEqual(r_status.status_code, 200)
        self.assertEqual(r_status.json()["synced_count"], 3)
        self.assertEqual(r_status.json()["pending_pricing_count"], 3)

    def test_mark_sold_and_delete_inventory_prevents_resync(self) -> None:
        r_sync = self.client.post(
            "/api/v6/drive/sync",
            headers=self._auth_header(),
            json={"files": [{"id": "file_sold_001", "name": "已賣出冰箱.jpg"}]},
        )
        self.assertEqual(r_sync.status_code, 200)
        sku = r_sync.json()["new_skus"][0]

        r_price = self.client.post(
            "/api/v6/inventory",
            headers=self._auth_header(),
            json={"sku": sku, "name": "已賣出冰箱", "asking_price": 12000},
        )
        self.assertEqual(r_price.status_code, 200)
        self.assertEqual(len(self.client.get("/api/v6/public-catalog").json()["items"]), 1)

        r_sold = self.client.post(f"/api/v6/inventory/{sku}/sold", headers=self._auth_header())
        self.assertEqual(r_sold.status_code, 200)
        self.assertEqual(r_sold.json()["status"], "sold")
        self.assertEqual(len(self.client.get("/api/v6/public-catalog").json()["items"]), 0)

        r_del = self.client.delete(f"/api/v6/inventory/{sku}", headers=self._auth_header())
        self.assertEqual(r_del.status_code, 200)
        self.assertTrue(r_del.json()["deleted"])

        r_resync = self.client.post(
            "/api/v6/drive/sync",
            headers=self._auth_header(),
            json={"files": [{"id": "file_sold_001", "name": "已賣出冰箱.jpg"}]},
        )
        self.assertEqual(r_resync.status_code, 200)
        self.assertEqual(r_resync.json()["inserted"], 0)
        self.assertEqual(r_resync.json()["skipped"], 1)

    def test_buyer_photo_upload_and_public_wanted_pii_isolation(self) -> None:
        image = io.BytesIO()
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate the image for display
        exif[0x013B] = "private-marker"
        exif[0x8825] = {1: "N", 2: (1.0, 2.0, 3.0)}
        Image.new("RGB", (5, 7)).save(image, "JPEG", exif=exif)
        self.assertTrue(Image.open(io.BytesIO(image.getvalue())).getexif().get_ifd(0x8825))
        r_up = self.client.post(
            "/api/v6/buyers/upload",
            headers=self._auth_header(),
            data={
                "name": "王老闆機密姓名",
                "contact": "LINE:secret_wang_0912345678",
                "equipment_name": "  四門冰箱  ",
                "category": "冷藏冷凍設備",
                "max_budget": "15000",
                "region": "宜蘭",
                "notes": "需 220V 四門冰箱",
            },
            files={"photo": ("fridge_ref.jpg", image.getvalue(), "image/jpeg")},
        )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        buyer = r_up.json()
        self.assertTrue(buyer["photo_url"].startswith("/api/v6/buyer-photos/"))

        r_img = self.client.get(buyer["photo_url"])
        self.assertEqual(r_img.status_code, 200)
        self.assertNotIn(b"private-marker", r_img.content)
        self.assertEqual(r_img.headers["cache-control"], "no-store")
        with Image.open(io.BytesIO(r_img.content)) as preview:
            self.assertEqual(preview.size, (7, 5))
            self.assertFalse(preview.getexif())

        r_wanted = self.client.get("/api/v6/public-wanted")
        self.assertEqual(r_wanted.status_code, 200)
        wanted_body = str(r_wanted.json())
        public, = r_wanted.json()["items"]
        self.assertEqual(public["equipment_name"], "四門冰箱")
        self.assertEqual(public["id"], buyer["id"])
        self.assertEqual(public["category"], "冷藏冷凍設備")
        self.assertIn("需 220V 四門冰箱", wanted_body)
        self.assertIn(buyer["photo_url"], wanted_body)
        self.assertNotIn("王老闆機密姓名", wanted_body)
        self.assertNotIn("secret_wang_0912345678", wanted_body)
        self.assertEqual(self.client.get("/api/v6/buyers").status_code, 401)
        with app_main.portal_server.get_portal_db()._connect() as conn:
            conn.execute("UPDATE buyers SET status='fulfilled' WHERE id=?", (buyer["id"],))
        self.assertEqual(self.client.get("/api/v6/public-wanted").json(), {"items": []})
        self.assertEqual(self.client.get(buyer["photo_url"]).status_code, 404)

    def test_legacy_photo_is_sanitized_without_modifying_original(self) -> None:
        target = app_main.get_buyer_photo_dir() / "buyer_old.png"
        exif = Image.Exif()
        exif[0x013B] = "private-marker"
        Image.new("RGBA", (8, 9)).save(target, "PNG", exif=exif)
        original = target.read_bytes()
        url = "/api/v6/buyer-photos/buyer_old.png"
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.post("/api/v6/buyers", headers=self._auth_header(),
                         json={"name": "測試", "contact": "內部", "photo_url": url})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertFalse(Image.open(io.BytesIO(response.content)).getexif())
        self.assertEqual(target.read_bytes(), original)

    def test_render_without_password_rejects_private_access(self) -> None:
        os.environ["RENDER"] = "true"
        del os.environ["PORTAL_ADMIN_PASS"]
        self.assertEqual(self.client.get("/api/v6/buyers").status_code, 503)
        self.assertEqual(self.client.get("/api/v6/public-wanted").status_code, 200)

    def test_legacy_schema_and_clients(self) -> None:
        conn = sqlite3.connect(os.environ["PORTAL_DB_PATH"])
        with conn:
            conn.execute("""CREATE TABLE buyers (id INTEGER PRIMARY KEY AUTOINCREMENT,
                         name TEXT, contact TEXT, category TEXT, max_budget INTEGER, region TEXT,
                         status TEXT DEFAULT 'active', created_at TEXT)""")
            conn.execute("INSERT INTO buyers (id,name,contact,category) VALUES (23,'私密','電話','舊分類')")
        conn.close()
        for _ in range(2):
            old, = self.client.get("/api/v6/public-wanted").json()["items"]
            self.assertEqual((old["id"], old["equipment_name"], old["photo_url"]), (23, "舊分類", ""))
            self.assertNotIn("私密", str(old))
        legacy = {"name": "舊客戶", "contact": "內部", "category": "舊分類"}
        r_json = self.client.post("/api/v6/buyers", headers=self._auth_header(), json=legacy)
        self.assertEqual(r_json.status_code, 200, r_json.text)
        r_no_photo = self.client.post("/api/v6/buyers/upload", headers=self._auth_header(), data=legacy)
        self.assertEqual(r_no_photo.status_code, 422, r_no_photo.text)
        sample = io.BytesIO()
        Image.new("RGB", (4, 4)).save(sample, "JPEG")
        r_with_photo = self.client.post(
            "/api/v6/buyers/upload",
            headers=self._auth_header(),
            data=legacy,
            files={"photo": ("ref.jpg", sample.getvalue(), "image/jpeg")},
        )
        self.assertEqual(r_with_photo.status_code, 200, r_with_photo.text)
        response = self.client.post("/api/v6/buyers", headers=self._auth_header(),
                                    json={**legacy, "equipment_name": "測試品名", "max_budget": 0})
        rows = self.client.get("/api/v6/buyers", headers=self._auth_header()).json()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[-1]["contact"], "電話")
        self.assertEqual(rows[0]["id"], response.json()["id"])
        self.assertEqual((rows[0]["equipment_name"], rows[0]["max_budget"]), ("測試品名", 0))

    def test_supabase_storage_buyer_photo_upload_serve_and_cleanup(self) -> None:
        os.environ["SUPABASE_URL"] = "https://supabase.invalid"
        os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "mock-service-key"
        os.environ["SUPABASE_BUYER_BUCKET"] = "buyer-photos"
        stored = {}

        def fake_up(bucket, key, content, content_type="image/jpeg"):
            stored[(bucket, key)] = (content, content_type)

        def fake_dl(bucket, key):
            item = stored.get((bucket, key))
            return item[0] if item else None

        def fake_del(bucket, key):
            stored.pop((bucket, key), None)

        img = io.BytesIO()
        Image.new("RGB", (6, 4)).save(img, "PNG")
        with (
            patch.object(app_main.supabase_storage, "upload_object", side_effect=fake_up),
            patch.object(app_main.supabase_storage, "download_object", side_effect=fake_dl),
            patch.object(app_main.supabase_storage, "delete_object", side_effect=fake_del),
        ):
            r = self.client.post(
                "/api/v6/buyers/upload",
                headers=self._auth_header(),
                data={"name": "虛構買家", "contact": "內部", "equipment_name": "虛構設備", "category": "冷藏冷凍設備"},
                files={"photo": ("ref.png", img.getvalue(), "image/png")},
            )
            self.assertEqual(r.status_code, 200, r.text)
            url = r.json()["photo_url"]
            self.assertEqual(len(stored), 1)
            r_get = self.client.get(url)
            self.assertEqual(r_get.status_code, 200)
            self.assertEqual(r_get.headers["content-type"], "image/jpeg")
            # Cleanup on DB insert failure
            with patch.object(app_main.portal_server, "add_buyer", side_effect=sqlite3.OperationalError("boom")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.client.post(
                        "/api/v6/buyers/upload",
                        headers=self._auth_header(),
                        data={"name": "失敗測試", "contact": "內部", "equipment_name": "失敗設備"},
                        files={"photo": ("ref.png", img.getvalue(), "image/png")},
                    )
            self.assertEqual(len(stored), 1)

    def test_invalid_buyer_or_photo_does_not_leave_files(self) -> None:
        data = {"name": "測試", "contact": "內部", "equipment_name": "測試品名"}
        url = "/api/v6/buyers/upload"
        self.assertEqual(self.client.post(url, data=data).status_code, 401)
        for change in ({"name":" "}, {"contact":" "}, {"equipment_name":" "}, {"category":" "}, {"max_budget":"-1"}):
            response = self.client.post(url, data={**data, **change}, headers=self._auth_header())
            self.assertEqual(response.status_code, 422)
        for content, code in ((b"not a photo", 422), (b"", 422), (bytes(10 * 1024 * 1024 + 1), 413)):
            response = self.client.post(url, data=data, headers=self._auth_header(),
                                        files={"photo": ("bad.jpg", content, "image/jpeg")})
            self.assertEqual(response.status_code, code)
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, "PNG")
        with patch.object(app_main.portal_server, "add_buyer", side_effect=sqlite3.OperationalError("test")):
            with self.assertRaises(sqlite3.OperationalError):
                self.client.post(url, data=data, headers=self._auth_header(),
                                 files={"photo": ("photo.png", image.getvalue(), "image/png")})
        self.assertEqual(list(app_main.get_buyer_photo_dir().iterdir()), [])
        self.assertEqual(self.client.get("/api/v6/public-wanted").json()["items"], [])

    def test_peer_items_keep_relation_and_no_false_empty_on_outage(self) -> None:
        path = "/api/v6/peers/listings"
        self.assertEqual(self.client.get(path).status_code, 401)
        rows = [{"item_name": "報價", "wanted_id": 7, "wanted_equipment_name": "徵求品名",
                 "notes": "備註", "image_urls": ["/uploads/p.jpg"]}]
        with patch.object(app_main.httpx, "get", return_value=httpx.Response(200, json=rows)) as fetch:
            data = self.client.get(path, params={"category": "分類"}, headers=self._auth_header()).json()
            self.assertEqual(data["items"], rows)
            self.assertEqual(fetch.call_args.kwargs["params"], {"category": "分類"})
            self.assertEqual(fetch.call_args.kwargs["headers"]["X-Radar-Token"], os.environ["RADAR_WEBHOOK_TOKEN"])
            fetch.return_value = httpx.Response(200, json={})
            self.assertIn("error", self.client.get(path, headers=self._auth_header()).json())
            fetch.side_effect = httpx.ReadTimeout("timeout")
            self.assertIn("error", self.client.get(path, headers=self._auth_header()).json())

    def test_templates_count_is_12(self) -> None:
        r_tpl = self.client.get("/api/v6/templates", headers=self._auth_header())
        self.assertEqual(r_tpl.status_code, 200)
        self.assertEqual(len(r_tpl.json()), 12)


    def test_postgres_dual_mode_adapter_queries_with_mock_conn(self) -> None:
        from app.modules import portal_server

        executed = []

        class FakeCursor:
            def __init__(self, sql):
                self._sql = sql
                self.rowcount = 1

            def fetchone(self):
                if "SELECT COUNT(*) AS cnt FROM templates" in self._sql:
                    return {"cnt": 0}
                if "SELECT COUNT(*) AS cnt FROM" in self._sql:
                    return {"cnt": 5}
                if "RETURNING id" in self._sql:
                    return {"id": 42}
                if "SELECT drive_file_id FROM inventory" in self._sql:
                    return {"drive_file_id": "drv_123"}
                if "SELECT 1 FROM buyers" in self._sql:
                    return {"?column?": 1}
                return None

            def fetchall(self):
                return []

        class FakeRawConn:
            def execute(self, sql, params=None):
                executed.append((sql, params))
                return FakeCursor(sql)

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        os.environ["DATABASE_URL"] = "postgres://user:pass@db.invalid:6543/postgres?sslmode=require"
        self.assertTrue(portal_server.is_postgres())
        self.assertTrue(portal_server.get_database_url().startswith("postgresql://"))

        with patch.object(portal_server, "_pg_connect", side_effect=lambda: portal_server._PgCompatConn(FakeRawConn())):
            dash = portal_server.get_dashboard()
            self.assertEqual(dash["inventory_total"], 5)
            added = portal_server.add_buyer(
                portal_server.BuyerIn(name="虛構", contact="LINE:x", equipment_name="虛構機", category="冷藏冷凍設備")
            )
            self.assertEqual(added["id"], 42)
            self.assertTrue(portal_server.is_active_buyer_photo("public_abc.jpg"))
            portal_server.delete_inventory("SKU-1")

        sqls = [s for s, _ in executed]
        self.assertTrue(any("RETURNING id" in s and "%s" in s for s in sqls))
        self.assertTrue(any("ON CONFLICT (drive_file_id) DO NOTHING" in s for s in sqls))
        self.assertTrue(any("INSERT INTO templates (title, content, sort_order)" in s for s in sqls))
        self.assertFalse(any("INSERT OR IGNORE" in s for s in sqls))
        self.assertFalse(any("PRAGMA" in s for s in sqls))


    def test_drive_status_and_sync_postgres_dual_mode_with_mock_conn(self) -> None:
        from app.modules import drive_sync, portal_server

        executed = []
        existing_cols = [{"column_name": "drive_file_id"}]

        class FakeCursor:
            def __init__(self, sql):
                self._sql = sql
                self.rowcount = 1

            def fetchone(self):
                if "SELECT COUNT(*) AS cnt FROM inventory WHERE drive_file_id IS NOT NULL" in self._sql:
                    return {"cnt": 12}
                if "SELECT COUNT(*) AS cnt FROM inventory WHERE drive_file_id != ''" in self._sql:
                    return {"cnt": 3}
                if "SELECT COUNT(*) AS cnt FROM templates" in self._sql:
                    return {"cnt": 12}
                return None

            def fetchall(self):
                if "information_schema.columns" in self._sql:
                    return list(existing_cols)
                if "SELECT drive_file_id FROM inventory" in self._sql:
                    return [{"drive_file_id": "drv_existing"}]
                if "SELECT drive_file_id FROM deleted_drive_files" in self._sql:
                    return [{"drive_file_id": "drv_deleted"}]
                return []

        class FakeRawConn:
            def execute(self, sql, params=None):
                executed.append((sql, params))
                return FakeCursor(sql)

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        os.environ["DATABASE_URL"] = "postgres://user:pass@db.invalid:6543/postgres?sslmode=require"
        self.assertTrue(portal_server.is_postgres())

        with patch.object(portal_server, "_pg_connect", side_effect=lambda: portal_server._PgCompatConn(FakeRawConn())):
            res_status = self.client.get("/api/v6/drive/status", headers=self._auth_header())
            self.assertEqual(res_status.status_code, 200)
            body = res_status.json()
            self.assertEqual(body["synced_count"], 12)
            self.assertEqual(body["pending_pricing_count"], 3)
            self.assertEqual(body["folder_id"], portal_server.DRIVE_CATALOG_FOLDER_ID)

            sync_res = drive_sync.sync_drive_files_to_portal(
                files=[
                    {"id": "drv_existing", "name": "already_there.jpg"},
                    {"id": "drv_deleted", "name": "was_deleted.jpg"},
                    {"id": "drv_new_001", "name": "demo_item_001.jpg"},
                ]
            )
            self.assertEqual(sync_res["fetched"], 3)
            self.assertEqual(sync_res["inserted"], 1)
            self.assertEqual(sync_res["skipped"], 2)
            self.assertEqual(len(sync_res["new_skus"]), 1)

        sqls = [s for s, _ in executed]
        self.assertTrue(any("information_schema.columns" in s for s in sqls))
        self.assertTrue(any("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS drive_view_url" in s for s in sqls))
        self.assertTrue(any("ALTER TABLE inventory ADD COLUMN IF NOT EXISTS thumbnail_url" in s for s in sqls))
        self.assertFalse(any("PRAGMA" in s for s in sqls))
        self.assertTrue(any("INSERT INTO inventory" in s and "ON CONFLICT (sku) DO NOTHING" in s and "%s" in s for s in sqls))
        self.assertFalse(any("INSERT OR IGNORE" in s for s in sqls))

if __name__ == "__main__":
    unittest.main()
