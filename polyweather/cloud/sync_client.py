"""GitHub Release asset client for syncing the unified PolyWeather SQLite ledger."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx

from polyweather.config import CLOUD_SYNC_DEFAULT_TAG, DATA_DIR
from polyweather.data_feeds.station_meta import resolve_http_proxy
from polyweather.storage.db import TerminalDB, utc_now_iso
from polyweather.storage.local_prefs import LocalPrefs, parse_github_repo, save_local_prefs

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_USER_AGENT = "PolyWeatherTerminal/1.0 CloudSync"


def build_release_asset_url(
    repo: str,
    filename: str,
    tag: str = CLOUD_SYNC_DEFAULT_TAG,
    cache_bust: bool = True,
) -> str:
    """Build direct GitHub Release asset download URL with optional cache-buster."""
    norm_repo = parse_github_repo(repo)
    if not norm_repo:
        raise ValueError(f"Invalid GitHub repository: {repo!r}")
    norm_tag = str(tag or CLOUD_SYNC_DEFAULT_TAG).strip() or CLOUD_SYNC_DEFAULT_TAG
    escaped_tag = urllib.parse.quote(norm_tag, safe="")
    url = f"https://github.com/{norm_repo}/releases/download/{escaped_tag}/{filename}"
    if cache_bust:
        url = f"{url}?t={time.time_ns()}"
    return url


def _make_client(proxy_url: str = "", timeout: float = 20.0) -> httpx.Client:
    resolved = resolve_http_proxy(proxy_url)
    if timeout >= 30.0:
        timeout_cfg = httpx.Timeout(timeout, connect=15.0)
    else:
        timeout_cfg = httpx.Timeout(timeout, connect=min(10.0, timeout))
    return httpx.Client(
        timeout=timeout_cfg,
        follow_redirects=True,
        proxy=resolved,
        trust_env=False,
        headers={
            "User-Agent": _USER_AGENT,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )


def fetch_cloud_status(
    repo: str,
    tag: str = CLOUD_SYNC_DEFAULT_TAG,
    proxy_url: str = "",
    stop_event: threading.Event | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Fetch `cloud_status.json` from the GitHub Release."""
    norm_repo = parse_github_repo(repo)
    if not norm_repo:
        return None, "GitHub 仓库格式无效（应为 owner/repo）"
    url = build_release_asset_url(norm_repo, "cloud_status.json", tag=tag, cache_bust=True)
    for attempt in range(2):
        if stop_event is not None and stop_event.is_set():
            return None, "已取消同步"
        try:
            with _make_client(proxy_url=proxy_url, timeout=20.0) as client:
                resp = client.get(url)
                if resp.status_code == 404:
                    return None, "云端 Release 尚未发布 cloud_status.json（请等待首轮 Actions 完成）"
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict):
                    return None, "cloud_status.json 格式异常（非 JSON 对象）"
                return data, ""
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if attempt == 0 and (code == 429 or code >= 500):
                if not _wait_backoff(2.0, stop_event):
                    return None, "已取消同步"
                continue
            return None, f"GitHub 返回 HTTP {code}"
        except httpx.ProxyError as exc:
            return None, f"代理连接失败: {exc}"
        except httpx.TimeoutException:
            if attempt == 0:
                if not _wait_backoff(2.0, stop_event):
                    return None, "已取消同步"
                continue
            return None, "连接 GitHub 超时，请检查网络或代理"
        except httpx.NetworkError as exc:
            if attempt == 0:
                if not _wait_backoff(2.0, stop_event):
                    return None, "已取消同步"
                continue
            return None, f"读取云端状态失败: {exc}"
        except Exception as exc:
            return None, f"读取云端状态失败: {exc}"
    return None, "读取云端状态失败"


