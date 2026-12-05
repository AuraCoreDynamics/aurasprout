"""Host-side Git demo catalog & distribution builder for Windows Sandbox evaluation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from aurasprout.catalog.git_catalog import is_local_git_repo
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import AppManifest
from aurasprout.catalog.packager import SproutPackager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import (
    SproutPaths,
    validate_identifier,
    validate_within_root,
    windowless_creationflags,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _run_git(
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=timeout,
        env=env,
        creationflags=windowless_creationflags(),
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or f"git {' '.join(args)} failed").strip()
        raise RuntimeError(f"Git command failed ({proc.returncode}): {msg}")
    return proc


class DemoCatalogHost:
    """Manages a host-side bare Git remote, working catalog checkout, dist builds, and registered apps."""

    def __init__(
        self,
        demo_root: Optional[Path] = None,
        *,
        paths: Optional[SproutPaths] = None,
        branch: str = "main",
        timeout: float = 60.0,
    ) -> None:
        self.paths = paths or SproutPaths()
        self.demo_root = (
            Path(demo_root).resolve()
            if demo_root is not None
            else (self.paths.user_root / "demo_sandbox").resolve()
        )
        self.branch = (branch or "main").strip() or "main"
        self.timeout = float(timeout)

        self.remote_root = self.demo_root / "remote"
        self.remote_repo_dir = self.remote_root / "demo-catalog.git"
        self.work_catalog_dir = self.demo_root / "catalog"
        self.dist_dir = self.demo_root / "dist"
        self.instances_dir = self.demo_root / "instances"
        self.bootstrap_cache_dir = self.demo_root / "bootstrap_cache"
        self.apps_file = self.demo_root / "registered_apps.json"
        self.sources_file = self.demo_root / "demo_sources.json"

        self.demo_root.mkdir(parents=True, exist_ok=True)
        self.dist_dir.mkdir(parents=True, exist_ok=True)
        self.instances_dir.mkdir(parents=True, exist_ok=True)
        self.bootstrap_cache_dir.mkdir(parents=True, exist_ok=True)

        self.sources_registry = CatalogSourcesRegistry(
            config_path=self.sources_file,
            paths=self.paths,
            default_source_url=str(self.work_catalog_dir),
        )
        # Keep relative `apps/...` bundle URLs so filesystem & git checkouts work identically.
        self.catalog_manager = SproutCatalogManager(
            catalog_dir=self.work_catalog_dir,
            paths=self.paths,
            base_url="",
            timeout=self.timeout,
        )

    def _ensure_sources_registered(self) -> None:
        self.sources_registry.attach_source(
            str(self.work_catalog_dir),
            label="Demo Catalog (Working Checkout)",
            set_default=True,
            kind="local",
        )
        if is_local_git_repo(self.remote_repo_dir):
            self.sources_registry.attach_source(
                str(self.remote_repo_dir),
                label="Demo Remote (Bare Git)",
                set_default=False,
                branch=self.branch,
                kind="git",
            )

    def is_initialized(self) -> bool:
        return (
            is_local_git_repo(self.remote_repo_dir)
            and (self.work_catalog_dir / ".git").is_dir()
            and (self.work_catalog_dir / "catalog.json").is_file()
        )

    def init_catalog(
        self,
        *,
        catalog_name: str = "AuraCore Sandbox Demo Catalog",
        branch: Optional[str] = None,
        force_reinit: bool = False,
    ) -> Dict[str, Any]:
        """Initialize the bare Git remote and host working catalog checkout, then push initial commit."""
        target_branch = (branch or self.branch).strip() or "main"
        self.branch = target_branch

        if force_reinit:
            shutil.rmtree(self.remote_repo_dir, ignore_errors=True)
            shutil.rmtree(self.work_catalog_dir, ignore_errors=True)

        self.remote_root.mkdir(parents=True, exist_ok=True)
        if not is_local_git_repo(self.remote_repo_dir):
            self.remote_repo_dir.mkdir(parents=True, exist_ok=True)
            _run_git(["init", "--bare"], cwd=self.remote_repo_dir, timeout=self.timeout)
            _run_git(
                ["symbolic-ref", "HEAD", f"refs/heads/{target_branch}"],
                cwd=self.remote_repo_dir,
                timeout=self.timeout,
            )

        self.work_catalog_dir.mkdir(parents=True, exist_ok=True)
        self.catalog_manager = SproutCatalogManager(
            catalog_dir=self.work_catalog_dir,
            paths=self.paths,
            base_url="",
            timeout=self.timeout,
        )
        self.catalog_manager.manifest.catalog_name = catalog_name
        self.catalog_manager.manifest.base_url = ""
        self.catalog_manager.save(build_html=True)

        # Ensure channels/.gitkeep & apps/.gitkeep exist so initial git commit is clean and non-empty.
        for sub in ("apps", "channels"):
            keep = self.work_catalog_dir / sub / ".gitkeep"
            keep.parent.mkdir(parents=True, exist_ok=True)
            if not keep.exists():
                keep.write_text("", encoding="utf-8")

        push_res = self.catalog_manager.push_git(
            remote_url=str(self.remote_repo_dir),
            branch=target_branch,
            commit_message=f"chore(demo-catalog): initialize {catalog_name}",
            build_html=True,
        )
        self._ensure_sources_registered()
        return {
            "initialized": True,
            "demoRoot": str(self.demo_root),
            "remoteRepo": str(self.remote_repo_dir),
            "workCatalog": str(self.work_catalog_dir),
            "branch": target_branch,
            **push_res,
        }

    # ------------------------------------------------------------------
    # Registered source applications
    # ------------------------------------------------------------------
    def _read_registered_raw(self) -> Dict[str, Dict[str, Any]]:
        if not self.apps_file.is_file():
            return {}
        try:
            data = json.loads(self.apps_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_registered_raw(self, data: Dict[str, Dict[str, Any]]) -> None:
        tmp = self.apps_file.with_name(f"{self.apps_file.name}.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.apps_file)

    def register_app(self, app_dir: Path, *, app_id: Optional[str] = None) -> Dict[str, Any]:
        """Validate `app.manifest.json` in *app_dir* and register it for demo distribution builds."""
        src = Path(app_dir).resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"Application source directory not found: {src}")
        manifest = AppManifest.from_file(src)
        resolved_id = validate_identifier(app_id or manifest.app_id, "appId")
        entry: Dict[str, Any] = {
            "appId": resolved_id,
            "name": manifest.name,
            "displayName": getattr(manifest, "display_name", "") or manifest.name,
            "version": manifest.version,
            "sourceDir": str(src),
            "description": manifest.description,
            "registeredAt": _now_iso(),
        }
        reg = self._read_registered_raw()
        reg[resolved_id] = entry
        self._write_registered_raw(reg)
        return self._enrich_app_entry(entry)

    def unregister_app(self, app_id: str) -> bool:
        safe_id = validate_identifier(app_id, "appId")
        reg = self._read_registered_raw()
        if safe_id not in reg:
            return False
        del reg[safe_id]
        self._write_registered_raw(reg)
        return True

    def _enrich_app_entry(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        app_id = str(raw["appId"])
        src_dir = Path(str(raw["sourceDir"]))
        manifest_ok = (src_dir / "app.manifest.json").is_file()
        current_ver = str(raw.get("version", ""))
        if manifest_ok:
            try:
                manifest = AppManifest.from_file(src_dir)
                current_ver = manifest.version
            except Exception:
                pass
        staged_apkgs = sorted(str(p) for p in self.dist_dir.glob(f"{app_id}-*.apkg") if p.is_file())
        cat_app = self.catalog_manager.manifest.get_app(app_id)
        published_versions = sorted(cat_app.versions.keys()) if cat_app else []
        return {
            **raw,
            "version": current_ver,
            "sourceExists": manifest_ok,
            "stagedApkgs": staged_apkgs,
            "publishedVersions": published_versions,
            "latestPublished": cat_app.latest_version if cat_app else None,
        }

    def list_registered_apps(self) -> List[Dict[str, Any]]:
        self.catalog_manager.reload()
        reg = self._read_registered_raw()
        return [self._enrich_app_entry(reg[k]) for k in sorted(reg.keys())]

    def discover_workspace_apps(
        self, search_roots: Optional[Sequence[Path]] = None
    ) -> List[Dict[str, Any]]:
        """Scan candidate workspace folders for `app.manifest.json` projects and return summaries."""
        roots: List[Path] = []
        if search_roots:
            roots.extend(Path(r).resolve() for r in search_roots)
        else:
            repo_root = Path(__file__).resolve().parents[4]
            parent = repo_root.parent
            roots.append(parent)
            if parent.parent != parent:
                roots.append(parent.parent)

        discovered: List[Dict[str, Any]] = []
        seen_dirs: set[Path] = set()
        for root in roots:
            if not root.is_dir():
                continue
            candidates = [root, *(p for p in root.iterdir() if p.is_dir())]
            for cand in candidates:
                resolved = cand.resolve()
                if resolved in seen_dirs:
                    continue
                if not (resolved / "app.manifest.json").is_file():
                    continue
                seen_dirs.add(resolved)
                try:
                    manifest = AppManifest.from_file(resolved)
                    discovered.append(
                        {
                            "appId": manifest.app_id,
                            "name": manifest.name,
                            "displayName": getattr(manifest, "display_name", "") or manifest.name,
                            "version": manifest.version,
                            "sourceDir": str(resolved),
                        }
                    )
                except Exception:
                    continue
        return sorted(discovered, key=lambda item: item["appId"])

    def _resolve_source_dir(self, target: str | Path) -> Path:
        reg = self._read_registered_raw()
        raw_str = str(target).strip()
        if raw_str in reg:
            return Path(str(reg[raw_str]["sourceDir"])).resolve()
        cand = Path(raw_str).resolve()
        if cand.is_dir() and (cand / "app.manifest.json").is_file():
            return cand
        raise FileNotFoundError(f"Registered appId or valid app directory not found: {target!r}")

    # ------------------------------------------------------------------
    # Build distributions & publish/move to demo Git catalog
    # ------------------------------------------------------------------
    def build_distribution(
        self,
        target: str | Path,
        *,
        output_dir: Optional[Path] = None,
        wheelhouse_dir: Optional[Path] = None,
        archive_format: str = "zip",
    ) -> Dict[str, Any]:
        """Package a registered appId or source directory into `<appId>-<version>.apkg` in `dist_dir`."""
        src_dir = self._resolve_source_dir(target)
        out_dir = Path(output_dir).resolve() if output_dir else self.dist_dir
        packager = SproutPackager(src_dir)
        apkg_path, sha256_hex, size_bytes = packager.package(
            out_dir,
            wheelhouse_dir=wheelhouse_dir,
            archive_format=archive_format,
        )
        return {
            "appId": packager.manifest.app_id,
            "version": packager.manifest.version,
            "apkgPath": str(apkg_path),
            "sha256": sha256_hex,
            "sizeBytes": size_bytes,
            "sourceDir": str(src_dir),
        }

    def publish_distribution(
        self,
        target: str | Path,
        *,
        channel: str = "stable",
        move_staged: bool = True,
        push: bool = True,
        commit_message: Optional[str] = None,
        wheelhouse_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Publish an `.apkg` file (or build + publish a registered app/dir) into the demo catalog and optionally push."""
        if (
            not is_local_git_repo(self.remote_repo_dir)
            or not (self.work_catalog_dir / ".git").is_dir()
        ):
            self.init_catalog()

        staged_to_remove: Optional[Path] = None
        target_str = str(target).strip()
        reg = self._read_registered_raw()
        if target_str in reg or Path(target_str).is_dir():
            built = self.build_distribution(target_str, wheelhouse_dir=wheelhouse_dir)
            apkg_path = Path(built["apkgPath"]).resolve()
            if move_staged:
                staged_to_remove = apkg_path
        else:
            apkg_path = Path(target_str).resolve()
            if not apkg_path.is_file():
                raise FileNotFoundError(f"Distribution package or app not found: {target!r}")
            try:
                validate_within_root(self.dist_dir, apkg_path)
                if move_staged:
                    staged_to_remove = apkg_path
            except ValueError:
                pass

        ver_entry = self.catalog_manager.publish_package(apkg_path, channel=channel)
        self.catalog_manager.build_static_site(title=self.catalog_manager.manifest.catalog_name)

        if staged_to_remove is not None and staged_to_remove.is_file():
            staged_to_remove.unlink()

        push_res: Optional[Dict[str, Any]] = None
        if push:
            msg = commit_message or f"chore(demo-catalog): publish {apkg_path.name}"
            push_res = self.push_catalog(commit_message=msg)

        return {
            "versionEntry": ver_entry.to_dict(),
            "movedStaged": staged_to_remove is not None,
            "pushed": push_res,
        }

    def build_and_publish_all(
        self,
        app_ids: Optional[Sequence[str]] = None,
        *,
        channel: str = "stable",
        move_staged: bool = True,
        push: bool = True,
        commit_message: Optional[str] = None,
        wheelhouse_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Build `.apkg` distributions for registered apps, move them into the demo catalog, and push once."""
        if (
            not is_local_git_repo(self.remote_repo_dir)
            or not (self.work_catalog_dir / ".git").is_dir()
        ):
            self.init_catalog()

        reg = self._read_registered_raw()
        targets = list(app_ids) if app_ids else sorted(reg.keys())
        published: List[Dict[str, Any]] = []
        for aid in targets:
            res = self.publish_distribution(
                aid,
                channel=channel,
                move_staged=move_staged,
                push=False,
                wheelhouse_dir=wheelhouse_dir,
            )
            published.append({"appId": aid, **res["versionEntry"]})

        push_res: Optional[Dict[str, Any]] = None
        if push and published:
            msg = commit_message or f"chore(demo-catalog): publish {len(published)} app(s)"
            push_res = self.push_catalog(commit_message=msg)

        return {
            "publishedCount": len(published),
            "published": published,
            "pushed": push_res,
        }

    def push_catalog(self, *, commit_message: Optional[str] = None) -> Dict[str, Any]:
        if not is_local_git_repo(self.remote_repo_dir):
            self.init_catalog()
        res = self.catalog_manager.push_git(
            remote_url=str(self.remote_repo_dir),
            branch=self.branch,
            commit_message=commit_message,
            build_html=True,
        )
        self._ensure_sources_registered()
        return res

    def pull_catalog(self) -> Dict[str, Any]:
        if not is_local_git_repo(self.remote_repo_dir):
            return self.init_catalog()
        res = self.catalog_manager.pull_git(
            source=str(self.remote_repo_dir),
            branch=self.branch,
        )
        self._ensure_sources_registered()
        return res

    def status(self) -> Dict[str, Any]:
        self.catalog_manager.reload()
        head_sha = ""
        dirty = False
        if (self.work_catalog_dir / ".git").is_dir():
            try:
                head_sha = _run_git(
                    ["rev-parse", "HEAD"], cwd=self.work_catalog_dir, timeout=15.0
                ).stdout.strip()
                dirty = bool(
                    _run_git(
                        ["status", "--porcelain"], cwd=self.work_catalog_dir, timeout=15.0
                    ).stdout.strip()
                )
            except RuntimeError:
                pass
        return {
            "demoRoot": str(self.demo_root),
            "initialized": self.is_initialized(),
            "remoteRepo": str(self.remote_repo_dir),
            "workCatalog": str(self.work_catalog_dir),
            "distDir": str(self.dist_dir),
            "branch": self.branch,
            "headSha": head_sha,
            "dirty": dirty,
            "appCount": len(self.catalog_manager.manifest.apps),
            "apps": sorted(self.catalog_manager.manifest.apps.keys()),
            "registeredAppsCount": len(self._read_registered_raw()),
        }
