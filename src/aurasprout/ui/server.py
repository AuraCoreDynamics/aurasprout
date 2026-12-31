"""Tier 3 Loopback Management HTTP Server matching `aurasprout/openapi.json`."""

from __future__ import annotations

import base64
import hmac
import http.cookies
import inspect
import json
import logging
import os
import secrets
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout import __version__

from aurasprout.catalog.git_catalog import is_git_source
from aurasprout.catalog.html_generator import generate_catalog_html
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths, split_command_tokens, validate_identifier, validate_within_root
from aurasprout.coordination.leases import VolunteerLeaseManager
from aurasprout.installer.contract_resolver import (
    DependencyInstallPlan,
    plan_app_dependencies,
)
from aurasprout.installer.doctor import run_doctor
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.pip_audit import (
    CancelToken,
    PipAuditReport,
    audit_pip_installs,
    normalize_package_name,
    remove_pip_installs,
)
from aurasprout.installer.registry import InstalledAppsRegistry
from aurasprout.logging_setup import configure_logging, resolve_role_log_file
from aurasprout.supervisor.runner import SproutSupervisor

import re

_LOG = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_LOOPBACK_HOST_RE = re.compile(
    r"^(?:\[::1\]|localhost|127\.0\.0\.1|::1)(?::\d{1,5})?$", re.IGNORECASE
)
DEFAULT_CATALOG_SYNC_INTERVAL_SEC = 600.0


def _is_loopback_host(host: str) -> bool:
    raw = (host or "").strip()
    return bool(raw and _LOOPBACK_HOST_RE.match(raw))


