"""CLI tool to pull the latest cloud shadow SQLite ledger into local data/polyweather.db."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from polyweather.cloud.sync_client import sync_cloud_to_local_db
from polyweather.config import CLOUD_SYNC_DEFAULT_TAG, DATA_DIR, DB_PATH, LOCAL_PREFS_PATH
from polyweather.storage.db import TerminalDB
from polyweather.storage.local_prefs import load_local_prefs, parse_github_repo, save_local_prefs

_IPC_PIPE_NAME = r"\\.\pipe\PolyWeatherTerminal_SingleInstance_v1"


def _try_ipc_sync_pipe() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        if not ctypes.windll.kernel32.WaitNamedPipeW(_IPC_PIPE_NAME, 500):
            return False
        with open(_IPC_PIPE_NAME, "wb", buffering=0) as pipe:
            pipe.write(b"SYNC_CLOUD\n")
            pipe.flush()
        return True
    except OSError:
        return False
    except Exception:
        return False


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            process_query_limited = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return kernel32.GetLastError() == 5
            try:
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == still_active
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_lock_active(lock_path: Path) -> int | None:
    if not lock_path.exists():
        return None
    try:
        first_line = lock_path.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        pid = int(first_line)
    except Exception:
        return None
    return pid if _is_pid_alive(pid) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync unified PolyWeather shadow DB from GitHub Releases.")
    parser.add_argument("--repo", default="", help="GitHub repo slug or URL (defaults to local_prefs.json).")
    parser.add_argument("--tag", default="", help=f"Release tag (default: {CLOUD_SYNC_DEFAULT_TAG}).")
    parser.add_argument("--db", default=str(DB_PATH), help="Target local SQLite DB path.")
    parser.add_argument("--proxy", default="", help="Optional explicit HTTP/SOCKS proxy URL.")
    parser.add_argument("--force", action="store_true", help="Force re-download even if SHA-256 matches.")
    parser.add_argument("--save-repo", action="store_true", help="Persist --repo into local_prefs.json.")
    parser.add_argument(
        "--allow-concurrent",
        action="store_true",
        help="Allow direct DB sync even if desktop app appears running.",
    )
    args = parser.parse_args(argv)

    target_db = Path(args.db)
    is_default_db = target_db.resolve() == DB_PATH.resolve()
    prefs_path = LOCAL_PREFS_PATH if is_default_db else target_db.parent / "local_prefs.json"

    if is_default_db and not args.allow_concurrent:
        if _try_ipc_sync_pipe():
            print("已通过 IPC 通知运行中的桌面端执行同步")
            return 0
        active_pid = _is_lock_active(DATA_DIR / "polyweather.lock")
        if active_pid is not None:
            print(
                f"WARNING: 检测到桌面端进程 (PID={active_pid}) 正在运行，"
                "请在已打开的应用中点击 `☁ 同步`（或传入 `--allow-concurrent` 强制执行）。",
                file=sys.stderr,
            )
            return 2

    prefs = load_local_prefs(prefs_path)
    orig_repo = prefs.cloud_sync_repo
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

    repo_override_no_save = bool(args.repo) and not args.save_repo and prefs.cloud_sync_repo != orig_repo
    persist_prefs = not repo_override_no_save

    db = TerminalDB(target_db)
    try:
        proxy_arg = args.proxy.strip() if args.proxy else None
        ok, changed, msg, status = sync_cloud_to_local_db(
            db,
            prefs,
            force=args.force,
            prefs_path=prefs_path,
            proxy_url=proxy_arg,
            persist_prefs=persist_prefs,
        )
        if ok and args.save_repo and args.repo and not changed:
            save_local_prefs(prefs, prefs_path)
        print(f"ok={ok} changed={changed} msg={msg}")
        if status:
            eq = (status.get("summary") or {}).get("equity_usd")
            print(f"cloud_updated_at={status.get('updated_at')} sha256={status.get('db_sha256', '')[:12]} equity=${eq}")
        return 0 if ok else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
