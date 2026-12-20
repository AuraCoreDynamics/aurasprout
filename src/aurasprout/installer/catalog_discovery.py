"""Manifest-only catalog discovery for contract resolution.

Catalogs already publish, for every release, a ``manifestUri`` (relative to the catalog
base) and a ``manifestSha256`` for the application's ``app.manifest.json``. This module
fetches *only those small manifests* - never the ``.apkg`` bundle - so the contract graph
can include apps that are available in a catalog but not installed.

Because a manifest feeds dependency resolution (and therefore what ends up on
``PYTHONPATH`` once an app is installed), discovery is deliberately strict:

* a manifest is accepted only if its bytes match the catalog's ``manifestSha256``
  (``require_sha256=True`` by default; entries without one are reported, not trusted);
* the manifest's ``appId`` must equal the catalog entry it was published under;
* ``manifestUri`` can never leave the catalog base (no ``..`` traversal, no foreign host,
  no scheme switching) and responses are size-capped, without following redirects;
* verified bytes are cached content-addressed (``<sha256>.json``) and re-hashed on every
  read, so a pinned manifest is immutable and discovery works offline.

Every failure is reported per app in :class:`DiscoveredManifest.error`; one bad entry
never aborts discovery of the others.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urljoin, urlparse

from packaging.version import InvalidVersion, Version

from aurasprout.catalog.models import CatalogAppEntry, CatalogManifest
from aurasprout.contracts.paths import validate_within_root
from aurasprout.installer.registry import InstalledAppsRegistry

DEFAULT_MAX_MANIFEST_BYTES = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_LOG = logging.getLogger(__name__)

Fetcher = Callable[[str, int], bytes]


class InstallState(str, Enum):
    """Install status of a catalog app relative to the local registry."""

    INSTALLED = "installed"
    UPDATE_AVAILABLE = "update-available"
    INSTALLED_NEWER = "installed-newer"
    AVAILABLE = "available"


@dataclass
class DiscoveredManifest:
    app_id: str
    version: str
    channel: str
    manifest_uri: str
    expected_sha256: str = ""
    payload: Optional[Dict[str, Any]] = None
    verified: bool = False
    from_cache: bool = False
    error: Optional[str] = None
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.payload is not None and self.error is None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "appId": self.app_id,
            "version": self.version,
            "channel": self.channel,
            "manifestUri": self.manifest_uri,
            "sha256": self.expected_sha256,
            "ok": self.ok,
            "verified": self.verified,
            "fromCache": self.from_cache,
            "error": self.error,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class CatalogAppStatus:
    app_id: str
    catalog_version: str
    installed_version: Optional[str]
    state: InstallState


class ManifestFetchError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# Location resolution (never escapes the catalog base)
# --------------------------------------------------------------------------- #
def _is_http(value: str) -> bool:
    return urlparse(value).scheme in ("http", "https")


def _origin(url: str) -> tuple:
    p = urlparse(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    return (p.scheme, (p.hostname or "").lower(), port)


def resolve_manifest_location(base: str, manifest_uri: str) -> str:
    """Resolve ``manifest_uri`` against ``base`` and prove it stays inside the base."""
    uri = (manifest_uri or "").strip()
    if not uri:
        raise ManifestFetchError("catalog entry has no manifestUri")
    scheme = urlparse(uri).scheme
    base_is_http = _is_http(base)

    if scheme and scheme not in ("http", "https") and not re.match(r"^[A-Za-z]:[\\/]", uri):
        raise ManifestFetchError(f"unsupported manifestUri scheme '{scheme}'")

    if base_is_http:
        root = base if base.endswith("/") else base + "/"
        target = uri if _is_http(uri) else urljoin(root, uri)
        if _origin(target) != _origin(root):
            raise ManifestFetchError(f"manifestUri {uri!r} is not on the catalog origin")
        root_path = urlparse(root).path
        norm = urlparse(urljoin(target, urlparse(target).path)).path
        if ".." in urlparse(target).path.split("/") or not norm.startswith(root_path):
            raise ManifestFetchError(f"manifestUri {uri!r} escapes the catalog base")
        return target

    if _is_http(uri):
        raise ManifestFetchError("remote manifestUri is not allowed for a local catalog")
    if re.match(r"^[A-Za-z]:[\\/]", uri):
        raise ManifestFetchError(f"manifestUri {uri!r} uses an absolute drive path")
    try:
        return str(validate_within_root(Path(base), uri))
    except Exception as exc:  # validate_within_root raises on traversal/absolute paths
        raise ManifestFetchError(f"manifestUri {uri!r} escapes the catalog base: {exc}") from exc


def default_fetch(location: str, max_bytes: int) -> bytes:
    """Fetch bytes from a local path or http(s) URL with a hard size cap."""
    if _is_http(location):
        import httpx

        chunks: List[bytes] = []
        total = 0
        with httpx.Client(timeout=15.0, follow_redirects=False) as client:
            with client.stream("GET", location) as resp:
                resp.raise_for_status()
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ManifestFetchError(f"manifest exceeds {max_bytes} bytes")
                    chunks.append(chunk)
        return b"".join(chunks)
    path = Path(location)
    if path.stat().st_size > max_bytes:
        raise ManifestFetchError(f"manifest exceeds {max_bytes} bytes")
    return path.read_bytes()


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def _cache_file(cache_dir: Path, sha256: str) -> Path:
    return Path(cache_dir) / "manifests" / f"{sha256}.json"


def _read_cache(cache_dir: Path, sha256: str) -> Optional[bytes]:
    path = _cache_file(cache_dir, sha256)
    if not path.is_file():
        return None
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:  # corrupt or tampered: ignore it
        return None
    return data


def _write_cache(cache_dir: Path, sha256: str, data: bytes) -> None:
    path = _cache_file(cache_dir, sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _discover_one(
    app: CatalogAppEntry,
    channel: Optional[str],
    base: str,
    cache_dir: Path,
    fetch: Fetcher,
    offline: bool,
    require_sha256: bool,
    max_bytes: int,
) -> DiscoveredManifest:
    entry = app.get_version(None, channel=channel)
    if entry is None:
        return DiscoveredManifest(
            app.app_id, "", channel or "", "", error=f"no version for channel '{channel}'"
        )
    uri = entry.manifest_uri or app.manifest_uri or ""
    result = DiscoveredManifest(
        app_id=app.app_id,
        version=entry.version,
        channel=entry.channel,
        manifest_uri=uri,
        expected_sha256=(entry.manifest_sha256 or "").strip().lower(),
    )
    sha = result.expected_sha256
    if sha and not _SHA256_RE.match(sha):
        result.error = f"invalid manifestSha256 {entry.manifest_sha256!r}"
        return result
    if not sha and require_sha256:
        result.error = "catalog entry has no manifestSha256; refusing an unverifiable manifest"
        return result

    raw: Optional[bytes] = _read_cache(cache_dir, sha) if sha else None
    if raw is not None:
        result.from_cache = True
    elif offline:
        result.error = "manifest not in cache (offline mode)"
        return result
    else:
        try:
            raw = fetch(resolve_manifest_location(base, uri), max_bytes)
        except Exception as exc:  # network, filesystem, traversal, size cap
            _LOG.debug("manifest discovery failed for %s: %s", app.app_id, exc)
            result.error = f"{type(exc).__name__}: {exc}"
            return result
        if len(raw) > max_bytes:
            result.error = f"manifest exceeds {max_bytes} bytes"
            return result
        actual = hashlib.sha256(raw).hexdigest()
        if sha and actual != sha:
            result.error = f"manifest sha256 mismatch (expected {sha}, got {actual})"
            return result
        sha = sha or actual

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        result.error = f"manifest is not valid JSON: {exc}"
        return result
    if not isinstance(payload, dict):
        result.error = "manifest JSON must be an object"
        return result
    if str(payload.get("appId") or "") != app.app_id:
        result.error = (
            f"manifest appId {payload.get('appId')!r} does not match catalog entry '{app.app_id}'"
        )
        return result

    if result.expected_sha256:
        result.verified = True
        if not result.from_cache:
            _write_cache(cache_dir, sha, raw)
    else:
        result.warnings.append("manifest accepted without a pinned sha256 (require_sha256=False)")
    if str(payload.get("version") or "") not in ("", entry.version):
        result.warnings.append(
            f"manifest version {payload.get('version')} differs from catalog version {entry.version}"
        )
    result.payload = payload
    return result


def discover_catalog_manifests(
    catalog: CatalogManifest,
    *,
    cache_dir: Path,
    base: Optional[str] = None,
    channel: Optional[str] = "stable",
    app_ids: Optional[Iterable[str]] = None,
    fetch: Optional[Fetcher] = None,
    offline: bool = False,
    require_sha256: bool = True,
    max_bytes: int = DEFAULT_MAX_MANIFEST_BYTES,
) -> List[DiscoveredManifest]:
    """Discover one app manifest per catalog app, in ``app_id`` order.

    ``base`` defaults to ``catalog.base_url``. ``fetch`` is injectable for testing and for
    callers that need custom transport (auth headers, proxies).
    """
    root = base or catalog.base_url
    if not root:
        raise ValueError("catalog has no base_url; pass base explicitly")
    wanted = set(app_ids) if app_ids is not None else None
    results: List[DiscoveredManifest] = []
    for app_id in sorted(catalog.apps):
        if wanted is not None and app_id not in wanted:
            continue
        results.append(
            _discover_one(
                catalog.apps[app_id],
                channel,
                root,
                Path(cache_dir),
                fetch or default_fetch,
                offline,
                require_sha256,
                max_bytes,
            )
        )
    return results


def manifests_for_resolver(discovered: Iterable[DiscoveredManifest]) -> List[Dict[str, Any]]:
    """Payloads of successfully discovered manifests, ready for ``catalog_manifests=``."""
    return [d.payload for d in discovered if d.ok and d.payload is not None]


def _safe_version(text: str) -> Optional[Version]:
    try:
        return Version(text)
    except InvalidVersion:
        return None


def catalog_install_status(
    registry: InstalledAppsRegistry, discovered: Iterable[DiscoveredManifest]
) -> List[CatalogAppStatus]:
    """Compare discovered catalog versions with local installs (the graph's install status)."""
    installed = {rec.app_id: rec.version for rec in registry.list_all()}
    out: List[CatalogAppStatus] = []
    for d in discovered:
        if not d.ok:
            continue
        local = installed.get(d.app_id)
        if local is None:
            state = InstallState.AVAILABLE
        else:
            lv, cv = _safe_version(local), _safe_version(d.version)
            if lv is None or cv is None or lv == cv:
                state = InstallState.INSTALLED
            elif cv > lv:
                state = InstallState.UPDATE_AVAILABLE
            else:
                state = InstallState.INSTALLED_NEWER
        out.append(CatalogAppStatus(d.app_id, d.version, local, state))
    return out
