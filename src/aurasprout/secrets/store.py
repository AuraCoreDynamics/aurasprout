"""Install-pinned encrypted secret vault using AES-256-GCM + HKDF-SHA256.

No conditional OS keyring branching: works identically for Windows user accounts,
Windows service accounts, and headless Linux environments.

Storage layout under ``SproutPaths.secrets_dir``:
- ``<sprout_root>/secrets/``: Owner-only directory locked down before any key
  or vault file is created.
- ``<sprout_root>/secrets/.vault.lock``: Cross-process lock file coordinated
  with ``msvcrt.locking`` (Windows) or ``fcntl.flock`` (POSIX).
- ``<sprout_root>/secrets/.vault.key``: 32-byte random root key created
  exclusively with owner-only permissions (``0o600`` on POSIX; ``icacls``
  SID-based owner-only ACL with inheritance stripped on Windows).
- ``<sprout_root>/secrets/vault.enc``: Owner-only JSON envelope containing
  per-secret AES-256-GCM ciphertexts with fresh 96-bit nonces and
  ``AAD = name.encode("utf-8")``.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import io
import json
import logging
import os
import platform
import re
import stat
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from aurasprout.contracts.paths import SproutPaths, windowless_creationflags


def _load_crypto() -> Any:
    """Import cryptography primitives on demand (declared in pyproject.toml dependencies)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return InvalidTag, hashes, AESGCM, HKDF


_LOG = logging.getLogger(__name__)

_VAULT_VERSION = 1
_VAULT_ALG = "AES-256-GCM"
_HKDF_INFO_PREFIX = b"aurasprout-secret-vault-v1:"
_ROOT_KEY_BYTES = 32
_SALT_BYTES = 32
_NONCE_BYTES = 12
_LOCK_TIMEOUT_SECONDS = 15.0
_LOCK_POLL_INTERVAL_SECONDS = 0.02
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class SecretVaultError(RuntimeError):
    """Raised when vault integrity, key derivation, permissions, or decryption fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_secret_name(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("Secret name must be a string")
    if not _SECRET_NAME_RE.match(name) or name in (".", "..") or ".." in name:
        raise ValueError(
            "Secret name must match ^[A-Za-z0-9._-]{1,128}$ and must not contain path traversal segments"
        )
    return name


def _current_windows_principal() -> Optional[str]:
    """Return Windows principal for ``icacls`` preferring ``*SID`` over localized account name."""
    try:
        res = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=5.0,
            creationflags=windowless_creationflags(),
        )
        if res.returncode == 0 and res.stdout.strip():
            rows = list(csv.reader(io.StringIO(res.stdout.strip())))
            if rows and len(rows[0]) >= 2:
                sid = rows[0][1].strip()
                if sid.startswith("S-1-"):
                    return f"*{sid}"
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        res = subprocess.run(
            ["whoami"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=5.0,
            creationflags=windowless_creationflags(),
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass

    domain = os.environ.get("USERDOMAIN", "").strip()
    user = os.environ.get("USERNAME", "").strip()
    if domain and user:
        return f"{domain}\\{user}"
    return user or None


def _apply_owner_only_permissions(path: Path, *, is_directory: bool = False) -> bool:
    """Restrict file or directory permissions strictly to the current user/service account."""
    if os.name == "nt":
        principal = _current_windows_principal()
        if not principal:
            _LOG.warning("Unable to determine Windows principal for ACL restriction on %s", path.name)
            return False
        grant_spec = f"{principal}:(OI)(CI)F" if is_directory else f"{principal}:(F)"
        try:
            res = subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    grant_spec,
                ],
                capture_output=True,
                text=True,
                shell=False,
                timeout=10.0,
                creationflags=windowless_creationflags(),
            )
            if res.returncode != 0:
                _LOG.warning("icacls returned %d for %s", res.returncode, path.name)
                return False
            return True
        except (OSError, subprocess.SubprocessError) as exc:
            _LOG.warning("Failed to apply Windows ACL on %s: %s", path.name, type(exc).__name__)
            return False

    try:
        os.chmod(path, 0o700 if is_directory else 0o600)
        return True
    except OSError as exc:
        _LOG.warning("Failed to chmod owner-only on %s: %s", path.name, type(exc).__name__)
        return False


def _ensure_secure_secrets_dir(secrets_dir: Path) -> None:
    """Ensure ``secrets_dir`` exists and has strict owner-only permissions before creating files."""
    created = not secrets_dir.exists()
    secrets_dir.mkdir(parents=True, exist_ok=True)
    if created or not _inspect_keyfile_permissions(secrets_dir).get("ownerOnly"):
        if not _apply_owner_only_permissions(secrets_dir, is_directory=True):
            raise SecretVaultError(
                f"Failed to enforce owner-only permissions on secrets directory '{secrets_dir}'"
            )


def _open_private_exclusive(path: Path) -> int:
    """Open a new file exclusively with mode 0o600 (no world-readable TOCTOU window on POSIX)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    return os.open(str(path), flags, 0o600)


