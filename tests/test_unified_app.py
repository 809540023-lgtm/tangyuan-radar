"""湯圓二手雷達｜單一入口雲端整合服務測試。"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import main as app_main


class UnifiedAppTests(unittest.TestCase):
    def setUp(self) -> None:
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

    def test_public_catalog_open_and_floor_price_isolated(self) -> None:
        r_inv = self.client.post(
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
        self.assertEqual(r_inv.status_code, 200)

        r_cat_page = self.client.get("/catalog")
        self.assertEqual(r_cat_page.status_code, 200)

        r_cat_api = self.client.get("/api/v6/public-catalog")
        self.assertEqual(r_cat_api.status_code, 200)
        body = str(r_cat_api.json())
        self.assertIn("14800", body)
        self.assertNotIn("6800", body)
        self.assertNotIn("機密底價", body)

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

    def test_incremental_drive_sync(self) -> None:
        r1 = self.client.post(
            "/api/v6/drive/sync",
            headers=self._auth_header(),
            json={
                "files": [
                    {"id": "file_abc_001", "name": "瑞興四門冷藏冰箱.jpg"},
                    {"id": "file_abc_002", "name": "企鵝製冰機.png"},
                ]
            },
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()["inserted"], 2)
        self.assertEqual(r1.json()["skipped"], 0)

        r2 = self.client.post(
            "/api/v6/drive/sync",
            headers=self._auth_header(),
            json={
                "files": [
                    {"id": "file_abc_001", "name": "瑞興四門冷藏冰箱.jpg"},
                    {"id": "file_abc_002", "name": "企鵝製冰機.png"},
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


if __name__ == "__main__":
    unittest.main()