def download_cloud_db(
    repo: str,
    dest_path: Path,
    *,
    expected_sha256: str = "",
    tag: str = CLOUD_SYNC_DEFAULT_TAG,
    proxy_url: str = "",
    max_bytes: int = 256 * 1024 * 1024,
    total_timeout_sec: float = 90.0,
    stop_event: threading.Event | None = None,
) -> tuple[bool, str, str]:
    """Stream, verify header/SHA-256/integrity, and save cloud `polyweather.db`."""
    norm_repo = parse_github_repo(repo)
    if not norm_repo:
        return False, "GitHub 仓库格式无效（应为 owner/repo）", ""

    if stop_event is not None and stop_event.is_set():
        return False, "下载已取消", ""

    dst = Path(dest_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    url = build_release_asset_url(norm_repo, "polyweather.db", tag=tag, cache_bust=True)

    def _cleanup() -> None:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    try:
        hasher = hashlib.sha256()
        total_bytes = 0
        deadline = time.monotonic() + float(total_timeout_sec)
        abort_msg = ""

        with _make_client(proxy_url=proxy_url, timeout=60.0) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code == 404:
                    return False, "云端 Release 尚未发布 polyweather.db", ""
                resp.raise_for_status()
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if stop_event is not None and stop_event.is_set():
                            abort_msg = "下载已取消"
                            break
                        if time.monotonic() > deadline:
                            abort_msg = "下载云端账本超时，请检查网络或代理"
                            break
                        if chunk:
                            total_bytes += len(chunk)
                            if total_bytes > max_bytes:
                                abort_msg = f"云端账本超过大小限制 ({max_bytes} bytes)"
                                break
                            fh.write(chunk)
                            hasher.update(chunk)
        if abort_msg:
            _cleanup()
            return False, abort_msg, ""
        actual_sha = hasher.hexdigest().lower()

        if not tmp.exists() or tmp.stat().st_size < 100:
            _cleanup()
            return False, "下载的云端账本为空或过小", ""

        with tmp.open("rb") as fh:
            header = fh.read(16)
        if header != _SQLITE_MAGIC:
            _cleanup()
            return False, "下载的文件不是有效的 SQLite 数据库", ""

        exp_sha = str(expected_sha256 or "").strip().lower()
        if exp_sha and actual_sha != exp_sha:
            _cleanup()
            return False, f"SHA-256 校验失败（期望 {exp_sha[:8]}，实际 {actual_sha[:8]}）", ""

        ro_uri = tmp.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, isolation_level=None)
        try:
            chk = conn.execute("PRAGMA quick_check").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                conn.close()
                _cleanup()
                return False, f"SQLite 完整性校验失败: {chk}", ""
        finally:
            try:
                conn.close()
            except Exception:
                pass

        os.replace(tmp, dst)
        return True, "", actual_sha
    except httpx.HTTPStatusError as exc:
        _cleanup()
        return False, f"下载云端账本失败 (HTTP {exc.response.status_code})", ""
    except httpx.TimeoutException:
        _cleanup()
        return False, "下载云端账本超时，请检查网络或代理", ""
    except httpx.ProxyError as exc:
        _cleanup()
        return False, f"代理连接失败: {exc}", ""
    except Exception as exc:
        _cleanup()
        return False, f"下载云端账本异常: {exc}", ""


def _wait_backoff(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep up to `seconds` in small steps; return False if cancelled via stop_event."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        rem = deadline - time.monotonic()
        if rem <= 0:
            return True
        step = min(0.25, rem)
        if stop_event is not None:
            if stop_event.wait(step):
                return False
        else:
            time.sleep(step)


def _prune_stale_tmp_files(tmp_dir: Path, max_age_sec: float = 3600.0) -> None:
    now_wall = time.time()
    try:
        entries = list(tmp_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and (now_wall - entry.stat().st_mtime) > max_age_sec:
                entry.unlink()
        except OSError:
            pass


def sync_cloud_to_local_db(
    db: TerminalDB,
    prefs: LocalPrefs,
    *,
    force: bool = False,
    prefs_path: Path | None = None,
    proxy_url: str | None = None,
    persist_prefs: bool = True,
    should_apply: Callable[[], bool] | None = None,
    apply_fn: Callable[[Path], None] | None = None,
    stop_event: threading.Event | None = None,
    retries: int = 2,
) -> tuple[bool, bool, str, dict[str, Any] | None]:
    """Check cloud status and hot-reload the local DB if a newer snapshot exists.

    Returns ``(ok, changed, message_cn, status_dict)``.
    """
    repo = parse_github_repo(prefs.cloud_sync_repo)
    if not repo:
        return False, False, "未配置有效的 GitHub 同步仓库", None
    tag = str(prefs.cloud_sync_tag or CLOUD_SYNC_DEFAULT_TAG).strip() or CLOUD_SYNC_DEFAULT_TAG
    eff_proxy = str(prefs.proxy_url if proxy_url is None else proxy_url or "").strip()

    status_kwargs: dict[str, Any] = {"tag": tag, "proxy_url": eff_proxy}
    if stop_event is not None:
        status_kwargs["stop_event"] = stop_event

    status, err = fetch_cloud_status(repo, **status_kwargs)
    if status is None:
        return False, False, err, None

    remote_sha = str(status.get("db_sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(remote_sha):
        return False, False, "cloud_status.json 缺少有效的 SHA-256", status

    remote_ts = str(status.get("updated_at") or "").strip()
    now_iso = utc_now_iso()

    def _persist_prefs() -> None:
        if prefs_path is not None:
            save_local_prefs(prefs, prefs_path)
        else:
            save_local_prefs(prefs)

    tmp_dir = db.db_path.parent / "cloud_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    _prune_stale_tmp_files(tmp_dir, max_age_sec=3600.0)

    local_db_empty = db.get_setting("shadow_cash_usd") is None
    if (
        not force
        and not local_db_empty
        and remote_sha == str(prefs.last_synced_sha256 or "").strip().lower()
    ):
        prefs.last_synced_at = now_iso
        prefs.last_cloud_run_at = remote_ts
        if persist_prefs:
            _persist_prefs()
        return True, False, "云端账本已是最新", status

    tmp_db = tmp_dir / f"sync_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.db"
    max_attempts = 1 + max(0, int(retries))
    try:
        actual_sha = ""
        for attempt in range(max_attempts):
            if attempt > 0:
                if not _wait_backoff(2.0, stop_event):
                    return False, False, "已取消同步", status
                refetched, refetch_err = fetch_cloud_status(repo, **status_kwargs)
                if refetched is None:
                    return False, False, refetch_err, status
                status = refetched
                remote_sha = str(status.get("db_sha256") or "").strip().lower()
                if not _SHA256_RE.fullmatch(remote_sha):
                    return False, False, "cloud_status.json 缺少有效的 SHA-256", status
                remote_ts = str(status.get("updated_at") or "").strip()
                if (
                    not force
                    and not local_db_empty
                    and remote_sha == str(prefs.last_synced_sha256 or "").strip().lower()
                ):
                    prefs.last_synced_at = utc_now_iso()
                    prefs.last_cloud_run_at = remote_ts
                    if persist_prefs:
                        _persist_prefs()
                    return True, False, "云端账本已是最新", status

            dl_kwargs: dict[str, Any] = {
                "expected_sha256": remote_sha,
                "tag": tag,
                "proxy_url": eff_proxy,
            }
            if stop_event is not None:
                dl_kwargs["stop_event"] = stop_event

            ok, dl_err, actual_sha = download_cloud_db(repo, tmp_db, **dl_kwargs)
            if ok:
                break
            if tmp_db.exists():
                try:
                    tmp_db.unlink()
                except OSError:
                    pass
            is_retryable = any(
                tok in dl_err
                for tok in (
                    "404",
                    "尚未发布",
                    "SHA-256",
                    "HTTP 429",
                    "HTTP 5",
                    "超时",
                    "异常",
                    "完整性",
                    "SQLite",
                    "为空",
                )
            )
            if not is_retryable or attempt + 1 >= max_attempts:
                return False, False, dl_err, status

        if stop_event is not None and stop_event.is_set():
            return False, False, "已取消同步", status

        if should_apply is not None and not should_apply():
            return True, False, "已取消同步（模式已切换）", status

        if apply_fn is not None:
            apply_fn(tmp_db)
        else:
            db.replace_from_snapshot(tmp_db)

        prefs.last_synced_sha256 = actual_sha or remote_sha
        prefs.last_synced_at = utc_now_iso()
        prefs.last_cloud_run_at = remote_ts
        if persist_prefs:
            _persist_prefs()
        return True, True, "已同步云端最新账本", status
    except Exception as exc:
        return False, False, f"本地账本热更新失败: {exc}", status
    finally:
        for p in (tmp_db, tmp_db.with_name(tmp_db.name + ".part")):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