def _atomic_write_bytes(target: Path, data: bytes, *, restrict_perms: bool = False) -> None:
    _ensure_secure_secrets_dir(target.parent)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd: Optional[int] = None
    try:
        fd = _open_private_exclusive(tmp)
        with os.fdopen(fd, "wb") as fh:
            fd = None
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if restrict_perms:
            if not _apply_owner_only_permissions(tmp, is_directory=False):
                raise SecretVaultError(
                    f"Failed to enforce owner-only permissions on temporary file for '{target.name}'"
                )
        os.replace(tmp, target)
        if restrict_perms:
            if not _apply_owner_only_permissions(target, is_directory=False):
                raise SecretVaultError(
                    f"Failed to enforce owner-only permissions on '{target.name}'"
                )
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _inspect_keyfile_permissions(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"exists": False, "ownerOnly": False, "mode": "missing"}

    if os.name == "nt":
        try:
            res = subprocess.run(
                ["icacls", str(path)],
                capture_output=True,
                text=True,
                shell=False,
                timeout=5.0,
                creationflags=windowless_creationflags(),
            )
            if res.returncode == 0:
                lines = [
                    ln.strip()
                    for ln in res.stdout.splitlines()
                    if ln.strip()
                    and not ln.lower().startswith("successfully processed")
                ]
                acl_entries: List[str] = []
                for idx, line in enumerate(lines):
                    if idx == 0 and line.lower().startswith(str(path).lower()):
                        remainder = line[len(str(path)) :].strip()
                        if remainder:
                            acl_entries.append(remainder)
                    else:
                        acl_entries.append(line)
                inherited = any("(I)" in entry for entry in acl_entries)
                owner_only = (not inherited) and len(acl_entries) == 1
                return {
                    "exists": True,
                    "ownerOnly": owner_only,
                    "mode": "acl-owner-only" if owner_only else "acl-broad",
                }
        except (OSError, subprocess.SubprocessError):
            pass
        return {"exists": True, "ownerOnly": False, "mode": "acl-unknown"}

    try:
        st_mode = stat.S_IMODE(os.stat(path).st_mode)
        owner_only = (st_mode & 0o077) == 0
        return {
            "exists": True,
            "ownerOnly": owner_only,
            "mode": oct(st_mode),
        }
    except OSError:
        return {"exists": True, "ownerOnly": False, "mode": "unknown"}


