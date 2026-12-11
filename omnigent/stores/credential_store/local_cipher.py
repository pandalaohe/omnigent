"""Local AES-256-GCM :class:`SecretCipher` backed by one deployment master key.

Fork-only backend for single-machine installs and self-hosted deployments
without AWS KMS or HashiCorp Vault Transit. The master key is supplied via
``OMNIGENT_CREDENTIAL_LOCAL_KEY`` (32 random bytes, base64-encoded).

Each ciphertext is cryptographically bound to its row identity
``(workspace_id, user_id, provider, account_id)`` via both HKDF-SHA256
per-context key derivation and AES-256-GCM AAD, using the same canonical
sorted-key JSON context encoding as :mod:`vault_cipher`. A wrong key, wrong
context, or tampered/corrupt blob degrades to ``None`` on :meth:`decrypt`
(matching :class:`KmsSecretCipher`) and never returns a wrong plaintext.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import json
import logging
import os
import secrets
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from omnigent.stores.credential_store.secret_cipher import SecretContext

_logger = logging.getLogger(__name__)
_T = TypeVar("_T")

#: Base64-encoded 32-byte master key for the local AES-256-GCM credential cipher.
#: Unset/blank ⇒ the local backend is not configured (unless an entrypoint
#: supplies ``auto_generate_dir``); a malformed or wrong-length value raises
#: ``ValueError`` so misconfiguration fails loud.
CREDENTIAL_LOCAL_KEY_ENV_VAR = "OMNIGENT_CREDENTIAL_LOCAL_KEY"

#: Filename persisted inside the server's data directory alongside
#: ``accounts-cookie-secret`` when no external credential cipher is configured.
CREDENTIAL_LOCAL_KEY_FILENAME = "credential-local-key"

_ENVELOPE_PREFIX = "oslocal:v1:"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_KEY_BYTES = 32
_HKDF_INFO_PREFIX = b"omnigent-local-v1:"
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    {errno.EPERM, errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP}
    | ({errno.ENOSYS} if hasattr(errno, "ENOSYS") else set())
)


def _strict_b64decode(raw: str, *, allow_unpadded: bool) -> bytes:
    """Strictly decode standard or URL-safe base64, rejecting non-alphabet bytes."""
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("invalid base64")
    normalized = raw.replace("-", "+").replace("_", "/")
    rem = len(normalized) % 4
    if rem == 1:
        raise ValueError("invalid base64 length")
    if rem:
        if not allow_unpadded:
            raise ValueError("invalid base64 padding")
        normalized += "=" * (4 - rem)
    return base64.b64decode(normalized.encode("ascii"), validate=True)


def _decode_master_key(raw: str) -> bytes:
    """Decode and strictly validate a 32-byte base64 master key."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{CREDENTIAL_LOCAL_KEY_ENV_VAR} must not be empty")
    try:
        key = _strict_b64decode(cleaned, allow_unpadded=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"{CREDENTIAL_LOCAL_KEY_ENV_VAR} is not valid base64") from exc
    if len(key) != _KEY_BYTES:
        raise ValueError(
            f"{CREDENTIAL_LOCAL_KEY_ENV_VAR} must decode to exactly {_KEY_BYTES} bytes "
            f"(got {len(key)})"
        )
    return key


def _canonical_aad(context: SecretContext) -> bytes:
    """Serialize non-empty context fields as canonical UTF-8 JSON for HKDF/AAD."""
    items = {k: v for k, v in context.items() if v != ""}
    return json.dumps(items, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _read_regular_secret_file(path: Path, *, label: str) -> str:
    """Read a regular non-symlink secret file safely (refusing symlinks and directories)."""
    if path.is_symlink():
        raise ValueError(f"{label} file at {path} must be a regular file, not a symlink")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(
                f"{label} file at {path} must be a regular file, not a symlink"
            ) from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} file at {path} must be a regular file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            total += len(chunk)
            if total > 4096:
                raise ValueError(f"{label} file at {path} is unexpectedly large")
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} file at {path} is not valid ASCII") from exc


