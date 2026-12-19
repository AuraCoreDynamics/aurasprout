"""Headless Shadow / Rogue Pip-Install Audit & Safe Remediation Service.

Directly inspects ``site-packages`` directories (``*.dist-info/METADATA``,
``direct_url.json``, ``*.egg-link``, and editable ``.pth`` files) across all
discovered virtual environments and AuraSprout MVenvs without shelling out to
``pip list``, so audits are fast and work even when ``pip`` is absent.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlparse

from auraseed.mvenv.manager import MvenvManager

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.installer.registry import InstalledAppsRegistry

_LOG = logging.getLogger(__name__)

__all__ = [
    "CancelToken",
    "PipAuditReport",
    "PipInstallFinding",
    "ProgressCallback",
    "RemovalBatchResult",
    "RemovalItemResult",
    "audit_pip_installs",
    "audit_shadow_installs",
    "collect_catalog_app_names",
    "discover_candidate_venvs",
    "find_site_packages_dirs",
    "find_venv_python",
    "get_active_interpreter_prefix",
    "is_active_interpreter",
    "normalize_package_name",
    "remove_pip_installs",
    "remove_shadow_install",
    "remove_shadow_installs",
]

_PEP503_RE = re.compile(r"[-_.]+")
_EDITABLE_PTH_RE = re.compile(
    r"^__editable__(?:\.|___)(?P<name>[A-Za-z0-9._-]+?)(?:-(?P<ver>[0-9][A-Za-z0-9.+!_-]*))?(?:_finder)?\.pth$",
    re.IGNORECASE,
)

ProgressCallback = Callable[[int, int, str], None]


def normalize_package_name(name: str) -> str:
    """Return PEP 503 canonical lowercase hyphenated package name."""
    return _PEP503_RE.sub("-", (name or "").strip()).lower()


def _norm_path(path: Path | str) -> str:
    """Return a canonical comparable path string (case-folded on Windows)."""
    try:
        resolved = str(Path(path).resolve())
    except OSError:
        resolved = os.path.abspath(str(path))
    return resolved.lower() if os.name == "nt" else resolved


def get_active_interpreter_prefix() -> Path:
    """Return the resolved ``sys.prefix`` of AuraSprout's active running interpreter."""
    return Path(sys.prefix).resolve()


def is_active_interpreter(venv_path: Path | str) -> bool:
    """Return True if ``venv_path`` matches AuraSprout's own active running interpreter."""
    active_norm = _norm_path(get_active_interpreter_prefix())
    target_norm = _norm_path(venv_path)
    if target_norm == active_norm:
        return True
    try:
        exe_parent = Path(sys.executable).resolve().parent
        # Scripts/python.exe or bin/python -> parent.parent is the prefix
        if exe_parent.name.lower() in ("scripts", "bin"):
            if target_norm == _norm_path(exe_parent.parent):
                return True
    except OSError:
        pass
    return False


