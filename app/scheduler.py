"""背景排程器：在雲端單一服務內於台灣時間日間（08:00-23:00）低頻巡檢公開社團並同步 Drive 圖庫。"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("tangyuan.scheduler")
TAIPEI_TZ = timezone(timedelta(hours=8))


def is_taiwan_daytime(now: datetime | None = None) -> bool:
    dt = now or datetime.now(TAIPEI_TZ)
    return 8 <= dt.hour < 23


async def scheduler_loop(stop_event: asyncio.Event) -> None:
    interval_minutes = int(os.getenv("PROBE_INTERVAL_MINUTES", "45"))
    sources_path = Path(os.getenv("RADAR_SOURCES_PATH", "config/sources.yaml"))
    logger.info("背景排程器啟動（間隔 %s 分鐘，來源設定 %s）", interval_minutes, sources_path)

    while not stop_event.is_set():
        try:
            if is_taiwan_daytime() and sources_path.exists():
                from app.modules.public_probe import run_public_probe_cycle
                from app.modules.storage import get_default_repo

                results = await asyncio.to_thread(run_public_probe_cycle, sources_path, get_default_repo())
                logger.info("公開社團巡檢完成，共執行 %s 個來源", len(results))
            else:
                logger.debug("非台灣日間時段或找不到來源設定，略過本次巡檢")

            from app.modules.drive_sync import sync_drive_catalog_from_env

            drive_res = await asyncio.to_thread(sync_drive_catalog_from_env)
            if drive_res.get("enabled"):
                logger.info(
                    "Drive 圖庫同步完成：取得 %s 筆、新增 %s 筆、略過重複 %s 筆",
                    drive_res.get("fetched", 0),
                    drive_res.get("inserted", 0),
                    drive_res.get("skipped", 0),
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("背景排程執行異常: %s", exc)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=max(60, interval_minutes * 60))
        except asyncio.TimeoutError:
            continue
