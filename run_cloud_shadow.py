"""CLI entry point for one headless PolyWeather V2 Cloud Shadow cycle."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from polyweather.cloud.runner import run_cloud_cycle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one headless PolyWeather V2 shadow cycle.")
    parser.add_argument("--db", required=True, help="Path to working SQLite DB file.")
    parser.add_argument("--out-dir", required=True, help="Directory for exported DB and cloud_status.json.")
    parser.add_argument("--run-id", default="", help="Optional run identifier (e.g. GITHUB_RUN_ID).")
    parser.add_argument("--top-n", type=int, default=18, help="Number of top weather events to evaluate.")
    parser.add_argument(
        "--reset-bankroll",
        type=float,
        default=None,
        help="Optional fresh shadow bankroll USD to reset before running (leave unset to continue ledger).",
    )
    parser.add_argument(
        "--unlock-kill-switch",
        action="store_true",
        help="Manually unlock a tripped cloud kill switch and re-anchor daily CB.",
    )
    args = parser.parse_args(argv)

    status = run_cloud_cycle(
        db_path=Path(args.db),
        out_dir=Path(args.out_dir),
        run_id=args.run_id,
        top_n=args.top_n,
        reset_fresh_bankroll=args.reset_bankroll,
        unlock_kill_switch=args.unlock_kill_switch,
    )
    print(json.dumps(
        {
            "updated_at": status["updated_at"],
            "run_id": status["run_id"],
            "db_sha256": status["db_sha256"],
            "db_size_bytes": status["db_size_bytes"],
            "kill_switch_tripped": status.get("kill_switch_tripped"),
            "equity_usd": status["summary"].get("equity_usd"),
            "settled_count": status["gate"].get("settled_count"),
            "cycle_stats": status["cycle_stats"],
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
