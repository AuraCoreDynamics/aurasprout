"""Sovereign Application Installer Engine for AuraSprout.

Handles `.apkg`/source installation, offline wheelhouse installation, versioned
upgrades & rollbacks (via `active_version.json` preserving `app_data/`), lifecycle
hooks (`shell=False`), launcher/shortcut generation, uninstall, and MVenv relinking
when consolidating environments through `auraseed.mvenv.manager.MvenvManager`.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import (
    GenerationRecord,
    MvenvCreateRequest,
    MvenvRecord,
    ProfileGenerationRegistry,
)
from auraseed.provision.backend import IndexSpec, venv_python_path

from aurasprout.catalog.crypto import extract_archive_safely, verify_sha256
from aurasprout.catalog.git_catalog import clone_or_update_git_app
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import AppManifest, MvenvProfileSpec
from aurasprout.contracts.paths import (
    SproutPaths,
    is_junction_or_reparse,
    split_command_tokens,
    validate_identifier,
    validate_release_id,
    validate_within_root,
)
from aurasprout.installer.autostart import (
    configure_user_autostart,
    create_user_desktop_shortcut,
    create_user_start_menu_shortcut,
    generate_launchers,
    resolve_entry_point_invocation,
    resolve_user_desktop_dir,
    windowless_creationflags,
)
from aurasprout.installer.cli_shims import (
    register_cli_entrypoints,
    remove_cli_entrypoints,
)
from aurasprout.installer.mvenv_graph import (
    build_app_mvenv_graph,
    can_delete_mvenv,
    find_curated_mvenv_for_app,
    resolve_target_mvenv,
)
from aurasprout.installer.registry import (
    InstalledAppRecord,
    InstalledAppsRegistry,
    InstalledServiceState,
)

_LOG = logging.getLogger(__name__)

ProgressCallback = Callable[[Dict[str, Any]], None]


def _emit_progress(
    progress_cb: Optional[ProgressCallback],
    event_type: str,
    **payload: Any,
) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb({"type": event_type, **payload})
    except Exception:
        pass


class SproutInstallerEngine:
    """User-space, zero-privilege application installation and lifecycle engine."""

    def __init__(
        self,
        paths: Optional[SproutPaths] = None,
        mvenv_manager: Optional[MvenvManager] = None,
        catalog_manager: Optional[SproutCatalogManager] = None,
        registry: Optional[InstalledAppsRegistry] = None,
    ) -> None:
        self.paths = paths or SproutPaths()
        self.mvenv_manager = mvenv_manager or MvenvManager()
        self.catalog_manager = catalog_manager or SproutCatalogManager(paths=self.paths)
        self.registry = registry or InstalledAppsRegistry(paths=self.paths)

    @staticmethod
    def _has_python_project(root: Path) -> bool:
        return any(
            (root / marker).exists() for marker in ("pyproject.toml", "setup.py", "setup.cfg")
        )

    @staticmethod
    def _build_backend_modules(project_dir: Path) -> List[str]:
        pyproject = project_dir / "pyproject.toml"
        reqs: List[str] = []
        if pyproject.exists():
            raw_text = pyproject.read_text(encoding="utf-8", errors="ignore")
            try:
                import tomllib  # Python 3.11+

                data = tomllib.loads(raw_text)
                raw_reqs = data.get("build-system", {}).get("requires") or []
                reqs = [str(r) for r in raw_reqs]
            except Exception:
                import re

                m = re.search(r"requires\s*=\s*\[([^\]]*)\]", raw_text, re.DOTALL)
                if m:
                    reqs = re.findall(r"""["']([^"']+)["']""", m.group(1))
        if not reqs:
            reqs = ["setuptools"]

        import re

        modules: List[str] = []
        for req in reqs:
            dist = re.split(r"[<>=!~;\[\s]", req.strip(), maxsplit=1)[0].strip().lower()
            if not dist:
                continue
            mod = {
                "flit-core": "flit_core",
                "poetry-core": "poetry",
                "pdm-backend": "pdm",
            }.get(dist, dist.replace("-", "_"))
            if mod not in modules:
                modules.append(mod)
        return modules or ["setuptools"]

    @staticmethod
    def _detach_link_or_junction(link_path: Path) -> bool:
        """Detach an NTFS junction or symlink without deleting the target's contents."""
        link_path = Path(link_path)
        if not link_path.exists() and not os.path.islink(link_path):
            return True
        if os.name == "nt" and is_junction_or_reparse(link_path):
            try:
                os.rmdir(link_path)
                return True
            except OSError:
                return False
        if link_path.is_symlink():
            try:
                link_path.unlink(missing_ok=True)
                return True
            except OSError:
                return False
        return False

    @staticmethod
    def _create_active_junction(active_link: Path, target_dir: Path) -> bool:
        """Create an active NTFS junction or symlink pointing to target_dir."""
        active_link = Path(active_link)
        target_dir = Path(target_dir).resolve()
        if not target_dir.exists():
            return False

        if active_link.exists() or os.path.islink(active_link):
            if not SproutInstallerEngine._detach_link_or_junction(active_link):
                try:
                    if active_link.is_dir() and not any(active_link.iterdir()):
                        active_link.rmdir()
                    else:
                        return False
                except OSError:
                    return False

        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(active_link), str(target_dir)],
                capture_output=True,
                check=False,
                creationflags=windowless_creationflags(),
            )
            if active_link.exists():
                return True

        if os.name != "nt":
            try:
                active_link.symlink_to(target_dir, target_is_directory=True)
                return True
            except OSError:
                return False
        return False

    @staticmethod
    def _ensure_git_tracking(target_dir: Path, repo_url: Optional[str] = None) -> None:
        """Initialize git repo and configure remote origin if not already a git repository."""
        target_dir = Path(target_dir).resolve()
        if not target_dir.exists():
            return
        git_dir = target_dir / ".git"
        inside_worktree = False
        if git_dir.exists():
            inside_worktree = True
        else:
            try:
                chk = subprocess.run(
                    ["git", "rev-parse", "--is-inside-work-tree"],
                    cwd=str(target_dir),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    creationflags=windowless_creationflags(),
                )
                inside_worktree = chk.returncode == 0 and chk.stdout.strip().lower() == "true"
            except OSError:
                inside_worktree = False
        if not inside_worktree:
            try:
                subprocess.run(
                    ["git", "init"],
                    cwd=str(target_dir),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    check=False,
                    creationflags=windowless_creationflags(),
                )
            except OSError:
                pass
        if repo_url and git_dir.exists():
            try:
                res = subprocess.run(
                    ["git", "remote"],
                    cwd=str(target_dir),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    creationflags=windowless_creationflags(),
                )
                if "origin" not in res.stdout.split():
                    subprocess.run(
                        ["git", "remote", "add", "origin", str(repo_url)],
                        cwd=str(target_dir),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                        creationflags=windowless_creationflags(),
                    )
                else:
                    subprocess.run(
                        ["git", "remote", "set-url", "origin", str(repo_url)],
                        cwd=str(target_dir),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                        creationflags=windowless_creationflags(),
                    )
            except OSError:
                pass

    @classmethod
    def _can_skip_build_isolation(cls, python_exe: Path, project_dir: Path) -> bool:
        mods = cls._build_backend_modules(project_dir)
        needs_wheel = "setuptools" in mods
        probe = (
            "import importlib.util, sys; "
            f"mods = {mods!r}; "
            "ok = all(importlib.util.find_spec(m) is not None for m in mods); "
            + (
                'ok = ok and (importlib.util.find_spec("wheel") is not None '
                'or importlib.util.find_spec("setuptools.command.bdist_wheel") is not None); '
                if needs_wheel
                else ""
            )
            + "sys.exit(0 if ok else 1)"
        )
        try:
            res = subprocess.run(
                [os.path.abspath(str(python_exe)), "-c", probe],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
                timeout=60,
                creationflags=windowless_creationflags(),
            )
            return res.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    @staticmethod
    def _run_pip(
        python_exe: Path,
        args: List[str],
        cwd: Optional[Path] = None,
        timeout: int = 300,
    ) -> None:
        cmd = [os.path.abspath(str(python_exe)), "-m", "pip", *args]
        env = os.environ.copy()
        if not env.get("PIP_CACHE_DIR"):
            local_app = env.get("LOCALAPPDATA", "").strip()
            pip_cache = (
                Path(local_app) / "pip" / "Cache"
                if local_app
                else Path(tempfile.gettempdir()) / "aurasprout_pip_cache"
            )
            pip_cache.mkdir(parents=True, exist_ok=True)
            env["PIP_CACHE_DIR"] = str(pip_cache.resolve())
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
            timeout=timeout,
            creationflags=windowless_creationflags(),
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"pip command failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr or res.stdout}"
            )

    @staticmethod
    def _run_hook(
        hook_name: str,
        hook_script: Path,
        python_exe: Path,
        install_dir: Path,
        app_root: Path,
        manifest: AppManifest,
        port: int,
        artifacts_dir: Optional[Path] = None,
    ) -> None:
        if not hook_script.exists():
            raise FileNotFoundError(f"Lifecycle hook '{hook_name}' not found: {hook_script}")
        env = os.environ.copy()
        resolved_artifacts = artifacts_dir
        if resolved_artifacts is None or not resolved_artifacts.exists():
            resolved_artifacts = app_root / "artifacts"
            if not resolved_artifacts.exists() and (app_root.parent / "artifacts").exists():
                resolved_artifacts = app_root.parent / "artifacts"

        hook_env = {
            "AURASPROUT_INSTALL_DIR": str(install_dir),
            "AURASPROUT_APP_ROOT": str(app_root),
            "AURASPROUT_ARTIFACTS_DIR": str(resolved_artifacts),
            "AURASPROUT_PYTHON": str(python_exe),
            "AURASPROUT_PORT": str(port),
            "AURASPROUT_APP_ID": manifest.app_id,
            "AURASPROUT_APP_NAME": manifest.name,
            "AURASPROUT_VERSION": manifest.version,
            "AURASPROUT_HOOK": hook_name,
            # Deprecated legacy compatibility variables for migrated auraseed hooks (scheduled for removal in 0.2.0)
            "AURASEED_INSTALL_DIR": str(install_dir),
            "AURASEED_APP_ROOT": str(app_root),
            "AURASEED_BUNDLE_DIR": str(app_root),
            "AURASEED_ARTIFACTS_DIR": str(resolved_artifacts),
            "AURASEED_PYTHON": str(python_exe),
            "AURASEED_PORT": str(port),
            "AURASEED_APP_NAME": manifest.app_id,
            "AURASEED_VERSION": manifest.version,
            "AURASEED_HOOK": hook_name,
        }
        env.update(hook_env)
        cmd = [os.path.abspath(str(python_exe)), str(Path(hook_script).resolve())]
        try:
            hook_text = hook_script.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            hook_text = ""
        if "--install-dir" in hook_text:
            cmd.extend(
                [
                    "--install-dir",
                    str(install_dir),
                    "--bundle-dir",
                    str(app_root),
                    "--port",
                    str(port),
                    "--hook",
                    hook_name,
                ]
            )
        res = subprocess.run(
            cmd,
            cwd=str(install_dir),
            env=env,
            capture_output=True,
            text=True,
            shell=False,
            timeout=180,
        )
        if res.returncode != 0:
            msg = f"Lifecycle hook '{hook_name}' failed ({res.returncode}): {res.stderr or res.stdout}"
            _LOG.error("%s (script=%s, install_dir=%s)", msg, hook_script, install_dir)
            raise RuntimeError(msg)

    def _create_mvenv_with_profile_fallback(
        self,
        req: MvenvCreateRequest,
        mvenv_profile: Optional[MvenvProfileSpec],
    ) -> MvenvRecord:
        try:
            return self.mvenv_manager.create_venv(req)
        except ValueError:
            if (
                mvenv_profile is not None
                and mvenv_profile.preferred_python
                and mvenv_profile.python_version
                and req.python_spec == mvenv_profile.preferred_python
                and mvenv_profile.python_version != mvenv_profile.preferred_python
            ):
                req.python_spec = mvenv_profile.python_version
                return self.mvenv_manager.create_venv(req)
            raise

    @staticmethod
    def _build_mvenv_create_request(
        *,
        version: Optional[str] = None,
        **kwargs: Any,
    ) -> MvenvCreateRequest:
        import dataclasses

        if version is not None and any(
            f.name == "version" for f in dataclasses.fields(MvenvCreateRequest)
        ):
            kwargs["version"] = version
        return MvenvCreateRequest(**kwargs)

    def _ensure_mvenv(
        self,
        manifest: AppManifest,
        mvenv_name: Optional[str],
        base_python: Optional[str],
        sovereign: bool,
        mvenv_profile: Optional[MvenvProfileSpec] = None,
    ) -> MvenvRecord:
        target_name = resolve_target_mvenv(
            manifest,
            explicit_mvenv=mvenv_name,
            mvenv_profile=mvenv_profile,
            mvenv_manager=self.mvenv_manager,
        )

        existing = self.mvenv_manager.get_venv(target_name)
        if existing and Path(existing.python_path).exists():
            if mvenv_profile is not None:
                existing_ver = getattr(existing, "version", "1.0.0") or "1.0.0"
                existing_sha = str(existing.metadata.get("catalogMvenvSha256") or "").lower()
                profile_sha = str(mvenv_profile.sha256 or "").lower()
                if existing_ver != mvenv_profile.version or (
                    profile_sha and existing_sha and existing_sha != profile_sha
                ):
                    return self.mvenv_manager.update_venv(
                        target_name,
                        packages=(
                            list(mvenv_profile.packages) if mvenv_profile.packages else None
                        ),
                        constraints=(
                            list(mvenv_profile.constraints) if mvenv_profile.constraints else None
                        ),
                        version=mvenv_profile.version,
                        metadata_updates={
                            "catalogMvenvSpec": mvenv_profile.spec_uri,
                            "catalogMvenvSha256": mvenv_profile.sha256,
                            "compatibleApps": list(mvenv_profile.compatible_apps),
                        },
                        upgrade=True,
                    )
            return existing

        resolved_base = base_python
        if not resolved_base:
            env_base = (
                os.environ.get("AURASPROUT_BASE_PYTHON")
                or os.environ.get("AURASEED_BASE_PYTHON")
                or ""
            ).strip()
            if env_base and Path(env_base).exists():
                resolved_base = env_base

        orphan_dir = (self.mvenv_manager.root_path / target_name).exists()
        effective_sovereign = mvenv_profile.sovereign if mvenv_profile is not None else sovereign
        req = self._build_mvenv_create_request(
            name=target_name,
            base_python=resolved_base,
            packages=(
                list(mvenv_profile.packages)
                if (mvenv_profile and mvenv_profile.packages)
                else None
            ),
            sovereign=effective_sovereign,
            force=(existing is not None) or orphan_dir,
            python_spec=(
                (mvenv_profile.preferred_python or mvenv_profile.python_version)
                if mvenv_profile is not None
                else None
            ),
            version=(
                mvenv_profile.version
                if mvenv_profile is not None
                else (manifest.distribution.mvenv_version or "1.0.0")
            ),
            tags=(
                {
                    "catalogMvenvSpec": mvenv_profile.spec_uri,
                    "catalogMvenvSha256": mvenv_profile.sha256,
                    "compatibleApps": list(mvenv_profile.compatible_apps),
                }
                if mvenv_profile is not None
                else None
            ),
        )
        return self._create_mvenv_with_profile_fallback(req, mvenv_profile)

    @staticmethod
    def _detect_gui_extras(manifest: AppManifest, src_root: Path) -> List[str]:
        if not manifest.gui_entry_points:
            return []
        pyproject = src_root / "pyproject.toml"
        if not pyproject.is_file():
            return []
        try:
            import tomllib
        except ImportError:
            return []
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        opt_deps = data.get("project", {}).get("optional-dependencies", {})
        if not isinstance(opt_deps, dict):
            return []
        return [extra for extra in ("gui", "ui") if extra in opt_deps]

    def _install_dependencies_and_source(
        self,
        manifest: AppManifest,
        python_exe: Path,
        payload_root: Path,
        src_root: Path,
        wheelhouse_dir: Optional[Path],
        editable: bool,
        mvenv_profile: Optional[MvenvProfileSpec] = None,
    ) -> None:
        constraints_tmp: Optional[Path] = None
        constraint_args: List[str] = []
        if mvenv_profile is not None and mvenv_profile.constraints:
            fd, tmp_name = tempfile.mkstemp(prefix="aurasprout_constraints_", suffix=".txt")
            os.close(fd)
            constraints_tmp = Path(tmp_name)
            constraints_tmp.write_text(
                "\n".join(mvenv_profile.constraints) + "\n", encoding="utf-8"
            )
            constraint_args = ["--constraint", str(constraints_tmp)]
        try:
            self._install_dependencies_and_source_inner(
                manifest=manifest,
                python_exe=python_exe,
                payload_root=payload_root,
                src_root=src_root,
                wheelhouse_dir=wheelhouse_dir,
                editable=editable,
                constraint_args=constraint_args,
            )
        finally:
            if constraints_tmp is not None:
                try:
                    constraints_tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _install_dependencies_and_source_inner(
        self,
        manifest: AppManifest,
        python_exe: Path,
        payload_root: Path,
        src_root: Path,
        wheelhouse_dir: Optional[Path],
        editable: bool,
        constraint_args: List[str],
    ) -> None:
        resolved_wh = Path(wheelhouse_dir).resolve() if wheelhouse_dir else None
        if resolved_wh is None and manifest.distribution.wheelhouse_path:
            for base in (payload_root, src_root):
                try:
                    cand = validate_within_root(base, manifest.distribution.wheelhouse_path)
                    if cand.exists() and cand.is_dir():
                        resolved_wh = cand
                        break
                except ValueError:
                    continue
        if resolved_wh is None:
            for cand in (
                payload_root / "wheels",
                payload_root / "wheelhouse",
                src_root / "wheels",
                src_root / "wheelhouse",
            ):
                if cand.exists() and cand.is_dir():
                    resolved_wh = cand
                    break

        if resolved_wh is not None and resolved_wh.exists():
            wh_files = sorted(
                p
                for p in resolved_wh.iterdir()
                if p.is_file() and p.suffix.lower() in (".whl", ".gz", ".zip")
            )
            req_txt = src_root / "requirements.txt"
            if req_txt.exists():
                self._run_pip(
                    python_exe,
                    [
                        "install",
                        "--no-index",
                        "--find-links",
                        str(resolved_wh),
                        *constraint_args,
                        "-r",
                        str(req_txt),
                    ],
                    cwd=src_root,
                )
            elif wh_files and not self._has_python_project(src_root):
                self._run_pip(
                    python_exe,
                    [
                        "install",
                        "--no-index",
                        "--find-links",
                        str(resolved_wh),
                        *[str(w) for w in wh_files],
                    ],
                    cwd=src_root,
                )

        if self._has_python_project(src_root):
            pip_args = list(manifest.distribution.pip_install_args)
            if not pip_args:
                pip_args = ["install"]
                if resolved_wh is not None and resolved_wh.exists():
                    if not self._can_skip_build_isolation(python_exe, src_root):
                        backend_pkgs = [
                            pkg
                            for pkg in ("setuptools", "wheel")
                            if any(resolved_wh.glob(f"{pkg}*"))
                        ]
                        if backend_pkgs:
                            self._run_pip(
                                python_exe,
                                [
                                    "install",
                                    "--no-index",
                                    "--find-links",
                                    str(resolved_wh),
                                    *backend_pkgs,
                                ],
                                cwd=src_root,
                            )
                    pip_args.extend(["--no-index", "--find-links", str(resolved_wh)])
                    if self._can_skip_build_isolation(python_exe, src_root):
                        pip_args.append("--no-build-isolation")
                elif self._can_skip_build_isolation(python_exe, src_root):
                    pip_args.append("--no-build-isolation")
                target_spec = str(src_root)
                if resolved_wh is None:
                    extras = self._detect_gui_extras(manifest, src_root)
                    if extras:
                        target_spec = f"{src_root}[{','.join(extras)}]"
                if editable:
                    pip_args.extend(["-e", target_spec])
                else:
                    pip_args.append(target_spec)
                if constraint_args:
                    pip_args.extend(constraint_args)
            elif pip_args[0] != "install":
                pip_args = ["install", *pip_args]
            self._run_pip(python_exe, pip_args, cwd=src_root)

        for rel_sub in manifest.distribution.subprojects:
            sub_dir = validate_within_root(src_root, rel_sub)
            if not sub_dir.exists():
                raise FileNotFoundError(f"Configured subproject not found: {sub_dir}")
            if resolved_wh is not None and resolved_wh.exists():
                sub_args = [
                    "install",
                    "--no-index",
                    "--find-links",
                    str(resolved_wh),
                ]
                if self._can_skip_build_isolation(python_exe, sub_dir):
                    sub_args.append("--no-build-isolation")
            elif self._can_skip_build_isolation(python_exe, sub_dir):
                sub_args = ["install", "--no-build-isolation"]
            else:
                sub_args = ["install"]
            sub_args.extend(["-e", str(sub_dir)] if editable else [str(sub_dir)])
            self._run_pip(python_exe, sub_args, cwd=sub_dir)

    def _copy_app_artifacts(
        self,
        manifest: AppManifest,
        payload_root: Path,
        src_root: Path,
        version_dir: Path,
    ) -> None:
        if (payload_root / "artifacts").exists():
            shutil.copytree(
                payload_root / "artifacts", version_dir / "artifacts", dirs_exist_ok=True
            )
        for pattern in manifest.distribution.artifacts:
            for matched in src_root.glob(pattern):
                if matched.is_file():
                    rel = matched.relative_to(src_root)
                    dest = validate_within_root(version_dir / "artifacts", rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(matched, dest)

    def install_from_directory(
        self,
        source_dir: Path,
        dest_dir: Optional[Path] = None,
        mvenv_name: Optional[str] = None,
        base_python: Optional[str] = None,
        editable: bool = False,
        create_shortcut: bool = False,
        enable_autostart: bool = False,
        port: Optional[int] = None,
        channel: str = "stable",
        sovereign: bool = True,
        desktop_dir: Optional[Path] = None,
        skills_dir: Optional[Path] = None,
        release_key: Optional[str] = None,
        source_fingerprint: Optional[str] = None,
        git_branch: Optional[str] = None,
        git_commit_sha: Optional[str] = None,
        mvenv_profile: Optional[MvenvProfileSpec] = None,
        progress_cb: Optional[ProgressCallback] = None,
        _emit_plan: bool = True,
    ) -> InstalledAppRecord:
        if _emit_plan:
            _emit_progress(
                progress_cb,
                "plan",
                steps=[
                    {"id": "stage", "label": "Stage files & run pre-install hooks"},
                    {"id": "mvenv", "label": "Prepare isolated Python environment"},
                    {"id": "install", "label": "Install dependencies & package"},
                    {"id": "finalize", "label": "Run post-install hooks, launchers & register app"},
                ],
            )
        _emit_progress(progress_cb, "step", stepId="stage", status="in_progress", detail=f"Staging {source_dir}")
        payload_root = Path(source_dir).resolve()
        if not payload_root.exists():
            raise FileNotFoundError(f"Application source directory not found: {payload_root}")

        manifest = AppManifest.from_file(payload_root)
        app_id = validate_identifier(manifest.app_id, "appId")
        ver = validate_release_id(manifest.version, "version")
        effective_key = validate_release_id(release_key or ver, "releaseKey")

        is_packaged_archive = (
            (payload_root / "app.manifest.json").exists()
            and (payload_root / "src").is_dir()
            and not self._has_python_project(payload_root)
        )
        src_root = (
            payload_root / "src"
            if (
                is_packaged_archive
                or (payload_root / "src" / "app.manifest.json").exists()
                or (
                    (payload_root / "src").is_dir()
                    and self._has_python_project(payload_root / "src")
                )
            )
            else payload_root
        )

        install_root = (
            Path(dest_dir).resolve()
            if dest_dir is not None
            else validate_within_root(self.registry.apps_dir, app_id)
        )
        versions_root = install_root / "versions"
        version_dir = validate_within_root(versions_root, effective_key)
        app_data_dir = install_root / "app_data"
        install_root.mkdir(parents=True, exist_ok=True)
        versions_root.mkdir(parents=True, exist_ok=True)
        app_data_dir.mkdir(parents=True, exist_ok=True)

        # Preserve previous versions & app_data across upgrades
        existing_record = self.registry.get(app_id)
        prev_versions = list(existing_record.previous_versions) if existing_record else []
        prev_key = (
            (existing_record.release_key or existing_record.version)
            if existing_record
            else None
        )
        if prev_key and prev_key != effective_key and prev_key not in prev_versions:
            prev_versions.append(prev_key)

        if version_dir.exists():
            shutil.rmtree(version_dir)
        version_dir.mkdir(parents=True, exist_ok=True)

        src_copy_target = version_dir / "src"
        shutil.copytree(
            src_root,
            src_copy_target,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(
                "__pycache__",
                "*.pyc",
                ".git",
                ".pytest_cache",
                ".ruff_cache",
                ".venv",
                "venv",
                "dist",
                "build",
                ".sprout",
                "*.egg-info",
            ),
        )
        manifest.to_file(version_dir / "app.manifest.json")
        self._copy_app_artifacts(manifest, payload_root, src_root, version_dir)

        _emit_progress(
            progress_cb,
            "step",
            stepId="mvenv",
            status="in_progress",
            detail=f"Preparing MVenv for {app_id}",
            completePrevious=False,
        )
        mvenv_rec = self._ensure_mvenv(
            manifest, mvenv_name, base_python, sovereign=sovereign, mvenv_profile=mvenv_profile
        )
        python_exe = Path(os.path.abspath(str(mvenv_rec.python_path)))
        assigned_port = int(port or manifest.distribution.default_port or 8000)

        artifacts_target = version_dir / "artifacts"
        pre_hook_rel = manifest.distribution.hooks.get(
            "preInstall"
        ) or manifest.distribution.hooks.get("pre_install")
        if pre_hook_rel:
            _emit_progress(progress_cb, "step", stepId="stage", status="in_progress", detail=f"Running pre-install hook ({pre_hook_rel})")
            hook_base = payload_root if (payload_root / pre_hook_rel).exists() else src_root
            hook_path = validate_within_root(hook_base, pre_hook_rel)
            self._run_hook(
                "preInstall",
                hook_path,
                python_exe,
                install_root,
                payload_root,
                manifest,
                assigned_port,
                artifacts_dir=artifacts_target,
            )
        _emit_progress(progress_cb, "step", stepId="stage", status="completed", detail=f"Staged v{ver}")
        _emit_progress(progress_cb, "step", stepId="mvenv", status="completed", detail=f"Using {mvenv_rec.name}")

        _emit_progress(
            progress_cb,
            "step",
            stepId="install",
            status="in_progress",
            detail=f"Installing {app_id} dependencies & package...",
        )
        install_target_src = src_root if editable else src_copy_target
        self._install_dependencies_and_source(
            manifest=manifest,
            python_exe=python_exe,
            payload_root=payload_root,
            src_root=install_target_src,
            wheelhouse_dir=None,
            editable=editable,
            mvenv_profile=mvenv_profile,
        )
        _emit_progress(progress_cb, "step", stepId="install", status="completed", detail="Dependencies & package installed")
        _emit_progress(
            progress_cb,
            "step",
            stepId="finalize",
            status="in_progress",
            detail="Running post-install hooks, launchers & registration...",
        )

        post_hook_rel = manifest.distribution.hooks.get(
            "postInstall"
        ) or manifest.distribution.hooks.get("post_install")
        if post_hook_rel:
            hook_base = payload_root if (payload_root / post_hook_rel).exists() else src_root
            hook_path = validate_within_root(hook_base, post_hook_rel)
            self._run_hook(
                "postInstall",
                hook_path,
                python_exe,
                install_root,
                payload_root,
                manifest,
                assigned_port,
                artifacts_dir=artifacts_target,
            )

        for raw_cmd in manifest.distribution.post_install_commands:
            cmd_str = (
                str(raw_cmd)
                .replace("{python}", str(python_exe))
                .replace("{port}", str(assigned_port))
                .replace("{install_dir}", str(install_root))
                .replace("{app_root}", str(payload_root))
                .replace("{artifacts_dir}", str(artifacts_target))
                .strip()
            )
            if not cmd_str:
                continue
            tokens = split_command_tokens(cmd_str)
            if not tokens:
                continue
            cmd_res = subprocess.run(
                tokens,
                cwd=str(install_root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
                timeout=120,
                creationflags=windowless_creationflags(),
            )
            if cmd_res.returncode != 0:
                raise RuntimeError(
                    f"post_install_commands entry {raw_cmd!r} failed: {cmd_res.stderr or cmd_res.stdout}"
                )

        entrypoint_cmd = manifest.distribution.entrypoint_command or (
            manifest.gui_entry_points[0].entry_command if manifest.gui_entry_points else f"{app_id}"
        )
        launchers: Dict[str, str] = {}
        if manifest.distribution.create_launchers:
            launchers = generate_launchers(
                install_dir=install_root,
                app_id=app_id,
                python_exe=python_exe,
                entrypoint_command=entrypoint_cmd,
                port=assigned_port,
                mvenv_root=Path(mvenv_rec.path),
            )
            primary_launcher = launchers.get("bat") or launchers.get("ps1") or launchers.get("sh")
            sm_target = (
                Path(launchers["pythonw"])
                if (launchers.get("pythonw") and launchers.get("pyw"))
                else (Path(primary_launcher) if primary_launcher else None)
            )
            sm_args = (
                f'"{launchers["pyw"]}"'
                if (launchers.get("pythonw") and launchers.get("pyw"))
                else ""
            )
            if sm_target is not None:
                resolved_icon: Optional[Path] = None
                raw_icon = (
                    manifest.gui_entry_points[0].icon_path
                    if manifest.gui_entry_points and manifest.gui_entry_points[0].icon_path
                    else None
                )
                if raw_icon:
                    for base_dir in (src_copy_target, version_dir, artifacts_target):
                        try:
                            cand_icon = validate_within_root(base_dir, raw_icon)
                        except ValueError:
                            continue
                        if cand_icon.exists() and cand_icon.is_file():
                            resolved_icon = cand_icon
                            break
                sm_shortcut = create_user_start_menu_shortcut(
                    app_id=app_id,
                    display_name=manifest.name,
                    launcher_path=sm_target,
                    arguments=sm_args,
                    working_dir=app_data_dir,
                    description=manifest.description or manifest.name,
                    icon_path=resolved_icon,
                    refresh_cache=True,
                )
                if sm_shortcut is not None:
                    launchers["start_menu_shortcut"] = str(sm_shortcut)
            if (
                create_shortcut
                and manifest.distribution.create_desktop_shortcut
                and primary_launcher
            ):
                desk_launcher = (
                    Path(launchers["pyw"])
                    if (launchers.get("pythonw") and launchers.get("pyw"))
                    else Path(primary_launcher)
                )
                shortcut = create_user_desktop_shortcut(
                    app_id=app_id,
                    display_name=manifest.name,
                    launcher_path=desk_launcher,
                    desktop_dir=desktop_dir,
                    pythonw_path=Path(launchers["pythonw"]) if launchers.get("pythonw") else None,
                )
                if shortcut is not None:
                    launchers["desktop_shortcut"] = str(shortcut)
            if enable_autostart and primary_launcher:
                autostart_path = configure_user_autostart(app_id, [primary_launcher], enabled=True)
                if autostart_path is not None:
                    launchers["autostart"] = str(autostart_path)

        InstalledAppsRegistry.write_active_version_pointer(
            install_dir=install_root,
            app_id=app_id,
            version=ver,
            previous_versions=prev_versions,
            attached_mode="extracted",
            source_path=str(src_copy_target),
            repository_url=manifest.repository_url,
            release_key=effective_key,
            source_fingerprint=source_fingerprint,
            git_branch=git_branch,
            git_commit_sha=git_commit_sha,
        )

        active_link = install_root / "active"
        self._create_active_junction(active_link, src_copy_target)
        self._ensure_git_tracking(src_copy_target, manifest.repository_url)

        # Preserve prior volunteer opt-in preference when upgrading; default STRICTLY False for new installs.
        prev_vol: Dict[str, bool] = {}
        if existing_record:
            prev_vol = {s.mas_id: s.volunteer_enabled for s in existing_record.services}

        service_states = [
            InstalledServiceState(
                mas_id=svc.mas_id,
                mode=svc.mode,
                runtime=svc.runtime,
                display_name=svc.display_name,
                volunteer_enabled=bool(prev_vol.get(svc.mas_id, False)),
                state="Installed",
            )
            for svc in manifest.services
        ]

        registered_skills: List[str] = []
        if manifest.distribution.skills:
            skills_root = (
                Path(skills_dir).resolve()
                if skills_dir is not None
                else (Path.home() / ".agents" / "skills").resolve()
            )
            skills_root.mkdir(parents=True, exist_ok=True)
            for rel_skill in manifest.distribution.skills:
                resolved_skill: Optional[Path] = None
                for base_dir in (src_copy_target, version_dir):
                    try:
                        cand = validate_within_root(base_dir, rel_skill)
                    except ValueError:
                        continue
                    if cand.exists():
                        resolved_skill = cand
                        break
                if resolved_skill is None:
                    continue
                if resolved_skill.is_dir():
                    skill_name = validate_identifier(resolved_skill.name, "skillName")
                    cand_dest = skills_root / skill_name
                    if is_junction_or_reparse(cand_dest):
                        try:
                            os.rmdir(cand_dest)
                        except OSError:
                            pass
                    elif cand_dest.is_symlink():
                        try:
                            cand_dest.unlink()
                        except OSError:
                            pass
                    dest_skill = validate_within_root(skills_root, skill_name)
                    shutil.copytree(resolved_skill, dest_skill, dirs_exist_ok=True)
                    registered_skills.append(str(dest_skill))
                    if skills_dir is None:
                        try:
                            from aurasprout.installer.harness import link_skill_to_harnesses

                            for hl in link_skill_to_harnesses(dest_skill):
                                registered_skills.append(str(hl))
                        except (ImportError, OSError):
                            pass
                elif resolved_skill.is_file():
                    parent_name = resolved_skill.parent.name
                    skill_name = validate_identifier(
                        parent_name if parent_name not in ("", "skills") else app_id,
                        "skillName",
                    )
                    dest_skill = validate_within_root(skills_root, skill_name)
                    dest_skill.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(resolved_skill, dest_skill / resolved_skill.name)
                    registered_skills.append(str(dest_skill))
                    if skills_dir is None:
                        try:
                            from aurasprout.installer.harness import link_skill_to_harnesses

                            for hl in link_skill_to_harnesses(dest_skill):
                                registered_skills.append(str(hl))
                        except (ImportError, OSError):
                            pass

        cli_shims = register_cli_entrypoints(
            manifest.cli_entry_points,
            app_root=src_copy_target,
            python_exe=python_exe,
            paths=self.paths,
            env_overrides={
                "AURASPROUT_HOME": str(self.paths.user_root),
                "AURASPROUT_CELL_ROOT": str(self.paths.cell_root),
            },
        )
        record = InstalledAppRecord(
            app_id=app_id,
            name=manifest.name,
            version=ver,
            install_path=str(install_root),
            mvenv_name=mvenv_rec.name,
            mvenv_path=mvenv_rec.path,
            python_path=str(python_exe),
            channel=channel,
            port=assigned_port,
            services=service_states,
            launchers=launchers,
            cli_shims=cli_shims,
            registered_skills=registered_skills,
            previous_versions=prev_versions,
            repository_url=manifest.repository_url,
            attached_mode="extracted",
            source_path=str(src_copy_target),
            release_key=effective_key,
            source_fingerprint=source_fingerprint,
            git_branch=git_branch,
            git_commit_sha=git_commit_sha,
        )
        self.registry.register(record)
        _emit_progress(progress_cb, "step", stepId="finalize", status="completed", detail=f"Registered {app_id} v{ver}")
        return record

    def install_from_package(
        self,
        package_path: Path,
        dest_dir: Optional[Path] = None,
        expected_sha256: Optional[str] = None,
        mvenv_name: Optional[str] = None,
        base_python: Optional[str] = None,
        create_shortcut: bool = False,
        enable_autostart: bool = False,
        port: Optional[int] = None,
        channel: str = "stable",
        sovereign: bool = True,
        desktop_dir: Optional[Path] = None,
        skills_dir: Optional[Path] = None,
        release_key: Optional[str] = None,
        source_fingerprint: Optional[str] = None,
        git_branch: Optional[str] = None,
        git_commit_sha: Optional[str] = None,
        mvenv_profile: Optional[MvenvProfileSpec] = None,
        progress_cb: Optional[ProgressCallback] = None,
        _emit_plan: bool = True,
    ) -> InstalledAppRecord:
        if _emit_plan:
            _emit_progress(
                progress_cb,
                "plan",
                steps=[
                    {"id": "verify", "label": "Verify package archive"},
                    {"id": "extract", "label": "Extract package archive"},
                    {"id": "stage", "label": "Stage files & run pre-install hooks"},
                    {"id": "mvenv", "label": "Prepare isolated Python environment"},
                    {"id": "install", "label": "Install dependencies & package"},
                    {"id": "finalize", "label": "Run post-install hooks, launchers & register app"},
                ],
            )
        _emit_progress(progress_cb, "step", stepId="verify", status="in_progress", detail=f"Checking {package_path}")
        pkg = Path(package_path).resolve()
        if not pkg.exists():
            raise FileNotFoundError(f"Package archive not found: {pkg}")
        if expected_sha256:
            verify_sha256(pkg, expected_sha256)
        _emit_progress(progress_cb, "step", stepId="verify", status="completed", detail=pkg.name)

        staging = Path(tempfile.mkdtemp(prefix="aurasprout_install_"))
        try:
            _emit_progress(progress_cb, "step", stepId="extract", status="in_progress", detail=f"Extracting {pkg.name}")
            extract_archive_safely(pkg, staging)
            _emit_progress(progress_cb, "step", stepId="extract", status="completed", detail=f"Extracted {pkg.name}")
            return self.install_from_directory(
                source_dir=staging,
                dest_dir=dest_dir,
                mvenv_name=mvenv_name,
                base_python=base_python,
                editable=False,
                create_shortcut=create_shortcut,
                enable_autostart=enable_autostart,
                port=port,
                channel=channel,
                sovereign=sovereign,
                desktop_dir=desktop_dir,
                skills_dir=skills_dir,
                release_key=release_key,
                source_fingerprint=source_fingerprint,
                git_branch=git_branch,
                git_commit_sha=git_commit_sha,
                mvenv_profile=mvenv_profile,
                progress_cb=progress_cb,
                _emit_plan=False,
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def install_from_catalog(
        self,
        source: str,
        app_id: str,
        version: Optional[str] = None,
        channel: Optional[str] = "stable",
        dest_dir: Optional[Path] = None,
        mvenv_name: Optional[str] = None,
        base_python: Optional[str] = None,
        create_shortcut: bool = False,
        port: Optional[int] = None,
        workspace_dir: Optional[Path] = None,
        editable: Optional[bool] = None,
        track: Optional[str] = None,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> InstalledAppRecord:
        _emit_progress(
            progress_cb,
            "plan",
            steps=[
                {"id": "resolve", "label": "Resolve catalog entry"},
                {"id": "fetch", "label": "Fetch application source / package"},
                {"id": "mvenv", "label": "Prepare isolated Python environment"},
                {"id": "install", "label": "Install dependencies & package"},
                {"id": "finalize", "label": "Create launchers, skills & register app"},
            ],
        )
        _emit_progress(progress_cb, "step", stepId="resolve", status="in_progress", detail=f"Fetching manifest for {app_id}")
        cat_manifest, app_entry, ver_entry = self.catalog_manager.resolve_catalog_entry(
            source=source,
            app_id=app_id,
            version=version,
            channel=channel,
            track=track,
        )
        effective_mvenv_name = mvenv_name
        if not effective_mvenv_name and isinstance(ver_entry.custom, dict):
            cv = ver_entry.custom.get("mvenv")
            if isinstance(cv, str) and cv.strip():
                effective_mvenv_name = cv.strip()
        if not effective_mvenv_name and isinstance(app_entry.custom, dict):
            ca = app_entry.custom.get("mvenv")
            if isinstance(ca, str) and ca.strip():
                effective_mvenv_name = ca.strip()
        mvenv_profile: Optional[MvenvProfileSpec] = None
        if effective_mvenv_name:
            mvenv_profile = self.catalog_manager.resolve_mvenv_profile(
                source=source,
                mvenv_name=effective_mvenv_name,
                manifest=cat_manifest,
                refresh=False,
            )
        if ver_entry.is_git:
            if not ver_entry.git_url:
                raise ValueError(
                    f"Git catalog entry {app_id!r} v{ver_entry.version} is missing gitUrl"
                )
            safe_id = validate_identifier(app_entry.app_id or app_id, "appId")
            existing = self.registry.get(safe_id)
            standalone_dir = (self.paths.user_root / "standalone").resolve()
            existing_is_standalone = (
                existing is not None
                and Path(existing.install_path).resolve() == standalone_dir
            )
            install_root = (
                Path(dest_dir).resolve()
                if dest_dir is not None
                else (
                    Path(existing.install_path).resolve()
                    if existing is not None and not existing_is_standalone
                    else validate_within_root(self.registry.apps_dir, safe_id)
                )
            )
            clone_dir = (
                Path(workspace_dir).resolve()
                if workspace_dir is not None
                else (install_root / "source").resolve()
            )
            use_editable = True if editable is None else bool(editable)
            if use_editable:
                _emit_progress(
                    progress_cb,
                    "plan",
                    steps=[
                        {"id": "resolve", "label": "Resolve catalog entry"},
                        {"id": "fetch", "label": "Clone or update Git repository"},
                        {"id": "mvenv", "label": "Prepare isolated Python environment"},
                        {"id": "install", "label": "Install dependencies & package (editable)"},
                        {"id": "finalize", "label": "Create launchers, skills & register app"},
                    ],
                )
            else:
                _emit_progress(
                    progress_cb,
                    "plan",
                    steps=[
                        {"id": "resolve", "label": "Resolve catalog entry"},
                        {"id": "fetch", "label": "Clone or update Git repository"},
                        {"id": "stage", "label": "Stage files & run pre-install hooks"},
                        {"id": "mvenv", "label": "Prepare isolated Python environment"},
                        {"id": "install", "label": "Install dependencies & package"},
                        {"id": "finalize", "label": "Run post-install hooks, launchers & register app"},
                    ],
                )
            _emit_progress(
                progress_cb,
                "step",
                stepId="resolve",
                status="completed",
                detail=f"{safe_id} v{ver_entry.version} ({ver_entry.channel})",
            )
            _emit_progress(
                progress_cb,
                "step",
                stepId="fetch",
                status="in_progress",
                detail=f"Syncing {ver_entry.git_url} ({ver_entry.git_ref or 'default'})",
            )
            sync_res = clone_or_update_git_app(
                ver_entry.git_url,
                clone_dir,
                ref=ver_entry.git_ref,
                commit_sha=ver_entry.git_commit_sha,
                pin_commit=not use_editable,
            )
            _emit_progress(
                progress_cb,
                "step",
                stepId="fetch",
                status="completed",
                detail=f"Synced {sync_res.commit_sha[:12]}" if sync_res.commit_sha else "Repository synced",
            )
            app_workspace = (
                validate_within_root(sync_res.repo_dir, ver_entry.git_subdir)
                if ver_entry.git_subdir
                else sync_res.repo_dir
            )
            if use_editable:
                return self.attach_workspace(
                    workspace_dir=app_workspace,
                    app_id=safe_id,
                    mvenv_name=effective_mvenv_name,
                    base_python=base_python,
                    create_shortcut=create_shortcut,
                    port=port or ver_entry.default_port,
                    dest_dir=install_root,
                    channel=ver_entry.channel,
                    repository_url=ver_entry.git_url,
                    mvenv_profile=mvenv_profile,
                    progress_cb=progress_cb,
                    _emit_plan=False,
                )
            return self.install_from_directory(
                source_dir=app_workspace,
                dest_dir=install_root,
                mvenv_name=effective_mvenv_name,
                base_python=base_python,
                editable=False,
                create_shortcut=create_shortcut,
                port=port or ver_entry.default_port,
                channel=ver_entry.channel,
                release_key=ver_entry.effective_release_id,
                source_fingerprint=ver_entry.computed_fingerprint or None,
                git_branch=ver_entry.git_branch or ver_entry.git_ref,
                git_commit_sha=ver_entry.git_commit_sha or sync_res.commit_sha or None,
                mvenv_profile=mvenv_profile,
                progress_cb=progress_cb,
                _emit_plan=False,
            )

        _emit_progress(
            progress_cb,
            "plan",
            steps=[
                {"id": "resolve", "label": "Resolve catalog entry"},
                {"id": "fetch", "label": "Download & verify .apkg (SHA-256)"},
                {"id": "extract", "label": "Extract package archive"},
                {"id": "stage", "label": "Stage files & run pre-install hooks"},
                {"id": "mvenv", "label": "Prepare isolated Python environment"},
                {"id": "install", "label": "Install dependencies & package"},
                {"id": "finalize", "label": "Run post-install hooks, launchers & register app"},
            ],
        )
        _emit_progress(
            progress_cb,
            "step",
            stepId="resolve",
            status="completed",
            detail=f"{app_entry.app_id} v{ver_entry.version} ({ver_entry.channel})",
        )
        _emit_progress(
            progress_cb,
            "step",
            stepId="fetch",
            status="in_progress",
            detail=f"Downloading {app_entry.app_id} v{ver_entry.version}...",
        )
        dl_dir = Path(tempfile.mkdtemp(prefix="aurasprout_cat_install_"))
        try:
            bundle_path, dl_ver = self.catalog_manager.download_verified_package(
                source=source,
                app_id=app_id,
                version=version,
                channel=channel,
                dest_dir=dl_dir,
                track=track,
            )
            _emit_progress(
                progress_cb,
                "step",
                stepId="fetch",
                status="completed",
                detail=bundle_path.name,
            )
            return self.install_from_package(
                package_path=bundle_path,
                dest_dir=dest_dir,
                expected_sha256=dl_ver.bundle_sha256 or None,
                mvenv_name=effective_mvenv_name,
                base_python=base_python,
                create_shortcut=create_shortcut,
                port=port or dl_ver.default_port,
                channel=dl_ver.channel,
                release_key=dl_ver.effective_release_id,
                source_fingerprint=dl_ver.computed_fingerprint or None,
                git_branch=dl_ver.git_branch or (dl_ver.provenance.git_branch if dl_ver.provenance else None),
                git_commit_sha=dl_ver.git_commit_sha or (dl_ver.provenance.git_commit_sha if dl_ver.provenance else None),
                mvenv_profile=mvenv_profile,
                progress_cb=progress_cb,
                _emit_plan=False,
            )
        finally:
            shutil.rmtree(dl_dir, ignore_errors=True)

    def rollback_app(
        self,
        app_id: str,
        target_version: Optional[str] = None,
    ) -> InstalledAppRecord:
        safe_id = validate_identifier(app_id, "appId")
        record = self.registry.get(safe_id)
        if record is None:
            raise KeyError(f"Application {safe_id!r} is not installed")

        install_root = Path(record.install_path).resolve()
        candidate_version = target_version or (
            record.previous_versions[-1] if record.previous_versions else None
        )
        if not candidate_version:
            raise ValueError(f"No previous version available to rollback for {safe_id!r}")

        ver_safe = validate_release_id(candidate_version, "version")
        target_dir = validate_within_root(install_root / "versions", ver_safe)
        if not target_dir.exists():
            raise FileNotFoundError(f"Rollback version directory missing: {target_dir}")
        active_src_dir = (target_dir / "src") if (target_dir / "src").is_dir() else target_dir

        manifest = AppManifest.from_file(target_dir)
        current_key = record.release_key or record.version
        updated_prev = [v for v in record.previous_versions if v != ver_safe]
        if current_key not in updated_prev:
            updated_prev.append(current_key)

        InstalledAppsRegistry.write_active_version_pointer(
            install_dir=install_root,
            app_id=safe_id,
            version=manifest.version,
            previous_versions=updated_prev,
            attached_mode="extracted",
            source_path=str(active_src_dir),
            repository_url=manifest.repository_url or record.repository_url,
            release_key=ver_safe,
        )
        self._create_active_junction(install_root / "active", active_src_dir)
        record.version = manifest.version
        record.release_key = ver_safe
        record.attached_mode = "extracted"
        record.source_path = str(active_src_dir)
        record.previous_versions = updated_prev
        if record.launchers:
            python_exe = (
                Path(os.path.abspath(str(record.python_path)))
                if record.python_path
                else Path(os.path.abspath(str(sys.executable)))
            )
            entrypoint_cmd = manifest.distribution.entrypoint_command or (
                manifest.gui_entry_points[0].entry_command if manifest.gui_entry_points else safe_id
            )
            new_launchers = generate_launchers(
                install_dir=install_root,
                app_id=safe_id,
                python_exe=python_exe,
                entrypoint_command=entrypoint_cmd,
                port=record.port,
                mvenv_root=Path(record.mvenv_path) if record.mvenv_path else None,
            )
            if "desktop_shortcut" in record.launchers:
                new_launchers["desktop_shortcut"] = record.launchers["desktop_shortcut"]
            if "start_menu_shortcut" in record.launchers:
                new_launchers["start_menu_shortcut"] = record.launchers["start_menu_shortcut"]
            record.launchers = new_launchers
        if manifest.services:
            vol_map = {s.mas_id: s.volunteer_enabled for s in record.services}
            record.services = [
                InstalledServiceState(
                    mas_id=svc.mas_id,
                    mode=svc.mode,
                    runtime=svc.runtime,
                    display_name=svc.display_name,
                    volunteer_enabled=bool(vol_map.get(svc.mas_id, False)),
                    state="Installed",
                )
                for svc in manifest.services
            ]
        self.registry.register(record)
        return record

    def uninstall_app(self, app_id: str, remove_mvenv: bool = False) -> bool:
        safe_id = validate_identifier(app_id, "appId")
        record = self.registry.get(safe_id)
        if record is None:
            return False

        shortcut_str = record.launchers.get("desktop_shortcut")
        if shortcut_str:
            shortcut_path = Path(shortcut_str)
            if shortcut_path.exists():
                shortcut_path.unlink()
        else:
            d_dir = resolve_user_desktop_dir()
            for cand in (d_dir / f"{safe_id}.cmd", d_dir / f"aurasprout-{safe_id}.desktop"):
                if cand.exists():
                    cand.unlink()

        sm_str = record.launchers.get("start_menu_shortcut")
        if sm_str:
            sm_path = Path(sm_str)
            if sm_path.exists():
                sm_path.unlink()
                from auraseed.lifecycle import refresh_os_shell_cache

                refresh_os_shell_cache(sm_path.parent)

        configure_user_autostart(safe_id, [], enabled=False)

        if record.cli_shims:
            remove_cli_entrypoints(record.cli_shims)

        for skill_path_str in record.registered_skills:
            skill_path = Path(skill_path_str)
            if is_junction_or_reparse(skill_path):
                try:
                    os.rmdir(skill_path)
                except OSError:
                    pass
            elif skill_path.is_symlink():
                skill_path.unlink(missing_ok=True)
            elif skill_path.exists():
                if skill_path.is_dir():
                    shutil.rmtree(skill_path, ignore_errors=True)
                else:
                    skill_path.unlink(missing_ok=True)

        # Execute optional preUninstall / postUninstall hooks cleanly before deleting files
        install_root = Path(record.install_path)
        ver_dir = install_root / "versions" / record.version
        active_src = Path(record.source_path) if record.source_path else (ver_dir / "src")
        manifest_obj = None
        for m_cand in (ver_dir / "app.manifest.json", active_src / "app.manifest.json"):
            if m_cand.exists():
                try:
                    manifest_obj = AppManifest.from_file(m_cand)
                except (OSError, ValueError):
                    manifest_obj = None
                break
        if manifest_obj is not None:
            pre_u = manifest_obj.distribution.hooks.get(
                "preUninstall"
            ) or manifest_obj.distribution.hooks.get("pre_uninstall")
            if pre_u and active_src.exists():
                try:
                    hook_path = validate_within_root(active_src, pre_u)
                    self._run_hook(
                        "preUninstall",
                        hook_path,
                        Path(record.python_path),
                        install_root,
                        active_src,
                        manifest_obj,
                        record.port,
                        artifacts_dir=ver_dir / "artifacts",
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    _LOG.warning("preUninstall hook failed for %s: %s", safe_id, exc)

        # Detach active NTFS junction / POSIX symlink BEFORE rmtree so attached workspaces are never deleted!
        self._detach_link_or_junction(install_root / "active")
        if install_root.exists():
            shutil.rmtree(install_root, ignore_errors=True)

        if manifest_obj is not None:
            post_u = manifest_obj.distribution.hooks.get(
                "postUninstall"
            ) or manifest_obj.distribution.hooks.get("post_uninstall")
            if post_u:
                _LOG.debug("postUninstall hook %s declared for removed app %s", post_u, safe_id)

        if remove_mvenv and record.mvenv_name:
            safe_to_delete, dependents = can_delete_mvenv(
                self.registry, record.mvenv_name, excluding_app_id=safe_id
            )
            if safe_to_delete:
                self.mvenv_manager.delete_venv(record.mvenv_name)
            else:
                _LOG.warning(
                    "Skipping deletion of shared MVenv %r; still required by: %s",
                    record.mvenv_name,
                    ", ".join(dependents),
                )

        self.registry.unregister(safe_id)
        return True

    def relink_app_mvenv(self, source_mvenvs: List[str], target_mvenv: str) -> List[str]:
        """Repoint callback invoked by `MvenvManager.merge_venvs(..., repoint_callback=...)`."""
        target_rec = self.mvenv_manager.get_venv(target_mvenv)
        if target_rec is None:
            raise KeyError(f"Target merged mvenv {target_mvenv!r} not found")

        source_set = {s.strip() for s in source_mvenvs}
        repointed: List[str] = []
        target_py = Path(os.path.abspath(str(target_rec.python_path)))
        target_venv_root = Path(os.path.abspath(str(target_rec.path)))

        for app_rec in self.registry.list_all():
            if app_rec.mvenv_name not in source_set:
                continue
            install_root = Path(app_rec.install_path).resolve()
            manifest_path = install_root / "versions" / app_rec.version / "app.manifest.json"
            entrypoint_cmd = f"{app_rec.app_id}"
            if manifest_path.exists():
                manifest = AppManifest.from_file(manifest_path)
                entrypoint_cmd = manifest.distribution.entrypoint_command or entrypoint_cmd

            app_rec.mvenv_name = target_rec.name
            app_rec.mvenv_path = str(target_venv_root)
            app_rec.python_path = str(target_py)
            if app_rec.launchers:
                new_launchers = generate_launchers(
                    install_dir=install_root,
                    app_id=app_rec.app_id,
                    python_exe=target_py,
                    entrypoint_command=entrypoint_cmd,
                    port=app_rec.port,
                    mvenv_root=target_venv_root,
                )
                if "desktop_shortcut" in app_rec.launchers:
                    new_launchers["desktop_shortcut"] = app_rec.launchers["desktop_shortcut"]
                if "start_menu_shortcut" in app_rec.launchers:
                    new_launchers["start_menu_shortcut"] = app_rec.launchers["start_menu_shortcut"]
                app_rec.launchers = new_launchers
            self.registry.register(app_rec)
            repointed.append(app_rec.app_id)

        return repointed

    def _resolve_active_generation_path(self, target_mvenv: str) -> Optional[Path]:
        list_gens = getattr(self.mvenv_manager, "list_generations", None)
        if not callable(list_gens):
            return None
        gen_reg = list_gens(target_mvenv)
        if not isinstance(gen_reg, ProfileGenerationRegistry) or not gen_reg.active_generation_id:
            return None
        active_gen = gen_reg.generations.get(gen_reg.active_generation_id)
        if active_gen is None or not active_gen.path:
            return None
        return Path(active_gen.path).resolve()

    def relink_app(
        self,
        app_id: str,
        target_mvenv: str,
        *,
        generation_path: Optional[Path] = None,
    ) -> InstalledAppRecord:
        """Relink a single installed application to ``target_mvenv`` and regenerate launchers."""
        safe_id = validate_identifier(app_id, "appId")
        app_rec = self.registry.get(safe_id)
        if app_rec is None:
            raise KeyError(f"Installed application {safe_id!r} not found")

        if generation_path is not None:
            target_name = target_mvenv
            target_venv_root = Path(os.path.abspath(str(generation_path)))
            target_py = Path(os.path.abspath(str(venv_python_path(target_venv_root))))
        else:
            target_rec = self.mvenv_manager.get_venv(target_mvenv)
            if target_rec is None:
                raise KeyError(f"Target mvenv {target_mvenv!r} not found")
            target_name = target_rec.name
            active_gen_path = self._resolve_active_generation_path(target_name)
            if active_gen_path is not None:
                target_venv_root = Path(os.path.abspath(str(active_gen_path)))
                target_py = Path(os.path.abspath(str(venv_python_path(target_venv_root))))
            else:
                target_venv_root = Path(os.path.abspath(str(target_rec.path)))
                target_py = Path(os.path.abspath(str(target_rec.python_path)))

        install_root = Path(app_rec.install_path).resolve()
        manifest_candidates = []
        if app_rec.release_key:
            manifest_candidates.append(
                install_root / "versions" / app_rec.release_key / "app.manifest.json"
            )
        manifest_candidates.append(install_root / "versions" / app_rec.version / "app.manifest.json")
        entrypoint_cmd = app_rec.app_id
        for manifest_path in manifest_candidates:
            if manifest_path.exists():
                manifest = AppManifest.from_file(manifest_path)
                entrypoint_cmd = manifest.distribution.entrypoint_command or entrypoint_cmd
                break

        app_rec.mvenv_name = target_name
        app_rec.mvenv_path = str(target_venv_root)
        app_rec.python_path = str(target_py)
        if app_rec.launchers:
            new_launchers = generate_launchers(
                install_dir=install_root,
                app_id=app_rec.app_id,
                python_exe=target_py,
                entrypoint_command=entrypoint_cmd,
                port=app_rec.port,
                mvenv_root=target_venv_root,
            )
            for k in ("desktop_shortcut", "start_menu_shortcut"):
                if k in app_rec.launchers:
                    new_launchers[k] = app_rec.launchers[k]
            app_rec.launchers = new_launchers
        self.registry.register(app_rec)
        return app_rec

    def _collect_profile_smoke_imports(
        self,
        profile_name: str,
        *,
        profile: Optional[MvenvProfileSpec] = None,
        extra_smoke_imports: Sequence[str] = (),
        app_ids: Optional[Sequence[str]] = None,
    ) -> List[str]:
        """Aggregate deduplicated, sorted smoke import module names for a profile."""
        modules: set[str] = set()
        if profile is not None:
            for mod in profile.smoke_imports:
                clean = str(mod).strip()
                if clean:
                    modules.add(clean)

        if app_ids is not None:
            target_apps = {str(a).strip() for a in app_ids if str(a).strip()}
        else:
            target_apps = {
                app_rec.app_id
                for app_rec in self.registry.list_all()
                if app_rec.mvenv_name == profile_name
            }

        for app_id in target_apps:
            try:
                manifest = self.get_app_manifest(app_id)
            except (OSError, ValueError):
                manifest = None
            if manifest is None:
                continue
            for mod in (*manifest.smoke_imports, *manifest.distribution.smoke_imports):
                clean = str(mod).strip()
                if clean:
                    modules.add(clean)

        for mod in extra_smoke_imports:
            clean = str(mod).strip()
            if clean:
                modules.add(clean)

        return sorted(modules)

    def _collect_profile_requirements(
        self,
        profile_name: str,
        *,
        profile: Optional[MvenvProfileSpec] = None,
    ) -> tuple[List[str], List[str], List[str]]:
        """Return ``(requirements, constraints, app_ids)`` for a profile and its bound apps."""
        requirements: set[str] = set()
        constraints: set[str] = set()
        app_ids: set[str] = set()

        if profile is not None:
            for req in profile.packages:
                clean = str(req).strip()
                if clean:
                    requirements.add(clean)
            for con in profile.constraints:
                clean = str(con).strip()
                if clean:
                    constraints.add(clean)

        for app_rec in self.registry.list_all():
            if app_rec.mvenv_name != profile_name:
                continue
            app_ids.add(app_rec.app_id)
            install_root = Path(app_rec.install_path).resolve()
            src_candidates: List[Path] = []
            if app_rec.release_key:
                src_candidates.append(install_root / "versions" / app_rec.release_key / "src")
            src_candidates.append(install_root / "versions" / app_rec.version / "src")
            src_candidates.append(install_root / "active")
            if app_rec.source_path:
                src_candidates.append(Path(app_rec.source_path))

            src_root: Optional[Path] = None
            for cand in src_candidates:
                if cand.is_dir():
                    src_root = cand
                    break
            if src_root is None:
                continue

            pyproject = src_root / "pyproject.toml"
            if pyproject.is_file():
                try:
                    import tomllib

                    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
                    proj_deps = data.get("project", {}).get("dependencies")
                    if isinstance(proj_deps, list):
                        for dep in proj_deps:
                            clean = str(dep).strip()
                            if clean:
                                requirements.add(clean)
                except (OSError, ValueError):
                    pass

            req_txt = src_root / "requirements.txt"
            if req_txt.is_file():
                try:
                    for raw_line in req_txt.read_text(encoding="utf-8").splitlines():
                        line = raw_line.strip()
                        if not line or line.startswith("#") or line.startswith("-"):
                            continue
                        requirements.add(line)
                except OSError:
                    pass

        return (sorted(requirements), sorted(constraints), sorted(app_ids))

    def _make_transactional_relink_callback(
        self,
        app_ids: Sequence[str],
        target_profile_name: str,
    ) -> Callable[[GenerationRecord], None]:
        """Build an idempotent ``on_relink(target_gen)`` callback for transactional promotion/rollback."""
        bound_ids = sorted({str(a).strip() for a in app_ids if str(a).strip()})

        def _on_relink(target_gen: GenerationRecord) -> None:
            gen_path = Path(target_gen.path).resolve()
            for app_id in bound_ids:
                if self.registry.get(app_id) is None:
                    continue
                self.relink_app(
                    app_id,
                    target_profile_name,
                    generation_path=gen_path,
                )

        return _on_relink

    def _resolve_catalog_mvenv_profile(
        self,
        safe_name: str,
        *,
        source: Optional[str] = None,
        profile: Optional[MvenvProfileSpec] = None,
        branch: Optional[str] = None,
        offline: Optional[bool] = None,
    ) -> tuple[Optional[MvenvProfileSpec], Optional[str]]:
        if profile is not None:
            return profile, source
        sources_to_try: List[str] = []
        if source:
            sources_to_try.append(source)
        elif not offline:
            from aurasprout.catalog.sources import CatalogSourcesRegistry

            src_reg = CatalogSourcesRegistry(paths=self.paths)
            for src_entry in src_reg.list_enabled():
                sources_to_try.append(src_entry.url)
        for cand in sources_to_try:
            try:
                prof = self.catalog_manager.resolve_mvenv_profile(
                    cand, safe_name, branch=branch, refresh=True
                )
                if prof is not None:
                    return prof, cand
            except (OSError, ValueError, RuntimeError):
                continue
        return None, source

    def get_mvenv_graph(
        self, catalog_profiles: Optional[Dict[str, MvenvProfileSpec]] = None
    ) -> Dict[str, Any]:
        """Return the App <-> MVenv dependency graph and version/update state."""
        return build_app_mvenv_graph(
            self.registry, self.mvenv_manager, catalog_profiles=catalog_profiles
        )

    def sync_mvenv_generational(
        self,
        mvenv_name: str,
        *,
        requirements: Optional[Sequence[str]] = None,
        constraints: Optional[Sequence[str]] = None,
        apps: Optional[Sequence[str]] = None,
        smoke_imports: Sequence[str] = (),
        source: Optional[str] = None,
        profile: Optional[MvenvProfileSpec] = None,
        precompiled_lock_file: Optional[Path] = None,
        wheelhouse: Optional[Path] = None,
        offline: Optional[bool] = None,
        require_hashes: bool = True,
        only_binary_all: bool = False,
        base_python: Optional[str] = None,
        retain_retired_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Build, smoke-test, and transactionally promote an immutable MVenv generation."""
        safe_name = validate_identifier(mvenv_name, "mvenv name")
        resolved_profile = profile
        if resolved_profile is None and (
            source is not None or (requirements is None and precompiled_lock_file is None)
        ):
            resolved_profile, _ = self._resolve_catalog_mvenv_profile(
                safe_name, source=source, profile=profile, offline=offline
            )

        collected_reqs, collected_cons, collected_apps = self._collect_profile_requirements(
            safe_name, profile=resolved_profile
        )
        if (
            resolved_profile is None
            and requirements is None
            and precompiled_lock_file is None
            and not collected_apps
            and not collected_reqs
        ):
            raise KeyError(f"MVenv profile {safe_name!r} not found in configured catalogs")
        effective_reqs = (
            sorted({str(r).strip() for r in requirements if str(r).strip()})
            if requirements is not None
            else collected_reqs
        )
        effective_cons = (
            sorted({str(c).strip() for c in constraints if str(c).strip()})
            if constraints is not None
            else collected_cons
        )
        effective_apps = (
            sorted({str(a).strip() for a in apps if str(a).strip()})
            if apps is not None
            else collected_apps
        )
        effective_smoke = self._collect_profile_smoke_imports(
            safe_name,
            profile=resolved_profile,
            extra_smoke_imports=smoke_imports,
            app_ids=effective_apps if apps is not None else None,
        )

        index_spec: Optional[IndexSpec] = None
        if wheelhouse is not None:
            effective_offline = True if offline is None else bool(offline)
            index_spec = IndexSpec(
                source="local_wheelhouse",
                find_links=Path(wheelhouse).resolve(),
                offline=effective_offline,
                only_binary_all=only_binary_all,
            )

        callback = self._make_transactional_relink_callback(effective_apps, safe_name)
        result = self.mvenv_manager.build_generation(
            safe_name,
            requirements=effective_reqs,
            apps=effective_apps,
            constraints=effective_cons,
            smoke_imports=effective_smoke,
            index=index_spec,
            precompiled_lock_file=(
                Path(precompiled_lock_file).resolve() if precompiled_lock_file is not None else None
            ),
            base_python=base_python,
            require_hashes=require_hashes,
            only_binary_all=only_binary_all,
            on_relink=callback,
            retain_retired_count=retain_retired_count,
            offline=offline,
        )
        return {
            "mvenv": result.profile_name,
            "action": result.action,
            "generation_id": result.generation.generation_id,
            "lock_sha256": result.lock_sha256,
            "hash_enforced": result.hash_enforced,
            "lock_mode": result.lock_mode,
            "python_path": result.python_path,
            "affected_apps": list(effective_apps),
            "warnings": list(result.warnings),
            "gc_result": (
                dataclasses.asdict(result.gc_result) if result.gc_result is not None else None
            ),
        }

    def rollback_mvenv(
        self,
        mvenv_name: str,
        *,
        target_generation_id: Optional[str] = None,
        smoke_imports: Sequence[str] = (),
    ) -> Dict[str, Any]:
        """Roll back a generational MVenv profile and atomically relink bound apps."""
        safe_name = validate_identifier(mvenv_name, "mvenv name")
        bound_apps = sorted(
            app_rec.app_id
            for app_rec in self.registry.list_all()
            if app_rec.mvenv_name == safe_name
        )
        effective_smoke = self._collect_profile_smoke_imports(
            safe_name, extra_smoke_imports=smoke_imports
        )
        callback = self._make_transactional_relink_callback(bound_apps, safe_name)
        result = self.mvenv_manager.rollback_generation(
            safe_name,
            target_generation_id=target_generation_id,
            smoke_imports=effective_smoke,
            on_relink=callback,
        )
        return {
            "mvenv": result.profile_name,
            "action": result.action,
            "generation_id": result.generation.generation_id,
            "lock_sha256": result.lock_sha256,
            "hash_enforced": result.hash_enforced,
            "lock_mode": result.lock_mode,
            "python_path": result.python_path,
            "affected_apps": bound_apps,
            "warnings": list(result.warnings),
            "gc_result": (
                dataclasses.asdict(result.gc_result) if result.gc_result is not None else None
            ),
        }

    def gc_mvenvs(
        self,
        profile_name: Optional[str] = None,
        *,
        retain_retired_count: Optional[int] = None,
        blocking: bool = False,
    ) -> List[Dict[str, Any]]:
        """Garbage-collect stale MVenv generations for one profile or all profiles."""
        safe_profile = (
            validate_identifier(profile_name, "mvenv name") if profile_name is not None else None
        )
        results = self.mvenv_manager.gc_generations(
            safe_profile,
            retain_retired_count=retain_retired_count,
            blocking=blocking,
        )
        return [dataclasses.asdict(res) for res in results]

    def sweep_deferred_gc_nonblocking(self) -> List[Dict[str, Any]]:
        """Best-effort startup sweep for deferred MVenv garbage collection."""
        try:
            return self.gc_mvenvs(blocking=False)
        except OSError as exc:
            _LOG.debug("Deferred non-blocking MVenv GC sweep failed: %s", exc)
            return []

    def sync_mvenv(
        self,
        mvenv_name: str,
        *,
        source: Optional[str] = None,
        profile: Optional[MvenvProfileSpec] = None,
        branch: Optional[str] = None,
        base_python: Optional[str] = None,
        generational: bool = False,
        smoke_imports: Sequence[str] = (),
        wheelhouse: Optional[Path] = None,
        offline: Optional[bool] = None,
        require_hashes: bool = True,
    ) -> Dict[str, Any]:
        """Install or update a version-controlled shared MVenv from a catalog profile."""
        safe_name = validate_identifier(mvenv_name, "mvenv name")
        resolved_profile, resolved_source = self._resolve_catalog_mvenv_profile(
            safe_name, source=source, profile=profile, branch=branch
        )

        if resolved_profile is None:
            raise KeyError(f"MVenv profile {safe_name!r} not found in configured catalogs")

        if generational:
            gen_res = self.sync_mvenv_generational(
                safe_name,
                source=resolved_source,
                profile=resolved_profile,
                smoke_imports=smoke_imports,
                wheelhouse=wheelhouse,
                offline=offline,
                require_hashes=require_hashes,
                base_python=base_python,
            )
            relinked = self.resolve_missing_mvenvs(preferred_mvenv=safe_name)
            return {
                "mvenv": gen_res["mvenv"],
                "version": resolved_profile.version,
                "sha256": resolved_profile.sha256,
                "action": gen_res["action"],
                "affectedApps": gen_res["affected_apps"],
                "relinkedApps": relinked,
                "pythonPath": gen_res["python_path"],
                "generation_id": gen_res["generation_id"],
                "lock_sha256": gen_res["lock_sha256"],
                "hash_enforced": gen_res["hash_enforced"],
                "lock_mode": gen_res["lock_mode"],
                "warnings": gen_res["warnings"],
                "gc_result": gen_res["gc_result"],
            }

        existing = self.mvenv_manager.get_venv(safe_name)
        meta_updates: Dict[str, Any] = {
            "catalogMvenvSpec": resolved_profile.spec_uri,
            "catalogMvenvSha256": resolved_profile.sha256,
            "compatibleApps": list(resolved_profile.compatible_apps),
        }
        if resolved_source:
            meta_updates["catalogSource"] = resolved_source

        if existing is None or not Path(existing.python_path).exists():
            orphan_dir = (self.mvenv_manager.root_path / safe_name).exists()
            req = self._build_mvenv_create_request(
                name=safe_name,
                base_python=base_python,
                packages=(
                    list(resolved_profile.packages) if resolved_profile.packages else None
                ),
                sovereign=resolved_profile.sovereign,
                force=(existing is not None) or orphan_dir,
                python_spec=resolved_profile.preferred_python or resolved_profile.python_version,
                version=resolved_profile.version,
                tags=meta_updates,
            )
            rec = self._create_mvenv_with_profile_fallback(req, resolved_profile)
            action = "created"
        else:
            existing_ver = getattr(existing, "version", "1.0.0") or "1.0.0"
            existing_sha = str(existing.metadata.get("catalogMvenvSha256") or "").lower()
            target_sha = str(resolved_profile.sha256 or "").lower()
            if existing_ver == resolved_profile.version and (
                not target_sha or existing_sha == target_sha
            ):
                rec = existing
                action = "up_to_date"
            else:
                rec = self.mvenv_manager.update_venv(
                    safe_name,
                    packages=(
                        list(resolved_profile.packages) if resolved_profile.packages else None
                    ),
                    constraints=(
                        list(resolved_profile.constraints) if resolved_profile.constraints else None
                    ),
                    version=resolved_profile.version,
                    metadata_updates=meta_updates,
                    upgrade=True,
                )
                action = "updated"

        affected = sorted(
            app_rec.app_id
            for app_rec in self.registry.list_all()
            if app_rec.mvenv_name == safe_name
        )
        relinked = self.resolve_missing_mvenvs(preferred_mvenv=safe_name)
        return {
            "mvenv": rec.name,
            "version": getattr(rec, "version", resolved_profile.version),
            "sha256": resolved_profile.sha256,
            "action": action,
            "affectedApps": affected,
            "relinkedApps": relinked,
            "pythonPath": rec.python_path,
        }

    def resolve_missing_mvenvs(
        self, *, preferred_mvenv: Optional[str] = None
    ) -> List[Dict[str, str]]:
        """Resolve any installed apps whose MVenv is missing to a curated/compatible MVenv."""
        resolved: List[Dict[str, str]] = []
        for app_rec in self.registry.list_all():
            current = self.mvenv_manager.get_venv(app_rec.mvenv_name) if app_rec.mvenv_name else None
            if current is not None and Path(current.python_path).exists():
                continue
            target = find_curated_mvenv_for_app(
                app_rec,
                self.mvenv_manager,
                excluding_mvenv=app_rec.mvenv_name,
                preferred_mvenv=preferred_mvenv,
            )
            if target:
                old_name = app_rec.mvenv_name
                self.relink_app(app_rec.app_id, target)
                resolved.append(
                    {"appId": app_rec.app_id, "fromMvenv": old_name, "toMvenv": target}
                )
        return resolved

    def attach_workspace(
        self,
        workspace_dir: Path,
        app_id: Optional[str] = None,
        mvenv_name: Optional[str] = None,
        base_python: Optional[str] = None,
        create_shortcut: bool = False,
        port: Optional[int] = None,
        skills_dir: Optional[Path] = None,
        dest_dir: Optional[Path] = None,
        channel: str = "dev",
        repository_url: Optional[str] = None,
        mvenv_profile: Optional[MvenvProfileSpec] = None,
        progress_cb: Optional[ProgressCallback] = None,
        _emit_plan: bool = True,
    ) -> InstalledAppRecord:
        if _emit_plan:
            _emit_progress(
                progress_cb,
                "plan",
                steps=[
                    {"id": "mvenv", "label": "Prepare isolated Python environment"},
                    {"id": "install", "label": "Install dependencies & package (editable)"},
                    {"id": "finalize", "label": "Create launchers, skills & register app"},
                ],
            )
        _emit_progress(progress_cb, "step", stepId="mvenv", status="in_progress", detail=f"Preparing MVenv for {app_id or workspace_dir.name}")
        """Attach a local source code directory/workspace directly to AuraSprout.

        Enables zero-copy, real-time live editing:
        - Points apps/<appId>/active directly to workspace_dir via NTFS junction / symlink
        - Binds the sovereign mvenv with `pip install -e`
        - Live-links companion skills directly to client agent harnesses
        - Tracks git remote origin from repositoryUrl or existing .git configuration
        """
        ws_root = Path(workspace_dir).resolve()
        if not ws_root.exists() or not ws_root.is_dir():
            raise FileNotFoundError(f"Workspace directory not found: {ws_root}")

        manifest = AppManifest.from_file(ws_root)
        resolved_app_id = validate_identifier(app_id or manifest.app_id, "appId")
        ver = validate_identifier(manifest.version, "version")
        resolved_repo_url = manifest.repository_url or repository_url

        existing_record = self.registry.get(resolved_app_id)
        install_root = (
            Path(dest_dir).resolve()
            if dest_dir is not None
            else (
                Path(existing_record.install_path).resolve()
                if existing_record
                else (self.paths.apps_dir / resolved_app_id).resolve()
            )
        )
        install_root.mkdir(parents=True, exist_ok=True)
        app_data_dir = install_root / "app_data"
        app_data_dir.mkdir(parents=True, exist_ok=True)

        prev_versions = list(existing_record.previous_versions) if existing_record else []
        if (
            existing_record
            and existing_record.version != ver
            and existing_record.version not in prev_versions
        ):
            prev_versions.append(existing_record.version)

        # 1. Point active junction directly to ws_root
        active_link = install_root / "active"
        self._create_active_junction(active_link, ws_root)

        # 2. Ensure git tracking and origin remote if repositoryUrl is declared
        self._ensure_git_tracking(ws_root, resolved_repo_url)

        # 3. Ensure mvenv
        mvenv_rec = self._ensure_mvenv(
            manifest, mvenv_name, base_python, sovereign=True, mvenv_profile=mvenv_profile
        )
        python_exe = Path(os.path.abspath(str(mvenv_rec.python_path)))
        assigned_port = int(
            port
            or (existing_record.port if existing_record else None)
            or manifest.distribution.default_port
            or 8000
        )
        _emit_progress(progress_cb, "step", stepId="mvenv", status="completed", detail=f"Using {mvenv_rec.name}")
        _emit_progress(
            progress_cb,
            "step",
            stepId="install",
            status="in_progress",
            detail=f"Installing {resolved_app_id} dependencies & editable source...",
        )

        # 4. Install dependencies and source in editable mode targeting ws_root
        self._install_dependencies_and_source(
            manifest=manifest,
            python_exe=python_exe,
            payload_root=ws_root,
            src_root=ws_root,
            wheelhouse_dir=None,
            editable=True,
            mvenv_profile=mvenv_profile,
        )
        _emit_progress(progress_cb, "step", stepId="install", status="completed", detail="Editable package installed")
        _emit_progress(
            progress_cb,
            "step",
            stepId="finalize",
            status="in_progress",
            detail="Creating launchers, linking skills & registering app...",
        )

        # 5. Generate launchers
        entrypoint_cmd = manifest.distribution.entrypoint_command or (
            manifest.gui_entry_points[0].entry_command
            if manifest.gui_entry_points
            else f"{resolved_app_id}"
        )
        launchers: Dict[str, str] = {}
        if manifest.distribution.create_launchers:
            launchers = generate_launchers(
                install_dir=install_root,
                app_id=resolved_app_id,
                python_exe=python_exe,
                entrypoint_command=entrypoint_cmd,
                port=assigned_port,
                mvenv_root=Path(mvenv_rec.path),
            )
            primary_launcher = launchers.get("bat") or launchers.get("ps1") or launchers.get("sh")
            sm_target = (
                Path(launchers["pythonw"])
                if (launchers.get("pythonw") and launchers.get("pyw"))
                else (Path(primary_launcher) if primary_launcher else None)
            )
            sm_args = (
                f'"{launchers["pyw"]}"'
                if (launchers.get("pythonw") and launchers.get("pyw"))
                else ""
            )
            if sm_target is not None:
                sm_shortcut = create_user_start_menu_shortcut(
                    app_id=resolved_app_id,
                    display_name=manifest.name,
                    launcher_path=sm_target,
                    arguments=sm_args,
                    working_dir=app_data_dir,
                    description=manifest.description or manifest.name,
                    refresh_cache=True,
                )
                if sm_shortcut is not None:
                    launchers["start_menu_shortcut"] = str(sm_shortcut)
            if create_shortcut and primary_launcher:
                desk_launcher = (
                    Path(launchers["pyw"])
                    if (launchers.get("pythonw") and launchers.get("pyw"))
                    else Path(primary_launcher)
                )
                shortcut = create_user_desktop_shortcut(
                    app_id=resolved_app_id,
                    display_name=manifest.name,
                    launcher_path=desk_launcher,
                    pythonw_path=Path(launchers["pythonw"]) if launchers.get("pythonw") else None,
                )
                if shortcut is not None:
                    launchers["desktop_shortcut"] = str(shortcut)

        # 6. Live-link companion skills to harnesses
        registered_skills: List[str] = []
        if manifest.distribution.skills:
            skills_root = (
                Path(skills_dir).resolve()
                if skills_dir is not None
                else (Path.home() / ".agents" / "skills").resolve()
            )
            skills_root.mkdir(parents=True, exist_ok=True)
            for rel_skill in manifest.distribution.skills:
                skill_path = validate_within_root(ws_root, rel_skill)
                if not skill_path.exists():
                    continue
                if skill_path.is_file():
                    parent_name = skill_path.parent.name
                    skill_name = validate_identifier(
                        parent_name if parent_name not in ("", "skills") else resolved_app_id,
                        "skillName",
                    )
                    dest_skill = validate_within_root(skills_root, skill_name)
                    if is_junction_or_reparse(dest_skill):
                        self._detach_link_or_junction(dest_skill)
                    dest_skill.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(skill_path, dest_skill / skill_path.name)
                    cand_dest = dest_skill
                    registered_skills.append(str(cand_dest))
                else:
                    skill_name = validate_identifier(skill_path.name, "skillName")
                    cand_dest = skills_root / skill_name
                    if cand_dest.exists() and not (
                        is_junction_or_reparse(cand_dest) or cand_dest.is_symlink()
                    ):
                        shutil.rmtree(cand_dest, ignore_errors=True)
                    if self._create_active_junction(cand_dest, skill_path):
                        registered_skills.append(str(cand_dest))
                    else:
                        continue
                if skills_dir is None:
                    try:
                        from aurasprout.installer.harness import link_skill_to_harnesses

                        for hl in link_skill_to_harnesses(cand_dest):
                            registered_skills.append(str(hl))
                    except (ImportError, OSError):
                        pass

        # 7. Write active version pointer
        InstalledAppsRegistry.write_active_version_pointer(
            install_dir=install_root,
            app_id=resolved_app_id,
            version=ver,
            previous_versions=prev_versions,
            attached_mode="workspace",
            source_path=str(ws_root),
            repository_url=resolved_repo_url,
        )

        prev_vol: Dict[str, bool] = {}
        if existing_record:
            prev_vol = {s.mas_id: s.volunteer_enabled for s in existing_record.services}

        service_states = [
            InstalledServiceState(
                mas_id=svc.mas_id,
                mode=svc.mode,
                runtime=svc.runtime,
                display_name=svc.display_name,
                volunteer_enabled=bool(prev_vol.get(svc.mas_id, False)),
                state="Installed",
            )
            for svc in manifest.services
        ]

        cli_shims = register_cli_entrypoints(
            manifest.cli_entry_points,
            app_root=ws_root,
            python_exe=python_exe,
            paths=self.paths,
            env_overrides={
                "AURASPROUT_HOME": str(self.paths.user_root),
                "AURASPROUT_CELL_ROOT": str(self.paths.cell_root),
            },
        )
        record = InstalledAppRecord(
            app_id=resolved_app_id,
            name=manifest.name,
            version=ver,
            install_path=str(install_root),
            mvenv_name=mvenv_rec.name,
            mvenv_path=mvenv_rec.path,
            python_path=str(python_exe),
            channel=channel,
            port=assigned_port,
            services=service_states,
            launchers=launchers,
            cli_shims=cli_shims,
            registered_skills=registered_skills,
            previous_versions=prev_versions,
            repository_url=resolved_repo_url,
            attached_mode="workspace",
            source_path=str(ws_root),
        )
        self.registry.register(record)
        _emit_progress(progress_cb, "step", stepId="finalize", status="completed", detail=f"Registered {resolved_app_id} v{ver}")
        return record

    def detach_workspace(self, app_id: str) -> InstalledAppRecord:
        """Detach an attached workspace app, reverting active junction to extracted version if present."""
        safe_id = validate_identifier(app_id, "appId")
        record = self.registry.get(safe_id)
        if record is None:
            raise KeyError(f"Application {safe_id!r} is not installed")

        install_root = Path(record.install_path).resolve()
        active_link = install_root / "active"
        target_version_dir = install_root / "versions" / record.version / "src"

        if target_version_dir.exists():
            self._create_active_junction(active_link, target_version_dir)
            mode = "extracted"
            src_path = str(target_version_dir)
        else:
            mode = "detached"
            src_path = None

        InstalledAppsRegistry.write_active_version_pointer(
            install_dir=install_root,
            app_id=safe_id,
            version=record.version,
            previous_versions=record.previous_versions,
            attached_mode=mode,
            source_path=src_path,
            repository_url=record.repository_url,
        )
        record.attached_mode = mode
        record.source_path = src_path
        self.registry.register(record)
        return record

    def get_app_manifest(self, app_id: str) -> Optional[AppManifest]:
        """Load the canonical `app.manifest.json` for an installed app's active version, if present."""
        safe_id = validate_identifier(app_id, "appId")
        record = self.registry.get(safe_id)
        if record is None:
            return None
        install_root = Path(record.install_path).resolve()
        candidates: List[Path] = [
            install_root / "versions" / record.version / "app.manifest.json",
            install_root / "active" / "app.manifest.json",
        ]
        if record.source_path:
            candidates.append(Path(record.source_path).resolve() / "app.manifest.json")
        candidates.append(install_root / "app.manifest.json")
        for manifest_path in candidates:
            if manifest_path.is_file():
                return AppManifest.from_file(manifest_path)
        return None

    def get_app_details(self, app_id: str) -> Dict[str, Any]:
        """Return full installed app metadata, manifest fields, services, and GUI entry points."""
        safe_id = validate_identifier(app_id, "appId")
        record = self.registry.get(safe_id)
        if record is None:
            raise KeyError(f"Application {safe_id!r} is not installed")
        manifest = self.get_app_manifest(safe_id)
        install_root = Path(record.install_path).resolve()
        app_data_dir = install_root / "app_data"

        entry_points: List[Dict[str, Any]] = []
        if manifest and manifest.gui_entry_points:
            for ep in manifest.gui_entry_points:
                entry_points.append(
                    {
                        "name": ep.name,
                        "context": ep.context,
                        "entryCommand": ep.entry_command,
                        "description": ep.description or "",
                        "iconPath": ep.icon_path or "",
                    }
                )
        else:
            default_cmd = (manifest.distribution.entrypoint_command if manifest else "") or safe_id
            entry_points.append(
                {
                    "name": "default",
                    "context": "Python",
                    "entryCommand": default_cmd,
                    "description": "Default application entrypoint",
                    "iconPath": "",
                }
            )

        return {
            "appId": record.app_id,
            "name": record.name,
            "version": record.version,
            "channel": record.channel,
            "description": manifest.description if manifest else "",
            "installPath": str(install_root),
            "appDataDir": str(app_data_dir if app_data_dir.exists() else install_root),
            "mvenvName": record.mvenv_name or "",
            "mvenvPath": record.mvenv_path or "",
            "pythonPath": record.python_path or "",
            "port": record.port,
            "previousVersions": list(record.previous_versions),
            "installedAt": record.installed_at,
            "updatedAt": record.updated_at,
            "tags": list(manifest.distribution.tags) if manifest else [],
            "services": [s.to_dict() for s in record.services],
            "guiEntryPoints": entry_points,
            "launchers": dict(record.launchers),
            "providesContracts": list(manifest.provides_contracts) if manifest else [],
            "dependencies": list(manifest.dependencies) if manifest else [],
        }

    def launch_entry_point(
        self,
        app_id: str,
        entry_point_name: Optional[str] = None,
        port: Optional[int] = None,
        extra_args: Optional[List[str]] = None,
    ) -> subprocess.Popen[Any]:
        """Manually launch a specific GUI entry point (or the primary launcher) for an installed app."""
        safe_id = validate_identifier(app_id, "appId")
        record = self.registry.get(safe_id)
        if record is None:
            raise KeyError(f"Application {safe_id!r} is not installed")
        manifest = self.get_app_manifest(safe_id)
        assigned_port = int(port or record.port or 8000)

        install_root = Path(record.install_path).resolve()
        app_data_dir = install_root / "app_data"
        work_dir = app_data_dir if app_data_dir.exists() else install_root

        context = "Python"
        entry_cmd = ""
        if manifest and manifest.gui_entry_points:
            chosen = None
            if entry_point_name:
                for ep in manifest.gui_entry_points:
                    if ep.name == entry_point_name:
                        chosen = ep
                        break
                if chosen is None:
                    raise KeyError(
                        f"GUI entry point {entry_point_name!r} not found for {safe_id!r}"
                    )
            else:
                chosen = manifest.gui_entry_points[0]
            context = chosen.context
            entry_cmd = chosen.entry_command
        else:
            if entry_point_name and entry_point_name != "default":
                raise KeyError(f"GUI entry point {entry_point_name!r} not found for {safe_id!r}")
            entry_cmd = (manifest.distribution.entrypoint_command if manifest else "") or safe_id

        env = os.environ.copy()
        env.update(
            {
                "AURASPROUT_APP_ID": safe_id,
                "AURASPROUT_INSTALL_DIR": str(install_root),
                "AURASPROUT_PORT": str(assigned_port),
            }
        )

        if context == "Python":
            py_str = record.python_path
            if not py_str and record.mvenv_name:
                mv = self.mvenv_manager.get_venv(record.mvenv_name)
                py_str = mv.python_path if mv else None
            if not py_str:
                raise RuntimeError(
                    f"No Python interpreter configured for installed app {safe_id!r}"
                )
            argv, env_updates = resolve_entry_point_invocation(
                python_exe=Path(py_str),
                entry_command=entry_cmd,
                port=assigned_port,
                mvenv_root=Path(record.mvenv_path) if record.mvenv_path else None,
                extra_args=extra_args,
            )
            env.update(env_updates)
        elif context == "PowerShell":
            rendered = entry_cmd.replace("{port}", str(assigned_port))
            ps_exe = (
                shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
            )
            if not ps_exe:
                raise RuntimeError("PowerShell executable not found on PATH")
            argv = [ps_exe, "-NoProfile", "-Command", rendered]
        else:
            rendered = entry_cmd.replace("{port}", str(assigned_port))
            argv = split_command_tokens(rendered)
            if extra_args:
                argv.extend(str(a) for a in extra_args)

        popen_kwargs: Dict[str, Any] = {
            "cwd": str(work_dir),
            "env": env,
            "shell": False,
        }
        cflags = windowless_creationflags()
        if cflags:
            popen_kwargs["creationflags"] = cflags

        return subprocess.Popen(argv, **popen_kwargs)