class CancelToken:
    """Thread-safe cooperative cancellation token for long-running audit/removal ops."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()


@dataclass
class PipInstallFinding:
    """A single discovered pip/editable installation of a catalog app in a venv."""

    app_name: str
    package_name: str
    installed_version: str
    venv_path: str
    site_packages_path: str
    install_type: str  # "editable" | "wheel" | "sdist"
    classification: str  # "managed" | "shadow"
    target_path: Optional[str] = None
    python_path: Optional[str] = None
    is_active_interpreter: bool = False
    reason: str = ""
    source: str = "dist-info"  # "dist-info" | "egg-link" | "editable-pth"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "appName": self.app_name,
            "packageName": self.package_name,
            "installedVersion": self.installed_version,
            "venvPath": self.venv_path,
            "sitePackagesPath": self.site_packages_path,
            "installType": self.install_type,
            "targetPath": self.target_path,
            "classification": self.classification,
            "pythonPath": self.python_path,
            "isActiveInterpreter": self.is_active_interpreter,
            "reason": self.reason,
            "source": self.source,
        }


@dataclass
class PipAuditReport:
    """Result of scanning all discovered venvs/mvenvs against catalog apps."""

    findings: List[PipInstallFinding] = field(default_factory=list)
    catalog_apps: List[str] = field(default_factory=list)
    scanned_venvs: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    cancelled: bool = False

    @property
    def shadow_findings(self) -> List[PipInstallFinding]:
        return [f for f in self.findings if f.classification == "shadow"]

    @property
    def managed_findings(self) -> List[PipInstallFinding]:
        return [f for f in self.findings if f.classification == "managed"]

    def to_dict(self) -> Dict[str, Any]:
        shadows = self.shadow_findings
        managed = self.managed_findings
        return {
            "findings": [f.to_dict() for f in self.findings],
            "catalogApps": list(self.catalog_apps),
            "scannedVenvs": list(self.scanned_venvs),
            "errors": list(self.errors),
            "cancelled": self.cancelled,
            "summary": {
                "totalFindings": len(self.findings),
                "shadowCount": len(shadows),
                "managedCount": len(managed),
                "scannedVenvCount": len(self.scanned_venvs),
                "catalogAppCount": len(self.catalog_apps),
                "errorCount": len(self.errors),
            },
        }


@dataclass
class RemovalItemResult:
    """Outcome of attempting to remove a single pip-installed instance."""

    app_name: str
    package_name: str
    venv_path: str
    status: str  # "removed" | "failed" | "blocked" | "skipped"
    verified: bool = False
    error: Optional[str] = None
    output: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "appName": self.app_name,
            "packageName": self.package_name,
            "venvPath": self.venv_path,
            "status": self.status,
            "verified": self.verified,
            "error": self.error,
            "output": self.output,
        }


@dataclass
class RemovalBatchResult:
    """Aggregated outcome of a single or batch removal operation."""

    scope: str  # "single" | "app" | "all"
    results: List[RemovalItemResult] = field(default_factory=list)
    cancelled: bool = False

    @property
    def succeeded(self) -> List[RemovalItemResult]:
        return [r for r in self.results if r.status == "removed"]

    @property
    def failed(self) -> List[RemovalItemResult]:
        return [r for r in self.results if r.status == "failed"]

    @property
    def blocked(self) -> List[RemovalItemResult]:
        return [r for r in self.results if r.status == "blocked"]

    @property
    def skipped(self) -> List[RemovalItemResult]:
        return [r for r in self.results if r.status == "skipped"]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scope": self.scope,
            "cancelled": self.cancelled,
            "results": [r.to_dict() for r in self.results],
            "succeeded": [r.to_dict() for r in self.succeeded],
            "failed": [r.to_dict() for r in self.failed],
            "blocked": [r.to_dict() for r in self.blocked],
            "skipped": [r.to_dict() for r in self.skipped],
            "summary": {
                "total": len(self.results),
                "removedCount": len(self.succeeded),
                "failedCount": len(self.failed),
                "blockedCount": len(self.blocked),
                "skippedCount": len(self.skipped),
            },
        }


def find_site_packages_dirs(venv_path: Path) -> List[Path]:
    """Locate ``site-packages`` (or ``dist-packages``) directories inside a venv."""
    candidates: List[Path] = []
    seen: Set[str] = set()

    def _add(p: Path) -> None:
        if p.is_dir():
            key = _norm_path(p)
            if key not in seen:
                seen.add(key)
                candidates.append(p)

    # Windows layout
    _add(venv_path / "Lib" / "site-packages")
    _add(venv_path / "lib" / "site-packages")

    # POSIX layout: lib/python3.x/site-packages, lib64/python3.x/site-packages
    for lib_name in ("lib", "lib64"):
        lib_dir = venv_path / lib_name
        if not lib_dir.is_dir():
            continue
        for child in sorted(lib_dir.iterdir()):
            if child.is_dir() and child.name.startswith("python"):
                _add(child / "site-packages")
                _add(child / "dist-packages")

    return candidates


def find_venv_python(venv_path: Path) -> Optional[Path]:
    """Return the Python executable inside ``venv_path`` if it exists."""
    for rel in (
        Path("Scripts") / "python.exe",
        Path("bin") / "python3",
        Path("bin") / "python",
        Path("python.exe"),
    ):
        cand = venv_path / rel
        if cand.is_file():
            return cand
    return None


def _file_url_to_path(url: str) -> Optional[str]:
    """Convert a ``file://`` URL into a local filesystem path string."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "file":
        return None
    raw_path = unquote(parsed.path or "")
    # Windows file:///C:/foo/bar -> C:/foo/bar
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", raw_path):
        raw_path = raw_path[1:]
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raw_path = f"//{parsed.netloc}{raw_path}"
    try:
        return str(Path(raw_path))
    except OSError:
        return raw_path


