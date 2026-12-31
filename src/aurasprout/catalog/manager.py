"""Unified Application Catalog Manager merging local/static HTML catalogs, channels,
delta upgrades, and HTTP/shared-FS distribution for AuraSprout.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import shutil
import tempfile
import urllib.parse
import uuid
import zipfile
import tarfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from importlib.metadata import PackageNotFoundError, version as _pkg_version

try:
    __version__ = _pkg_version("aurasprout")
except PackageNotFoundError:
    __version__ = "0.4.4"

from aurasprout.catalog.crypto import compute_sha256, verify_sha256
from aurasprout.catalog.git_catalog import (
    git_checkout_dir_for,
    git_repo_status,
    is_git_source,
    ls_remote_refs,
    parse_git_source,
    pull_git_repo,
    push_git_repo,
    read_git_head_info,
    sync_git_checkout,
)
from aurasprout.catalog.html_generator import generate_catalog_html
from aurasprout.catalog.models import (
    RELEASE_CHANNELS,
    AppManifest,
    AppVersionEntry,
    CatalogAppEntry,
    CatalogManifest,
    DistributionArtifact,
    MvenvProfileSpec,
    SnapshotProvenance,
    now_utc_iso,
)
from aurasprout.catalog.packager import SproutPackager
from aurasprout.contracts.paths import (
    SproutPaths,
    sanitize_branch_segment,
    validate_identifier,
    validate_release_id,
    validate_within_root,
)

_LOG = logging.getLogger(__name__)


def get_or_create_anonymous_client_id(paths: Optional[SproutPaths] = None) -> str:
    """Return a persistent, privacy-preserving anonymous client ID (no hostname/MAC/username)."""
    resolved = paths or SproutPaths()
    id_file = resolved.user_root / "client_id"
    try:
        if id_file.is_file():
            existing = id_file.read_text(encoding="utf-8").strip()
            if existing:
                return existing
    except OSError:
        pass
    client_id = hashlib.sha256(uuid.uuid4().bytes).hexdigest()[:32]
    try:
        id_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = id_file.with_name(f"{id_file.name}.tmp")
        tmp.write_text(client_id, encoding="utf-8")
        os.replace(tmp, id_file)
    except OSError:
        pass
    return client_id


def build_catalog_client_headers(paths: Optional[SproutPaths] = None) -> Dict[str, str]:
    """Build minimal non-invasive HTTP headers for catalog compatibility & unique-check tracking."""
    sys_name = platform.system() or "Unknown"
    sys_rel = platform.release() or ""
    machine = platform.machine() or "unknown"
    os_str = f"{sys_name} {sys_rel} ({machine})".strip()
    py_ver = platform.python_version()
    client_id = get_or_create_anonymous_client_id(paths)
    return {
        "User-Agent": f"AuraSprout/{__version__} ({sys_name} {sys_rel}; {machine}; Python/{py_ver})",
        "X-AuraSprout-Client-Id": client_id,
        "X-AuraSprout-OS": os_str,
        "X-AuraSprout-Python": py_ver,
        "X-AuraSprout-Version": __version__,
    }


class ReleaseIdCollisionError(ValueError):
    """Raised when deterministic releaseId disambiguation collides with a different snapshot."""

    def __init__(
        self,
        app_id: str,
        candidate_id: str,
        existing_fingerprint: str,
        new_fingerprint: str,
    ) -> None:
        self.app_id = app_id
        self.candidate_id = candidate_id
        self.existing_fingerprint = existing_fingerprint
        self.new_fingerprint = new_fingerprint
        super().__init__(
            f"Release ID collision for {app_id!r}: {candidate_id!r} already exists with a "
            f"different snapshot fingerprint ({existing_fingerprint or 'none'} != {new_fingerprint or 'none'}). "
            "Supply an explicit unique --release-id."
        )


def _extract_manifest_from_archive(archive_path: Path) -> AppManifest:
    target = Path(archive_path).resolve()
    if zipfile.is_zipfile(target):
        with zipfile.ZipFile(target, "r") as zf:
            if "app.manifest.json" in zf.namelist():
                data = json.loads(zf.read("app.manifest.json").decode("utf-8"))
                return AppManifest.from_dict(data)
    elif tarfile.is_tarfile(target):
        with tarfile.open(target, "r:*") as tf:
            try:
                member = tf.getmember("app.manifest.json")
                fobj = tf.extractfile(member)
                if fobj is not None:
                    data = json.loads(fobj.read().decode("utf-8"))
                    return AppManifest.from_dict(data)
            except KeyError:
                pass
    raise ValueError(f"Package archive {target} missing app.manifest.json")


class SproutCatalogManager:
    """Manages local, static-web, shared-filesystem, and HTTP/REST application catalogs."""

    def __init__(
        self,
        catalog_dir: Optional[Path] = None,
        base_url: Optional[str] = None,
        paths: Optional[SproutPaths] = None,
        timeout: float = 30.0,
    ) -> None:
        resolved_paths = paths or SproutPaths()
        self.paths = resolved_paths
        self.catalog_dir = (
            Path(catalog_dir).resolve() if catalog_dir is not None else resolved_paths.catalog_dir
        )
        self.catalog_dir.mkdir(parents=True, exist_ok=True)
        self.apps_dir = self.catalog_dir / "apps"
        self.channels_dir = self.catalog_dir / "channels"
        self.catalog_file = self.catalog_dir / "catalog.json"
        self.apps_dir.mkdir(parents=True, exist_ok=True)
        self.channels_dir.mkdir(parents=True, exist_ok=True)
        self.base_url = base_url
        self.timeout = float(timeout)
        self.manifest = self._load_or_create()

    def _load_or_create(self) -> CatalogManifest:
        if self.catalog_file.exists():
            try:
                loaded = CatalogManifest.from_file(self.catalog_file)
                if self.base_url and not loaded.base_url:
                    loaded.base_url = self.base_url
                return loaded
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                _LOG.warning(
                    "Initializing fresh catalog after unreadable %s: %s", self.catalog_file, exc
                )
        return CatalogManifest(base_url=self.base_url)

    def reload(self) -> CatalogManifest:
        """Reload `catalog.json` from disk so out-of-band/git updates are reflected."""
        self.manifest = self._load_or_create()
        return self.manifest

    def save(self, build_html: bool = True) -> None:
        self.manifest.to_file(self.catalog_file)
        if build_html:
            self.build_static_site()

    def resolve_git_source(
        self,
        source: str,
        *,
        branch: Optional[str] = None,
        refresh: bool = True,
    ) -> Path:
        """Sync a Git catalog source into `catalog_cache` and return its local checkout directory."""
        res = sync_git_checkout(
            source,
            self.paths.catalog_cache_dir,
            branch=branch,
            refresh=refresh,
            timeout=max(self.timeout, 60.0),
        )
        return res.repo_dir

    def pull_git(
        self,
        source: Optional[str] = None,
        *,
        branch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pull/clone a Git catalog directly into `self.catalog_dir` and reload the manifest."""
        res = pull_git_repo(
            self.catalog_dir,
            remote_url=source,
            branch=branch,
            timeout=max(self.timeout, 60.0),
        )
        self.apps_dir.mkdir(parents=True, exist_ok=True)
        self.channels_dir.mkdir(parents=True, exist_ok=True)
        self.reload()
        return {
            **res.to_dict(),
            "appCount": len(self.manifest.apps),
            "apps": sorted(self.manifest.apps.keys()),
        }

    def push_git(
        self,
        remote_url: Optional[str] = None,
        *,
        branch: Optional[str] = None,
        commit_message: Optional[str] = None,
        build_html: bool = True,
    ) -> Dict[str, Any]:
        """Save `catalog.json` (+ HTML site), commit changes, and push `self.catalog_dir` to Git."""
        self.save(build_html=build_html)
        res = push_git_repo(
            self.catalog_dir,
            remote_url=remote_url,
            branch=branch,
            commit_message=commit_message,
            timeout=max(self.timeout, 60.0),
        )
        return {
            **res.to_dict(),
            "appCount": len(self.manifest.apps),
            "apps": sorted(self.manifest.apps.keys()),
        }

    def open_writable_catalog(
        self,
        source: str,
        *,
        branch: Optional[str] = None,
        pull_if_clean: bool = True,
    ) -> "SproutCatalogManager":
        """Return a writable SproutCatalogManager backed by a local dir or writable Git worktree."""
        raw = (source or "").strip()
        if not raw:
            return self
        if is_git_source(raw):
            work_root = self.paths.catalog_cache_dir / "work"
            work_dir = git_checkout_dir_for(raw, work_root, branch=branch)
            remote_url, parsed_branch = parse_git_source(raw, branch=branch)
            if not (work_dir / ".git").is_dir():
                pull_git_repo(
                    work_dir,
                    remote_url=remote_url,
                    branch=parsed_branch,
                    timeout=max(self.timeout, 60.0),
                )
            elif pull_if_clean:
                st = git_repo_status(work_dir)
                if not st["dirty"] and st["ahead"] == 0:
                    try:
                        pull_git_repo(
                            work_dir,
                            remote_url=remote_url,
                            branch=parsed_branch,
                            timeout=max(self.timeout, 60.0),
                        )
                    except RuntimeError as exc:
                        _LOG.debug("Skipping pull on writable catalog %s: %s", work_dir, exc)
            return SproutCatalogManager(
                catalog_dir=work_dir,
                base_url="",
                paths=self.paths,
                timeout=self.timeout,
            )

        if raw.startswith(("http://", "https://")):
            raise ValueError(
                "Remote HTTP catalogs are read-only; select a local or Git catalog to edit."
            )

        local_dir = Path(raw).resolve()
        if local_dir == self.catalog_dir:
            self.reload()
            return self
        return SproutCatalogManager(
            catalog_dir=local_dir,
            base_url="",
            paths=self.paths,
            timeout=self.timeout,
        )

    def build_static_site(
        self,
        output_dir: Optional[Path] = None,
        title: Optional[str] = None,
    ) -> Path:
        out_dir = Path(output_dir).resolve() if output_dir else self.catalog_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        if title:
            self.manifest.catalog_name = title
        html_content = generate_catalog_html(self.manifest, catalog_url=self.base_url)
        index_file = out_dir / "index.html"
        index_file.write_text(html_content, encoding="utf-8")
        return index_file

    @staticmethod
    def _resolve_release_id(
        app_id: str,
        app_entry: Optional[CatalogAppEntry],
        version: str,
        fingerprint: str,
        *,
        explicit_release_id: Optional[str] = None,
        branch: Optional[str] = None,
        short_sha: Optional[str] = None,
        is_git: bool = False,
        prompt_fn: Optional[Callable[[str, str, str, str], Optional[str]]] = None,
    ) -> str:
        existing_versions = app_entry.versions if app_entry is not None else {}

        if explicit_release_id:
            candidate = validate_release_id(explicit_release_id, "releaseId")
        elif version not in existing_versions:
            candidate = validate_release_id(version, "version")
        else:
            existing = existing_versions[version]
            existing_fp = existing.computed_fingerprint
            if existing_fp and fingerprint and existing_fp.lower() == fingerprint.lower():
                return version
            if is_git or branch:
                branch_tok = sanitize_branch_segment(branch or existing.git_branch or "git")
                sha_tok = (short_sha or fingerprint.split(":", 1)[-1] or "snap")[:7]
                candidate = validate_release_id(f"{version}+{branch_tok}-{sha_tok}", "releaseId")
            else:
                sha_tok = (short_sha or fingerprint.split(":", 1)[-1] or "pkg")[:8]
                candidate = validate_release_id(f"{version}+{sha_tok}", "releaseId")

        while candidate in existing_versions:
            existing_entry = existing_versions[candidate]
            existing_fp = existing_entry.computed_fingerprint
            if existing_fp and fingerprint and existing_fp.lower() == fingerprint.lower():
                return candidate
            if prompt_fn is None:
                raise ReleaseIdCollisionError(app_id, candidate, existing_fp, fingerprint)
            user_val = prompt_fn(app_id, candidate, existing_fp, fingerprint)
            if not user_val or not str(user_val).strip():
                raise ReleaseIdCollisionError(app_id, candidate, existing_fp, fingerprint)
            candidate = validate_release_id(str(user_val).strip(), "releaseId")

        return candidate

    def publish_git_app(
        self,
        git_url: str,
        *,
        branch: Optional[str] = None,
        subdir: Optional[str] = None,
        channel: str = "stable",
        changelog: str = "",
        tags: Optional[List[str]] = None,
        is_latest: bool = True,
        release_id: Optional[str] = None,
        track: Optional[str] = None,
        prompt_fn: Optional[Callable[[str, str, str, str], Optional[str]]] = None,
    ) -> AppVersionEntry:
        """Inspect a Git-hosted app repository and publish an immutable source snapshot entry."""
        if channel not in RELEASE_CHANNELS:
            raise ValueError(f"Unsupported channel {channel!r}; expected one of {RELEASE_CHANNELS}")

        remote_url, parsed_branch = parse_git_source(git_url, branch=branch)
        inspect_root = self.paths.catalog_cache_dir / "_apps_inspect"
        sync_res = sync_git_checkout(
            remote_url,
            inspect_root,
            branch=parsed_branch,
            refresh=True,
            timeout=max(self.timeout, 60.0),
        )
        clean_subdir = (subdir or "").strip().strip("/\\") or None
        app_root = (
            validate_within_root(sync_res.repo_dir, clean_subdir)
            if clean_subdir
            else sync_res.repo_dir
        )
        manifest = AppManifest.from_file(app_root)
        app_id = validate_identifier(manifest.app_id, "appId")
        ver = validate_release_id(manifest.version, "version")

        resolved_ref = parsed_branch or sync_res.branch or None
        commit_sha = (sync_res.commit_sha or "").strip() or None
        fingerprint = f"git:{commit_sha.lower()}" if commit_sha else ""
        resolved_release_id = self._resolve_release_id(
            app_id,
            self.manifest.get_app(app_id),
            ver,
            fingerprint,
            explicit_release_id=release_id,
            branch=resolved_ref,
            short_sha=commit_sha,
            is_git=True,
            prompt_fn=prompt_fn,
        )

        dest_app_dir = validate_within_root(self.apps_dir, app_id)
        dest_app_dir.mkdir(parents=True, exist_ok=True)

        ch_dir = validate_within_root(self.channels_dir, channel)
        ch_dir.mkdir(parents=True, exist_ok=True)
        manifest.to_file(validate_within_root(ch_dir, f"{app_id}.manifest.json"))
        ver_manifest_path = validate_within_root(
            dest_app_dir, f"{app_id}-{resolved_release_id}.manifest.json"
        )
        manifest.to_file(ver_manifest_path)

        manifest_sha256 = compute_sha256(ver_manifest_path)
        combined_tags = list(dict.fromkeys([*(tags or []), *manifest.distribution.tags]))
        effective_track = track or (f"branch:{resolved_ref}" if resolved_ref else None)
        prov = SnapshotProvenance(
            source_type="git",
            git_url=remote_url,
            git_ref=resolved_ref,
            git_branch=resolved_ref,
            git_commit_sha=commit_sha,
            git_subdir=clean_subdir,
            materialized_at=now_utc_iso(),
        )

        version_entry = AppVersionEntry(
            version=ver,
            release_id=resolved_release_id,
            source_fingerprint=fingerprint or None,
            channel=channel,
            release_date=now_utc_iso(),
            source_type="git",
            git_url=remote_url,
            git_ref=resolved_ref,
            git_branch=resolved_ref,
            git_commit_sha=commit_sha,
            git_subdir=clean_subdir,
            provenance=prov,
            manifest_sha256=manifest_sha256,
            manifest_uri=f"channels/{channel}/{app_id}.manifest.json",
            entrypoint_command=manifest.distribution.entrypoint_command,
            default_port=manifest.distribution.default_port,
            subprojects=list(manifest.distribution.subprojects),
            artifacts=list(manifest.distribution.artifacts),
            changelog=changelog,
            custom={
                **(
                    {"providesContracts": list(manifest.provides_contracts)}
                    if manifest.provides_contracts
                    else {}
                ),
                **(
                    {"dependencies": list(manifest.dependencies)}
                    if manifest.dependencies
                    else {}
                ),
            },
        )
        self.manifest.register_app_version(
            app_id=app_id,
            display_name=manifest.name,
            version_entry=version_entry,
            description=manifest.description,
            tags=combined_tags,
            is_latest=is_latest,
            name=manifest.name,
            website_url=manifest.website_url,
            repository_url=manifest.repository_url or remote_url,
            track=effective_track,
        )
        self.save()
        return version_entry

    def publish_source_directory(
        self,
        app_dir: Path,
        channel: str = "stable",
        delta_from_version: Optional[str] = None,
        changelog: str = "",
        wheelhouse_dir: Optional[Path] = None,
        is_latest: bool = True,
        release_id: Optional[str] = None,
        track: Optional[str] = None,
        prompt_fn: Optional[Callable[[str, str, str, str], Optional[str]]] = None,
        provenance: Optional[SnapshotProvenance] = None,
    ) -> AppVersionEntry:
        packager = SproutPackager(app_dir)
        git_info = read_git_head_info(app_dir) if provenance is None else {}
        effective_prov = provenance
        if effective_prov is None and git_info.get("commitSha"):
            effective_prov = SnapshotProvenance(
                source_type="git",
                git_url=git_info.get("remoteUrl") or None,
                git_ref=git_info.get("branch") or None,
                git_branch=git_info.get("branch") or None,
                git_commit_sha=git_info.get("commitSha") or None,
                materialized_at=now_utc_iso(),
            )
        tmp_out = Path(tempfile.mkdtemp(prefix="aurasprout_pub_"))
        try:
            apkg_path, _, _ = packager.package(tmp_out, wheelhouse_dir=wheelhouse_dir)
            return self.publish_package(
                package_source=apkg_path,
                channel=channel,
                delta_from_version=delta_from_version,
                changelog=changelog,
                is_latest=is_latest,
                release_id=release_id,
                track=track,
                prompt_fn=prompt_fn,
                provenance=effective_prov,
            )
        finally:
            shutil.rmtree(tmp_out, ignore_errors=True)

    def publish_package(
        self,
        package_source: Union[Path, bytes],
        channel: str = "stable",
        filename: Optional[str] = None,
        delta_from_version: Optional[str] = None,
        changelog: str = "",
        tags: Optional[List[str]] = None,
        is_latest: bool = True,
        release_id: Optional[str] = None,
        track: Optional[str] = None,
        prompt_fn: Optional[Callable[[str, str, str, str], Optional[str]]] = None,
        provenance: Optional[SnapshotProvenance] = None,
    ) -> AppVersionEntry:
        if channel not in RELEASE_CHANNELS:
            raise ValueError(f"Unsupported channel {channel!r}; expected one of {RELEASE_CHANNELS}")

        temp_archive: Optional[Path] = None
        if isinstance(package_source, bytes):
            if not package_source:
                raise ValueError("Empty package bytes payload")
            safe_filename = Path(str(filename or "package.apkg")).name.strip()
            if (
                not safe_filename
                or safe_filename in {".", ".."}
                or "\x00" in safe_filename
                or "/" in safe_filename
                or "\\" in safe_filename
            ):
                safe_filename = "package.apkg"
            temp_archive = validate_within_root(
                Path(tempfile.mkdtemp(prefix="aurasprout_upload_")), safe_filename
            )
            temp_archive.write_bytes(package_source)
            src_path = temp_archive
        else:
            src_path = Path(package_source).resolve()
            if not src_path.exists():
                raise FileNotFoundError(f"Package not found: {src_path}")
            if src_path.is_dir():
                return self.publish_source_directory(
                    src_path,
                    channel=channel,
                    delta_from_version=delta_from_version,
                    changelog=changelog,
                    is_latest=is_latest,
                    release_id=release_id,
                    track=track,
                    prompt_fn=prompt_fn,
                    provenance=provenance,
                )

        try:
            manifest = _extract_manifest_from_archive(src_path)
            app_id = validate_identifier(manifest.app_id, "appId")
            ver = validate_release_id(manifest.version, "version")
            sha256 = compute_sha256(src_path)
            fingerprint = f"sha256:{sha256.lower()}"
            branch_hint = provenance.git_branch if provenance is not None else None
            resolved_release_id = self._resolve_release_id(
                app_id,
                self.manifest.get_app(app_id),
                ver,
                fingerprint,
                explicit_release_id=release_id,
                branch=branch_hint,
                short_sha=sha256,
                is_git=False,
                prompt_fn=prompt_fn,
            )

            dest_app_dir = validate_within_root(self.apps_dir, app_id)
            dest_app_dir.mkdir(parents=True, exist_ok=True)
            bundle_filename = f"{app_id}-{resolved_release_id}.apkg"
            dest_bundle = validate_within_root(dest_app_dir, bundle_filename)
            shutil.copy2(src_path, dest_bundle)

            size_bytes = dest_bundle.stat().st_size

            # Write channel manifest copy for CatalogChannelReconciler compatibility
            ch_dir = validate_within_root(self.channels_dir, channel)
            ch_dir.mkdir(parents=True, exist_ok=True)
            manifest.to_file(validate_within_root(ch_dir, f"{app_id}.manifest.json"))
            manifest.to_file(
                validate_within_root(dest_app_dir, f"{app_id}-{resolved_release_id}.manifest.json")
            )

            manifest_sha256 = compute_sha256(
                validate_within_root(dest_app_dir, f"{app_id}-{resolved_release_id}.manifest.json")
            )
            combined_tags = list(dict.fromkeys([*(tags or []), *manifest.distribution.tags]))
            effective_prov = provenance or SnapshotProvenance(
                source_type="apkg",
                materialized_at=now_utc_iso(),
            )
            effective_track = track or (f"branch:{branch_hint}" if branch_hint else None)

            rel_bundle_url = f"apps/{app_id}/{bundle_filename}"
            if self.base_url:
                rel_bundle_url = f"{self.base_url.rstrip('/')}/{rel_bundle_url}"

            version_entry = AppVersionEntry(
                version=ver,
                release_id=resolved_release_id,
                source_fingerprint=fingerprint,
                channel=channel,
                release_date=now_utc_iso(),
                git_branch=branch_hint,
                provenance=effective_prov,
                bundle_filename=bundle_filename,
                bundle_url=rel_bundle_url,
                bundle_sha256=sha256,
                bundle_size_bytes=size_bytes,
                manifest_sha256=manifest_sha256,
                manifest_uri=f"channels/{channel}/{app_id}.manifest.json",
                entrypoint_command=manifest.distribution.entrypoint_command,
                default_port=manifest.distribution.default_port,
                wheelhouse_path=manifest.distribution.wheelhouse_path,
                delta_from_version=delta_from_version,
                subprojects=list(manifest.distribution.subprojects),
                artifacts=list(manifest.distribution.artifacts),
                changelog=changelog,
                custom={
                    **(
                        {"providesContracts": list(manifest.provides_contracts)}
                        if manifest.provides_contracts
                        else {}
                    ),
                    **(
                        {"dependencies": list(manifest.dependencies)}
                        if manifest.dependencies
                        else {}
                    ),
                },
            )
            self.manifest.register_app_version(
                app_id=app_id,
                display_name=manifest.name,
                version_entry=version_entry,
                description=manifest.description,
                tags=combined_tags,
                is_latest=is_latest,
                name=manifest.name,
                website_url=manifest.website_url,
                repository_url=manifest.repository_url,
                track=effective_track,
            )
            self.save()
            return version_entry
        finally:
            if temp_archive is not None:
                shutil.rmtree(temp_archive.parent, ignore_errors=True)

    def list_apps(
        self,
        query: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> List[CatalogAppEntry]:
        q = (query or "").strip().lower()
        results: List[CatalogAppEntry] = []
        for app in sorted(self.manifest.apps.values(), key=lambda a: a.app_id):
            if channel and not any(v.channel == channel for v in app.versions.values()):
                continue
            if q:
                haystack = " ".join(
                    [app.app_id, app.name, app.display_name, app.description, *app.tags]
                ).lower()
                if q not in haystack:
                    continue
            results.append(app)
        return results

    def get_app(self, app_id: str) -> Optional[CatalogAppEntry]:
        return self.manifest.get_app(app_id)

    def get_bundle_path(
        self,
        app_id: str,
        version: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> Optional[Path]:
        safe_id = validate_identifier(app_id, "appId")
        app = self.get_app(safe_id)
        if not app:
            return None
        ver_entry = app.get_version(version, channel=channel)
        if not ver_entry:
            return None
        candidate = validate_within_root(self.apps_dir, Path(safe_id) / ver_entry.bundle_filename)
        return candidate if candidate.exists() else None

    def delete_app(self, app_id: str) -> bool:
        safe_id = validate_identifier(app_id, "appId")
        if safe_id not in self.manifest.apps:
            return False
        del self.manifest.apps[safe_id]
        app_dir = validate_within_root(self.apps_dir, safe_id)
        if app_dir.exists():
            shutil.rmtree(app_dir, ignore_errors=True)
        for ch in RELEASE_CHANNELS:
            ch_manifest = validate_within_root(
                self.channels_dir, Path(ch) / f"{safe_id}.manifest.json"
            )
            if ch_manifest.exists():
                ch_manifest.unlink()
        self.save()
        return True

    def fetch_remote_manifest(
        self,
        source: str,
        *,
        branch: Optional[str] = None,
        refresh: bool = True,
    ) -> CatalogManifest:
        raw = (source or "").strip()
        if is_git_source(raw):
            checkout_dir = self.resolve_git_source(raw, branch=branch, refresh=refresh)
            manifest_file = checkout_dir / "catalog.json"
            if not manifest_file.exists():
                raise FileNotFoundError(
                    f"Catalog manifest not found in Git checkout at {manifest_file}"
                )
            manifest = CatalogManifest.from_file(manifest_file)
            if not manifest.base_url:
                manifest.base_url = str(checkout_dir)
            return manifest

        if raw.startswith(("http://", "https://")):
            import httpx

            url = raw if raw.endswith(".json") else f"{raw.rstrip('/')}/catalog.json"
            with httpx.Client(
                timeout=self.timeout,
                headers=build_catalog_client_headers(self.paths),
            ) as client:
                resp = client.get(url)
                resp.raise_for_status()
                manifest = CatalogManifest.from_dict(resp.json())
                if not manifest.base_url:
                    manifest.base_url = url.rsplit("/", 1)[0]
                return manifest

        local = Path(raw).resolve()
        if local.is_dir():
            local = local / "catalog.json"
        if not local.exists():
            raise FileNotFoundError(f"Catalog manifest not found at {local}")
        manifest = CatalogManifest.from_file(local)
        if not manifest.base_url:
            manifest.base_url = str(local.parent)
        return manifest

    def check_updates(
        self,
        app_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Read-only upstream discovery checking Git tags and branch heads without mutating catalog.json."""
        notifications: List[Dict[str, Any]] = []
        apps = (
            [self.manifest.apps[app_id]]
            if app_id and app_id in self.manifest.apps
            else list(self.manifest.apps.values())
        )
        for app in apps:
            git_urls = []
            for ver in app.versions.values():
                url = ver.git_url or (ver.provenance.git_url if ver.provenance else None)
                if url and url not in git_urls:
                    git_urls.append(url)
            for git_url in git_urls:
                try:
                    refs = ls_remote_refs(git_url, timeout=self.timeout)
                except RuntimeError as exc:
                    _LOG.debug("check_updates failed for %s (%s): %s", app.app_id, git_url, exc)
                    continue

                # 1. Check sub-release branch movement for tracked snapshots from this repo
                for ver in app.versions.values():
                    entry_url = ver.git_url or (ver.provenance.git_url if ver.provenance else None)
                    if entry_url != git_url:
                        continue
                    branch_name = ver.git_branch or ver.git_ref or (
                        ver.provenance.git_branch if ver.provenance else None
                    )
                    pinned_sha = ver.git_commit_sha or (
                        ver.provenance.git_commit_sha if ver.provenance else None
                    )
                    if branch_name and pinned_sha:
                        head_ref = (
                            branch_name
                            if branch_name.startswith("refs/heads/")
                            else f"refs/heads/{branch_name}"
                        )
                        upstream_sha = refs.get(head_ref)
                        if upstream_sha and upstream_sha.lower() != pinned_sha.lower():
                            notifications.append(
                                {
                                    "appId": app.app_id,
                                    "kind": "sub-release-commit",
                                    "channel": ver.channel,
                                    "currentVersion": ver.version,
                                    "upstreamVersion": ver.version,
                                    "currentReleaseId": ver.effective_release_id,
                                    "currentFingerprint": f"git:{pinned_sha.lower()}",
                                    "upstreamFingerprint": f"git:{upstream_sha.lower()}",
                                    "gitUrl": git_url,
                                    "gitBranch": branch_name,
                                    "detectedAt": now_utc_iso(),
                                    "autoPromotable": ver.channel in ("canary", "nightly"),
                                }
                            )

                # 2. Check for newer release tags (vX.Y.Z or X.Y.Z)
                known_versions = {v.version.lstrip("v") for v in app.versions.values()}
                best_tag = None
                best_tuple = tuple(int(p) for p in app.latest_version.split("+", 1)[0].split(".", 2) if p.isdigit())
                for ref_name, sha in refs.items():
                    if not ref_name.startswith("refs/tags/") or ref_name.endswith("^{}"):
                        continue
                    tag_ver = ref_name[len("refs/tags/") :].lstrip("v")
                    parts = [p for p in tag_ver.split("-")[0].split(".") if p.isdigit()]
                    if len(parts) < 2:
                        continue
                    ver_tuple = tuple(int(p) for p in parts[:3])
                    if tag_ver not in known_versions and ver_tuple > best_tuple:
                        best_tuple = ver_tuple
                        best_tag = (tag_ver, sha)
                if best_tag is not None:
                    tag_ver, sha = best_tag
                    notifications.append(
                        {
                            "appId": app.app_id,
                            "kind": "release",
                            "channel": app.channel,
                            "currentVersion": app.latest_version,
                            "upstreamVersion": tag_ver,
                            "currentReleaseId": app.latest_version,
                            "upstreamFingerprint": f"git:{sha.lower()}",
                            "gitUrl": git_url,
                            "detectedAt": now_utc_iso(),
                            "autoPromotable": app.channel in ("canary", "nightly"),
                        }
                    )
        return notifications

    def resolve_catalog_entry(
        self,
        source: str,
        app_id: str,
        version: Optional[str] = None,
        channel: Optional[str] = None,
        *,
        branch: Optional[str] = None,
        track: Optional[str] = None,
        refresh: bool = True,
    ) -> Tuple[CatalogManifest, CatalogAppEntry, AppVersionEntry]:
        """Fetch *source* manifest and resolve `(manifest, app_entry, version_entry)`."""
        manifest = self.fetch_remote_manifest(source, branch=branch, refresh=refresh)
        app = manifest.get_app(app_id)
        if not app:
            raise KeyError(f"Application {app_id!r} not found in catalog source {source!r}")
        v_entry = app.get_version(version, channel=channel, track=track)
        if not v_entry:
            raise KeyError(f"No matching version/channel for {app_id!r} in catalog")
        return manifest, app, v_entry

    def publish_mvenv_profile(self, spec: MvenvProfileSpec) -> Dict[str, Any]:
        """Write ``mvenvs/<name>.yaml`` into this catalog and register it under ``custom.mvenvs``."""
        safe_name = validate_identifier(spec.name, "mvenv name")
        rel_uri = f"mvenvs/{safe_name}.yaml"
        target_path = validate_within_root(self.catalog_dir, rel_uri)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        normalized_yaml = spec.to_yaml().replace("\r\n", "\n").replace("\r", "\n")
        target_path.write_text(normalized_yaml, encoding="utf-8", newline="\n")
        sha256 = compute_sha256(target_path)

        mvenvs_map = self.manifest.custom.setdefault("mvenvs", {})
        if not isinstance(mvenvs_map, dict):
            mvenvs_map = {}
            self.manifest.custom["mvenvs"] = mvenvs_map
        entry = {"specUri": rel_uri, "sha256": sha256, "version": spec.version}
        mvenvs_map[safe_name] = entry
        self.manifest.updated_at = now_utc_iso()
        self.save()
        return entry

    def list_mvenv_profiles(self) -> Dict[str, MvenvProfileSpec]:
        """Load all ``mvenvs/*.yaml`` profiles registered or present in this catalog."""
        profiles: Dict[str, MvenvProfileSpec] = {}
        mvenvs_dir = self.catalog_dir / "mvenvs"
        if mvenvs_dir.is_dir():
            for yaml_file in sorted(mvenvs_dir.glob("*.yaml")):
                try:
                    spec = MvenvProfileSpec.from_yaml(
                        yaml_file.read_text(encoding="utf-8"), default_name=yaml_file.stem
                    )
                    spec.spec_uri = f"mvenvs/{yaml_file.name}"
                    spec.sha256 = compute_sha256(yaml_file)
                    profiles[spec.name] = spec
                except (OSError, ValueError):
                    continue
        return profiles

    def publish_distribution_artifact(
        self,
        app_id: str,
        artifact_path: Path,
        *,
        kind: str,
        version: Optional[str] = None,
        channel: str = "stable",
        platform_name: Optional[str] = None,
        arch: Optional[str] = None,
        label: Optional[str] = None,
        primary: bool = False,
        rel_dir: str = "installers",
    ) -> DistributionArtifact:
        """Register an additional typed distribution artifact (e.g. .zip, .exe, .msi) on a catalog version."""
        safe_id = validate_identifier(app_id, "appId")
        app = self.manifest.get_app(safe_id)
        if app is None:
            raise KeyError(f"Application {safe_id!r} not found in catalog")
        v_entry = app.get_version(version, channel=channel)
        if v_entry is None:
            raise KeyError(f"No matching version for {safe_id!r} in catalog")

        src = Path(artifact_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Distribution artifact not found: {src}")

        dest_rel = f"{rel_dir.strip('/')}/{src.name}" if rel_dir else src.name
        dest_path = validate_within_root(self.catalog_dir, dest_rel)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if src != dest_path:
            shutil.copy2(src, dest_path)

        sha256 = compute_sha256(dest_path)
        size_bytes = dest_path.stat().st_size
        base = (self.manifest.base_url or "").rstrip("/")
        url = f"{base}/{dest_rel}" if base else dest_rel

        artifact = DistributionArtifact(
            kind=kind,
            filename=dest_rel,
            sha256=sha256,
            size_bytes=size_bytes,
            url=url,
            platform=platform_name,
            arch=arch,
            label=label,
            primary=primary,
        )
        v_entry.distribution_artifacts = [
            d for d in v_entry.distribution_artifacts if d.kind != kind or d.filename != dest_rel
        ]
        v_entry.distribution_artifacts.append(artifact)
        self.manifest.updated_at = now_utc_iso()
        self.save()
        return artifact

    def resolve_mvenv_profile(
        self,
        source: str,
        mvenv_name: str,
        *,
        manifest: Optional[CatalogManifest] = None,
        branch: Optional[str] = None,
        refresh: bool = True,
    ) -> Optional[MvenvProfileSpec]:
        """Fetch and verify ``mvenvs/<name>.yaml`` from a Git, HTTP, or local FS catalog."""
        import hashlib

        safe_name = validate_identifier(mvenv_name, "mvenv name")
        resolved_manifest = manifest or self.fetch_remote_manifest(
            source, branch=branch, refresh=refresh
        )
        mvenvs_map = resolved_manifest.custom.get("mvenvs") if isinstance(resolved_manifest.custom, dict) else None
        declared = mvenvs_map.get(safe_name) if isinstance(mvenvs_map, dict) else None
        rel_uri = (
            str(declared.get("specUri") or f"mvenvs/{safe_name}.yaml")
            if isinstance(declared, dict)
            else f"mvenvs/{safe_name}.yaml"
        )
        expected_sha = (
            str(declared.get("sha256") or "").strip().lower()
            if isinstance(declared, dict)
            else ""
        )

        raw = (source or "").strip()
        raw_bytes: Optional[bytes] = None

        if is_git_source(raw):
            checkout_dir = self.resolve_git_source(raw, branch=branch, refresh=False)
            cand = validate_within_root(checkout_dir, rel_uri)
            if cand.is_file():
                raw_bytes = cand.read_bytes()
        elif raw.startswith(("http://", "https://")):
            import httpx

            base = (resolved_manifest.base_url or raw.rsplit("/", 1)[0]).rstrip("/")
            if rel_uri.startswith(("http://", "https://")):
                spec_url = rel_uri
            else:
                spec_url = f"{base}/{rel_uri.lstrip('/')}"
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(spec_url)
                if resp.status_code == 200:
                    raw_bytes = resp.content
                elif resp.status_code != 404:
                    resp.raise_for_status()
        else:
            local = Path(raw).resolve()
            root_dir = local.parent if local.is_file() else local
            cand = validate_within_root(root_dir, rel_uri)
            if cand.is_file():
                raw_bytes = cand.read_bytes()

        if raw_bytes is None:
            return None

        actual_sha = hashlib.sha256(raw_bytes).hexdigest().lower()
        if expected_sha and actual_sha != expected_sha:
            # Git checkouts / HTTP servers may normalize CRLF <-> LF on YAML sidecars.
            lf_bytes = raw_bytes.replace(b"\r\n", b"\n")
            crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
            lf_sha = hashlib.sha256(lf_bytes).hexdigest().lower()
            crlf_sha = hashlib.sha256(crlf_bytes).hexdigest().lower()
            if expected_sha not in (lf_sha, crlf_sha):
                raise ValueError(
                    f"SHA-256 mismatch for MVenv sidecar {rel_uri!r}: expected {expected_sha}, got {actual_sha}"
                )
            _LOG.debug(
                "MVenv sidecar %r matched expected SHA-256 after EOL normalization (%s -> %s)",
                rel_uri,
                actual_sha[:12],
                expected_sha[:12],
            )
            actual_sha = expected_sha
        spec = MvenvProfileSpec.from_yaml(raw_bytes.decode("utf-8"), default_name=safe_name)
        spec.spec_uri = rel_uri
        spec.sha256 = actual_sha
        return spec

    def download_verified_package(
        self,
        source: str,
        app_id: str,
        version: Optional[str] = None,
        channel: Optional[str] = None,
        dest_dir: Optional[Path] = None,
        *,
        branch: Optional[str] = None,
        track: Optional[str] = None,
        refresh: bool = True,
    ) -> Tuple[Path, AppVersionEntry]:
        git_source = is_git_source(source)
        src_root_override: Optional[Path] = None
        if git_source:
            src_root_override = self.resolve_git_source(source, branch=branch, refresh=refresh)
            manifest = CatalogManifest.from_file(src_root_override / "catalog.json")
            if not manifest.base_url:
                manifest.base_url = str(src_root_override)
        else:
            manifest = self.fetch_remote_manifest(source)

        app = manifest.get_app(app_id)
        if not app:
            raise KeyError(f"Application {app_id!r} not found in catalog source {source!r}")
        v_entry = app.get_version(version, channel=channel, track=track)
        if not v_entry:
            raise KeyError(f"No matching version/channel for {app_id!r} in catalog")
        if v_entry.is_git:
            raise ValueError(
                f"Application {app_id!r} v{v_entry.version} is a Git source entry ({v_entry.git_url}); "
                "install via SproutInstallerEngine.install_from_catalog() to clone and attach as editable."
            )

        target_dir = (
            Path(dest_dir).resolve()
            if dest_dir
            else Path(tempfile.mkdtemp(prefix="aurasprout_dl_"))
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        out_file = validate_within_root(target_dir, Path(v_entry.bundle_filename).name)

        bundle_loc = v_entry.bundle_url or f"apps/{app_id}/{v_entry.bundle_filename}"
        if not git_source and (
            bundle_loc.startswith(("http://", "https://"))
            or source.startswith(("http://", "https://"))
        ):
            import httpx

            dl_url = (
                bundle_loc
                if bundle_loc.startswith(("http://", "https://"))
                else urllib.parse.urljoin(
                    (manifest.base_url or source).rstrip("/") + "/", bundle_loc
                )
            )
            with httpx.Client(
                timeout=self.timeout,
                headers=build_catalog_client_headers(self.paths),
            ) as client:
                with client.stream("GET", dl_url) as resp:
                    resp.raise_for_status()
                    with open(out_file, "wb") as handle:
                        for chunk in resp.iter_bytes(65536):
                            handle.write(chunk)
        else:
            if src_root_override is not None:
                src_root = src_root_override
            else:
                src_root = Path(source).resolve()
                if src_root.is_file():
                    src_root = src_root.parent
            if bundle_loc.startswith(("http://", "https://")):
                src_bundle = validate_within_root(
                    src_root, Path("apps") / app_id / v_entry.bundle_filename
                )
            else:
                src_bundle = validate_within_root(src_root, bundle_loc)
            if not src_bundle.exists():
                src_bundle = validate_within_root(
                    src_root, Path("apps") / app_id / v_entry.bundle_filename
                )
            if not src_bundle.exists():
                raise FileNotFoundError(f"Bundle not found in catalog: {src_bundle}")
            shutil.copy2(src_bundle, out_file)

        if v_entry.bundle_sha256:
            verify_sha256(out_file, v_entry.bundle_sha256)
        return out_file, v_entry

    def push_package_http(
        self,
        server_url: str,
        package_source: Path,
        bootstrap_token: Optional[str] = None,
        channel: str = "stable",
        token_file: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Push an `.apkg` archive (or package an app directory first) over HTTP to AuraSprout UI."""
        if channel not in RELEASE_CHANNELS:
            raise ValueError(f"Unsupported channel {channel!r}; expected one of {RELEASE_CHANNELS}")

        parsed = urllib.parse.urlsplit((server_url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid AuraSprout server URL: {server_url!r}")
        base_url = f"{parsed.scheme}://{parsed.netloc}"

        resolved_token = (bootstrap_token or "").strip()
        if not resolved_token and parsed.fragment:
            resolved_token = parsed.fragment.strip()
        if not resolved_token and token_file is not None:
            raw_token_text = Path(token_file).read_text(encoding="utf-8").strip()
            if raw_token_text.startswith("{"):
                try:
                    token_payload = json.loads(raw_token_text)
                    if isinstance(token_payload, dict) and token_payload.get("token"):
                        raw_token_text = str(token_payload["token"]).strip()
                except json.JSONDecodeError:
                    pass
            resolved_token = raw_token_text
        if not resolved_token:
            resolved_token = (os.environ.get("AURASPROUT_UI_TOKEN") or "").strip()
        if not resolved_token:
            raise ValueError(
                "Bootstrap token required to push to AuraSprout HTTP API "
                "(pass --token, include #<token> in URL, or set AURASPROUT_UI_TOKEN)"
            )

        src = Path(package_source).resolve()
        if not src.exists():
            raise FileNotFoundError(f"Package or application directory not found: {src}")

        temp_dir: Optional[Path] = None
        if src.is_dir():
            temp_dir = Path(tempfile.mkdtemp(prefix="aurasprout_push_"))
            apkg_path, _, _ = SproutPackager(src).package(temp_dir)
        else:
            apkg_path = src

        try:
            import httpx

            payload_bytes = apkg_path.read_bytes()
            qs = urllib.parse.urlencode({"channel": channel, "filename": apkg_path.name})
            with httpx.Client(base_url=base_url, timeout=max(self.timeout, 60.0)) as client:
                auth_resp = client.post("/api/v1/auth/session", json={"token": resolved_token})
                auth_resp.raise_for_status()
                csrf_token = str(auth_resp.json().get("csrfToken") or "")
                pub_resp = client.post(
                    f"/api/v1/catalog/publish?{qs}",
                    content=payload_bytes,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "X-CSRF-Token": csrf_token,
                        "X-Filename": apkg_path.name,
                    },
                )
                pub_resp.raise_for_status()
                data = pub_resp.json()
                if isinstance(data, dict):
                    data.setdefault("catalogUrl", f"{base_url}/catalog")
                return data
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