class SproutSecretStore:
    """Install-pinned cross-platform encrypted secret vault."""

    def __init__(
        self,
        paths: Optional[SproutPaths] = None,
        install_root: Optional[Path | str] = None,
    ) -> None:
        self.paths = paths or SproutPaths()
        self.install_root = (
            Path(install_root).resolve()
            if install_root is not None
            else self.paths.user_root.resolve()
        )
        self.secrets_dir = self.paths.secrets_dir
        self.vault_path = self.paths.secrets_vault_file
        self.key_path = self.paths.secrets_key_file
        self.lock_path = self.secrets_dir / ".vault.lock"
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def _file_lock(self, *, create_dir: bool = True, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Acquire both an in-process RLock and a cross-process file lock on ``.vault.lock``."""
        with self._lock:
            if not create_dir and not self.secrets_dir.exists():
                yield
                return
            _ensure_secure_secrets_dir(self.secrets_dir)
            fd = os.open(
                str(self.lock_path),
                os.O_CREAT | os.O_RDWR | (os.O_BINARY if hasattr(os, "O_BINARY") else 0),
                0o600,
            )
            acquired = False
            try:
                if os.name == "nt":
                    import msvcrt

                    deadline = time.monotonic() + timeout
                    while True:
                        try:
                            if os.fstat(fd).st_size == 0:
                                os.lseek(fd, 0, os.SEEK_SET)
                                os.write(fd, b"\x00")
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            acquired = True
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise SecretVaultError(
                                    f"Timed out waiting for secret vault lock '{self.lock_path.name}'"
                                ) from None
                            time.sleep(_LOCK_POLL_INTERVAL_SECONDS)
                else:
                    import fcntl

                    deadline = time.monotonic() + timeout
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            acquired = True
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                raise SecretVaultError(
                                    f"Timed out waiting for secret vault lock '{self.lock_path.name}'"
                                ) from None
                            time.sleep(_LOCK_POLL_INTERVAL_SECONDS)

                yield
            finally:
                if acquired:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _canonical_install_root(self) -> str:
        resolved = str(self.install_root.resolve())
        if platform.system().lower() == "windows":
            return resolved.replace("\\", "/").lower()
        return resolved

    def _canonical_root_bytes(self) -> bytes:
        return self._canonical_install_root().encode("utf-8")

    def _derive_active_key(self, root_key: bytes, salt: bytes) -> bytes:
        _, hashes, _, HKDF = _load_crypto()
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            info=_HKDF_INFO_PREFIX + self._canonical_root_bytes(),
        )
        return hkdf.derive(root_key)

    def _read_or_create_root_key(self, *, create: bool) -> Optional[bytes]:
        if not self.key_path.exists():
            if not create:
                return None
            _ensure_secure_secrets_dir(self.secrets_dir)
            new_key = os.urandom(_ROOT_KEY_BYTES)
            fd: Optional[int] = None
            try:
                fd = _open_private_exclusive(self.key_path)
                with os.fdopen(fd, "wb") as fh:
                    fd = None
                    fh.write(new_key)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
            except FileExistsError:
                # Another process won the first-init race; read the existing key instead.
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            else:
                if not _apply_owner_only_permissions(self.key_path, is_directory=False):
                    raise SecretVaultError(
                        f"Failed to enforce owner-only permissions on '{self.key_path.name}'"
                    )
                return new_key

        raw = self.key_path.read_bytes()
        if len(raw) != _ROOT_KEY_BYTES:
            raise SecretVaultError(
                f"Vault keyfile has unexpected length ({len(raw)} bytes; expected {_ROOT_KEY_BYTES})"
            )
        return raw

    def _empty_vault(self) -> Dict[str, Any]:
        return {
            "version": _VAULT_VERSION,
            "alg": _VAULT_ALG,
            "salt": base64.b64encode(os.urandom(_SALT_BYTES)).decode("ascii"),
            "secrets": {},
        }

    def _load_vault(self, *, create: bool) -> Optional[Dict[str, Any]]:
        if not self.vault_path.exists():
            return self._empty_vault() if create else None
        try:
            data = json.loads(self.vault_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SecretVaultError(
                f"Failed to read secret vault envelope: {type(exc).__name__}"
            ) from None
        if not isinstance(data, dict) or data.get("version") != _VAULT_VERSION:
            raise SecretVaultError("Unsupported or corrupted secret vault envelope")
        if data.get("alg") != _VAULT_ALG:
            raise SecretVaultError(f"Unsupported vault algorithm: {data.get('alg')!r}")
        if not isinstance(data.get("secrets"), dict):
            raise SecretVaultError("Corrupted secret vault 'secrets' section")
        if not isinstance(data.get("salt"), str):
            raise SecretVaultError("Missing or invalid secret vault salt")
        return data

    def _save_vault(self, vault: Dict[str, Any]) -> None:
        encoded = json.dumps(vault, indent=2, sort_keys=True).encode("utf-8")
        _atomic_write_bytes(self.vault_path, encoded, restrict_perms=True)

    def _decode_salt(self, vault: Dict[str, Any]) -> bytes:
        try:
            salt = base64.b64decode(vault["salt"].encode("ascii"), validate=True)
        except Exception as exc:
            raise SecretVaultError(
                f"Invalid base64 salt in vault: {type(exc).__name__}"
            ) from None
        if not salt:
            raise SecretVaultError("Vault salt must not be empty")
        return salt

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        """Decrypt and return ``{"name", "value", "updatedAt", "version"}`` or ``None``."""
        secret_name = _validate_secret_name(name)
        with self._file_lock(create_dir=False):
            vault = self._load_vault(create=False)
            if vault is None:
                return None
            entry = vault["secrets"].get(secret_name)
            if not isinstance(entry, dict):
                return None

            root_key = self._read_or_create_root_key(create=False)
            if root_key is None:
                raise SecretVaultError("Vault exists but .vault.key is missing")

            salt = self._decode_salt(vault)
            key = self._derive_active_key(root_key, salt)
            try:
                nonce = base64.b64decode(str(entry["nonce"]).encode("ascii"), validate=True)
                ct = base64.b64decode(str(entry["ct"]).encode("ascii"), validate=True)
            except Exception as exc:
                raise SecretVaultError(
                    f"Corrupted ciphertext envelope for secret '{secret_name}': {type(exc).__name__}"
                ) from None

            InvalidTag, _, AESGCM, _ = _load_crypto()
            try:
                plaintext = AESGCM(key).decrypt(nonce, ct, secret_name.encode("utf-8"))
            except InvalidTag:
                raise SecretVaultError(
                    f"Failed to decrypt secret '{secret_name}' "
                    "(install-root mismatch, tampered ciphertext/AAD, or wrong key)"
                ) from None

            return {
                "name": secret_name,
                "value": plaintext.decode("utf-8"),
                "updatedAt": str(entry.get("updatedAt") or ""),
                "version": int(entry.get("version") or 1),
            }

    def set(self, name: str, value: str) -> Dict[str, Any]:
        """Encrypt and store a secret. Returns metadata only (never echoes plaintext)."""
        secret_name = _validate_secret_name(name)
        if not isinstance(value, str):
            raise ValueError("Secret value must be a string")

        with self._file_lock(create_dir=True):
            root_key = self._read_or_create_root_key(create=True)
            assert root_key is not None
            vault = self._load_vault(create=True)
            assert vault is not None
            salt = self._decode_salt(vault)
            key = self._derive_active_key(root_key, salt)

            existing = vault["secrets"].get(secret_name)
            new_version = (
                int(existing.get("version") or 0) + 1
                if isinstance(existing, dict)
                else 1
            )
            updated_at = _utc_now_iso()
            nonce = os.urandom(_NONCE_BYTES)
            _, _, AESGCM, _ = _load_crypto()
            ct = AESGCM(key).encrypt(
                nonce,
                value.encode("utf-8"),
                secret_name.encode("utf-8"),
            )

            vault["secrets"][secret_name] = {
                "nonce": base64.b64encode(nonce).decode("ascii"),
                "ct": base64.b64encode(ct).decode("ascii"),
                "updatedAt": updated_at,
                "version": new_version,
            }
            self._save_vault(vault)

            return {
                "name": secret_name,
                "updatedAt": updated_at,
                "version": new_version,
            }

    def delete(self, name: str) -> bool:
        """Delete a secret by logical name. Returns ``True`` if removed."""
        secret_name = _validate_secret_name(name)
        with self._file_lock(create_dir=False):
            vault = self._load_vault(create=False)
            if vault is None:
                return False
            if secret_name not in vault["secrets"]:
                return False
            del vault["secrets"][secret_name]
            self._save_vault(vault)
            return True

    def list_metadata(self) -> List[Dict[str, Any]]:
        """List metadata ONLY for all secrets (never returns plaintext values)."""
        with self._file_lock(create_dir=False):
            vault = self._load_vault(create=False)
            if vault is None:
                return []
            items: List[Dict[str, Any]] = []
            for secret_name, entry in sorted(vault["secrets"].items()):
                if not isinstance(entry, dict):
                    continue
                items.append(
                    {
                        "name": secret_name,
                        "updatedAt": str(entry.get("updatedAt") or ""),
                        "version": int(entry.get("version") or 1),
                    }
                )
            return items

    def status(self) -> Dict[str, Any]:
        """Return vault status summary (never includes secret names or values)."""
        with self._lock:
            vault_exists = self.vault_path.exists()
            secret_count = 0
            version = _VAULT_VERSION
            alg = _VAULT_ALG
            if vault_exists:
                try:
                    vault = self._load_vault(create=False)
                    if vault is not None:
                        secret_count = len(vault["secrets"])
                        version = int(vault.get("version") or _VAULT_VERSION)
                        alg = str(vault.get("alg") or _VAULT_ALG)
                except SecretVaultError:
                    secret_count = -1

            return {
                "vaultPath": str(self.vault_path),
                "keyPath": str(self.key_path),
                "algorithm": alg,
                "version": version,
                "secretCount": secret_count,
                "installRoot": str(self.install_root),
                "initialized": vault_exists and self.key_path.exists(),
                "keyPermissions": _inspect_keyfile_permissions(self.key_path),
            }
