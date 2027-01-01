"""Windowless desktop launcher for PolyWeather Terminal (single-instance safe)."""

from __future__ import annotations

import ctypes
import datetime as dt
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import TextIO

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

_EARLY_DATA_DIR = ROOT_DIR / "data"
_EARLY_LOG_PATH = _EARLY_DATA_DIR / "terminal.log"
_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB
_KEY_REDACT_RE = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")


def _redact_secrets(text: str) -> str:
    return _KEY_REDACT_RE.sub("[REDACTED_KEY]", text)


class _RotatingUtf8Stream:
    """Thread-safe UTF-8 rotating file stream for pythonw.exe stdout/stderr."""

    encoding = "utf-8"
    errors = "replace"
    _ROTATE_FAIL_COOLDOWN_SEC = 30.0

    def __init__(self, path: Path, max_bytes: int = _MAX_LOG_BYTES) -> None:
        self._path = path
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._last_rotate_fail_mono: float = 0.0
        self._stream: TextIO = self._open_stream()

    def _open_stream(self) -> TextIO:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            return open(self._path, "a", encoding="utf-8", errors="replace")
        except Exception:
            return open(os.devnull, "w", encoding="utf-8", errors="replace")

    def _rotate_if_needed(self) -> None:
        try:
            if self._last_rotate_fail_mono > 0.0:
                if (time.monotonic() - self._last_rotate_fail_mono) < self._ROTATE_FAIL_COOLDOWN_SEC:
                    return
            if self._path.exists() and self._path.stat().st_size >= self._max_bytes:
                try:
                    self._stream.close()
                except Exception:
                    pass
                backup = self._path.with_suffix(".log.1")
                try:
                    os.replace(self._path, backup)
                    self._last_rotate_fail_mono = 0.0
                except Exception:
                    self._last_rotate_fail_mono = time.monotonic()
                self._stream = self._open_stream()
        except Exception:
            pass

    def write(self, data: str) -> int:
        if not data:
            return 0
        text = _redact_secrets(str(data))
        with self._lock:
            self._rotate_if_needed()
            try:
                written = self._stream.write(text)
                self._stream.flush()
                return written
            except Exception:
                return len(text)

    def writelines(self, lines) -> None:  # noqa: ANN001
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        with self._lock:
            try:
                self._stream.flush()
            except Exception:
                pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._stream.fileno()