class ManagementServerState:
    """Shared backend state for Tier 3 loopback Web UI."""

    def __init__(
        self,
        paths: Optional[SproutPaths] = None,
        mvenv_manager: Optional[MvenvManager] = None,
        catalog_manager: Optional[SproutCatalogManager] = None,
        sources_registry: Optional[CatalogSourcesRegistry] = None,
        registry: Optional[InstalledAppsRegistry] = None,
        installer: Optional[SproutInstallerEngine] = None,
        supervisor: Optional[SproutSupervisor] = None,
        bootstrap_token: Optional[str] = None,
        auto_sync_interval: Optional[float] = None,
    ) -> None:
        self.paths = paths or SproutPaths()
        configure_logging(self.paths, role="ui")
        self.mvenv_manager = mvenv_manager or MvenvManager()
        self.catalog_manager = catalog_manager or SproutCatalogManager(paths=self.paths)
        self.sources_registry = sources_registry or CatalogSourcesRegistry(paths=self.paths)
        self.registry = registry or InstalledAppsRegistry(paths=self.paths)
        self.installer = installer or SproutInstallerEngine(
            paths=self.paths,
            mvenv_manager=self.mvenv_manager,
            catalog_manager=self.catalog_manager,
            registry=self.registry,
        )
        self.supervisor = supervisor or SproutSupervisor(
            paths=self.paths,
            registry=self.registry,
        )
        self.lease_manager: VolunteerLeaseManager = self.supervisor.ipc_server.state.lease_manager
        self.node_id = self.supervisor.ipc_server.state.node_id
        self.bootstrap_token = bootstrap_token or secrets.token_urlsafe(32)
        if auto_sync_interval is not None:
            self.auto_sync_interval = max(0.0, float(auto_sync_interval))
        else:
            env_interval = os.environ.get("AURASPROUT_CATALOG_SYNC_INTERVAL_SEC")
            self.auto_sync_interval = (
                max(0.0, float(env_interval))
                if env_interval is not None and env_interval.strip() != ""
                else DEFAULT_CATALOG_SYNC_INTERVAL_SEC
            )
        self._lock = threading.Lock()
        self._sessions: Dict[str, str] = {}
        self._install_jobs_lock = threading.Lock()
        self._install_jobs: Dict[str, Dict[str, Any]] = {}
        self._restart_required_version: Optional[str] = None
        self._sync_lock = threading.Lock()
        self._sync_stop_event = threading.Event()
        self._sync_thread: Optional[threading.Thread] = None
        self._sync_status: Dict[str, Any] = {
            "intervalSec": self.auto_sync_interval,
            "lastSyncAt": None,
            "nextSyncAt": None,
            "inProgress": False,
            "syncCount": 0,
            "sources": [],
        }
        self._pip_audit_lock = threading.Lock()
        self._pip_audit_cancel: Optional[CancelToken] = None
        self._pip_audit_report: Optional[PipAuditReport] = None
        self._pip_audit_status: Dict[str, Any] = {
            "state": "idle",  # idle | running | completed | cancelled | failed
            "current": 0,
            "total": 0,
            "message": "",
            "cancelled": False,
            "error": None,
            "startedAt": None,
            "finishedAt": None,
            "report": None,
        }
        try:
            self.installer.sweep_deferred_gc_nonblocking()
        except Exception as exc:  # pragma: no cover - defensive startup guard
            _LOG.debug("Deferred non-blocking MVenv GC startup sweep failed: %s", exc)

    def get_pip_audit_status(self) -> Dict[str, Any]:
        with self._pip_audit_lock:
            out = dict(self._pip_audit_status)
            out["report"] = self._pip_audit_report.to_dict() if self._pip_audit_report else None
            return out

    def start_pip_audit(self) -> Dict[str, Any]:
        with self._pip_audit_lock:
            if self._pip_audit_status.get("state") == "running":
                out = dict(self._pip_audit_status)
                out["report"] = self._pip_audit_report.to_dict() if self._pip_audit_report else None
                return out
            token = CancelToken()
            self._pip_audit_cancel = token
            self._pip_audit_status = {
                "state": "running",
                "current": 0,
                "total": 0,
                "message": "Discovering virtual environments and catalog apps...",
                "cancelled": False,
                "error": None,
                "startedAt": datetime.now(timezone.utc).isoformat(),
                "finishedAt": None,
                "report": None,
            }

        def _progress(current: int, total: int, message: str) -> None:
            with self._pip_audit_lock:
                self._pip_audit_status["current"] = current
                self._pip_audit_status["total"] = total
                self._pip_audit_status["message"] = message

        def _worker() -> None:
            try:
                report = audit_pip_installs(
                    mvenv_manager=self.mvenv_manager,
                    catalog_manager=self.catalog_manager,
                    sources_registry=self.sources_registry,
                    registry=self.registry,
                    progress_callback=_progress,
                    cancel_token=token,
                )
                with self._pip_audit_lock:
                    self._pip_audit_report = report
                    self._pip_audit_status["state"] = "cancelled" if report.cancelled else "completed"
                    self._pip_audit_status["cancelled"] = report.cancelled
                    self._pip_audit_status["message"] = (
                        "Audit cancelled."
                        if report.cancelled
                        else (
                            f"Scanned {len(report.scanned_venvs)} environments; "
                            f"found {len(report.shadow_findings)} shadow and "
                            f"{len(report.managed_findings)} managed install(s)."
                        )
                    )
                    self._pip_audit_status["finishedAt"] = datetime.now(timezone.utc).isoformat()
            except Exception as exc:
                _LOG.exception("Pip audit failed")
                with self._pip_audit_lock:
                    self._pip_audit_status["state"] = "failed"
                    self._pip_audit_status["error"] = str(exc)
                    self._pip_audit_status["message"] = f"Audit failed: {exc}"
                    self._pip_audit_status["finishedAt"] = datetime.now(timezone.utc).isoformat()

        threading.Thread(target=_worker, name="aurasprout-pip-audit", daemon=True).start()
        return self.get_pip_audit_status()

    def cancel_pip_audit(self) -> Dict[str, Any]:
        with self._pip_audit_lock:
            token = self._pip_audit_cancel
            if token is not None:
                token.cancel()
            if self._pip_audit_status.get("state") == "running":
                self._pip_audit_status["message"] = "Cancelling..."
        return self.get_pip_audit_status()

    def remove_pip_audit_installs(
        self,
        *,
        scope: str = "single",
        app_name: Optional[str] = None,
        venv_path: Optional[str] = None,
        allow_managed: bool = False,
    ) -> Dict[str, Any]:
        with self._pip_audit_lock:
            report = self._pip_audit_report
            findings = list(report.findings) if report is not None else []
        if report is None:
            raise ValueError("No pip audit report available. Run an audit first.")

        batch = remove_pip_installs(
            findings,
            scope=scope,
            app_name=app_name,
            venv_path=venv_path,
            allow_managed=allow_managed,
        )

        # Remove verified-removed entries from the cached report so UI updates immediately
        removed_keys = {
            (normalize_package_name(r.package_name), os.path.normcase(os.path.abspath(r.venv_path)))
            for r in batch.succeeded
            if r.verified
        }
        if removed_keys:
            with self._pip_audit_lock:
                if self._pip_audit_report is not None:
                    self._pip_audit_report.findings = [
                        f
                        for f in self._pip_audit_report.findings
                        if (
                            normalize_package_name(f.package_name),
                            os.path.normcase(os.path.abspath(f.venv_path)),
                        )
                        not in removed_keys
                    ]

        out = batch.to_dict()
        out["auditStatus"] = self.get_pip_audit_status()
        return out

    def get_sync_status(self) -> Dict[str, Any]:
        with self._sync_lock:
            return dict(self._sync_status)

    def sync_all_catalogs(
        self,
        *,
        source: Optional[str] = None,
        branch: Optional[str] = None,
        refresh: bool = True,
    ) -> Dict[str, Any]:
        """Synchronize local and all attached catalog sources (HTTP, Git, and local)."""
        with self._sync_lock:
            self._sync_status["inProgress"] = True
        try:
            pulled_local: Optional[Dict[str, Any]] = None
            if (source and is_git_source(source)) or (
                not source and (self.catalog_manager.catalog_dir / ".git").is_dir()
            ):
                try:
                    pulled_local = self.catalog_manager.pull_git(source=source, branch=branch)
                except Exception as exc:
                    _LOG.debug("Local git catalog pull skipped/failed: %s", exc)
                    if source:
                        raise

            synced_sources: List[Dict[str, Any]] = []
            for src_item in self.sources_registry.list_sources():
                if source and src_item.get("url") != source:
                    continue
                try:
                    man = self.catalog_manager.fetch_remote_manifest(
                        src_item["url"],
                        branch=branch or src_item.get("branch"),
                        refresh=refresh,
                    )
                    synced_sources.append(
                        {
                            "url": src_item["url"],
                            "kind": src_item.get("kind"),
                            "appCount": len(man.apps),
                            "apps": sorted(man.apps.keys()),
                        }
                    )
                except Exception as exc:
                    _LOG.debug("Catalog sync failed for %s: %s", src_item.get("url"), exc)
                    synced_sources.append(
                        {
                            "url": src_item["url"],
                            "kind": src_item.get("kind"),
                            "error": str(exc),
                        }
                    )

            now = datetime.now(timezone.utc)
            next_at = (
                (now + timedelta(seconds=self.auto_sync_interval)).isoformat()
                if self.auto_sync_interval > 0
                else None
            )
            with self._sync_lock:
                self._sync_status = {
                    "intervalSec": self.auto_sync_interval,
                    "lastSyncAt": now.isoformat(),
                    "nextSyncAt": next_at,
                    "inProgress": False,
                    "syncCount": int(self._sync_status.get("syncCount", 0)) + 1,
                    "sources": synced_sources,
                }
            return {
                "pulledLocal": pulled_local,
                "syncedSources": synced_sources,
                "syncStatus": self.get_sync_status(),
            }
        finally:
            with self._sync_lock:
                self._sync_status["inProgress"] = False

    def start_auto_sync(self) -> None:
        """Start background 10-minute catalog sync loop if interval > 0."""
        if self.auto_sync_interval <= 0:
            return
        with self._sync_lock:
            if self._sync_thread is not None and self._sync_thread.is_alive():
                return
            self._sync_stop_event.clear()
            now = datetime.now(timezone.utc)
            self._sync_status["nextSyncAt"] = (
                now + timedelta(seconds=self.auto_sync_interval)
            ).isoformat()

            def _loop() -> None:
                while not self._sync_stop_event.wait(self.auto_sync_interval):
                    try:
                        self.sync_all_catalogs(refresh=True)
                    except Exception as exc:
                        _LOG.debug("Periodic catalog sync error: %s", exc)

            self._sync_thread = threading.Thread(
                target=_loop,
                name="aurasprout-catalog-sync",
                daemon=True,
            )
            self._sync_thread.start()

    def stop_auto_sync(self) -> None:
        """Stop the background catalog sync loop."""
        self._sync_stop_event.set()
        if self._sync_thread is not None and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=2.0)

    def _fetch_manifest_for_catalog_version(
        self,
        source_url: str,
        catalog_manifest: Any,
        app_entry: Any,
        ver_entry: Any,
    ) -> Dict[str, Any]:
        """Resolve an `app.manifest.json`-shaped payload for a catalog app version."""
        custom = getattr(ver_entry, "custom", None) or {}
        if isinstance(custom, dict) and (
            "providesContracts" in custom or "dependencies" in custom
        ):
            return {
                "appId": app_entry.app_id,
                "name": app_entry.name,
                "version": ver_entry.version,
                "description": app_entry.description,
                "providesContracts": list(custom.get("providesContracts") or []),
                "dependencies": list(custom.get("dependencies") or []),
            }

        manifest_uri = str(getattr(ver_entry, "manifest_uri", "") or "").strip()
        if manifest_uri:
            # Local filesystem catalog
            local_dir: Optional[Path] = None
            if source_url in ("", "local"):
                local_dir = self.catalog_manager.catalog_dir
            else:
                cand = Path(source_url)
                if cand.is_dir():
                    local_dir = cand
            if local_dir is not None:
                try:
                    m_path = validate_within_root(local_dir, manifest_uri)
                    if m_path.is_file():
                        data = json.loads(m_path.read_text(encoding="utf-8"))
                        if isinstance(data, dict):
                            return data
                except (OSError, ValueError):
                    pass
            elif source_url.startswith(("http://", "https://")):
                try:
                    import httpx

                    base = (getattr(catalog_manifest, "base_url", "") or source_url).rstrip("/")
                    url = f"{base}/{manifest_uri.lstrip('/')}"
                    resp = httpx.get(url, timeout=8.0, follow_redirects=True)
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, dict):
                            return data
                except Exception as exc:
                    _LOG.debug(
                        "Preflight failed fetching manifest %s from %s: %s",
                        manifest_uri,
                        source_url,
                        exc,
                    )

        return {
            "appId": app_entry.app_id,
            "name": app_entry.name,
            "version": ver_entry.version,
            "description": app_entry.description,
            "providesContracts": [],
            "dependencies": [],
        }

    def _collect_catalog_preflight_entries(
        self,
        *,
        preferred_source: Optional[str] = None,
        channel: str = "stable",
    ) -> List[Dict[str, Any]]:
        """Collect app manifests across local and attached catalogs for pre-flight."""
        sources: List[tuple[str, Any]] = []
        seen_urls: set[str] = set()

        def _add_source(src_url: str, manifest_obj: Any) -> None:
            key = src_url.rstrip("/")
            if key in seen_urls or manifest_obj is None:
                return
            seen_urls.add(key)
            sources.append((src_url, manifest_obj))

        if preferred_source and preferred_source != "local":
            try:
                man = self.catalog_manager.fetch_remote_manifest(preferred_source)
                _add_source(preferred_source, man)
            except Exception as exc:
                _LOG.debug("Preflight could not load preferred source %s: %s", preferred_source, exc)

        try:
            self.catalog_manager.reload()
            _add_source(str(self.catalog_manager.catalog_dir), self.catalog_manager.manifest)
        except Exception:
            pass

        for src_item in self.sources_registry.list_sources():
            url = str(src_item.get("url") or "").strip()
            if not url or url.rstrip("/") in seen_urls:
                continue
            try:
                man = self.catalog_manager.fetch_remote_manifest(url)
                _add_source(url, man)
            except Exception as exc:
                _LOG.debug("Preflight could not load attached source %s: %s", url, exc)

        entries: List[Dict[str, Any]] = []
        for src_url, man in sources:
            for app_entry in man.apps.values():
                ver_entry = app_entry.get_version(None, channel=channel)
                if ver_entry is None:
                    continue
                payload = self._fetch_manifest_for_catalog_version(
                    src_url, man, app_entry, ver_entry
                )
                entries.append(
                    {
                        "appId": app_entry.app_id,
                        "version": ver_entry.version,
                        "sourceUrl": src_url,
                        "name": app_entry.name or app_entry.app_id,
                        "description": app_entry.description or "",
                        "manifest": payload,
                    }
                )
        return entries

    def preflight_install(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Compute direct and transitive companion app dependencies for an install request."""
        pkg_path = body.get("packagePath")
        app_id = str(body.get("appId") or "").strip()
        version = body.get("version")
        channel = str(body.get("channel") or "stable")
        source_hint = body.get("source")
        src_str = str(source_hint) if source_hint else None

        root_manifest: Optional[Dict[str, Any]] = None
        if pkg_path:
            src = Path(str(pkg_path)).resolve()
            if src.is_dir() and (src / "app.manifest.json").is_file():
                root_manifest = json.loads((src / "app.manifest.json").read_text(encoding="utf-8"))
            else:
                from aurasprout.catalog.manager import _read_manifest_from_archive

                m_obj = _read_manifest_from_archive(src)
                root_manifest = m_obj.to_dict()
            catalog_entries = self._collect_catalog_preflight_entries(
                preferred_source=src_str, channel=channel
            )
        elif app_id:
            catalog_entries = self._collect_catalog_preflight_entries(
                preferred_source=src_str, channel=channel
            )
            match = None
            if src_str and src_str != "local":
                match = next(
                    (
                        e
                        for e in catalog_entries
                        if e["appId"] == app_id and e["sourceUrl"].rstrip("/") == src_str.rstrip("/")
                    ),
                    None,
                )
            if match is None:
                match = next((e for e in catalog_entries if e["appId"] == app_id), None)
            if match is not None:
                root_manifest = dict(match["manifest"])
                if version:
                    root_manifest["version"] = str(version)
            else:
                # Fallback empty plan if not found in catalog (install itself will report 404)
                return DependencyInstallPlan(
                    root_app_id=app_id, root_version=str(version or "")
                ).to_dict()
        else:
            raise ValueError("Provide either 'packagePath' or 'appId' for preflight")

        plan = plan_app_dependencies(
            root_manifest or {"appId": app_id, "version": str(version or "")},
            self.registry,
            catalog_entries=catalog_entries,
        )
        return plan.to_dict()

    def _perform_install(
        self,
        body: Dict[str, Any],
        progress_cb: Optional[Any] = None,
    ) -> Dict[str, Any]:
        pkg_path = body.get("packagePath")
        app_id = body.get("appId")
        version = body.get("version")
        channel = str(body.get("channel") or "stable")
        source_hint = body.get("source")
        editable = bool(body.get("editable", False))
        dest_dir = Path(body["destDir"]) if body.get("destDir") else None
        requested_deps = [
            str(d).strip()
            for d in (body.get("installDeps") or [])
            if str(d).strip()
        ]
        installed_deps: List[Dict[str, Any]] = []
        linked_deps: List[Dict[str, Any]] = []

        if requested_deps and ((app_id and str(app_id) != "aurasprout") or pkg_path):
            try:
                preflight = self.preflight_install(body)
            except Exception as exc:
                _LOG.debug("Preflight during install skipped: %s", exc)
                preflight = {"entries": []}
            plan_entries = preflight.get("entries") or []
            req_set = set(requested_deps)
            for entry in plan_entries:
                dep_id = str(entry.get("appId") or "")
                if not dep_id or (app_id and dep_id == str(app_id)):
                    continue
                status = str(entry.get("status") or "")
                if status == "installed":
                    # Already installed & compatible: link only, never reinstall via pip
                    linked_deps.append(
                        {
                            "appId": dep_id,
                            "version": entry.get("installedVersion") or "",
                            "contractId": entry.get("contractId") or "",
                            "status": "linked",
                        }
                    )
                    continue
                if dep_id in req_set and status in ("install_available", "upgrade_available"):
                    dep_source = str(entry.get("sourceUrl") or source_hint or "").strip()
                    if dep_source and dep_source != "local":
                        dep_rec = self.installer.install_from_catalog(
                            source=dep_source,
                            app_id=dep_id,
                            version=entry.get("availableVersion") or None,
                            channel=channel,
                            editable=editable,
                            progress_cb=progress_cb,
                        )
                    else:
                        dep_rec = self.installer.install_from_catalog(
                            source=str(self.catalog_manager.catalog_dir),
                            app_id=dep_id,
                            version=entry.get("availableVersion") or None,
                            channel=channel,
                            editable=editable,
                            progress_cb=progress_cb,
                        )
                    installed_deps.append(
                        {
                            "appId": dep_rec.app_id,
                            "version": dep_rec.version,
                            "contractId": entry.get("contractId") or "",
                            "status": "upgraded" if status == "upgrade_available" else "installed",
                        }
                    )

        if pkg_path:
            src = Path(str(pkg_path)).resolve()
            if src.is_dir():
                rec = self.installer.install_from_directory(
                    src,
                    dest_dir=dest_dir,
                    channel=channel,
                    editable=editable,
                    progress_cb=progress_cb,
                )
            else:
                rec = self.installer.install_from_package(
                    src,
                    dest_dir=dest_dir,
                    channel=channel,
                    progress_cb=progress_cb,
                )
        elif app_id:
            if str(app_id) == "aurasprout" and dest_dir is None:
                from aurasprout.installer.self_install import self_update_from_catalog

                upd = self_update_from_catalog(
                    source=(
                        str(source_hint)
                        if source_hint and str(source_hint) != "local"
                        else None
                    ),
                    version=version,
                    channel=channel,
                    editable=bool(editable) if "editable" in body else None,
                    paths=self.paths,
                    progress_cb=progress_cb,
                )
                updated_rec = InstalledAppsRegistry(paths=self.paths).get("aurasprout")
                summary = (
                    updated_rec.to_summary_dict()
                    if updated_rec is not None
                    else {
                        "appId": "aurasprout",
                        "name": "AuraSprout",
                        "version": str(upd.get("newVersion") or version or __version__),
                        "channel": channel,
                        "installPath": str(upd.get("install_dir") or self.paths.user_root / "standalone"),
                    }
                )
                summary["restartRecommended"] = bool(upd.get("restartRecommended", False))
                if summary["restartRecommended"]:
                    self._restart_required_version = str(summary.get("version") or "")
                return summary
            installed_rec = None
            if source_hint and str(source_hint) != "local":
                installed_rec = self.installer.install_from_catalog(
                    source=str(source_hint),
                    app_id=str(app_id),
                    version=version,
                    channel=channel,
                    dest_dir=dest_dir,
                    editable=editable,
                    progress_cb=progress_cb,
                )
            else:
                local_app = self.catalog_manager.reload() and self.catalog_manager.get_app(
                    str(app_id)
                )
                local_ver = (
                    local_app.get_version(version, channel=channel)
                    if local_app is not None
                    else None
                )
                if local_app is not None and local_ver is not None:
                    installed_rec = self.installer.install_from_catalog(
                        source=str(self.catalog_manager.catalog_dir),
                        app_id=str(app_id),
                        version=version,
                        channel=channel,
                        dest_dir=dest_dir,
                        editable=editable,
                        progress_cb=progress_cb,
                    )
                elif str(source_hint or "") != "local":
                    for src_item in self.sources_registry.list_sources():
                        try:
                            installed_rec = self.installer.install_from_catalog(
                                source=src_item["url"],
                                app_id=str(app_id),
                                version=version,
                                channel=channel,
                                dest_dir=dest_dir,
                                editable=editable,
                                progress_cb=progress_cb,
                            )
                            break
                        except KeyError:
                            continue
            if installed_rec is None:
                raise KeyError(
                    f"Application {app_id!r} not found in local or attached catalogs"
                )
            rec = installed_rec
        else:
            raise ValueError("Provide either 'packagePath' or 'appId' to install")
        summary = rec.to_summary_dict()
        if installed_deps:
            summary["installedDependencies"] = installed_deps
        if linked_deps:
            summary["linkedDependencies"] = linked_deps
        return summary

    def _apply_install_progress(self, job_id: str, event: Dict[str, Any]) -> None:
        now = time.time()
        ev_type = event.get("type")
        with self._install_jobs_lock:
            cur = self._install_jobs.get(job_id)
            if cur is None:
                return
            if ev_type == "plan":
                existing_by_id = {s["id"]: s for s in cur.get("steps", []) if isinstance(s, dict)}
                new_steps: List[Dict[str, Any]] = []
                for raw_step in event.get("steps") or []:
                    sid = str(raw_step.get("id") or "")
                    prev = existing_by_id.get(sid)
                    new_steps.append(
                        {
                            "id": sid,
                            "label": str(raw_step.get("label") or sid),
                            "status": prev["status"] if prev else "pending",
                            "detail": prev["detail"] if prev else "",
                            "startedAt": prev["startedAt"] if prev else None,
                            "finishedAt": prev["finishedAt"] if prev else None,
                        }
                    )
                cur["steps"] = new_steps
                return

            if ev_type == "step":
                sid = str(event.get("stepId") or "")
                status = str(event.get("status") or "in_progress")
                detail = str(event.get("detail") or "")
                steps = cur.setdefault("steps", [])
                target = next((s for s in steps if s.get("id") == sid), None)
                if target is None:
                    target = {
                        "id": sid,
                        "label": str(event.get("label") or sid),
                        "status": "pending",
                        "detail": "",
                        "startedAt": None,
                        "finishedAt": None,
                    }
                    steps.append(target)
                target["status"] = status
                if detail:
                    target["detail"] = detail
                if status == "in_progress":
                    if target["startedAt"] is None:
                        target["startedAt"] = now
                    cur["currentStep"] = target["label"]
                    cur["message"] = target["label"]
                elif status in ("completed", "failed"):
                    if target["startedAt"] is None:
                        target["startedAt"] = now
                    target["finishedAt"] = now

    def start_install_job(self, body: Dict[str, Any]) -> Dict[str, Any]:
        job_id = secrets.token_hex(6)
        label_target = str(body.get("appId") or body.get("packagePath") or "application")
        _LOG.info("Starting install job %s for %s", job_id, label_target)
        job: Dict[str, Any] = {
            "jobId": job_id,
            "status": "running",
            "appId": str(body.get("appId") or ""),
            "version": str(body.get("version") or ""),
            "source": str(body.get("source") or ""),
            "message": f"Installing {label_target}...",
            "currentStep": "Initializing",
            "steps": [],
            "logFile": str(resolve_role_log_file(self.paths, role="ui")),
            "startedAt": time.time(),
            "finishedAt": None,
            "result": None,
            "error": None,
        }
        with self._install_jobs_lock:
            self._install_jobs[job_id] = job

        def _on_progress(ev: Dict[str, Any]) -> None:
            self._apply_install_progress(job_id, ev)

        def _worker() -> None:
            try:
                sig = inspect.signature(self._perform_install)
                if "progress_cb" in sig.parameters:
                    summary = self._perform_install(body, progress_cb=_on_progress)
                else:
                    summary = self._perform_install(body)
                now = time.time()
                with self._install_jobs_lock:
                    cur = self._install_jobs[job_id]
                    for step in cur.get("steps", []):
                        if step.get("status") == "in_progress":
                            step["status"] = "completed"
                            step["finishedAt"] = now
                    cur["status"] = "succeeded"
                    cur["result"] = summary
                    cur["appId"] = str(summary.get("appId") or cur["appId"])
                    cur["currentStep"] = "Completed"
                    cur["message"] = f"Installed {cur['appId']} v{summary.get('version', '')}"
                    cur["finishedAt"] = now
                _LOG.info("Install job %s succeeded for %s", job_id, summary.get("appId") or label_target)
            except Exception as exc:
                _LOG.exception("Install job %s failed for %s", job_id, label_target)
                now = time.time()
                with self._install_jobs_lock:
                    cur = self._install_jobs[job_id]
                    for step in cur.get("steps", []):
                        if step.get("status") == "in_progress":
                            step["status"] = "failed"
                            step["detail"] = str(exc)
                            step["finishedAt"] = now
                    cur["status"] = "failed"
                    cur["error"] = str(exc)
                    cur["currentStep"] = "Failed"
                    cur["message"] = f"Install failed: {exc}"
                    cur["finishedAt"] = now

        threading.Thread(target=_worker, daemon=True, name=f"install-job-{job_id}").start()
        return self.get_install_job(job_id) or dict(job)

    def get_install_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._install_jobs_lock:
            job = self._install_jobs.get(job_id)
            if job is None:
                return None
            out = dict(job)
            out["steps"] = [dict(s) for s in job.get("steps", [])]
            return out

    def list_install_jobs(self) -> List[Dict[str, Any]]:
        with self._install_jobs_lock:
            jobs = []
            for job in self._install_jobs.values():
                out = dict(job)
                out["steps"] = [dict(s) for s in job.get("steps", [])]
                jobs.append(out)
        jobs.sort(key=lambda j: float(j.get("startedAt") or 0.0), reverse=True)
        return jobs

    def issue_session(self, candidate_token: str) -> Optional[tuple[str, str]]:
        if not candidate_token or not hmac.compare_digest(candidate_token, self.bootstrap_token):
            return None
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions[sid] = csrf
        return sid, csrf

    def get_session_csrf(self, sid: Optional[str]) -> Optional[str]:
        if not sid:
            return None
        with self._lock:
            return self._sessions.get(sid)


class _ManagementRequestHandler(BaseHTTPRequestHandler):
    server_version = f"AuraSproutUI/{__version__}"
    protocol_version = "HTTP/1.1"

    @property
    def ui_state(self) -> ManagementServerState:
        return self.server.ui_state  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        _LOG.debug("UI: " + format, *args)

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        if status >= 400 and not getattr(self, "_body_consumed", False):
            log_fn = _LOG.error if status >= 500 else _LOG.warning
            detail = (
                payload.get("detail")
                or payload.get("error")
                or payload.get("message")
                if isinstance(payload, dict)
                else payload
            )
            log_fn("API %s %s -> %s: %s", self.command, self.path, status, detail)
            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                content_len = 0
            if 0 < content_len <= 1024 * 1024:
                try:
                    self.rfile.read(content_len)
                    self._body_consumed = True
                except OSError:
                    pass
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, file_path: Path, content_type: str) -> None:
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self, max_bytes: int = 16 * 1024 * 1024) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ValueError("Invalid Content-Length header") from None
        self._body_consumed = True
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ValueError(f"JSON payload exceeds maximum allowed size ({max_bytes} bytes)")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object")
        return parsed

    def _read_raw_body(self, max_bytes: int = 256 * 1024 * 1024) -> bytes:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            self._body_consumed = True
            return b""
        if length > max_bytes:
            raise ValueError(f"Payload exceeds maximum allowed upload size ({max_bytes} bytes)")
        self._body_consumed = True
        return self.rfile.read(length)

    def _catalog_http_base_url(self) -> str:
        host_hdr = (self.headers.get("Host") or "").strip()
        if host_hdr and _is_loopback_host(host_hdr):
            return f"http://{host_hdr}/catalog"
        addr, port = self.server.server_address  # type: ignore[attr-defined]
        host_fmt = f"[{addr}]" if ":" in str(addr) else str(addr)
        return f"http://{host_fmt}:{port}/catalog"

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        filename: Optional[str] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if filename:
            safe_disp = filename.replace('"', "")
            self.send_header("Content-Disposition", f'attachment; filename="{safe_disp}"')
        self.end_headers()
        self.wfile.write(data)

    def _serve_hosted_catalog(self, path: str) -> bool:
        """Serve read-only static HTML portal, catalog.json, and `.apkg` bundles under `/catalog`."""
        st = self.ui_state
        catalog_base = self._catalog_http_base_url()

        if path in ("/catalog", "/catalog/", "/catalog/index.html"):
            st.catalog_manager.reload()
            html_doc = generate_catalog_html(st.catalog_manager.manifest, catalog_url=catalog_base)
            data = html_doc.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return True

        if path == "/catalog/catalog.json":
            st.catalog_manager.reload()
            manifest_dict = st.catalog_manager.manifest.to_dict()
            manifest_dict["baseUrl"] = catalog_base
            apps_block = manifest_dict.get("apps")
            if isinstance(apps_block, dict):
                for app_id, app_entry in apps_block.items():
                    if not isinstance(app_entry, dict):
                        continue
                    versions = app_entry.get("versions")
                    if isinstance(versions, dict):
                        for v_entry in versions.values():
                            if isinstance(v_entry, dict) and v_entry.get("bundleFilename"):
                                b_url = str(v_entry.get("bundleUrl") or "")
                                if not b_url.startswith(("http://", "https://")):
                                    v_entry["bundleUrl"] = (
                                        f"{catalog_base}/apps/{app_id}/{v_entry['bundleFilename']}"
                                    )
            self._send_json(200, manifest_dict)
            return True

        for prefix, root_dir in (
            ("/catalog/apps/", st.catalog_manager.apps_dir),
            ("/catalog/channels/", st.catalog_manager.channels_dir),
            ("/catalog/installers/", st.catalog_manager.catalog_dir / "installers"),
        ):
            if path.startswith(prefix):
                rel = path[len(prefix) :].lstrip("/")
                try:
                    target = validate_within_root(root_dir, rel)
                except ValueError:
                    self._send_json(
                        400, {"error": "BadRequest", "detail": "Invalid catalog asset path"}
                    )
                    return True
                if not target.exists() or not target.is_file():
                    self._send_json(
                        404, {"error": "NotFound", "detail": f"Catalog artifact not found: {rel}"}
                    )
                    return True
                ctype = (
                    "application/json; charset=utf-8"
                    if target.suffix.lower() == ".json"
                    else "application/octet-stream"
                )
                self._send_bytes(
                    200,
                    target.read_bytes(),
                    content_type=ctype,
                    filename=(target.name if target.suffix.lower() == ".apkg" else None),
                )
                return True

        return False

    def _check_origin_and_host(self) -> bool:
        host_hdr = self.headers.get("Host") or ""
        if host_hdr and not _is_loopback_host(host_hdr):
            self._send_json(403, {"error": "ForbiddenHost", "detail": "Loopback Host required"})
            return False

        origin = self.headers.get("Origin")
        if origin is not None:
            parsed = urllib.parse.urlsplit(origin)
            port = self.server.server_port  # type: ignore[attr-defined]
            allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
            if f"{parsed.scheme}://{parsed.netloc}".lower() not in allowed_origins:
                self._send_json(
                    403, {"error": "ForbiddenOrigin", "detail": f"Origin rejected: {origin}"}
                )
                return False
        return True

    def _authenticate_api(self) -> bool:
        cookie_hdr = self.headers.get("Cookie") or ""
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(cookie_hdr)
        except http.cookies.CookieError:
            jar = http.cookies.SimpleCookie()

        morsel = jar.get("aurasprout_session")
        sid = morsel.value if morsel is not None else None
        expected_csrf = self.ui_state.get_session_csrf(sid)
        if not expected_csrf:
            self._send_json(
                401, {"error": "Unauthorized", "detail": "Valid session cookie required"}
            )
            return False

        provided_csrf = self.headers.get("X-CSRF-Token") or ""
        if not hmac.compare_digest(provided_csrf, expected_csrf):
            self._send_json(
                403, {"error": "CsrfValidationFailed", "detail": "Invalid X-CSRF-Token"}
            )
            return False
        return True

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        # Strict loopback: no wildcard CORS headers
        self._send_json(405, {"error": "MethodNotAllowed"})

    def _dispatch(self, method: str) -> None:
        self._body_consumed = False
        if not self._check_origin_and_host():
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        # Static web assets
        if method == "GET" and path in ("/", "/index.html"):
            self._send_static(_STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return
        if method == "GET" and path == "/app.js":
            self._send_static(_STATIC_DIR / "app.js", "application/javascript; charset=utf-8")
            return
        if method == "GET" and path == "/aurasprout.ico":
            self._send_static(_STATIC_DIR / "aurasprout.ico", "image/x-icon")
            return
        if method == "GET" and path == "/aurasprout.png":
            self._send_static(_STATIC_DIR / "aurasprout.png", "image/png")
            return

        # Public health & hosted static HTTP catalog
        if method == "GET" and path in ("/api/health", "/api/v1/health"):
            self._send_json(
                200,
                {
                    "status": "Healthy",
                    "version": __version__,
                    "nodeId": self.ui_state.node_id,
                    "logFile": str(resolve_role_log_file(self.ui_state.paths, role="ui")),
                },
            )
            return

        if method == "GET" and (path == "/catalog" or path.startswith("/catalog/")):
            if not self._serve_hosted_catalog(path):
                self._send_json(
                    404, {"error": "NotFound", "detail": f"Catalog route not found: {path}"}
                )
            return

        if method == "POST" and path == "/api/v1/auth/session":
            try:
                body = self._read_json()
            except ValueError as exc:
                self._send_json(400, {"error": "BadRequest", "detail": str(exc)})
                return
            issued = self.ui_state.issue_session(str(body.get("token") or ""))
            if issued is None:
                self._send_json(401, {"error": "Unauthorized", "detail": "Invalid bootstrap token"})
                return
            sid, csrf = issued
            cookie_val = f"aurasprout_session={sid}; HttpOnly; SameSite=Strict; Path=/"
            self._send_json(
                200,
                {"authenticated": True, "csrfToken": csrf},
                extra_headers={"Set-Cookie": cookie_val},
            )
            return

        if not self._authenticate_api():
            return

        try:
            self._route_authenticated(method, path, query)
        except KeyError as exc:
            self._send_json(404, {"error": "NotFound", "detail": str(exc)})
        except FileNotFoundError as exc:
            self._send_json(404, {"error": "NotFound", "detail": str(exc)})
        except PermissionError as exc:
            self._send_json(409, {"error": "Conflict", "detail": str(exc)})
        except ValueError as exc:
            from aurasprout.catalog.manager import ReleaseIdCollisionError

            if isinstance(exc, ReleaseIdCollisionError):
                self._send_json(
                    409,
                    {
                        "error": "ReleaseIdCollision",
                        "candidateId": exc.candidate_id,
                        "detail": str(exc),
                    },
                )
            else:
                self._send_json(400, {"error": "BadRequest", "detail": str(exc)})
        except Exception as exc:
            _LOG.exception("Unhandled Management UI error on %s %s", method, path)
            self._send_json(500, {"error": "InternalError", "detail": str(exc)})

    def _route_authenticated(self, method: str, path: str, query: Dict[str, List[str]]) -> None:
        st = self.ui_state

        if method == "GET" and path == "/api/v1/apps":
            apps = [rec.to_summary_dict() for rec in st.registry.list_all()]
            self._send_json(200, {"apps": apps})
            return

        if method == "POST" and path == "/api/v1/self/restart":
            body = self._read_json()
            dry_run = bool(body.get("dryRun", False))
            if not dry_run:
                import subprocess
                import sys

                from aurasprout.contracts.paths import windowless_creationflags
                from aurasprout.installer.autostart import resolve_windowless_python

                py_exe = Path(sys.executable).resolve()
                if os.name == "nt":
                    pyw = resolve_windowless_python(py_exe)
                    if pyw is not None:
                        py_exe = pyw
                launch_cmd = [
                    str(py_exe),
                    "-m",
                    "aurasprout",
                    "--cell-root",
                    str(st.paths.cell_root),
                    "--user-root",
                    str(st.paths.user_root),
                    "desktop",
                ]
                relaunch_py = (
                    "import subprocess, time; time.sleep(0.8); "
                    f"subprocess.Popen({launch_cmd!r}, shell=False, creationflags={windowless_creationflags()!r})"
                )
                kwargs: Dict[str, Any] = {
                    "shell": False,
                    "creationflags": windowless_creationflags(),
                }
                subprocess.Popen([str(py_exe), "-c", relaunch_py], **kwargs)

                def _delayed_exit() -> None:
                    time.sleep(0.3)
                    os._exit(0)

                threading.Thread(target=_delayed_exit, daemon=True).start()
            self._send_json(202, {"restarting": True, "dryRun": dry_run})
            return

        if method == "POST" and path == "/api/v1/apps/install/preflight":
            body = self._read_json()
            plan = st.preflight_install(body)
            self._send_json(200, plan)
            return

        if method == "POST" and path == "/api/v1/apps/install":
            body = self._read_json()
            is_async = bool(body.get("async")) or (query.get("async") == ["1"])
            if is_async:
                job = st.start_install_job(body)
                self._send_json(202, job)
                return
            summary = st._perform_install(body)
            self._send_json(200, summary)
            return

        if method == "GET" and path == "/api/v1/apps/install-jobs":
            self._send_json(
                200,
                {
                    "jobs": st.list_install_jobs(),
                    "restartRequired": bool(st._restart_required_version),
                    "restartVersion": st._restart_required_version,
                },
            )
            return

        if method == "GET" and path.startswith("/api/v1/apps/install-jobs/"):
            job_id = path[len("/api/v1/apps/install-jobs/") :].strip("/")
            job = st.get_install_job(job_id)
            if job is None:
                raise KeyError(f"Install job {job_id!r} not found")
            self._send_json(200, job)
            return

        if path.startswith("/api/v1/apps/"):
            rest = path[len("/api/v1/apps/") :]
            if rest.endswith("/rollback") and method == "POST":
                app_id = validate_identifier(rest[: -len("/rollback")], "appId")
                body = self._read_json()
                rec = st.installer.rollback_app(
                    app_id,
                    target_version=body.get("version"),
                )
                self._send_json(200, rec.to_summary_dict())
                return
            if rest.endswith("/launch") and method == "POST":
                app_id = rest[: -len("/launch")]
                body = self._read_json()
                raw_port = body.get("port")
                port_val = int(raw_port) if raw_port is not None and str(raw_port).strip() else None
                raw_args = body.get("extraArgs")
                if isinstance(raw_args, list):
                    extra_args = [str(a) for a in raw_args if str(a).strip()]
                elif isinstance(raw_args, str) and raw_args.strip():
                    extra_args = split_command_tokens(raw_args)
                else:
                    extra_args = None
                proc_st = st.supervisor.start_app_entrypoint(
                    app_id=app_id,
                    entrypoint_name=body.get("entrypointName"),
                    port=port_val,
                    extra_args=extra_args,
                )
                self._send_json(
                    200,
                    {
                        "appId": app_id,
                        "launched": proc_st is not None,
                        "pid": proc_st.pid if proc_st else None,
                        "processId": proc_st.instance_id if proc_st else None,
                    },
                )
                return
            if "/services/" in rest and method == "POST":
                svc_app_part, svc_tail = rest.split("/services/", 1)
                app_id = validate_identifier(svc_app_part, "appId")
                for action in ("start", "stop", "restart"):
                    suffix = f"/{action}"
                    if svc_tail.endswith(suffix):
                        mas_id = validate_identifier(svc_tail[: -len(suffix)], "masId")
                        body = self._read_json()
                        if action == "stop":
                            force = bool(body.get("force", False))
                            live = st.supervisor.get_service_live_state(app_id, mas_id)
                            if live is not None:
                                st.supervisor.stop_process(live["processId"], force=force)
                                stopped = True
                            else:
                                stopped = st.supervisor.stop_service(mas_id, force=force)
                            self._send_json(
                                200,
                                {
                                    "appId": app_id,
                                    "masId": mas_id,
                                    "stopped": stopped,
                                    "process": st.supervisor.get_service_live_state(app_id, mas_id),
                                },
                            )
                            return
                        raw_port = body.get("port")
                        port_val = (
                            int(raw_port)
                            if raw_port is not None and str(raw_port).strip()
                            else None
                        )
                        allow_local = bool(body.get("allowLocalOverride", False))
                        if action == "restart":
                            live = st.supervisor.get_service_live_state(app_id, mas_id)
                            if live is not None and live.get("state") == "Running":
                                st.supervisor.stop_process(live["processId"], force=False)
                        proc_st = st.supervisor.start_installed_service(
                            app_id=app_id,
                            mas_id=mas_id,
                            allow_local_override=allow_local,
                            port=port_val,
                        )
                        self._send_json(
                            200,
                            {
                                "appId": app_id,
                                "masId": mas_id,
                                "started": True,
                                "process": st.supervisor.get_process(proc_st.instance_id),
                            },
                        )
                        return
            if "/" not in rest:
                app_id = rest
                if method == "GET":
                    details = st.installer.get_app_details(app_id)
                    for svc in details.get("services") or []:
                        live = st.supervisor.get_service_live_state(app_id, str(svc.get("masId", "")))
                        svc["running"] = bool(live and live.get("state") == "Running")
                        svc["liveState"] = live.get("state") if live else svc.get("state", "Stopped")
                        svc["pid"] = live.get("pid") if live else None
                        svc["processId"] = live.get("processId") if live else None
                        svc["uptimeSeconds"] = live.get("uptimeSeconds") if live else None
                        svc["exitCode"] = live.get("exitCode") if live else None
                        svc["allowLocalOverride"] = (
                            bool(live.get("allowLocalOverride")) if live else False
                        )
                    self._send_json(200, details)
                    return
                if method == "DELETE":
                    removed = st.installer.uninstall_app(app_id)
                    self._send_json(200, {"appId": app_id, "uninstalled": removed})
                    return

        if method == "GET" and path == "/api/v1/processes":
            app_filter = query.get("appId", [None])[0]
            state_filter = query.get("state", [None])[0]
            self._send_json(
                200,
                {"processes": st.supervisor.list_processes(app_id=app_filter, state=state_filter)},
            )
            return

        if method == "POST" and path == "/api/v1/processes/clear":
            body = self._read_json()
            cleared = st.supervisor.clear_exited_processes(app_id=body.get("appId"))
            self._send_json(200, {"cleared": cleared})
            return

        if path.startswith("/api/v1/processes/"):
            rest = path[len("/api/v1/processes/") :]
            if method == "GET" and rest.endswith("/logs"):
                proc_id = validate_identifier(rest[: -len("/logs")], "processId")
                tail_raw = query.get("tail", ["200"])[0]
                self._send_json(200, st.supervisor.get_process_logs(proc_id, tail=int(tail_raw)))
                return
            if method == "POST" and rest.endswith("/stop"):
                proc_id = validate_identifier(rest[: -len("/stop")], "processId")
                body = self._read_json()
                res = st.supervisor.stop_process(proc_id, force=bool(body.get("force", False)))
                self._send_json(200, res)
                return
            if method == "POST" and rest.endswith("/restart"):
                proc_id = validate_identifier(rest[: -len("/restart")], "processId")
                restarted = st.supervisor.restart_process(proc_id)
                self._send_json(200, st.supervisor.get_process(restarted.instance_id))
                return

        if method == "GET" and path == "/api/v1/catalog":
            q = query.get("q", [None])[0]
            channel = query.get("channel", [None])[0]
            source_filter = query.get("source", [None])[0]
            st.catalog_manager.reload()
            seen: Dict[str, Dict[str, Any]] = {}

            def _ver_key(v_str: Optional[str]) -> tuple:
                parts = []
                for tok in str(v_str or "0").replace("-", ".").split("."):
                    parts.append((0, int(tok)) if tok.isdigit() else (1, tok))
                return tuple(parts)

            def _serialize_catalog_app(app_obj: Any, v_entry: Any, src_label: str) -> Dict[str, Any]:
                vers = []
                for ve in sorted(
                    app_obj.versions.values(),
                    key=lambda item: _ver_key(item.version),
                    reverse=True,
                ):
                    vers.append(
                        {
                            "version": ve.version,
                            "channel": ve.channel,
                            "bundleSha256": ve.bundle_sha256,
                            "sizeBytes": ve.bundle_size_bytes,
                            "gitUrl": ve.git_url,
                            "gitBranch": ve.git_ref,
                            "gitCommit": ve.git_commit_sha,
                            "changelog": ve.changelog,
                            "defaultPort": ve.default_port,
                        }
                    )
                return {
                    "appId": app_obj.app_id,
                    "name": app_obj.name,
                    "displayName": app_obj.display_name,
                    "description": app_obj.description,
                    "latestVersion": v_entry.version if v_entry else app_obj.latest_version,
                    "channel": v_entry.channel if v_entry else app_obj.channel,
                    "channels": sorted({ve.channel for ve in app_obj.versions.values()})
                    or [app_obj.channel],
                    "bundleSha256": v_entry.bundle_sha256 if v_entry else None,
                    "tags": list(app_obj.tags),
                    "source": src_label,
                    "versions": vers,
                }

            if not source_filter or source_filter == "local":
                for app in st.catalog_manager.list_apps(query=q, channel=channel):
                    v_entry = app.get_version(channel=channel)
                    seen[app.app_id] = _serialize_catalog_app(app, v_entry, "local")

            source_errors: List[Dict[str, str]] = []
            if source_filter != "local":
                for src_item in st.sources_registry.list_sources():
                    if source_filter and src_item["url"] != source_filter:
                        continue
                    try:
                        remote_manifest = st.catalog_manager.fetch_remote_manifest(
                            src_item["url"],
                            branch=src_item.get("branch"),
                        )
                    except Exception as exc:
                        is_empty_local_catalog = isinstance(exc, FileNotFoundError) and (
                            not src_item["url"].startswith(("http://", "https://", "git+"))
                            and Path(src_item["url"]).resolve() == st.paths.catalog_dir.resolve()
                        )
                        if is_empty_local_catalog:
                            _LOG.debug(
                                "Local catalog directory not initialized yet (%s): %s",
                                src_item["url"],
                                exc,
                            )
                        else:
                            _LOG.warning(
                                "Failed to load catalog source %s: %s",
                                src_item["url"],
                                exc,
                                exc_info=True,
                            )
                            source_errors.append({"url": src_item["url"], "error": str(exc)})
                        continue
                    for app in remote_manifest.apps.values():
                        v_entry = app.get_version(channel=channel)
                        if channel and (v_entry is None or v_entry.channel != channel):
                            continue
                        cand_ver = v_entry.version if v_entry else app.latest_version
                        if app.app_id in seen and _ver_key(cand_ver) <= _ver_key(
                            seen[app.app_id].get("latestVersion")
                        ):
                            continue
                        if q:
                            hay = " ".join(
                                [app.app_id, app.name, app.display_name, app.description, *app.tags]
                            ).lower()
                            if q.lower() not in hay:
                                continue
                        seen[app.app_id] = _serialize_catalog_app(app, v_entry, src_item["url"])
            self._send_json(200, {"apps": list(seen.values()), "errors": source_errors})
            return

        if path == "/api/v1/catalog/sources":
            if method == "GET":
                self._send_json(
                    200,
                    {"sources": st.sources_registry.list_sources()},
                )
                return
            if method == "POST":
                body = self._read_json()
                src = st.sources_registry.attach_source(
                    url=str(body["url"]),
                    label=str(body.get("label") or body["url"]),
                    set_default=bool(body.get("isDefault", False)),
                    branch=body.get("branch"),
                    kind=body.get("kind"),
                )
                _LOG.info(
                    "Attached catalog source %s (label=%s, branch=%s)",
                    src.get("url"),
                    src.get("label"),
                    src.get("branch"),
                )
                self._send_json(200, src)
                return
            if method == "DELETE":
                target_url = query.get("url", [None])[0]
                if not target_url:
                    body = self._read_json()
                    target_url = body.get("url")
                if not target_url:
                    raise ValueError(
                        "Provide 'url' query param or JSON body to remove a catalog source"
                    )
                removed = st.sources_registry.remove_source(str(target_url))
                self._send_json(200, {"url": str(target_url), "removed": removed})
                return

        if method == "GET" and path == "/api/v1/tray/settings":
            from aurasprout.ui.tray import TraySettingsStore, is_tray_running

            store = TraySettingsStore(st.paths)
            pid = is_tray_running(st.paths)
            self._send_json(
                200,
                {
                    "running": pid is not None,
                    "pid": pid,
                    "settings": store.load_settings(),
                    "state": store.load_state(),
                },
            )
            return

        if method == "POST" and path == "/api/v1/tray/settings":
            from aurasprout.ui.tray import (
                TraySettingsStore,
                apply_login_autostart,
                ensure_tray_running,
                is_tray_running,
                stop_running_tray,
            )

            body = self._read_json()
            store = TraySettingsStore(st.paths)
            if "autoStartOnLogin" in body and body["autoStartOnLogin"] is not None:
                apply_login_autostart(bool(body["autoStartOnLogin"]))
            saved = store.save_settings(body)
            if body.get("stopTray"):
                stop_running_tray(st.paths)
            elif body.get("startTray") or saved.get("autoStartOnDesktop"):
                ensure_tray_running(st.paths)
            pid = is_tray_running(st.paths)
            self._send_json(
                200,
                {
                    "running": pid is not None,
                    "pid": pid,
                    "settings": saved,
                    "state": store.load_state(),
                },
            )
            return

        if method == "POST" and path == "/api/v1/tray/sync":
            from aurasprout.ui.tray import SproutTrayAgent

            tray_state = SproutTrayAgent(
                paths=st.paths,
                catalog_manager=st.catalog_manager,
                sources_registry=st.sources_registry,
                apps_registry=st.registry,
            ).sync_and_notify()
            self._send_json(200, {"state": tray_state})
            return

        if method == "GET" and path == "/api/v1/catalog/sync-status":
            self._send_json(200, st.get_sync_status())
            return

        if method == "POST" and path == "/api/v1/catalog/sync":
            body = self._read_json()
            res = st.sync_all_catalogs(
                source=body.get("source"),
                branch=body.get("branch"),
                refresh=bool(body.get("refresh", True)),
            )
            self._send_json(200, res)
            return

        if method == "POST" and path == "/api/v1/catalog/pull":
            body = self._read_json()
            source = body.get("source")
            branch = body.get("branch")
            pulled_local: Optional[Dict[str, Any]] = None
            if source or (st.catalog_manager.catalog_dir / ".git").is_dir():
                pulled_local = st.catalog_manager.pull_git(source=source, branch=branch)

            synced_sources: List[Dict[str, Any]] = []
            for src_item in st.sources_registry.list_sources():
                if src_item.get("kind") == "git" or (source and src_item.get("url") == source):
                    try:
                        man = st.catalog_manager.fetch_remote_manifest(
                            src_item["url"],
                            branch=branch or src_item.get("branch"),
                            refresh=True,
                        )
                        synced_sources.append(
                            {
                                "url": src_item["url"],
                                "appCount": len(man.apps),
                                "apps": sorted(man.apps.keys()),
                            }
                        )
                    except Exception as exc:
                        synced_sources.append({"url": src_item["url"], "error": str(exc)})
            self._send_json(
                200,
                {
                    "pulledLocal": pulled_local,
                    "syncedSources": synced_sources,
                },
            )
            return

        if method == "POST" and path == "/api/v1/catalog/git-push":
            body = self._read_json()
            res = st.catalog_manager.push_git(
                remote_url=body.get("remoteUrl"),
                branch=body.get("branch"),
                commit_message=body.get("commitMessage"),
            )
            self._send_json(200, res)
            return

        if method == "POST" and path == "/api/v1/catalog/publish":
            ctype = (
                (self.headers.get("Content-Type") or "application/json")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            ch = str(query.get("channel", ["stable"])[0] or "stable")
            raw_fname = query.get("filename", [None])[0] or self.headers.get("X-Filename")
            fname = Path(str(raw_fname)).name if raw_fname else None

            if ctype in ("application/octet-stream", "application/zip", "application/x-gzip"):
                raw_bytes = self._read_raw_body()
                ver_entry = st.catalog_manager.publish_package(
                    raw_bytes,
                    channel=ch,
                    filename=fname or "package.apkg",
                )
            elif ctype == "multipart/form-data":
                full_ctype = self.headers.get("Content-Type") or ""
                raw_bytes = self._read_raw_body()
                msg = BytesParser(policy=email_policy).parsebytes(
                    b"Content-Type: "
                    + full_ctype.encode("latin-1")
                    + b"\r\nMIME-Version: 1.0\r\n\r\n"
                    + raw_bytes
                )
                pkg_bytes: Optional[bytes] = None
                for part in msg.iter_parts():
                    disp_name = part.get_param("name", header="content-disposition")
                    part_fname = part.get_filename()
                    if disp_name == "channel":
                        ch = part.get_content().strip() or ch
                    elif part_fname or disp_name in ("package", "file"):
                        payload = part.get_payload(decode=True)
                        if isinstance(payload, bytes):
                            pkg_bytes = payload
                            if part_fname and not fname:
                                fname = Path(str(part_fname)).name
                if not pkg_bytes:
                    raise ValueError("Multipart upload missing 'package' or 'file' payload")
                ver_entry = st.catalog_manager.publish_package(
                    pkg_bytes,
                    channel=ch,
                    filename=fname or "package.apkg",
                )
            else:
                body = self._read_json()
                ch = str(body.get("channel") or ch or "stable")
                if body.get("packageBase64"):
                    decoded = base64.b64decode(str(body["packageBase64"]), validate=True)
                    body_fname = body.get("filename")
                    safe_body_fname = Path(str(body_fname)).name if body_fname else None
                    ver_entry = st.catalog_manager.publish_package(
                        decoded,
                        channel=ch,
                        filename=safe_body_fname or fname or "package.apkg",
                    )
                elif body.get("gitUrl"):
                    ver_entry = st.catalog_manager.publish_git_app(
                        str(body["gitUrl"]),
                        branch=body.get("branch"),
                        channel=ch,
                        changelog=body.get("changelog") or "",
                        release_id=body.get("releaseId"),
                        track=body.get("track"),
                    )
                elif body.get("packagePath"):
                    pkg_path = Path(str(body["packagePath"])).resolve()
                    if pkg_path.is_dir():
                        ver_entry = st.catalog_manager.publish_source_directory(
                            pkg_path,
                            channel=ch,
                            release_id=body.get("releaseId"),
                            track=body.get("track"),
                        )
                    else:
                        ver_entry = st.catalog_manager.publish_package(
                            pkg_path,
                            channel=ch,
                            release_id=body.get("releaseId"),
                            track=body.get("track"),
                        )
                else:
                    raise ValueError(
                        "Provide 'packagePath', 'gitUrl', 'packageBase64', or binary upload body"
                    )

            # Find published catalog entry
            published_app = None
            rel_key = ver_entry.effective_release_id
            for app in st.catalog_manager.manifest.apps.values():
                if (
                    rel_key in app.versions
                    and app.versions[rel_key].computed_fingerprint == ver_entry.computed_fingerprint
                ):
                    published_app = app
                    break
            if published_app is None:
                raise RuntimeError("Published entry missing from catalog manifest")
            self._send_json(
                200,
                {
                    "appId": published_app.app_id,
                    "name": published_app.name,
                    "displayName": published_app.display_name,
                    "description": published_app.description,
                    "latestVersion": published_app.latest_version,
                    "releaseId": rel_key,
                    "sourceFingerprint": ver_entry.computed_fingerprint,
                    "channel": published_app.channel,
                    "bundleSha256": ver_entry.bundle_sha256,
                    "tags": list(published_app.tags),
                },
            )
            return

        if method == "GET" and path == "/api/v1/catalog/updates":
            app_filter = query.get("appId", [None])[0]
            updates = st.catalog_manager.check_updates(app_id=app_filter)
            self._send_json(200, {"updates": updates})
            return

        if (
            method == "DELETE"
            and path.startswith("/api/v1/catalog/apps/")
            and "/" not in path[len("/api/v1/catalog/apps/") :]
        ):
            app_id = validate_identifier(path[len("/api/v1/catalog/apps/") :], "appId")
            removed = st.catalog_manager.delete_app(app_id)
            self._send_json(200, {"appId": app_id, "removed": removed})
            return

        if method == "POST" and path == "/api/v1/catalog/build-site":
            body = self._read_json()
            title = str(
                body.get("title") or st.catalog_manager.manifest.catalog_name or "AuraSprout Catalog"
            )
            html_path = st.catalog_manager.build_static_site(title=title)
            self._send_json(
                200,
                {"htmlPath": str(html_path), "catalogDir": str(st.catalog_manager.catalog_dir)},
            )
            return

        if (
            method == "GET"
            and path.startswith("/api/v1/catalog/apps/")
            and path.endswith("/download")
        ):
            app_id = validate_identifier(
                path[len("/api/v1/catalog/apps/") : -len("/download")], "appId"
            )
            ver = query.get("version", [None])[0]
            ch = query.get("channel", [None])[0]
            st.catalog_manager.reload()
            bundle_path = st.catalog_manager.get_bundle_path(app_id, version=ver, channel=ch)
            if bundle_path is not None:
                self._send_bytes(
                    200,
                    bundle_path.read_bytes(),
                    content_type="application/octet-stream",
                    filename=bundle_path.name,
                )
                return
            for src_item in st.sources_registry.list_sources():
                try:
                    with tempfile.TemporaryDirectory(prefix="aurasprout_api_dl_") as tmp_dl:
                        dl_path, _ = st.catalog_manager.download_verified_package(
                            source=src_item["url"],
                            app_id=app_id,
                            version=ver,
                            channel=ch,
                            dest_dir=Path(tmp_dl),
                            branch=src_item.get("branch"),
                        )
                        self._send_bytes(
                            200,
                            dl_path.read_bytes(),
                            content_type="application/octet-stream",
                            filename=dl_path.name,
                        )
                        return
                except (KeyError, FileNotFoundError):
                    continue
            raise KeyError(f"Bundle for application {app_id!r} not found")

        if method == "GET" and path == "/api/v1/volunteer":
            items: List[Dict[str, Any]] = []
            for app in st.registry.list_all():
                for svc in app.services:
                    lease = st.lease_manager.get_lease(svc.mas_id, active_only=False)
                    items.append(
                        {
                            "masId": svc.mas_id,
                            "mode": svc.mode,
                            "volunteerEnabled": bool(svc.volunteer_enabled),
                            "state": lease.get("state", svc.state) if lease else svc.state,
                            "holderNodeId": lease.get("holderNodeId") if lease else None,
                            "holderUser": lease.get("holderUser") if lease else None,
                            "fencingToken": lease.get("fencingToken") if lease else None,
                            "activitySummary": lease.get("activitySummary") if lease else None,
                            "progressPct": lease.get("progressPct") if lease else None,
                        }
                    )
            self._send_json(200, {"services": items})
            return

        if method == "POST" and path.startswith("/api/v1/volunteer/"):
            mas_id = path[len("/api/v1/volunteer/") :]
            body = self._read_json()
            enabled = bool(body["enabled"])
            svc_mode = "CellSingleton"
            matched_app = None
            for app in st.registry.list_all():
                for svc in app.services:
                    if svc.mas_id == mas_id:
                        svc_mode = svc.mode
                        svc.volunteer_enabled = enabled if svc_mode != "LocalOnly" else False
                        matched_app = app
            if matched_app is None:
                raise KeyError(f"Service {mas_id!r} does not belong to any installed application")
            st.registry.register(matched_app)
            lease = st.lease_manager.set_volunteer_enabled(
                mas_id=mas_id,
                enabled=enabled,
                mode=svc_mode,
            )
            self._send_json(
                200,
                {
                    "masId": mas_id,
                    "mode": svc_mode,
                    "volunteerEnabled": bool(lease.get("volunteerEnabled", False)),
                    "state": str(lease.get("state", "Standby")),
                    "holderNodeId": lease.get("holderNodeId"),
                    "holderUser": lease.get("holderUser"),
                    "fencingToken": lease.get("fencingToken"),
                    "activitySummary": lease.get("activitySummary"),
                    "progressPct": lease.get("progressPct"),
                },
            )
            return

        if method == "GET" and path == "/api/v1/conflicts":
            self._send_json(200, {"conflicts": st.lease_manager.list_conflicts()})
            return

        if method == "POST" and path.startswith("/api/v1/conflicts/") and path.endswith("/resolve"):
            cid = path[len("/api/v1/conflicts/") : -len("/resolve")]
            body = self._read_json()
            resolved = st.lease_manager.resolve_conflict(cid, str(body["action"]))
            self._send_json(
                200,
                {
                    "masId": resolved["masId"],
                    "mode": str(resolved.get("mode", "CellSingleton")),
                    "volunteerEnabled": bool(resolved.get("volunteerEnabled", False)),
                    "state": str(resolved.get("state", "Standby")),
                    "holderNodeId": resolved.get("holderNodeId"),
                    "holderUser": resolved.get("holderUser"),
                    "fencingToken": resolved.get("fencingToken"),
                    "activitySummary": resolved.get("activitySummary"),
                    "progressPct": resolved.get("progressPct"),
                },
            )
            return

        if method == "GET" and path == "/api/v1/runtimes":
            runtimes: List[Dict[str, Any]] = []
            for env in st.mvenv_manager.discover_interpreters(
                probe_capabilities=True, use_cache=True
            ):
                caps: Dict[str, str] = {}
                if env.capabilities is not None:
                    caps = {
                        "hasPip": str(env.capabilities.has_pip),
                        "hasVenv": str(env.capabilities.has_venv),
                        "hasTkinter": str(env.capabilities.has_tkinter),
                        "score": str(env.capabilities.composite_score),
                        "architecture": env.capabilities.architecture,
                    }
                runtimes.append(
                    {
                        "name": env.name,
                        "pythonExecutable": str(env.executable),
                        "version": env.version,
                        "isMvenv": False,
                        "capabilities": caps,
                    }
                )
            for rec in st.mvenv_manager.list_venvs():
                runtimes.append(
                    {
                        "name": rec.name,
                        "pythonExecutable": rec.python_path,
                        "version": rec.python_version,
                        "isMvenv": True,
                        "capabilities": {
                            "sovereign": str(rec.is_sovereign),
                            "packages": str(len(rec.packages)),
                        },
                    }
                )
            self._send_json(200, {"runtimes": runtimes})
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs":
            body = self._read_json()
            name = validate_identifier(str(body.get("name") or ""), "name")
            raw_pkgs = body.get("packages")
            if isinstance(raw_pkgs, str):
                pkgs = [p.strip() for p in raw_pkgs.replace(",", " ").split() if p.strip()]
            elif isinstance(raw_pkgs, list):
                pkgs = [str(p).strip() for p in raw_pkgs if str(p).strip()]
            else:
                pkgs = None
            req = MvenvCreateRequest(
                name=name,
                base_python=str(body["basePython"]).strip() if body.get("basePython") else None,
                packages=pkgs,
                sovereign=bool(body.get("sovereign", True)),
                force=bool(body.get("force", False)),
                python_spec=str(body["pythonSpec"]).strip() if body.get("pythonSpec") else None,
                adapter=str(body.get("adapter") or "all").strip(),
            )
            rec = st.mvenv_manager.create_venv(req)
            self._send_json(
                200,
                {
                    "name": rec.name,
                    "pythonExecutable": rec.python_path,
                    "version": rec.python_version,
                    "isMvenv": True,
                    "sovereign": rec.is_sovereign,
                },
            )
            return

        if method == "GET" and path == "/api/v1/runtimes/graph":
            from aurasprout.catalog.models import MvenvProfileSpec
            from aurasprout.catalog.sources import CatalogSourcesRegistry

            profiles: Dict[str, MvenvProfileSpec] = dict(
                st.catalog_manager.list_mvenv_profiles()
            )
            profile_sources: Dict[str, str] = {
                name: str(st.catalog_manager.catalog_dir) for name in profiles
            }
            explicit_source = query.get("source", [""])[0].strip()
            do_refresh = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
            sources_to_scan: List[str] = []
            if explicit_source:
                sources_to_scan.append(explicit_source)
            elif do_refresh:
                src_reg = CatalogSourcesRegistry(st.paths)
                sources_to_scan.extend(s.url for s in src_reg.list_enabled())

            for src_url in sources_to_scan:
                try:
                    manifest = st.catalog_manager.fetch_remote_manifest(
                        src_url, refresh=True
                    )
                    mv_map = (
                        manifest.custom.get("mvenvs")
                        if isinstance(manifest.custom, dict)
                        else {}
                    )
                    if isinstance(mv_map, dict):
                        for mv_name in mv_map:
                            prof = st.catalog_manager.resolve_mvenv_profile(
                                src_url, mv_name, manifest=manifest, refresh=False
                            )
                            if prof is not None:
                                profiles[prof.name] = prof
                                profile_sources[prof.name] = src_url
                except (OSError, ValueError, RuntimeError):
                    continue

            graph = st.installer.get_mvenv_graph(catalog_profiles=profiles or None)
            for item in graph.get("availableProfiles", []):
                if item.get("name") in profile_sources:
                    item["source"] = profile_sources[item["name"]]
            self._send_json(200, graph)
            return

        if method == "POST" and path == "/api/v1/runtimes/pip-audit/start":
            self._send_json(202, st.start_pip_audit())
            return

        if method == "GET" and path == "/api/v1/runtimes/pip-audit/status":
            self._send_json(200, st.get_pip_audit_status())
            return

        if method == "POST" and path == "/api/v1/runtimes/pip-audit/cancel":
            self._send_json(200, st.cancel_pip_audit())
            return

        if method == "POST" and path == "/api/v1/runtimes/pip-audit/remove":
            body = self._read_json()
            scope = str(body.get("scope") or "single").strip().lower()
            app_name = str(body.get("appName") or "").strip() or None
            venv_path = str(body.get("venvPath") or "").strip() or None
            allow_managed = bool(body.get("allowManaged", False))
            res = st.remove_pip_audit_installs(
                scope=scope,
                app_name=app_name,
                venv_path=venv_path,
                allow_managed=allow_managed,
            )
            self._send_json(200, res)
            return

        if method == "GET" and path == "/api/v1/runtimes/doctor":
            raw_app = query.get("app", [None])[0]
            app_name = str(raw_app).strip() if raw_app and str(raw_app).strip() else None
            raw_offline = (query.get("offline", [""])[0] or "").strip().lower()
            offline: Optional[bool]
            if raw_offline in ("1", "true", "yes"):
                offline = True
            elif raw_offline in ("0", "false", "no"):
                offline = False
            else:
                offline = None
            report = run_doctor(
                paths=st.paths,
                mvenv_manager=st.mvenv_manager,
                catalog_manager=st.catalog_manager,
                sources_registry=st.sources_registry,
                registry=st.registry,
                app_name=app_name,
                offline=offline,
            )
            self._send_json(200, report.to_dict())
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs/gc":
            body = self._read_json()
            raw_prof = body.get("profile_name")
            profile_name = (
                str(raw_prof).strip()
                if raw_prof is not None and str(raw_prof).strip()
                else None
            )
            raw_retain = body.get("retain_retired_count")
            if raw_retain is None:
                retain_retired: Optional[int] = None
            elif isinstance(raw_retain, bool):
                raise ValueError("retain_retired_count must be an integer")
            else:
                retain_retired = int(raw_retain)
            blocking = bool(body.get("blocking", False))
            results = st.installer.gc_mvenvs(
                profile_name,
                retain_retired_count=retain_retired,
                blocking=blocking,
            )
            self._send_json(200, {"results": results})
            return

        if (
            method == "POST"
            and path.startswith("/api/v1/runtimes/mvenvs/")
            and path.endswith("/rollback")
        ):
            from auraseed.mvenv.generations import ProfileLockBusyError

            mvenv_name = validate_identifier(
                path[len("/api/v1/runtimes/mvenvs/") : -len("/rollback")], "name"
            )
            body = self._read_json()
            raw_target = body.get("target_generation_id")
            target_gen_id = (
                str(raw_target).strip()
                if raw_target is not None and str(raw_target).strip()
                else None
            )
            raw_smoke = body.get("smoke_imports")
            if raw_smoke is None:
                smoke_imports: List[str] = []
            elif isinstance(raw_smoke, list):
                smoke_imports = [str(m).strip() for m in raw_smoke if str(m).strip()]
            else:
                raise ValueError("smoke_imports must be a list of module names")
            try:
                res = st.installer.rollback_mvenv(
                    mvenv_name,
                    target_generation_id=target_gen_id,
                    smoke_imports=smoke_imports,
                )
            except ProfileLockBusyError as exc:
                self._send_json(409, {"error": "Conflict", "detail": str(exc)})
                return
            self._send_json(200, res)
            return

        if method == "POST" and path == "/api/v1/logs/open":
            body = self._read_json()
            app_id_raw = str(body.get("appId") or "").strip()
            base_logs = st.paths.logs_dir.resolve()
            if app_id_raw:
                safe_app = validate_identifier(app_id_raw, "appId")
                target_dir = validate_within_root(base_logs, base_logs / "apps" / safe_app)
            else:
                target_dir = base_logs
            target_dir.mkdir(parents=True, exist_ok=True)
            opened = False
            try:
                import subprocess as _sp
                import sys as _sys

                if _sys.platform == "win32":
                    os.startfile(str(target_dir))  # type: ignore[attr-defined]
                    opened = True
                elif _sys.platform == "darwin":
                    _sp.Popen(["open", str(target_dir)], shell=False)
                    opened = True
                else:
                    _sp.Popen(["xdg-open", str(target_dir)], shell=False)
                    opened = True
            except OSError as exc:
                self._send_json(500, {"error": "OpenFailed", "detail": str(exc)})
                return
            self._send_json(200, {"opened": opened, "path": str(target_dir)})
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs/reconcile":
            relinked = st.installer.resolve_missing_mvenvs()
            self._send_json(200, {"relinkedApps": relinked, "count": len(relinked)})
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs/sync":
            body = self._read_json()
            name = validate_identifier(str(body.get("name") or "auracore"), "name")
            source = str(body.get("source") or "").strip() or None
            branch = str(body.get("branch") or "").strip() or None
            res = st.installer.sync_mvenv(name, source=source, branch=branch)
            self._send_json(200, res)
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs/relink":
            body = self._read_json()
            app_id = validate_identifier(str(body.get("appId") or ""), "appId")
            target_mvenv = validate_identifier(
                str(body.get("targetMvenv") or ""), "targetMvenv"
            )
            rec = st.installer.relink_app(app_id, target_mvenv)
            self._send_json(
                200,
                {
                    "appId": rec.app_id,
                    "mvenvName": rec.mvenv_name,
                    "pythonPath": rec.python_path,
                },
            )
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs/merge":
            body = self._read_json()
            sources = [
                validate_identifier(str(s), "sourceMvenv")
                for s in (body.get("sourceMvenvs") or [])
                if str(s).strip()
            ]
            target = validate_identifier(str(body.get("targetMvenv") or ""), "targetMvenv")
            repoint = bool(body.get("repointApps", True))
            res = st.mvenv_manager.merge_venvs(
                source_names=sources,
                target_name=target,
                delete_sources=bool(body.get("deleteSources", True)),
                repoint_apps=repoint,
                repoint_callback=st.installer.relink_app_mvenv if repoint else None,
            )
            self._send_json(200, res)
            return

        if (
            method == "POST"
            and path.startswith("/api/v1/runtimes/mvenvs/")
            and path.endswith("/verify")
        ):
            mvenv_name = validate_identifier(
                path[len("/api/v1/runtimes/mvenvs/") : -len("/verify")], "name"
            )
            res = st.mvenv_manager.verify_venv(mvenv_name)
            self._send_json(200, res)
            return

        if (
            method == "POST"
            and path.startswith("/api/v1/runtimes/mvenvs/")
            and path.endswith("/packages")
        ):
            mvenv_name = validate_identifier(
                path[len("/api/v1/runtimes/mvenvs/") : -len("/packages")], "name"
            )
            body = self._read_json()
            raw_pkgs = body.get("packages")
            if isinstance(raw_pkgs, str):
                pkgs = [p.strip() for p in raw_pkgs.replace(",", " ").split() if p.strip()]
            elif isinstance(raw_pkgs, list):
                pkgs = [str(p).strip() for p in raw_pkgs if str(p).strip()]
            else:
                pkgs = []
            ver = str(body.get("version") or "").strip() or None
            rec = st.mvenv_manager.update_venv(
                mvenv_name,
                packages=pkgs or None,
                version=ver,
                upgrade=bool(body.get("upgrade", True)),
            )
            self._send_json(
                200,
                {
                    "name": rec.name,
                    "version": getattr(rec, "version", "1.0.0"),
                    "packages": list(rec.packages),
                },
            )
            return

        if method == "POST" and path == "/api/v1/runtimes/mvenvs/prune":
            body = self._read_json()
            hours = float(body.get("hours", 24.0))
            pruned = st.mvenv_manager.prune_stale(hours=hours)
            self._send_json(200, {"pruned": pruned, "count": len(pruned)})
            return

        if (
            method == "GET"
            and path.startswith("/api/v1/runtimes/mvenvs/")
            and path.endswith("/packages")
        ):
            mvenv_name = validate_identifier(
                path[len("/api/v1/runtimes/mvenvs/") : -len("/packages")], "name"
            )
            match = next((r for r in st.mvenv_manager.list_venvs() if r.name == mvenv_name), None)
            if match is None:
                raise KeyError(f"MVenv {mvenv_name!r} not found")
            self._send_json(
                200,
                {
                    "name": match.name,
                    "pythonExecutable": match.python_path,
                    "version": match.python_version,
                    "sovereign": match.is_sovereign,
                    "packages": list(match.packages),
                },
            )
            return

        if method == "DELETE" and path.startswith("/api/v1/runtimes/mvenvs/"):
            from aurasprout.installer.mvenv_graph import check_delete_mvenv_plan

            mvenv_name = validate_identifier(path[len("/api/v1/runtimes/mvenvs/") :], "name")
            force = query.get("force", ["0"])[0] in ("1", "true", "yes")
            relink = query.get("relink", ["0"])[0] in ("1", "true", "yes")
            plan = check_delete_mvenv_plan(
                st.installer.registry, st.mvenv_manager, mvenv_name
            )
            relinked_apps: List[Dict[str, str]] = []
            if plan["dependents"]:
                if relink and plan["allResolvable"]:
                    for item in plan["resolutions"]:
                        st.installer.relink_app(item["appId"], item["toMvenv"])
                    relinked_apps = list(plan["resolutions"])
                elif not force:
                    self._send_json(
                        409,
                        {
                            "error": "SharedMvenvInUse",
                            "dependents": plan["dependents"],
                            "resolutions": plan["resolutions"],
                            "unresolved": plan["unresolved"],
                            "allResolvable": plan["allResolvable"],
                            "detail": (
                                f"MVenv {mvenv_name!r} is still used by: "
                                f"{', '.join(plan['dependents'])}"
                            ),
                        },
                    )
                    return
            removed = st.mvenv_manager.delete_venv(mvenv_name)
            if removed and not relinked_apps:
                relinked_apps = st.installer.resolve_missing_mvenvs()
            self._send_json(
                200,
                {
                    "name": mvenv_name,
                    "deleted": removed,
                    "relinkedApps": relinked_apps,
                },
            )
            return

        self._send_json(404, {"error": "NotFound", "detail": f"Unknown route {method} {path}"})


class _InProcessRequestAdapter:
    """In-memory adapter to invoke `_ManagementRequestHandler._route_authenticated` without TCP."""

    def __init__(
        self,
        ui_state: ManagementServerState,
        body: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.ui_state = ui_state
        self.headers: Dict[str, str] = {"Content-Type": "application/json"}
        self._body = body if body is not None else {}
        self.status: int = 200
        self.payload: Dict[str, Any] = {}

    def _read_json(self) -> Dict[str, Any]:
        return dict(self._body)

    def _read_raw_body(self) -> bytes:
        return json.dumps(self._body).encode("utf-8")

    def _send_json(self, status: int, data: Dict[str, Any]) -> None:
        self.status = int(status)
        self.payload = data
        if self.status >= 400:
            log_fn = _LOG.error if self.status >= 500 else _LOG.warning
            detail = (
                data.get("detail") or data.get("error") or data.get("message")
                if isinstance(data, dict)
                else data
            )
            log_fn(
                "API (in-process) %s %s -> %s: %s",
                getattr(self, "command", "?"),
                getattr(self, "path", "?"),
                self.status,
                detail,
            )

    def _send_bytes(
        self, status: int, data: bytes, content_type: str, headers: Optional[Dict[str, str]] = None
    ) -> None:
        self.status = int(status)
        self.payload = {"bytesLength": len(data), "contentType": content_type}


def dispatch_api_json(
    ui_state: ManagementServerState,
    method: str,
    raw_path: str,
    body: Optional[Dict[str, Any]] = None,
) -> tuple[int, Dict[str, Any]]:
    """Execute an `/api/v1/...` route in-process without opening a TCP socket."""
    parsed = urllib.parse.urlsplit(raw_path)
    path = urllib.parse.unquote(parsed.path)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    norm_method = (method or "GET").upper()

    if norm_method == "GET" and path in ("/api/health", "/api/v1/health"):
        return 200, {
            "status": "Healthy",
            "version": __version__,
            "nodeId": ui_state.node_id,
            "logFile": str(resolve_role_log_file(ui_state.paths, role="ui")),
        }

    adapter = _InProcessRequestAdapter(ui_state=ui_state, body=body)
    try:
        _ManagementRequestHandler._route_authenticated(adapter, norm_method, path, query)  # type: ignore[arg-type]
    except KeyError as exc:
        return 404, {"error": "NotFound", "detail": str(exc)}
    except FileNotFoundError as exc:
        return 404, {"error": "NotFound", "detail": str(exc)}
    except PermissionError as exc:
        return 409, {"error": "Conflict", "detail": str(exc)}
    except ValueError as exc:
        return 400, {"error": "BadRequest", "detail": str(exc)}
    except Exception as exc:
        _LOG.exception("Unhandled in-process Management UI error on %s %s", norm_method, path)
        return 500, {"error": "InternalError", "detail": str(exc)}
    return adapter.status, adapter.payload


class SproutManagementServer:
    """Tier 3 Loopback Management Web UI Server."""

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        state: Optional[ManagementServerState] = None,
    ) -> None:
        resolved_host = host or os.environ.get("AURASPROUT_UI_HOST") or "127.0.0.1"
        if not _is_loopback_host(resolved_host):
            raise ValueError(
                f"Tier 3 Management UI must bind strictly to loopback, got {resolved_host!r}"
            )
        raw_port = port if port is not None else int(os.environ.get("AURASPROUT_UI_PORT") or "0")
        self.host = resolved_host
        self.state = state or ManagementServerState()
        self._httpd = ThreadingHTTPServer((self.host, int(raw_port)), _ManagementRequestHandler)
        self._httpd.daemon_threads = True
        self._httpd.ui_state = self.state  # type: ignore[attr-defined]
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host_fmt}:{self.port}"

    @property
    def auth_url(self) -> str:
        return f"{self.base_url}/#{self.state.bootstrap_token}"

    @property
    def bootstrap_token(self) -> str:
        return self.state.bootstrap_token

    def start(self) -> "SproutManagementServer":
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                name="aurasprout-management-ui",
                daemon=True,
            )
            self._thread.start()
        self.state.start_auto_sync()
        return self

    def stop(self) -> None:
        self.state.stop_auto_sync()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "SproutManagementServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        del exc_type, exc_val, exc_tb
        self.stop()
