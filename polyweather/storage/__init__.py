"""Storage package exports for PolyWeather Terminal."""

from polyweather.storage.db import TerminalDB, local_today_str, utc_now_iso

__all__ = ["TerminalDB", "LocalVault", "utc_now_iso", "local_today_str"]


def __getattr__(name: str):
    """Lazily import LocalVault (Windows DPAPI / ctypes.wintypes) so Linux cloud runs stay clean."""
    if name == "LocalVault":
        from polyweather.storage.vault import LocalVault

        return LocalVault
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
