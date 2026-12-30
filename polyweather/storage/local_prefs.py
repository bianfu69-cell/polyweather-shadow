"""Machine-local preferences (kept separate from the synced SQLite shadow ledger)."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from polyweather.config import (
    CLOUD_SYNC_DEFAULT_TAG,
    CLOUD_SYNC_INTERVAL_SEC,
    LOCAL_PREFS_PATH,
    _coerce_value,
)

_REPO_PAIR_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HTTPS_GITHUB_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/\s]+/[^/\s?#]+?)(?:\.git)?/?$", re.IGNORECASE)
_SSH_GITHUB_RE = re.compile(r"^git@github\.com:([^/\s]+/[^/\s]+?)(?:\.git)?/?$", re.IGNORECASE)
_PREFS_LOCK = threading.Lock()


def parse_github_repo(repo_or_url: str) -> str:
    """Normalize a GitHub repo slug or URL to 'owner/repo', or return '' if invalid."""
    raw = str(repo_or_url or "").strip()
    if not raw:
        return ""
    m = _HTTPS_GITHUB_RE.match(raw)
    if m:
        candidate = m.group(1)
    else:
        m = _SSH_GITHUB_RE.match(raw)
        candidate = m.group(1) if m else raw
    candidate = candidate.strip().strip("/")
    if candidate.lower().endswith(".git"):
        candidate = candidate[:-4]
    if not _REPO_PAIR_RE.match(candidate):
        return ""
    owner, name = candidate.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return ""
    return candidate


@dataclass
class LocalPrefs:
    """Per-machine UI, proxy, and GitHub Cloud Shadow sync settings."""

    cloud_sync_enabled: bool = False
    cloud_sync_repo: str = ""
    cloud_sync_tag: str = CLOUD_SYNC_DEFAULT_TAG
    cloud_sync_interval_sec: int = CLOUD_SYNC_INTERVAL_SEC
    proxy_url: str = ""
    minimize_to_tray: bool = True
    desktop_notifications: bool = True
    last_synced_sha256: str = ""
    last_synced_at: str = ""
    last_cloud_run_at: str = ""

    def normalized(self) -> "LocalPrefs":
        self.cloud_sync_repo = parse_github_repo(self.cloud_sync_repo)
        self.cloud_sync_tag = str(self.cloud_sync_tag or CLOUD_SYNC_DEFAULT_TAG).strip() or CLOUD_SYNC_DEFAULT_TAG
        self.cloud_sync_interval_sec = max(30, min(3600, int(self.cloud_sync_interval_sec or CLOUD_SYNC_INTERVAL_SEC)))
        self.proxy_url = str(self.proxy_url or "").strip()
        self.last_synced_sha256 = str(self.last_synced_sha256 or "").strip().lower()
        self.last_synced_at = str(self.last_synced_at or "").strip()
        self.last_cloud_run_at = str(self.last_cloud_run_at or "").strip()
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LocalPrefs":
        defaults = cls()
        kwargs: dict[str, Any] = {}
        for f in fields(cls):
            if f.name in data:
                kwargs[f.name] = _coerce_value(data[f.name], getattr(defaults, f.name))
        return cls(**kwargs).normalized()


def load_local_prefs(path: Path | str = LOCAL_PREFS_PATH) -> LocalPrefs:
    """Load machine-local preferences from JSON, gracefully falling back to defaults."""
    p = Path(path)
    if not p.exists():
        return LocalPrefs()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return LocalPrefs.from_dict(raw)
    except Exception:
        pass
    return LocalPrefs()


def save_local_prefs(prefs: LocalPrefs, path: Path | str = LOCAL_PREFS_PATH) -> None:
    """Atomically persist machine-local preferences to JSON."""
    p = Path(path)
    prefs.normalized()
    payload = json.dumps(prefs.to_dict(), indent=2, ensure_ascii=False)
    with _PREFS_LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, p)
        except BaseException:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise
