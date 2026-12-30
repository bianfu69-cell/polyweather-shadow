"""Red-team unit tests for LocalVault encrypted credential storage and strict validation."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import pytest
from eth_account import Account

from polyweather.storage.vault import LocalVault

SAMPLE_PK = "0x" + "a1b2c3d4" * 8  # 66 chars realistic 0x + 64-hex private key
SAMPLE_PK_NO_PREFIX = "a1b2c3d4" * 8
SAMPLE_WALLET = Account.from_key(SAMPLE_PK).address
SAMPLE_FUNDER = "0x1234567890abcdef1234567890abcdef12345678"


def test_vault_roundtrip_and_no_plaintext_leak(tmp_path: Path) -> None:
    vault_path = tmp_path / "vault.enc"
    vault = LocalVault(vault_path=vault_path)

    assert not vault.exists()
    assert vault.load_credentials() is None

    method = vault.save_credentials(
        private_key=f"  {SAMPLE_PK}  ",
        funder_address=f"  {SAMPLE_FUNDER}  ",
        signature_type=2,
        api_key="test-api-key-999",
        api_secret="test-api-secret-xyz",
        api_passphrase="test-passphrase-123",
    )
    assert method in {"DPAPI", "FERNET"}
    assert vault.exists()
    assert vault_path.exists()

    raw_text = vault_path.read_text(encoding="utf-8")
    # Plaintext secrets MUST NEVER appear inside the raw file
    assert SAMPLE_PK not in raw_text
    assert "a1b2c3d4a1b2c3d4" not in raw_text
    assert SAMPLE_FUNDER not in raw_text
    assert "test-api-key-999" not in raw_text
    assert "test-api-secret-xyz" not in raw_text
    assert "test-passphrase-123" not in raw_text

    env = json.loads(raw_text)
    assert env["version"] == 1
    assert env["method"] == method
    decoded_blob = base64.b64decode(env["blob_b64"])
    assert SAMPLE_PK.encode("utf-8") not in decoded_blob
    assert b"test-api-secret-xyz" not in decoded_blob

    loaded = vault.load_credentials()
    assert loaded == {
        "private_key": SAMPLE_PK.lower(),
        "wallet_address": SAMPLE_WALLET,
        "funder_address": SAMPLE_FUNDER,
        "signature_type": 2,
        "api_key": "test-api-key-999",
        "api_secret": "test-api-secret-xyz",
        "api_passphrase": "test-passphrase-123",
    }


@pytest.mark.parametrize(
    "bad_pk",
    [
        "",
        "   ",
        "shortkey",
        "0x" + "a" * 63,            # 63-hex typo
        "a" * 63,                   # 63-hex typo without prefix
        "0x" + "a" * 65,            # 65-hex typo
        "0x" + "g" * 64,            # non-hex chars
        "0x" + "a1b2 c3d4" * 8,     # internal whitespace
        "abandon " * 11 + "about",  # 12-word seed phrase
        "0x0000000000000000000000000000000000000000000000000000000000000000",  # zero key invalid
    ],
)
def test_vault_rejects_invalid_private_keys(tmp_path: Path, bad_pk: str) -> None:
    vault = LocalVault(vault_path=tmp_path / "vault.enc")
    with pytest.raises(ValueError):
        vault.save_credentials(private_key=bad_pk, signature_type=0)
    assert not vault.exists()


def test_vault_sig_type_funder_rules(tmp_path: Path) -> None:
    vault = LocalVault(vault_path=tmp_path / "vault.enc")

    # sig_type=0 (EOA) forces empty funder even if user accidentally typed one
    vault.save_credentials(
        private_key=SAMPLE_PK_NO_PREFIX,
        funder_address=SAMPLE_FUNDER,
        signature_type=0,
    )
    loaded = vault.load_credentials()
    assert loaded is not None
    assert loaded["private_key"] == SAMPLE_PK.lower()
    assert loaded["funder_address"] == ""
    assert loaded["signature_type"] == 0

    # sig_type=1 or 2 requires valid 40-hex 0x funder address
    for stype in (1, 2):
        for bad_funder in ("", "   ", "0x1234", "1234567890abcdef1234567890abcdef12345678", "0x" + "z" * 40):
            with pytest.raises(ValueError):
                vault.save_credentials(
                    private_key=SAMPLE_PK,
                    funder_address=bad_funder,
                    signature_type=stype,
                )

    # Valid 40-hex funder succeeds for sig_type=1 and 2
    for stype in (1, 2):
        vault.save_credentials(
            private_key=SAMPLE_PK,
            funder_address=SAMPLE_FUNDER,
            signature_type=stype,
        )
        cred = vault.load_credentials()
        assert cred is not None
        assert cred["funder_address"] == SAMPLE_FUNDER
        assert cred["signature_type"] == stype


def test_vault_status_summary_returns_derived_wallet_never_pk_chars(tmp_path: Path) -> None:
    vault = LocalVault(vault_path=tmp_path / "vault.enc")

    initial_status = vault.status_summary()
    assert initial_status["configured"] is False
    assert initial_status["wallet_address"] == ""
    assert initial_status["funder"] == ""
    assert initial_status["sig_type"] == 0

    vault.save_credentials(
        private_key=SAMPLE_PK,
        funder_address=SAMPLE_FUNDER,
        signature_type=1,
    )
    status = vault.status_summary()
    assert status["configured"] is True
    assert status["wallet_address"] == SAMPLE_WALLET
    assert re.fullmatch(r"0x[0-9a-fA-F]{40}", status["wallet_address"])
    assert status["funder"] == SAMPLE_FUNDER
    assert status["sig_type"] == 1
    assert status["method"] in {"DPAPI", "FERNET"}

    # NEVER expose private key prefix or suffix anywhere in status_summary
    status_blob = json.dumps(status).lower()
    assert SAMPLE_PK[2:8].lower() not in status_blob
    assert SAMPLE_PK[-6:].lower() not in status_blob
    assert "a1b2c3" not in status_blob
    assert "c3d4" not in status_blob
    assert status["wallet_masked"] == f"{SAMPLE_WALLET[:6]}...{SAMPLE_WALLET[-4:]}"


def test_vault_fernet_fallback_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("polyweather.storage.vault._dpapi_available", lambda: False)
    vault_path = tmp_path / "vault.enc"
    vault = LocalVault(vault_path=vault_path)

    method = vault.save_credentials(
        private_key=SAMPLE_PK,
        funder_address=SAMPLE_FUNDER,
        signature_type=2,
        api_key="fernet-key",
    )
    assert method == "FERNET"
    assert vault_path.with_suffix(".key").exists()

    raw_text = vault_path.read_text(encoding="utf-8")
    assert SAMPLE_PK not in raw_text
    assert "fernet-key" not in raw_text

    loaded = vault.load_credentials()
    assert loaded is not None
    assert loaded["private_key"] == SAMPLE_PK.lower()
    assert loaded["wallet_address"] == SAMPLE_WALLET
    assert loaded["api_key"] == "fernet-key"


def test_vault_clear_removes_file_and_resets_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("polyweather.storage.vault._dpapi_available", lambda: False)
    vault_path = tmp_path / "vault.enc"
    vault = LocalVault(vault_path=vault_path)
    vault.save_credentials(private_key=SAMPLE_PK, funder_address=SAMPLE_FUNDER, signature_type=1)
    assert vault.exists()
    assert vault_path.with_suffix(".key").exists()

    vault.clear()
    assert not vault.exists()
    assert not vault_path.exists()
    assert not vault_path.with_suffix(".key").exists()
    assert vault.load_credentials() is None

    status = vault.status_summary()
    assert status["configured"] is False
    assert status["wallet_address"] == ""

    # Clearing again is idempotent
    vault.clear()


def test_vault_corrupt_files_and_tampered_ciphertext(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault_path = tmp_path / "vault.enc"
    vault = LocalVault(vault_path=vault_path)

    # 1. Invalid JSON
    vault_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        vault.load_credentials()
    status = vault.status_summary()
    assert status["configured"] is False
    assert status["method"] == "ERROR"
    assert "error" in status

    # 2. Invalid base64 / tampered ciphertext in Fernet mode
    monkeypatch.setattr("polyweather.storage.vault._dpapi_available", lambda: False)
    vault.save_credentials(private_key=SAMPLE_PK, signature_type=0)
    env = json.loads(vault_path.read_text(encoding="utf-8"))
    raw_cipher = bytearray(base64.b64decode(env["blob_b64"]))
    raw_cipher[-1] ^= 0xFF
    env["blob_b64"] = base64.b64encode(bytes(raw_cipher)).decode("ascii")
    vault_path.write_text(json.dumps(env), encoding="utf-8")

    with pytest.raises(Exception):
        vault.load_credentials()
    tampered_status = vault.status_summary()
    assert tampered_status["configured"] is False
    assert tampered_status["method"] == "ERROR"
    assert "error" in tampered_status
