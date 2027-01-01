"""Local Windows DPAPI encrypted credential vault (never leaves this machine).

Uses Windows CryptProtectData / CryptUnprotectData (bound to the current Windows user
login session) with graceful Fernet fallback if run on non-Windows platforms.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from eth_account import Account

from polyweather.config import VAULT_PATH

_PK_RE = re.compile(r"\A(?:0x)?([0-9a-fA-F]{64})\Z")
_ADDR_RE = re.compile(r"\A0x[0-9a-fA-F]{40}\Z")
_VALID_METHODS = frozenset({"DPAPI", "FERNET"})


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_available() -> bool:
    return sys.platform == "win32"


def _get_win32_apis() -> tuple[Any, Any]:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    return crypt32, kernel32


def _dpapi_encrypt(plaintext: bytes) -> bytes:
    crypt32, kernel32 = _get_win32_apis()
    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), in_buf)
    out_blob = _DATA_BLOB()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN = 0x01
        if not crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "PolyWeatherVault",
            None,
            None,
            None,
            0x01,
            ctypes.byref(out_blob),
        ):
            err = ctypes.get_last_error()
            raise OSError(f"DPAPI CryptProtectData failed (err={err})")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                kernel32.LocalFree(out_blob.pbData)
    finally:
        ctypes.memset(in_buf, 0, ctypes.sizeof(in_buf))


def _dpapi_decrypt(ciphertext: bytes) -> bytes:
    crypt32, kernel32 = _get_win32_apis()
    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), in_buf)
    out_blob = _DATA_BLOB()
    try:
        if not crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            0x01,
            ctypes.byref(out_blob),
        ):
            err = ctypes.get_last_error()
            raise OSError(f"DPAPI CryptUnprotectData failed (err={err})")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                kernel32.LocalFree(out_blob.pbData)
    finally:
        ctypes.memset(in_buf, 0, ctypes.sizeof(in_buf))


def _fernet_key_path(vault_path: Path) -> Path:
    return vault_path.with_suffix(".key")


def _get_or_create_fernet_key(kp: Path) -> bytes:
    from cryptography.fernet import Fernet

    if kp.exists():
        return kp.read_bytes()
    key_bytes = Fernet.generate_key()
    if os.name != "nt":
        try:
            fd = os.open(str(kp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return kp.read_bytes()
        with os.fdopen(fd, "wb") as fh:
            fh.write(key_bytes)
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
        return key_bytes
    kp.write_bytes(key_bytes)
    try:
        os.chmod(kp, 0o600)
    except OSError:
        pass
    return key_bytes


def _encrypt_bytes(plaintext: bytes, vault_path: Path) -> tuple[str, bytes]:
    if _dpapi_available():
        return "DPAPI", _dpapi_encrypt(plaintext)
    from cryptography.fernet import Fernet

    kp = _fernet_key_path(vault_path)
    f = Fernet(_get_or_create_fernet_key(kp))
    return "FERNET", f.encrypt(plaintext)


def _decrypt_bytes(method: str, blob: bytes, vault_path: Path) -> bytes:
    if method not in _VALID_METHODS:
        raise ValueError(f"不支持的保险箱加密方式: {method!r}")
    if _dpapi_available() and method != "DPAPI":
        raise ValueError(f"Windows 环境下拒绝使用非 DPAPI 降级加密方式: {method!r}")
    if method == "DPAPI":
        return _dpapi_decrypt(blob)
    from cryptography.fernet import Fernet

    kp = _fernet_key_path(vault_path)
    if not kp.exists():
        raise FileNotFoundError(f"缺少 Fernet 密钥文件: {kp}")
    f = Fernet(kp.read_bytes())
    return f.decrypt(blob)


def _mask_address(addr: str) -> str:
    if len(addr) >= 12:
        return f"{addr[:6]}...{addr[-4:]}"
    return ""


class LocalVault:
    """Stores optional Polymarket Polygon private key / funder / sig_type encrypted locally."""

    def __init__(self, vault_path: Path | str = VAULT_PATH) -> None:
        self.vault_path = Path(vault_path)

    def exists(self) -> bool:
        return self.vault_path.exists()

    def save_credentials(
        self,
        *,
        private_key: str,
        funder_address: str = "",
        signature_type: int = 0,
        api_key: str = "",
        api_secret: str = "",
        api_passphrase: str = "",
    ) -> str:
        raw_pk = str(private_key).strip()
        m = _PK_RE.match(raw_pk)
        if not m:
            raise ValueError(
                "私钥格式无效：必须为 64 位十六进制字符（可选 0x 前缀），请勿填写助记词、钱包地址或含空格内容"
            )
        norm_pk = "0x" + m.group(1).lower()
        try:
            acct = Account.from_key(norm_pk)
            wallet_address = str(acct.address)
        except Exception as exc:
            raise ValueError(f"私钥无法通过以太坊签名校验: {exc}") from exc

        sig_type = int(signature_type)
        if sig_type not in (0, 1, 2):
            raise ValueError(f"不支持的签名类型: {sig_type}（仅支持 0=EOA / 1=Magic / 2=GnosisProxy）")

        if sig_type == 0:
            funder_clean = ""
        else:
            funder_clean = str(funder_address).strip()
            if not _ADDR_RE.match(funder_clean):
                raise ValueError(
                    "代理钱包模式 (sig_type 1/2) 必须提供有效的 0x 开头 40 位十六进制 Funder 地址"
                )

        payload = {
            "private_key": norm_pk,
            "wallet_address": wallet_address,
            "funder_address": funder_clean,
            "signature_type": sig_type,
            "api_key": api_key.strip(),
            "api_secret": api_secret.strip(),
            "api_passphrase": api_passphrase.strip(),
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        method, enc = _encrypt_bytes(raw, self.vault_path)
        envelope = {
            "version": 1,
            "method": method,
            "blob_b64": base64.b64encode(enc).decode("ascii"),
        }
        text = json.dumps(envelope, indent=2)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.vault_path.parent,
                prefix=".vault.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(text)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.vault_path)
            tmp_path = None
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return method

    def load_credentials(self) -> dict[str, Any] | None:
        if not self.vault_path.exists():
            return None
        try:
            envelope = json.loads(self.vault_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"保险箱文件格式损坏: {exc}") from exc
        if not isinstance(envelope, dict) or "blob_b64" not in envelope:
            raise ValueError("保险箱信封结构无效")
        method = str(envelope.get("method", ""))
        if method not in _VALID_METHODS:
            raise ValueError(f"保险箱加密方法无效: {method!r}")
        try:
            enc = base64.b64decode(envelope["blob_b64"], validate=True)
        except Exception as exc:
            raise ValueError(f"保险箱密文 Base64 解码失败: {exc}") from exc
        raw = _decrypt_bytes(method, enc, self.vault_path)
        try:
            creds = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"保险箱解密后载荷解析失败: {exc}") from exc
        if not isinstance(creds, dict):
            raise ValueError("保险箱解密后载荷类型无效")
        return creds

    def status_summary(self) -> dict[str, Any]:
        default_method = "DPAPI" if _dpapi_available() else "FERNET"
        if not self.vault_path.exists():
            return {
                "configured": False,
                "method": default_method,
                "wallet_address": "",
                "wallet_masked": "",
                "pk_masked": "",
                "funder": "",
                "sig_type": 0,
            }
        try:
            env = json.loads(self.vault_path.read_text(encoding="utf-8"))
            creds = self.load_credentials() or {}
            pk = str(creds.get("private_key", "")).strip()
            wallet_addr = str(creds.get("wallet_address", "")).strip()
            if not wallet_addr and pk and _PK_RE.match(pk):
                try:
                    wallet_addr = str(Account.from_key(pk).address)
                except Exception:
                    wallet_addr = ""
            wallet_masked = _mask_address(wallet_addr) or ("已配置" if pk else "")
            return {
                "configured": bool(pk),
                "method": env.get("method", default_method),
                "wallet_address": wallet_addr,
                "wallet_masked": wallet_masked,
                "pk_masked": wallet_masked,
                "funder": str(creds.get("funder_address", "")),
                "sig_type": int(creds.get("signature_type", 0)),
            }
        except Exception as exc:
            return {
                "configured": False,
                "method": "ERROR",
                "error": str(exc),
                "wallet_address": "",
                "wallet_masked": "",
                "pk_masked": "",
                "funder": "",
                "sig_type": 0,
            }

    def clear(self) -> None:
        if self.vault_path.exists():
            self.vault_path.unlink()
        kp = _fernet_key_path(self.vault_path)
        if kp.exists():
            kp.unlink()
