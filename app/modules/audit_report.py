"""第 1 條 72 小時驗收報表產生器（同時支援終端輸出、JSON 與 Markdown 報告）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from app.modules.storage import get_default_repo


def render_markdown_report(report: dict[str, Any]) -> str:
    checks = report["acceptance_checks"]
    miss_str = f"{report['miss_rate_pct']}%" if report["miss_rate_pct"] is not None else "尚無人工抽查資料"
    lines = [
        f"# 湯圓二手雷達｜第 1 條驗收報表（近 {report['window_hours']} 小時）",
        f"- 產出時間（UTC）：{report['generated_at']}",
        f"- **總驗收判定：`{report['verdict']}`**",
        "",
        "## 核心量化數據",
        "| 指標 | 實際數值 | 驗收門檻 | 判定 |",
        "|---|---|---|---|",
        f"| 帳號警告／驗證次數 | {report['account_alerts']} 次 | 0 次 | {'PASS' if checks['zero_account_alerts'] else 'FAIL'} |",
        f"| 採集成功率 | {report['success_rate_pct']}% ({report['success_runs']}/{report['total_runs']}) | >= 90% | {'PASS' if checks['success_rate_ge_90'] else 'FAIL'} |",
        f"| 人工對照漏抓率 | {miss_str} ({report['captured_relevant_posts']}/{report['actual_relevant_posts']}) | <= 20% | {'PASS' if checks['miss_rate_le_20'] else 'PENDING/FAIL'} |",
        f"| 去重後有效入庫貼文 | {report['unique_listings_stored']} 筆 | 紀錄用 | - |",
        f"| 平均處理延遲 | {report['avg_latency_ms']} ms | 紀錄用 | - |",
        "",
        "## 各來源健康狀態",
        "| 來源 ID | 軌道 | 狀態 | 連續失敗次數 | 最後成功時間 | 最後錯誤 |",
        "|---|---|---|---|---|---|",
    ]
    for src in report["sources"]:
        lines.append(
            f"| {src['source_id']} | {src['track']} | {src['status']} | "
            f"{src['consecutive_failures']} | {src['last_success_at'] or '-'} | {src['last_error'] or '-'} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="產出第 1 條 FB 採集可行性驗證報表")
    parser.add_argument("--hours", type=int, default=72)
    parser.add_argument("--output", type=str, default="", help="選填：輸出 Markdown 報表檔案路徑")
    parser.add_argument("--json", action="store_true", help="改以 JSON 格式輸出至終端")
    args = parser.parse_args()

    repo = get_default_repo()
    report = repo.build_phase1_report(hours=args.hours)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        md = render_markdown_report(report)
        print(md)
        if args.output:
            Path(args.output).write_text(md, encoding="utf-8")


if __name__ == "__main__":
    main()