def _install_stdio_and_hooks() -> None:
    """Redirect None stdout/stderr (pythonw.exe) and install redacted exception hooks."""
    _log_stream: _RotatingUtf8Stream | None = None
    if sys.stdout is None or sys.stderr is None:
        _log_stream = _RotatingUtf8Stream(_EARLY_LOG_PATH)
        if sys.stdout is None:
            sys.stdout = _log_stream  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = _log_stream  # type: ignore[assignment]

    def _write_redacted_tb(prefix: str, exc_type, exc_value, exc_tb) -> str:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        redacted = _redact_secrets(f"[{ts}] {prefix}\n{tb_text}\n")
        if _log_stream is not None:
            try:
                _log_stream.write(redacted)
            except Exception:
                pass
        else:
            try:
                _EARLY_DATA_DIR.mkdir(parents=True, exist_ok=True)
                if _EARLY_LOG_PATH.exists() and _EARLY_LOG_PATH.stat().st_size >= _MAX_LOG_BYTES:
                    try:
                        os.replace(_EARLY_LOG_PATH, _EARLY_LOG_PATH.with_suffix(".log.1"))
                    except Exception:
                        pass
                with open(_EARLY_LOG_PATH, "a", encoding="utf-8", errors="replace") as f:
                    f.write(redacted)
            except Exception:
                pass
            if sys.stderr is not None:
                try:
                    sys.stderr.write(redacted)
                    sys.stderr.flush()
                except Exception:
                    pass
        return redacted

    def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        _write_redacted_tb("UNHANDLED_EXCEPTION", exc_type, exc_value, exc_tb)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if issubclass(args.exc_type, SystemExit):
            return
        tname = args.thread.name if args.thread else "unknown"
        _write_redacted_tb(f"THREAD_EXCEPTION ({tname})", args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook


_install_stdio_and_hooks()

from polyweather.config import DATA_DIR, ICON_PATH  # noqa: E402


def _log_crash(exc_text: str) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        redacted = _redact_secrets(f"[{ts}] FATAL_STARTUP_ERROR\n{exc_text}\n")
        (DATA_DIR / "crash.log").write_text(redacted, encoding="utf-8")
        with open(_EARLY_LOG_PATH, "a", encoding="utf-8", errors="replace") as f:
            f.write(redacted)
    except Exception:
        pass


def _show_fatal_popup(title: str, message: str) -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.user32.MessageBoxW(0, _redact_secrets(message), title, 0x10)
    except Exception:
        pass


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PolyWeather.Terminal.v1")
    except Exception:
        pass


def _notify_running_instance(server_name: str) -> bool:
    from PySide6.QtNetwork import QLocalSocket

    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if sock.waitForConnected(2000):
        sock.write(b"RAISE")
        sock.flush()
        sock.waitForBytesWritten(500)
        sock.disconnectFromServer()
        sock.deleteLater()
        return True
    sock.deleteLater()
    return False


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _set_windows_app_id()

    from PySide6.QtCore import QLockFile, Qt
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import QApplication

    # High-DPI sharpness on Windows 125%/150%/200% displays
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    app.setApplicationName("PolyWeather Terminal")
    app.setOrganizationName("PolyWeather")
    app.setQuitOnLastWindowClosed(False)

    # Single-instance lock + IPC wakeup so double-clicking shortcut raises window
    server_name = "PolyWeatherTerminal_SingleInstance_v1"
    lock_file = QLockFile(str(DATA_DIR / "polyweather.lock"))
    lock_file.setStaleLockTime(0)

    if not lock_file.tryLock(100):
        if _notify_running_instance(server_name):
            return 0
        # IPC unreachable: recover stale lock if LockFailedError
        if lock_file.error() == QLockFile.LockError.LockFailedError:
            lock_file.removeStaleLockFile()
            if not lock_file.tryLock(100):
                _notify_running_instance(server_name)
                return 0
        else:
            return 0

    # Start IPC listener immediately after lock acquisition
    QLocalServer.removeServer(server_name)
    ipc_server = QLocalServer(app)
    ipc_listening = ipc_server.listen(server_name)
    pending_ipc: list[bytes] = []
    window_ref: list[object] = []

    def _read_ipc_payload(conn) -> bytes:
        from PySide6.QtNetwork import QLocalSocket

        buf = bytearray()
        deadline = time.monotonic() + 0.25
        while True:
            if conn.bytesAvailable() > 0:
                chunk = bytes(conn.readAll().data())
                if chunk:
                    buf.extend(chunk)
                    if b"\n" in buf or b"RAISE" in buf:
                        break
            rem_ms = int((deadline - time.monotonic()) * 1000)
            if rem_ms <= 0:
                break
            if conn.state() != QLocalSocket.LocalSocketState.ConnectedState:
                if conn.bytesAvailable() > 0:
                    buf.extend(bytes(conn.readAll().data()))
                break
            if not conn.waitForReadyRead(min(50, rem_ms)):
                if conn.bytesAvailable() > 0:
                    buf.extend(bytes(conn.readAll().data()))
                    if b"\n" in buf or b"RAISE" in buf:
                        break
                if conn.state() != QLocalSocket.LocalSocketState.ConnectedState:
                    break
        return bytes(buf)

    def _dispatch_ipc_payload(data: bytes) -> None:
        if not window_ref:
            if data:
                pending_ipc.append(data)
            return
        win = window_ref[0]
        if getattr(win, "_quitting", False):
            return
        if b"SYNC_CLOUD" in data:
            win.orchestrator.sync_from_cloud_now(force=True)
        elif b"RAISE" in data:
            if win.isMinimized():
                win.setWindowState(win.windowState() & ~Qt.WindowState.WindowMinimized)
            win.show()
            win.raise_()
            win.activateWindow()

    def _on_ipc_conn() -> None:
        while ipc_server.hasPendingConnections():
            conn = ipc_server.nextPendingConnection()
            if conn is None:
                continue
            try:
                data = _read_ipc_payload(conn)
                conn.disconnectFromServer()
            finally:
                conn.deleteLater()
            _dispatch_ipc_payload(data)

    if ipc_listening:
        ipc_server.newConnection.connect(_on_ipc_conn)

    from polyweather.ui.theme import apply_theme, build_app_icon, save_app_ico

    apply_theme(app)
    try:
        if (not ICON_PATH.exists()) or ICON_PATH.stat().st_size == 0:
            save_app_ico(ICON_PATH)
    except Exception:
        pass
    app.setWindowIcon(build_app_icon())

    from polyweather.core.orchestrator import TerminalOrchestrator
    from polyweather.storage.db import TerminalDB
    from polyweather.storage.vault import LocalVault
    from polyweather.ui.main_window import MainWindow

    db = TerminalDB()
    vault = LocalVault()
    orchestrator = TerminalOrchestrator(db, vault)
    window = MainWindow(orchestrator, ipc_server=ipc_server)
    window_ref.append(window)
    for pending_payload in pending_ipc:
        _dispatch_ipc_payload(pending_payload)
    pending_ipc.clear()

    def _cleanup() -> None:
        try:
            ipc_server.close()
        except Exception:
            pass
        try:
            orchestrator.stop()
        except Exception:
            pass
        try:
            db.close()
        except Exception:
            pass
        try:
            lock_file.unlock()
        except Exception:
            pass

    app.aboutToQuit.connect(_cleanup)

    window.show()
    orchestrator.start()
    return app.exec()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        tb = traceback.format_exc()
        _log_crash(tb)
        _show_fatal_popup(
            "PolyWeather 终端启动失败",
            f"PolyWeather 启动过程中发生致命错误：\n\n{exc}\n\n详情已写入 data\\crash.log 与 data\\terminal.log。",
        )
        raise