def _parse_metadata_file(metadata_path: Path) -> Tuple[Optional[str], str]:
    """Parse ``Name`` and ``Version`` headers from a ``METADATA`` / ``PKG-INFO`` file."""
    pkg_name: Optional[str] = None
    pkg_version = "unknown"
    try:
        with metadata_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.rstrip("\r\n")
                if not stripped:
                    # End of RFC 822 header block
                    break
                if stripped[0] in (" ", "\t"):
                    continue
                if ":" not in stripped:
                    continue
                key, value = stripped.split(":", 1)
                key_l = key.strip().lower()
                if key_l == "name" and pkg_name is None:
                    pkg_name = value.strip()
                elif key_l == "version" and pkg_version == "unknown":
                    pkg_version = value.strip() or "unknown"
                if pkg_name is not None and pkg_version != "unknown":
                    break
    except OSError:
        pass
    return pkg_name, pkg_version


def _parse_direct_url(direct_url_path: Path) -> Tuple[str, Optional[str]]:
    """Parse ``direct_url.json`` returning ``(install_type, target_path)``."""
    try:
        data = json.loads(direct_url_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return "wheel", None
    if not isinstance(data, dict):
        return "wheel", None

    url = data.get("url")
    target_path = _file_url_to_path(url) if isinstance(url, str) else None
    dir_info = data.get("dir_info")
    if isinstance(dir_info, dict) and dir_info.get("editable") is True:
        return "editable", target_path
    if isinstance(url, str) and url.lower().startswith("file://"):
        if url.lower().endswith(".whl"):
            return "wheel", target_path
        if isinstance(data.get("archive_info"), dict):
            return "sdist", target_path
        return "sdist", target_path
    return "wheel", target_path


def _parse_dist_info_dir(dist_dir: Path) -> Optional[Dict[str, Any]]:
    """Extract package metadata from a ``*.dist-info`` directory."""
    meta_path = dist_dir / "METADATA"
    pkg_name: Optional[str] = None
    pkg_version = "unknown"
    if meta_path.is_file():
        pkg_name, pkg_version = _parse_metadata_file(meta_path)

    if not pkg_name:
        stem = dist_dir.name[: -len(".dist-info")]
        if "-" in stem:
            pkg_name, inferred_ver = stem.split("-", 1)
            if pkg_version == "unknown":
                pkg_version = inferred_ver
        else:
            pkg_name = stem

    install_type = "wheel"
    target_path: Optional[str] = None
    direct_url_path = dist_dir / "direct_url.json"
    if direct_url_path.is_file():
        install_type, target_path = _parse_direct_url(direct_url_path)

    return {
        "package_name": pkg_name,
        "installed_version": pkg_version,
        "install_type": install_type,
        "target_path": target_path,
        "source": "dist-info",
    }


def _infer_version_from_target(target_path: Optional[str]) -> str:
    if not target_path:
        return "unknown"
    tpath = Path(target_path)
    if not tpath.is_dir():
        return "unknown"
    for egg_info in list(tpath.glob("*.egg-info")) + list((tpath / "src").glob("*.egg-info")):
        pkg_info = egg_info / "PKG-INFO"
        if pkg_info.is_file():
            _, ver = _parse_metadata_file(pkg_info)
            if ver != "unknown":
                return ver
    return "unknown"


def _scan_site_packages(
    site_packages: Path,
    catalog_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Scan one ``site-packages`` directory for matches in ``catalog_map``.

    ``catalog_map`` maps PEP 503 normalized package name -> canonical ``app_name``.
    """
    matches_by_norm: Dict[str, Dict[str, Any]] = {}

    try:
        entries = sorted(site_packages.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    # Pass 1: *.dist-info directories (most authoritative)
    for entry in entries:
        if entry.is_dir() and entry.name.endswith(".dist-info"):
            info = _parse_dist_info_dir(entry)
            if not info:
                continue
            norm = normalize_package_name(info["package_name"])
            if norm in catalog_map:
                info["app_name"] = catalog_map[norm]
                info["site_packages_path"] = str(site_packages)
                matches_by_norm[norm] = info

    # Pass 2: *.egg-link files (legacy editable installs)
    for entry in entries:
        if entry.is_file() and entry.name.endswith(".egg-link"):
            raw_name = entry.name[: -len(".egg-link")]
            norm = normalize_package_name(raw_name)
            if norm not in catalog_map:
                continue
            target_path: Optional[str] = None
            try:
                lines = entry.read_text(encoding="utf-8", errors="replace").splitlines()
                for line in lines:
                    if line.strip():
                        target_path = line.strip()
                        break
            except OSError:
                pass

            if norm in matches_by_norm:
                existing = matches_by_norm[norm]
                if existing["install_type"] != "editable":
                    existing["install_type"] = "editable"
                if not existing.get("target_path") and target_path:
                    existing["target_path"] = target_path
            else:
                matches_by_norm[norm] = {
                    "app_name": catalog_map[norm],
                    "package_name": raw_name,
                    "installed_version": _infer_version_from_target(target_path),
                    "install_type": "editable",
                    "target_path": target_path,
                    "source": "egg-link",
                    "site_packages_path": str(site_packages),
                }

    # Pass 3: editable *.pth files (PEP 660 __editable__.*.pth and path-only .pth)
    for entry in entries:
        if not (entry.is_file() and entry.name.endswith(".pth")):
            continue
        pth_match = _EDITABLE_PTH_RE.match(entry.name)
        if pth_match:
            raw_name = pth_match.group("name")
            ver = pth_match.group("ver") or "unknown"
            norm = normalize_package_name(raw_name)
            if norm not in catalog_map:
                continue
            target_path = None
            try:
                for line in entry.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if stripped and not stripped.startswith(("import ", "#")):
                        target_path = stripped
                        break
            except OSError:
                pass
            if norm in matches_by_norm:
                existing = matches_by_norm[norm]
                existing["install_type"] = "editable"
                if not existing.get("target_path") and target_path:
                    existing["target_path"] = target_path
            else:
                matches_by_norm[norm] = {
                    "app_name": catalog_map[norm],
                    "package_name": raw_name,
                    "installed_version": ver,
                    "install_type": "editable",
                    "target_path": target_path,
                    "source": "editable-pth",
                    "site_packages_path": str(site_packages),
                }
            continue

        # Check plain .pth files containing directory paths matching catalog app names
        try:
            lines = entry.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "import ")):
                continue
            cand_path = Path(stripped)
            cand_name = cand_path.name
            if cand_name.lower() == "src" and cand_path.parent.name:
                cand_name = cand_path.parent.name
            norm = normalize_package_name(cand_name)
            if norm in catalog_map:
                if norm in matches_by_norm:
                    existing = matches_by_norm[norm]
                    if existing["install_type"] != "editable":
                        existing["install_type"] = "editable"
                    if not existing.get("target_path"):
                        existing["target_path"] = stripped
                else:
                    matches_by_norm[norm] = {
                        "app_name": catalog_map[norm],
                        "package_name": cand_name,
                        "installed_version": _infer_version_from_target(stripped),
                        "install_type": "editable",
                        "target_path": stripped,
                        "source": "editable-pth",
                        "site_packages_path": str(site_packages),
                    }

    return list(matches_by_norm.values())


def collect_catalog_app_names(
    catalog_manager: Optional[SproutCatalogManager] = None,
    sources_registry: Optional[CatalogSourcesRegistry] = None,
    registry: Optional[InstalledAppsRegistry] = None,
    extra_app_names: Optional[Iterable[str]] = None,
) -> Dict[str, str]:
    """Return ``{normalized_name: canonical_app_id}`` for all catalog & installed apps."""
    catalog_map: Dict[str, str] = {}

    def _register(raw_id: str, display_name: Optional[str] = None) -> None:
        canonical = (raw_id or "").strip()
        if not canonical:
            return
        norm = normalize_package_name(canonical)
        if norm and norm not in catalog_map:
            catalog_map[norm] = canonical
        if display_name:
            disp_norm = normalize_package_name(display_name)
            if disp_norm and disp_norm not in catalog_map:
                catalog_map[disp_norm] = canonical

    # 1. Explicit extras (e.g. caller/test overrides)
    if extra_app_names:
        for name in extra_app_names:
            _register(name)

    # 2. Local catalog apps (installed or not)
    if catalog_manager is not None:
        try:
            manifest = catalog_manager.load_catalog()
            for app in manifest.apps:
                _register(app.app_id, getattr(app, "name", None))
        except Exception as exc:
            _LOG.debug("Failed to load local catalog apps for pip audit: %s", exc)

    # 3. Attached catalog sources (check all apps, whether installed or not)
    if sources_registry is not None and catalog_manager is not None:
        try:
            for src in sources_registry.list_sources():
                url = getattr(src, "url", None) or getattr(src, "source", None)
                if not url:
                    continue
                try:
                    if hasattr(catalog_manager, "load_catalog_from_source"):
                        src_manifest = catalog_manager.load_catalog_from_source(url)
                    elif Path(url).is_file():
                        from aurasprout.catalog.models import CatalogManifest

                        src_manifest = CatalogManifest.from_file(Path(url))
                    elif (Path(url) / "catalog.json").is_file():
                        from aurasprout.catalog.models import CatalogManifest

                        src_manifest = CatalogManifest.from_file(Path(url) / "catalog.json")
                    else:
                        continue
                    for app in src_manifest.apps:
                        _register(app.app_id, getattr(app, "name", None))
                except Exception as exc:
                    _LOG.debug("Skipping catalog source %s during pip audit: %s", url, exc)
        except Exception as exc:
            _LOG.debug("Failed to enumerate catalog sources for pip audit: %s", exc)

    # 4. Locally installed apps registry
    if registry is not None:
        try:
            for rec in registry.list_all():
                _register(rec.app_id, rec.name)
        except Exception as exc:
            _LOG.debug("Failed to read installed apps registry for pip audit: %s", exc)

    return catalog_map


def _build_managed_venv_map(
    registry: Optional[InstalledAppsRegistry],
    mvenv_manager: Optional[MvenvManager],
) -> Dict[str, Set[str]]:
    """Map normalized ``app_name`` -> set of normalized expected managed ``venv_path``s."""
    managed: Dict[str, Set[str]] = {}
    if registry is None:
        return managed

    local_mvenvs: Dict[str, str] = {}
    if mvenv_manager is not None:
        try:
            for rec in mvenv_manager.list_venvs():
                if rec.path:
                    local_mvenvs[rec.name] = _norm_path(rec.path)
        except Exception as exc:
            _LOG.debug("Failed to list local mvenvs for pip audit: %s", exc)

    for app_rec in registry.list_all():
        norm_app = normalize_package_name(app_rec.app_id)
        if not norm_app:
            continue
        expected_paths = managed.setdefault(norm_app, set())
        if app_rec.mvenv_path:
            expected_paths.add(_norm_path(app_rec.mvenv_path))
        if app_rec.mvenv_name and app_rec.mvenv_name in local_mvenvs:
            expected_paths.add(local_mvenvs[app_rec.mvenv_name])
        if app_rec.python_path:
            py_p = Path(app_rec.python_path)
            if py_p.parent.name.lower() in ("scripts", "bin"):
                expected_paths.add(_norm_path(py_p.parent.parent))

    return managed


def discover_candidate_venvs(
    mvenv_manager: Optional[MvenvManager] = None,
    *,
    include_host_interpreters: bool = True,
    extra_venv_paths: Optional[Iterable[Path | str]] = None,
) -> Tuple[List[Tuple[Path, Optional[str]]], List[str]]:
    """Discover venv/mvenv roots using AuraSprout/AuraSeed's existing discovery APIs.

    Returns ``(venv_entries, errors)`` where each entry is ``(venv_root, python_path)``.
    """
    entries: List[Tuple[Path, Optional[str]]] = []
    errors: List[str] = []
    seen: Set[str] = set()

    def _add(venv_dir: Path, python_exe: Optional[str] = None) -> None:
        try:
            resolved = venv_dir.resolve()
        except OSError:
            return
        if not resolved.is_dir():
            return
        key = _norm_path(resolved)
        if key in seen:
            return
        seen.add(key)
        py_str = python_exe
        if not py_str:
            found_py = find_venv_python(resolved)
            py_str = str(found_py) if found_py else None
        entries.append((resolved, py_str))

    if mvenv_manager is not None:
        try:
            for rec in mvenv_manager.discover_venvs(include_registry=True):
                if rec.path:
                    _add(Path(rec.path), rec.python_path)
        except Exception as exc:
            errors.append(f"MVenv discovery failed: {exc}")

        if include_host_interpreters:
            try:
                for env in mvenv_manager.discover_interpreters(
                    adapter="all",
                    probe_capabilities=False,
                    use_cache=False,
                ):
                    exe = getattr(env, "executable", None)
                    if not exe:
                        continue
                    exe_path = Path(exe)
                    if exe_path.parent.name.lower() in ("scripts", "bin"):
                        prefix = exe_path.parent.parent
                    else:
                        prefix = exe_path.parent
                    _add(prefix, str(exe_path))
            except Exception as exc:
                errors.append(f"Host interpreter discovery failed: {exc}")

    if extra_venv_paths:
        for raw_p in extra_venv_paths:
            _add(Path(raw_p))

    return entries, errors


def audit_pip_installs(
    *,
    mvenv_manager: Optional[MvenvManager] = None,
    catalog_manager: Optional[SproutCatalogManager] = None,
    sources_registry: Optional[CatalogSourcesRegistry] = None,
    registry: Optional[InstalledAppsRegistry] = None,
    catalog_app_names: Optional[Iterable[str]] = None,
    venv_paths: Optional[Iterable[Path | str]] = None,
    include_host_interpreters: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancelToken] = None,
) -> PipAuditReport:
    """Scan discovered venvs/mvenvs for pip/editable installs of catalog apps."""
    catalog_map = collect_catalog_app_names(
        catalog_manager=catalog_manager,
        sources_registry=sources_registry,
        registry=registry,
        extra_app_names=catalog_app_names,
    )
    canonical_apps = sorted(set(catalog_map.values()))
    report = PipAuditReport(catalog_apps=canonical_apps)

    if not catalog_map:
        if progress_callback:
            progress_callback(0, 0, "No catalog apps found to audit.")
        return report

    if venv_paths is not None:
        candidates = [(Path(p).resolve(), str(find_venv_python(Path(p)) or "") or None) for p in venv_paths if Path(p).is_dir()]
        discovery_errors: List[str] = []
    else:
        candidates, discovery_errors = discover_candidate_venvs(
            mvenv_manager=mvenv_manager,
            include_host_interpreters=include_host_interpreters,
        )
    report.errors.extend(discovery_errors)

    managed_map = _build_managed_venv_map(registry, mvenv_manager)
    total = len(candidates)

    for idx, (venv_dir, python_path) in enumerate(candidates, start=1):
        if cancel_token and cancel_token.is_cancelled:
            report.cancelled = True
            if progress_callback:
                progress_callback(idx - 1, total, "Audit cancelled.")
            break

        if progress_callback:
            progress_callback(idx, total, f"Scanning {venv_dir}...")

        report.scanned_venvs.append(str(venv_dir))
        venv_norm = _norm_path(venv_dir)
        active = is_active_interpreter(venv_dir)

        for sp_dir in find_site_packages_dirs(venv_dir):
            matches = _scan_site_packages(sp_dir, catalog_map)
            for match in matches:
                norm_app = normalize_package_name(match["app_name"])
                expected_venvs = managed_map.get(norm_app, set())
                if venv_norm in expected_venvs:
                    classification = "managed"
                    reason = "Matches expected managed MVenv for this app."
                elif expected_venvs:
                    classification = "shadow"
                    reason = "Installed outside the app's expected managed MVenv."
                else:
                    classification = "shadow"
                    reason = "App is not registered as installed in AuraSprout."

                report.findings.append(
                    PipInstallFinding(
                        app_name=match["app_name"],
                        package_name=match["package_name"],
                        installed_version=match["installed_version"],
                        venv_path=str(venv_dir),
                        site_packages_path=match["site_packages_path"],
                        install_type=match["install_type"],
                        classification=classification,
                        target_path=match.get("target_path"),
                        python_path=python_path,
                        is_active_interpreter=active,
                        reason=reason,
                        source=match.get("source", "dist-info"),
                    )
                )

    report.findings.sort(
        key=lambda f: (0 if f.classification == "shadow" else 1, f.app_name.lower(), f.venv_path.lower())
    )
    return report


def _has_pip(python_exe: Path) -> bool:
    """Return True if ``python_exe -m pip --version`` succeeds."""
    try:
        proc = subprocess.run(
            [str(python_exe), "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            shell=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _verify_removed(venv_path: Path, package_name: str) -> bool:
    """Re-scan ``venv_path`` site-packages to verify ``package_name`` is gone."""
    target_norm = normalize_package_name(package_name)
    catalog_map = {target_norm: package_name}
    for sp_dir in find_site_packages_dirs(venv_path):
        if _scan_site_packages(sp_dir, catalog_map):
            return False
    return True


def _uninstall_one(finding: PipInstallFinding) -> RemovalItemResult:
    """Safely uninstall a single finding with active-interpreter guard and verification."""
    venv_dir = Path(finding.venv_path)

    # Hard safety guard #1: never touch AuraSprout's active running interpreter
    if is_active_interpreter(venv_dir):
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="blocked",
            verified=False,
            error=(
                f"Refusing to uninstall from AuraSprout's active running interpreter "
                f"({get_active_interpreter_prefix()})."
            ),
        )

    python_exe = Path(finding.python_path) if finding.python_path else find_venv_python(venv_dir)
    if python_exe is None or not python_exe.is_file():
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error=f"No Python executable found inside {venv_dir}; cannot run pip uninstall.",
        )

    if not _has_pip(python_exe):
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error=f"pip is not available in {venv_dir}; automatic uninstall skipped.",
        )

    try:
        proc = subprocess.run(
            [str(python_exe), "-m", "pip", "uninstall", "-y", finding.package_name],
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
    except PermissionError as exc:
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error=f"Permission denied (possible Windows file lock): {exc}",
        )
    except subprocess.TimeoutExpired:
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error="pip uninstall timed out after 120s.",
        )
    except OSError as exc:
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error=f"Failed to execute pip uninstall: {exc}",
        )

    combined_output = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)

    if proc.returncode != 0:
        err_msg = proc.stderr.strip() or proc.stdout.strip() or f"pip exited with code {proc.returncode}"
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error=err_msg,
            output=combined_output,
        )

    # Re-verify removal in site-packages
    still_present = not _verify_removed(venv_dir, finding.package_name)
    if still_present:
        return RemovalItemResult(
            app_name=finding.app_name,
            package_name=finding.package_name,
            venv_path=finding.venv_path,
            status="failed",
            verified=False,
            error=(
                f"{finding.package_name} is still present in site-packages after pip uninstall "
                "(possibly locked files or editable .pth shim)."
            ),
            output=combined_output,
        )

    return RemovalItemResult(
        app_name=finding.app_name,
        package_name=finding.package_name,
        venv_path=finding.venv_path,
        status="removed",
        verified=True,
        output=combined_output,
    )


def remove_pip_installs(
    findings: Sequence[PipInstallFinding],
    *,
    scope: str = "single",
    app_name: Optional[str] = None,
    venv_path: Optional[str] = None,
    allow_managed: bool = False,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancelToken] = None,
) -> RemovalBatchResult:
    """Safely remove matching pip installs for ``scope`` (``single`` | ``app`` | ``all``).

    Safety guards:
    - Never uninstalls from AuraSprout's active running interpreter (``sys.prefix``).
    - Bulk scopes (``app``, ``all``) always exclude ``managed`` instances.
    - Single-item removal requires ``allow_managed=True`` to touch a ``managed`` instance.
    - Never aborts a batch on a single failure; re-verifies each removed instance.
    """
    norm_scope = (scope or "").strip().lower()
    if norm_scope not in ("single", "app", "all"):
        raise ValueError(f"Unsupported removal scope {scope!r}; expected 'single', 'app', or 'all'.")

    result = RemovalBatchResult(scope=norm_scope)
    targets: List[PipInstallFinding] = []

    norm_app_filter = normalize_package_name(app_name) if app_name else None
    norm_venv_filter = _norm_path(venv_path) if venv_path else None

    for item in findings:
        item_app_norm = normalize_package_name(item.app_name)
        item_pkg_norm = normalize_package_name(item.package_name)
        item_venv_norm = _norm_path(item.venv_path)

        if norm_scope == "single":
            if norm_app_filter and norm_app_filter not in (item_app_norm, item_pkg_norm):
                continue
            if norm_venv_filter and item_venv_norm != norm_venv_filter:
                continue
            if item.classification == "managed" and not allow_managed:
                result.results.append(
                    RemovalItemResult(
                        app_name=item.app_name,
                        package_name=item.package_name,
                        venv_path=item.venv_path,
                        status="skipped",
                        verified=False,
                        error="Managed instance skipped (explicit allow_managed confirmation required).",
                    )
                )
                continue
            targets.append(item)
        elif norm_scope == "app":
            if not norm_app_filter or norm_app_filter not in (item_app_norm, item_pkg_norm):
                continue
            if item.classification == "managed":
                result.results.append(
                    RemovalItemResult(
                        app_name=item.app_name,
                        package_name=item.package_name,
                        venv_path=item.venv_path,
                        status="skipped",
                        verified=False,
                        error="Managed instance excluded from bulk removal.",
                    )
                )
                continue
            targets.append(item)
        else:  # "all"
            if item.classification == "managed":
                result.results.append(
                    RemovalItemResult(
                        app_name=item.app_name,
                        package_name=item.package_name,
                        venv_path=item.venv_path,
                        status="skipped",
                        verified=False,
                        error="Managed instance excluded from bulk removal.",
                    )
                )
                continue
            targets.append(item)

    total = len(targets)
    for idx, finding in enumerate(targets, start=1):
        if cancel_token and cancel_token.is_cancelled:
            result.cancelled = True
            if progress_callback:
                progress_callback(idx - 1, total, "Removal cancelled.")
            break

        if progress_callback:
            progress_callback(
                idx,
                total,
                f"Removing {finding.package_name} from {finding.venv_path}...",
            )

        item_res = _uninstall_one(finding)
        result.results.append(item_res)

    return result


def audit_shadow_installs(
    *,
    app_name: Optional[str] = None,
    mvenv_manager: Optional[MvenvManager] = None,
    catalog_manager: Optional[SproutCatalogManager] = None,
    sources_registry: Optional[CatalogSourcesRegistry] = None,
    registry: Optional[InstalledAppsRegistry] = None,
    catalog_app_names: Optional[Iterable[str]] = None,
    venv_paths: Optional[Iterable[Path | str]] = None,
    include_host_interpreters: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancelToken] = None,
) -> PipAuditReport:
    """Audit discovered venvs/MVenvs for shadow/rogue pip installs of catalog apps.

    Inspects each environment's ``site-packages`` directly (``*.dist-info/METADATA``,
    ``direct_url.json``, ``*.egg-link``, and editable ``.pth`` files) without calling
    ``pip list``.

    Parameters
    ----------
    app_name:
        Optional single catalog app name/ID to restrict findings to (PEP 503 matched).
    mvenv_manager:
        Optional ``MvenvManager`` used for MVenv and host interpreter discovery.
    catalog_manager:
        Optional ``SproutCatalogManager`` supplying local and attached catalog apps.
    sources_registry:
        Optional ``CatalogSourcesRegistry`` listing attached remote/local catalogs.
    registry:
        Optional ``InstalledAppsRegistry`` used to classify ``managed`` vs. ``shadow``.
    catalog_app_names:
        Optional explicit app names to include in the audit (useful in tests/scripts).
    venv_paths:
        Optional explicit venv directories to scan instead of running discovery.
    include_host_interpreters:
        When ``True`` (default), include host Python prefixes found via discovery.
    progress_callback:
        Optional ``(current, total, message)`` callback invoked as venvs are scanned.
    cancel_token:
        Optional cooperative :class:`CancelToken` to abort scanning cleanly.

    Returns
    -------
    PipAuditReport
        Report containing ``findings``, ``catalog_apps``, ``scanned_venvs``,
        ``errors``, ``cancelled``, and ``.to_dict()`` serialization.
    """
    report = audit_pip_installs(
        mvenv_manager=mvenv_manager,
        catalog_manager=catalog_manager,
        sources_registry=sources_registry,
        registry=registry,
        catalog_app_names=catalog_app_names,
        venv_paths=venv_paths,
        include_host_interpreters=include_host_interpreters,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
    )
    if app_name:
        norm_filter = normalize_package_name(app_name)
        report.findings = [
            f
            for f in report.findings
            if norm_filter in (normalize_package_name(f.app_name), normalize_package_name(f.package_name))
        ]
    return report


def remove_shadow_install(
    findings: Sequence[PipInstallFinding],
    *,
    app_name: str,
    venv_path: str,
    allow_managed: bool = False,
) -> RemovalItemResult:
    """Safely remove a single pip-installed instance from a specific environment.

    Safety guards:
    - Never uninstalls from AuraSprout's active running interpreter (``sys.prefix``);
      returns ``status="blocked"`` if targeted.
    - Skips ``managed`` instances unless ``allow_managed=True`` is explicitly passed.
    - Uses ``pip uninstall -y`` when available and re-verifies ``site-packages`` afterward.
    """
    batch = remove_pip_installs(
        findings,
        scope="single",
        app_name=app_name,
        venv_path=venv_path,
        allow_managed=allow_managed,
    )
    if batch.results:
        return batch.results[0]
    return RemovalItemResult(
        app_name=app_name,
        package_name=app_name,
        venv_path=venv_path,
        status="skipped",
        verified=False,
        error=f"No matching finding for {app_name!r} in {venv_path!r}.",
    )


def remove_shadow_installs(
    findings: Sequence[PipInstallFinding],
    *,
    scope: str = "all",
    app_name: Optional[str] = None,
    venv_path: Optional[str] = None,
    allow_managed: bool = False,
    progress_callback: Optional[ProgressCallback] = None,
    cancel_token: Optional[CancelToken] = None,
) -> RemovalBatchResult:
    """Safely remove matching pip-installed instances across ``single``, ``app``, or ``all``.

    Safety guards:
    - Never uninstalls from AuraSprout's active running interpreter (``sys.prefix``).
    - Bulk scopes (``app``, ``all``) always exclude ``managed`` instances.
    - ``single`` scope skips ``managed`` instances unless ``allow_managed=True``.
    - Never aborts a batch on a single failure; re-verifies every removed instance.
    """
    return remove_pip_installs(
        findings,
        scope=scope,
        app_name=app_name,
        venv_path=venv_path,
        allow_managed=allow_managed,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
    )
