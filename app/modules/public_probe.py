"""軌道 B：公開社團免登入低頻只讀探針（嚴格不帶 Cookie、遇登入牆或限流自動退避熔斷）。"""

from __future__ import annotations

import argparse
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from bs4 import BeautifulSoup

from app.modules.storage import TAIPEI_TZ, RadarRepository, get_default_repo

_LOGIN_WALL_MARKERS = (
    "log in to facebook",
    "登入 facebook",
    "你必須先登入",
    "checkpoint",
    "temporarily blocked",
    "暫時遭到封鎖",
)


def is_within_active_hours(start_hour: int, end_hour: int, now: datetime | None = None) -> bool:
    current = now or datetime.now(TAIPEI_TZ)
    return start_hour <= current.hour < end_hour


def detect_block_signal(status_code: int, html: str) -> str | None:
    """偵測限流、登入牆或驗證頁；一旦偵測到就停止該來源，絕不硬刷。"""
    if status_code == 429:
        return "http_429_rate_limited"
    if status_code in {401, 403}:
        return f"http_{status_code}_blocked"
    lowered = (html or "").lower()
    for marker in _LOGIN_WALL_MARKERS:
        if marker in lowered:
            return f"login_or_block_wall:{marker}"
    return None


def parse_public_html_posts(html: str, base_url: str) -> list[dict[str, Any]]:
    """從公開社團 HTML 中提取可見的貼文連結與摘要（僅只讀解析）。"""
    soup = BeautifulSoup(html or "", "html.parser")
    posts: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if "/posts/" not in href and "/permalink/" not in href:
            continue
        full_url = href if href.startswith("http") else f"https://www.facebook.com{href}"
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        parent_text = anchor.parent.get_text(" ", strip=True) if anchor.parent else ""
        snippet = re.sub(r"\s+", " ", parent_text).strip()
        if len(snippet) < 8:
            snippet = anchor.get_text(" ", strip=True) or "公開貼文待人工檢視"

        posts.append(
            {
                "post_url": full_url,
                "author_name": "",
                "posted_at": "",
                "raw_text": snippet[:1500],
                "image_urls": [],
            }
        )

    # 若頁面僅提供 OpenGraph 摘要（常見於免登入靜態回傳），至少驗證頁面可達性
    if not posts:
        og_desc = soup.find("meta", attrs={"property": "og:description"})
        if og_desc and og_desc.get("content"):
            posts.append(
                {
                    "post_url": base_url,
                    "author_name": "",
                    "posted_at": "",
                    "raw_text": og_desc["content"].strip()[:1500],
                    "image_urls": [],
                }
            )

    return posts


def probe_single_public_source(
    source: dict[str, Any],
    repo: RadarRepository,
    client: httpx.Client,
) -> dict[str, Any]:
    """對單一公開社團執行免登入只讀探針並更新健康狀態。"""
    source_id = source["id"]
    if repo.is_source_tripped(source_id):
        return {"source_id": source_id, "skipped": True, "reason": "circuit_breaker_tripped"}

    repo.upsert_source(
        source_id=source_id,
        name=source.get("name", source_id),
        track="public_probe",
        url=source["url"],
        visibility="public",
        tier=int(source.get("tier", 1)),
        interval_minutes=int(source.get("interval_minutes", 30)),
    )

    t0 = time.perf_counter()
    try:
        resp = client.get(source["url"], follow_redirects=True, timeout=20.0)
        latency_ms = int((time.perf_counter() - t0) * 1000)
    except httpx.HTTPError as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        state = repo.record_failure(
            source_id=source_id,
            track="public_probe",
            error_message=f"network_error: {exc}",
            http_status=None,
            latency_ms=latency_ms,
        )
        return {"source_id": source_id, "ok": False, "state": state}

    block_reason = detect_block_signal(resp.status_code, resp.text)
    if block_reason or resp.status_code >= 400:
        immediate_trip = resp.status_code == 429 or (block_reason is not None and "checkpoint" in block_reason)
        state = repo.record_failure(
            source_id=source_id,
            track="public_probe",
            error_message=block_reason or f"http_{resp.status_code}",
            http_status=resp.status_code,
            latency_ms=latency_ms,
            immediate_trip=immediate_trip,
            account_alert=False,  # 免登入探針不牽連個人帳號
        )
        return {"source_id": source_id, "ok": False, "reason": block_reason, "state": state}

    posts = parse_public_html_posts(resp.text, source["url"])
    stats = repo.ingest_posts(
        source_id=source_id,
        track="public_probe",
        group_name=source.get("name", source_id),
        posts=posts,
        latency_ms=latency_ms,
        http_status=resp.status_code,
    )
    return {"source_id": source_id, "ok": True, **stats}


def run_public_probe_cycle(config_path: str | Path, repo: RadarRepository, force: bool = False) -> list[dict[str, Any]]:
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    active = cfg.get("active_hours", {})
    if not force and not is_within_active_hours(int(active.get("start", 8)), int(active.get("end", 23))):
        return [{"skipped": True, "reason": "outside_active_hours"}]

    cb_cfg = cfg.get("circuit_breaker", {})
    min_jitter = int(cb_cfg.get("min_jitter_seconds", 15))
    max_jitter = int(cb_cfg.get("max_jitter_seconds", 45))

    public_sources = [
        s for s in cfg.get("sources", [])
        if s.get("enabled") and s.get("track") == "public_probe" and s.get("visibility") == "public"
    ]

    results: list[dict[str, Any]] = []
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; TangyuanRadarProbe/1.0; +readonly)",
        "Accept-Language": "zh-TW,zh;q=0.9",
    }
    with httpx.Client(headers=headers) as client:
        for idx, src in enumerate(public_sources):
            if idx > 0:
                time.sleep(random.uniform(min_jitter, max_jitter))
            results.append(probe_single_public_source(src, repo, client))

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="湯圓二手雷達軌道 B：公開社團低頻只讀探針")
    parser.add_argument("--config", default=os.getenv("RADAR_SOURCES_CONFIG", "config/sources.yaml"))
    parser.add_argument("--once", action="store_true", help="執行單輪探針後結束")
    parser.add_argument("--force", action="store_true", help="忽略日間時段限制立即執行一次")
    args = parser.parse_args()

    repo = get_default_repo()
    results = run_public_probe_cycle(args.config, repo, force=args.force)
    for row in results:
        print(row)


if __name__ == "__main__":
    main()