def _create_secret_file_exclusive(path: Path, payload: bytes) -> bool:
    """Atomically create *path* with mode ``0o600`` without overwriting an existing file.

    Uses write-to-sibling-temp + ``fsync`` + POSIX ``os.link`` so a concurrent
    reader never observes an empty or partially written file. Falls back to
    ``O_CREAT | O_EXCL`` on filesystems/platforms without hardlink support.
    Returns ``True`` if this call created *path*, ``False`` if *path* already
    existed (lost a concurrent startup race).
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(8)}"
    tmp_fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(tmp_fd, stat.S_IRUSR | stat.S_IWUSR)
        view = memoryview(payload)
        while view:
            written = os.write(tmp_fd, view)
            view = view[written:]
        os.fsync(tmp_fd)
    finally:
        os.close(tmp_fd)

    try:
        try:
            os.link(tmp_path, path)
            return True
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in _LINK_UNSUPPORTED_ERRNOS:
                raise
            # Filesystems without hardlinks (e.g. certain Windows/FUSE mounts):
            # fall back to O_CREAT | O_EXCL directly on the target path.
            try:
                direct_fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return False
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(direct_fd, stat.S_IRUSR | stat.S_IWUSR)
                view = memoryview(payload)
                while view:
                    written = os.write(direct_fd, view)
                    view = view[written:]
                os.fsync(direct_fd)
            finally:
                os.close(direct_fd)
            return True
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


def load_or_generate_secret_file(
    path: Path,
    *,
    generator: Callable[[], str],
    validator: Callable[[str], _T],
    label: str,
    env_hint: str,
) -> _T:
    """Load and validate a persisted secret file, or create it once with mode ``0o600``.

    A pre-existing file that is empty, malformed, wrong-length, or a symlink
    always raises ``ValueError`` — it is NEVER silently overwritten.
    """
    if path.exists() or path.is_symlink():
        raw = _read_regular_secret_file(path, label=label)
        try:
            return validator(raw)
        except ValueError as exc:
            raise ValueError(f"{label} file at {path} is malformed: {exc}") from exc

    fresh = generator()
    parsed = validator(fresh)
    created = _create_secret_file_exclusive(path, fresh.encode("ascii") + b"\n")
    if created:
        _logger.info(
            "%s: generated persistent secret at %s (set %s to share across replicas)",
            label,
            path,
            env_hint,
        )
        return parsed

    # Lost a concurrent startup race — read and strictly validate the winner's file.
    raw = _read_regular_secret_file(path, label=label)
    try:
        return validator(raw)
    except ValueError as exc:
        raise ValueError(f"{label} file at {path} is malformed: {exc}") from exc


def load_or_generate_local_key(data_dir: str | os.PathLike[str]) -> bytes:
    """Return the 32-byte local credential master key from *data_dir*, generating once."""
    path = Path(data_dir) / CREDENTIAL_LOCAL_KEY_FILENAME
    return load_or_generate_secret_file(
        path,
        generator=lambda: base64.b64encode(os.urandom(_KEY_BYTES)).decode("ascii"),
        validator=_decode_master_key,
        label="credential local key",
        env_hint=CREDENTIAL_LOCAL_KEY_ENV_VAR,
    )


def build_local_secret_cipher(
    *, auto_generate_dir: str | os.PathLike[str] | None = None
) -> LocalSecretCipher | None:
    """Construct :class:`LocalSecretCipher` from env or persistent data dir, or ``None``.

    ``OMNIGENT_CREDENTIAL_LOCAL_KEY`` always takes precedence when set. When
    unset and *auto_generate_dir* is provided, loads or atomically generates
    ``<auto_generate_dir>/credential-local-key`` (mode ``0o600``). Raises
    ``ValueError`` when an env value or existing key file is malformed.
    """
    raw = os.environ.get(CREDENTIAL_LOCAL_KEY_ENV_VAR, "").strip()
    if raw:
        return LocalSecretCipher(_decode_master_key(raw))
    if auto_generate_dir is not None:
        return LocalSecretCipher(load_or_generate_local_key(auto_generate_dir))
    return None


class LocalSecretCipher:
    """:class:`SecretCipher` backed by AES-256-GCM + per-context HKDF-SHA256.

    :param master_key: Raw 32-byte master key (use :func:`build_local_secret_cipher`
        to load and validate from ``OMNIGENT_CREDENTIAL_LOCAL_KEY``).
    """

    def __init__(self, master_key: bytes) -> None:
        if len(master_key) != _KEY_BYTES:
            raise ValueError(f"master_key must be exactly {_KEY_BYTES} bytes")
        self._master_key = master_key

    def _derive_aead(self, aad: bytes) -> AESGCM:
        subkey = HKDF(
            algorithm=hashes.SHA256(),
            length=_KEY_BYTES,
            salt=None,
            info=_HKDF_INFO_PREFIX + aad,
        ).derive(self._master_key)
        return AESGCM(subkey)

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        """Encrypt *plaintext* bound to *context* under a fresh 96-bit nonce."""
        aad = _canonical_aad(context)
        nonce = os.urandom(_NONCE_BYTES)
        ct = self._derive_aead(aad).encrypt(nonce, plaintext.encode("utf-8"), aad)
        token = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"{_ENVELOPE_PREFIX}{token}"

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        """Return plaintext, or ``None`` if key, context, or ciphertext is invalid."""
        if not ciphertext.startswith(_ENVELOPE_PREFIX):
            _logger.warning(
                "local cipher: ciphertext does not carry recognized envelope — "
                "affected integration will read as disconnected"
            )
            return None
        payload_b64 = ciphertext[len(_ENVELOPE_PREFIX) :]
        if "+" in payload_b64 or "/" in payload_b64:
            _logger.warning(
                "local cipher: ciphertext is not valid base64url — "
                "affected integration will read as disconnected"
            )
            return None
        try:
            blob = _strict_b64decode(payload_b64, allow_unpadded=False)
        except (ValueError, binascii.Error):
            _logger.warning(
                "local cipher: ciphertext is not valid base64 — "
                "affected integration will read as disconnected"
            )
            return None
        if len(blob) < _NONCE_BYTES + _TAG_BYTES:
            _logger.warning(
                "local cipher: ciphertext payload is truncated — "
                "affected integration will read as disconnected"
            )
            return None
        nonce, ct = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
        aad = _canonical_aad(context)
        try:
            plaintext = self._derive_aead(aad).decrypt(nonce, ct, aad)
        except InvalidTag:
            _logger.warning(
                "local cipher: authentication failed (wrong key/context or corrupt) — "
                "affected integration will read as disconnected"
            )
            return None
        try:
            return plaintext.decode("utf-8")
        except UnicodeDecodeError:
            _logger.warning("local cipher: decrypted payload is not valid UTF-8")
            return None
