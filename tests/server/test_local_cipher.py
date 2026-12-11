"""Tests for the fork-only local AES-256-GCM credential cipher."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest
import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine
from omnigent.stores.credential_store.local_cipher import (
    CREDENTIAL_LOCAL_KEY_ENV_VAR,
    LocalSecretCipher,
    build_local_secret_cipher,
)
from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    CREDENTIAL_KMS_KEY_ENV_VAR,
    build_secret_cipher,
)
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.credential_store.vault_cipher import CREDENTIAL_VAULT_KEY_ENV_VAR

CTX_A = {
    "workspace_id": "0",
    "user_id": "alice@example.test",
    "provider": "mcp-svc-key:docs",
    "account_id": "",
}
CTX_B = {
    "workspace_id": "0",
    "user_id": "bob@example.test",
    "provider": "mcp-svc-key:docs",
    "account_id": "",
}


def _gen_key_b64(*, urlsafe: bool = False, strip_padding: bool = False) -> str:
    raw = os.urandom(32)
    encoded = (base64.urlsafe_b64encode(raw) if urlsafe else base64.b64encode(raw)).decode("ascii")
    return encoded.rstrip("=") if strip_padding else encoded


def _clear_cipher_env(mp: pytest.MonkeyPatch) -> None:
    for var in (
        CREDENTIAL_CIPHER_ENV_VAR,
        CREDENTIAL_KMS_KEY_ENV_VAR,
        CREDENTIAL_LOCAL_KEY_ENV_VAR,
        CREDENTIAL_VAULT_KEY_ENV_VAR,
    ):
        mp.delenv(var, raising=False)


def test_local_cipher_roundtrip_and_unique_nonces() -> None:
    cipher = LocalSecretCipher(os.urandom(32))
    ct1 = cipher.encrypt('{"secret":"tok-abc-123"}', context=CTX_A)
    ct2 = cipher.encrypt('{"secret":"tok-abc-123"}', context=CTX_A)
    assert ct1 != ct2
    assert ct1.startswith("oslocal:v1:")
    assert "tok-abc-123" not in ct1
    assert cipher.decrypt(ct1, context=CTX_A) == '{"secret":"tok-abc-123"}'
    assert cipher.decrypt(ct2, context=CTX_A) == '{"secret":"tok-abc-123"}'


def test_local_cipher_context_binding_and_empty_field_equivalence() -> None:
    cipher = LocalSecretCipher(os.urandom(32))
    ct = cipher.encrypt("secret-payload", context=CTX_A)
    # Different user context cannot decrypt.
    assert cipher.decrypt(ct, context=CTX_B) is None
    # Different provider cannot decrypt.
    assert cipher.decrypt(ct, context={**CTX_A, "provider": "mcp-svc-key:other"}) is None
    # Different workspace cannot decrypt.
    assert cipher.decrypt(ct, context={**CTX_A, "workspace_id": "1"}) is None
    # Empty string value and omitted key bind identically (matches KMS / Vault).
    ctx_no_account = {k: v for k, v in CTX_A.items() if k != "account_id"}
    assert cipher.decrypt(ct, context=ctx_no_account) == "secret-payload"


def test_local_cipher_wrong_key_and_corrupt_blobs_return_none() -> None:
    cipher1 = LocalSecretCipher(os.urandom(32))
    cipher2 = LocalSecretCipher(os.urandom(32))
    ct = cipher1.encrypt("hello-secret", context=CTX_A)
    assert cipher2.decrypt(ct, context=CTX_A) is None

    # Tamper a byte inside the ciphertext.
    prefix = "oslocal:v1:"
    raw = bytearray(base64.urlsafe_b64decode(ct[len(prefix) :].encode("ascii")))
    raw[-1] ^= 0x01
    tampered = prefix + base64.urlsafe_b64encode(bytes(raw)).decode("ascii")
    assert cipher1.decrypt(tampered, context=CTX_A) is None

    # Corrupt / foreign / non-base64url envelopes return None.
    assert cipher1.decrypt("not-an-envelope", context=CTX_A) is None
    assert cipher1.decrypt("oslocal:v1:!!!not-base64!!!", context=CTX_A) is None
    assert cipher1.decrypt("oslocal:v1:AAAA", context=CTX_A) is None
    assert cipher1.decrypt(ct.replace("-", "+").replace("_", "/") + " ", context=CTX_A) is None
    assert cipher1.decrypt(ct.rstrip("="), context=CTX_A) is None or ct.endswith("=") is False


@pytest.mark.parametrize(
    "bad_value",
    [
        "not-valid-base64!!!",
        base64.b64encode(b"too-short").decode("ascii"),
        base64.b64encode(b"x" * 33).decode("ascii"),
        "a b c d",
    ],
)
def test_build_local_cipher_rejects_malformed_key(
    monkeypatch: pytest.MonkeyPatch, bad_value: str
) -> None:
    _clear_cipher_env(monkeypatch)
    monkeypatch.setenv(CREDENTIAL_LOCAL_KEY_ENV_VAR, bad_value)
    with pytest.raises(ValueError, match=CREDENTIAL_LOCAL_KEY_ENV_VAR):
        build_local_secret_cipher()


@pytest.mark.parametrize(
    ("urlsafe", "strip_padding"),
    [(False, False), (True, False), (True, True)],
)
def test_build_secret_cipher_selects_and_autodetects_local(
    monkeypatch: pytest.MonkeyPatch, urlsafe: bool, strip_padding: bool
) -> None:
    _clear_cipher_env(monkeypatch)
    assert build_secret_cipher() is None

    monkeypatch.setenv(
        CREDENTIAL_LOCAL_KEY_ENV_VAR,
        _gen_key_b64(urlsafe=urlsafe, strip_padding=strip_padding),
    )
    cipher = build_secret_cipher()
    assert isinstance(cipher, LocalSecretCipher)

    # Explicit selector works even when another backend's env var is also set.
    monkeypatch.setenv(CREDENTIAL_KMS_KEY_ENV_VAR, "alias/test")
    with pytest.raises(ValueError, match="multiple credential backends"):
        build_secret_cipher()
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "local")
    assert isinstance(build_secret_cipher(), LocalSecretCipher)

    # Explicit local selector without key fails loud.
    monkeypatch.delenv(CREDENTIAL_LOCAL_KEY_ENV_VAR)
    with pytest.raises(ValueError, match="key is unset"):
        build_secret_cipher()


def test_local_cipher_with_credential_store_at_rest(db_uri: str) -> None:
    key1 = os.urandom(32)
    store1 = CredentialStore(db_uri, LocalSecretCipher(key1))
    store1.upsert(
        "__workspace_settings__",
        "mcp-svc-key:docs",
        secret={"secret": "synthetic-api-key-value-999"},
        metadata={},
    )
    # Raw DB column must never hold plaintext.
    engine = get_or_create_engine(db_uri)
    with engine.connect() as conn:
        raw_enc = conn.execute(
            sa.text("SELECT secret_enc FROM connections WHERE provider = 'mcp-svc-key:docs'")
        ).scalar_one()
    assert "synthetic-api-key-value-999" not in raw_enc
    assert raw_enc.startswith("oslocal:v1:")

    loaded = store1.get("__workspace_settings__", "mcp-svc-key:docs", with_secret=True)
    assert loaded is not None and loaded.secret == {"secret": "synthetic-api-key-value-999"}

    # Different master key degrades cleanly to secret=None.
    store2 = CredentialStore(db_uri, LocalSecretCipher(os.urandom(32)))
    rotated = store2.get("__workspace_settings__", "mcp-svc-key:docs", with_secret=True)
    assert rotated is not None and rotated.secret is None


def test_auto_generated_local_key_persists_with_0600_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import stat

    from omnigent.stores.credential_store.local_cipher import (
        CREDENTIAL_LOCAL_KEY_FILENAME,
        load_or_generate_local_key,
    )

    _clear_cipher_env(monkeypatch)
    secret_dir = tmp_path / "data"
    cipher1 = build_secret_cipher(auto_generate_dir=secret_dir)
    assert isinstance(cipher1, LocalSecretCipher)
    key_file = secret_dir / CREDENTIAL_LOCAL_KEY_FILENAME
    assert key_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    first_raw = key_file.read_text(encoding="ascii")

    # Second boot reuses the exact same key and decrypts data encrypted by boot 1.
    ct = cipher1.encrypt("persisted-secret", context=CTX_A)
    cipher2 = build_secret_cipher(auto_generate_dir=secret_dir)
    assert isinstance(cipher2, LocalSecretCipher)
    assert key_file.read_text(encoding="ascii") == first_raw
    assert cipher2.decrypt(ct, context=CTX_A) == "persisted-secret"
    assert load_or_generate_local_key(secret_dir) == cipher1._master_key

    # Explicit env var overrides the on-disk key without touching the file.
    override_b64 = _gen_key_b64()
    monkeypatch.setenv(CREDENTIAL_LOCAL_KEY_ENV_VAR, override_b64)
    cipher_env = build_secret_cipher(auto_generate_dir=secret_dir)
    assert isinstance(cipher_env, LocalSecretCipher)
    assert cipher_env.decrypt(ct, context=CTX_A) is None
    assert key_file.read_text(encoding="ascii") == first_raw

    # Explicit KMS selector with missing KMS key never falls back to local key file.
    _clear_cipher_env(monkeypatch)
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "kms")
    with pytest.raises(ValueError, match="key is unset"):
        build_secret_cipher(auto_generate_dir=secret_dir)


def test_auto_generated_local_key_fails_loud_on_malformed_or_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import errno

    from omnigent.stores.credential_store.local_cipher import CREDENTIAL_LOCAL_KEY_FILENAME

    _clear_cipher_env(monkeypatch)
    key_file = tmp_path / CREDENTIAL_LOCAL_KEY_FILENAME
    key_file.write_text("not-valid-base64!!!\n", encoding="ascii")
    if os.name == "posix":
        key_file.chmod(0o600)
    with pytest.raises(ValueError, match="malformed"):
        build_secret_cipher(auto_generate_dir=tmp_path)
    # File must NOT be overwritten on error.
    assert key_file.read_text(encoding="ascii") == "not-valid-base64!!!\n"

    key_file.write_text("", encoding="ascii")
    with pytest.raises(ValueError, match="malformed"):
        build_secret_cipher(auto_generate_dir=tmp_path)

    # Short decoded key (<32B) fails loud.
    key_file.write_text(base64.b64encode(b"short").decode("ascii") + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="malformed"):
        build_secret_cipher(auto_generate_dir=tmp_path)

    # Unsafe permissions (0644), symlinks, and FIFOs are refused without hanging.
    if os.name == "posix":
        perm_dir = tmp_path / "perm"
        perm_dir.mkdir()
        loose = perm_dir / CREDENTIAL_LOCAL_KEY_FILENAME
        loose.write_text(_gen_key_b64() + "\n", encoding="ascii")
        loose.chmod(0o644)
        with pytest.raises(ValueError, match="unsafe permissions"):
            build_secret_cipher(auto_generate_dir=perm_dir)

        sym_dir = tmp_path / "sym"
        sym_dir.mkdir()
        real_target = tmp_path / "real.key"
        real_target.write_text(_gen_key_b64() + "\n", encoding="ascii")
        real_target.chmod(0o600)
        (sym_dir / CREDENTIAL_LOCAL_KEY_FILENAME).symlink_to(real_target)
        with pytest.raises(ValueError, match="symlink"):
            build_secret_cipher(auto_generate_dir=sym_dir)

        fifo_dir = tmp_path / "fifo"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / CREDENTIAL_LOCAL_KEY_FILENAME, 0o600)
        with pytest.raises(ValueError, match="regular file"):
            build_secret_cipher(auto_generate_dir=fifo_dir)

    # Filesystem without hardlink support fails loud instead of non-atomic fallback.
    nolink_dir = tmp_path / "nolink"

    def _no_link(_src: object, _dst: object) -> None:
        raise OSError(errno.ENOTSUP, "hardlinks unsupported")

    monkeypatch.setattr(os, "link", _no_link)
    with pytest.raises(RuntimeError, match=CREDENTIAL_LOCAL_KEY_ENV_VAR):
        build_secret_cipher(auto_generate_dir=nolink_dir)
    assert not (nolink_dir / CREDENTIAL_LOCAL_KEY_FILENAME).exists()


def test_auto_generated_local_key_concurrent_startup_converges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.stores.credential_store.local_cipher import load_or_generate_local_key

    _clear_cipher_env(monkeypatch)
    secret_dir = tmp_path / "race"
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: load_or_generate_local_key(secret_dir), range(8)))
    assert len(set(results)) == 1
    assert len(results[0]) == 32
