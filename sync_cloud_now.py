"""CLI tool to pull the latest cloud shadow SQLite ledger into local data/polyweather.db."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from polyweather.cloud.sync_client import sync_cloud_to_local_db
from polyweather.config import CLOUD_SYNC_DEFAULT_TAG, DB_PATH, LOCAL_PREFS_PATH
from polyweather.storage.db import TerminalDB
from polyweather.storage.local_prefs import load_local_prefs, parse_github_repo


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync unified PolyWeather shadow DB from GitHub Releases.")
    parser.add_argument("--repo", default="", help="GitHub repo slug or URL (defaults to local_prefs.json).")
    parser.add_argument("--tag", default="", help=f"Release tag (default: {CLOUD_SYNC_DEFAULT_TAG}).")
    parser.add_argument("--db", default=str(DB_PATH), help="Target local SQLite DB path.")
    parser.add_argument("--proxy", default="", help="Optional explicit HTTP/SOCKS proxy URL.")
    parser.add_argument("--force", action="store_true", help="Force re-download even if SHA-256 matches.")
    args = parser.parse_args(argv)

    prefs = load_local_prefs(LOCAL_PREFS_PATH)
    if args.repo:
        norm = parse_github_repo(args.repo)
        if not norm:
            print(f"ERROR: Invalid GitHub repo: {args.repo}", file=sys.stderr)
            return 2
        prefs.cloud_sync_repo = norm
    if args.tag:
        prefs.cloud_sync_tag = args.tag.strip()

    if not prefs.cloud_sync_repo:
        print("ERROR: No GitHub repo configured. Pass --repo owner/repo.", file=sys.stderr)
        return 2

    db = TerminalDB(Path(args.db))
    try:
        proxy_arg = args.proxy.strip() if args.proxy else None
        ok, changed, msg, status = sync_cloud_to_local_db(
            db,
            prefs,
            force=args.force,
            prefs_path=LOCAL_PREFS_PATH if Path(args.db).resolve() == DB_PATH.resolve() else Path(args.db).parent / "local_prefs.json",
            proxy_url=proxy_arg,
        )
        print(f"ok={ok} changed={changed} msg={msg}")
        if status:
            eq = (status.get("summary") or {}).get("equity_usd")
            print(f"cloud_updated_at={status.get('updated_at')} sha256={status.get('db_sha256', '')[:12]} equity=${eq}")
        return 0 if ok else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
