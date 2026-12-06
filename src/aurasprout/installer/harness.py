"""Agent client harness discovery and companion skill sync/linking for AuraSprout.

Detects installed agent harnesses (Claude Code, Antigravity/Gemini, Codex, OpenCode,
Cursor, and workspace-level .agents/skills) and syncs/links AuraSprout-registered
application companion skills into all discovered harness skill roots.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from aurasprout.contracts.paths import default_user_data_root, is_junction_or_reparse
from aurasprout.installer.autostart import windowless_creationflags


def default_aurasprout_user_root(home_dir: Optional[Path] = None) -> Path:
    """Resolve the default AuraSprout user data root."""
    env_home = os.environ.get("AURASPROUT_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    if home_dir is not None:
        home = Path(home_dir).resolve()
        if platform.system().lower() == "windows":
            return (home / "AppData" / "Local" / "AuraSprout").resolve()
        return (home / ".aurasprout").resolve()
    return default_user_data_root().resolve()


def _remove_dest(dest: Path) -> None:
    """Safely remove an existing skill directory, symlink, or NTFS junction."""
    if not dest.exists() and not os.path.islink(dest) and not is_junction_or_reparse(dest):
        return
    if is_junction_or_reparse(dest):
        try:
            dest.rmdir()
        except OSError:
            dest.unlink(missing_ok=True)
    elif os.path.islink(dest):
        dest.unlink(missing_ok=True)
    elif dest.is_dir():
        shutil.rmtree(dest)
    else:
        dest.unlink(missing_ok=True)


def _create_link_or_copy(src: Path, dest: Path, mode: str = "auto") -> str:
    """Sync src skill directory to dest using 'copy', 'junction', or 'auto'."""
    effective_mode = mode
    if mode == "auto":
        # Antigravity's .agents/skills scanner skips symlinks/junctions; use real copies there.
        effective_mode = "copy" if dest.parent.parent.name == ".agents" else "junction"

    if effective_mode == "junction" and is_junction_or_reparse(dest):
        try:
            raw_link = os.readlink(dest).removeprefix("\\\\?\\")
            if raw_link == str(src.resolve()):
                return "junction"
        except OSError:
            pass

    _remove_dest(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if effective_mode == "junction":
        if os.name == "nt":
            try:
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(dest), str(src.resolve())],
                    capture_output=True,
                    text=True,
                    check=False,
                    creationflags=windowless_creationflags(),
                )
                if res.returncode == 0 and dest.exists():
                    return "junction"
            except OSError:
                pass
        else:
            try:
                dest.symlink_to(src.resolve(), target_is_directory=True)
                return "symlink"
            except (OSError, NotImplementedError):
                pass

    shutil.copytree(src, dest, dirs_exist_ok=True)
    return "copy"


def _collect_skills_from_paths(
    base_dirs: List[Path],
    explicit_skill_paths: Tuple[str, ...] | List[str] = (),
) -> Tuple[Dict[str, Path], str]:
    """Collect {skill_name: skill_dir} and optional manifest version from candidate roots."""
    skill_sources: Dict[str, Path] = {}
    detected_version = ""

    for base in base_dirs:
        if not base.is_dir():
            continue
        manifest_path = base / "app.manifest.json"
        if manifest_path.is_file():
            try:
                mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(mdata, dict):
                    if not detected_version and mdata.get("version"):
                        detected_version = str(mdata["version"])
                    dist_skills = mdata.get("distribution", {}).get("skills", [])
                    if isinstance(dist_skills, list):
                        for rel in dist_skills:
                            sp = (base / str(rel)).resolve()
                            if sp.is_dir() and (sp / "SKILL.md").is_file():
                                skill_sources.setdefault(sp.name, sp)
            except (OSError, json.JSONDecodeError):
                pass
        skills_sub = base / "skills"
        if skills_sub.is_dir():
            for child in sorted(skills_sub.iterdir(), key=lambda p: p.name):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    skill_sources.setdefault(child.name, child.resolve())

    for reg_path in explicit_skill_paths:
        rp = Path(str(reg_path))
        if rp.is_dir() and (rp / "SKILL.md").is_file():
            resolved = rp.resolve()
            skill_sources.setdefault(resolved.name, resolved)

    return skill_sources, detected_version


def _venv_aurasprout_bundle_candidates(python_path: Path) -> List[Path]:
    """Return candidate bundled skill roots inside a standalone/venv interpreter."""
    candidates: List[Path] = []
    venv_root = python_path.parent.parent
    win_site = venv_root / "Lib" / "site-packages" / "aurasprout" / "_bundled"
    candidates.append(win_site)
    lib_dir = venv_root / "lib"
    if lib_dir.is_dir():
        for py_dir in sorted(lib_dir.glob("python*")):
            candidates.append(py_dir / "site-packages" / "aurasprout" / "_bundled")
    return [c for c in candidates if c.is_dir()]


def _aurasprout_package_candidates() -> Tuple[List[Path], str]:
    """Inspect active environment's installed/editable aurasprout package for skills."""
    candidates: List[Path] = []
    version = ""
    try:
        spec = importlib.util.find_spec("aurasprout")
    except (ImportError, ValueError):
        spec = None
    if spec and spec.origin:
        pkg_dir = Path(spec.origin).resolve().parent
        for cand in (pkg_dir / "_bundled", *(pkg_dir.parents[1:2])):
            if cand.is_dir() and cand not in candidates:
                candidates.append(cand)
    try:
        version = importlib.metadata.version("aurasprout")
    except importlib.metadata.PackageNotFoundError:
        pass
    return candidates, version


def _discover_innate_aurasprout(
    root: Path,
    *,
    allow_package_fallback: bool,
) -> Optional[Dict[str, Any]]:
    """Resolve AuraSprout's innate skills without requiring explicit app attach."""
    base_dirs: List[Path] = []
    explicit_skills: List[str] = []
    receipt_file = root / "standalone_install.json"

    if receipt_file.is_file():
        try:
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            receipt = {}
        if isinstance(receipt, dict):
            install_dir = receipt.get("install_dir")
            if install_dir:
                p = Path(str(install_dir))
                if p.is_dir() and p not in base_dirs:
                    base_dirs.append(p)
            py_path = receipt.get("python_path")
            if py_path:
                for venv_cand in _venv_aurasprout_bundle_candidates(Path(str(py_path))):
                    if venv_cand not in base_dirs:
                        base_dirs.append(venv_cand)
            for item in receipt.get("registered_skills") or []:
                explicit_skills.append(str(item))

    pkg_version = ""
    if allow_package_fallback or receipt_file.is_file():
        pkg_cands, pkg_version = _aurasprout_package_candidates()
        for pc in pkg_cands:
            if pc not in base_dirs:
                base_dirs.append(pc)

    if not base_dirs and not explicit_skills:
        return None

    skill_sources, manifest_version = _collect_skills_from_paths(base_dirs, explicit_skills)
    if not skill_sources:
        return None

    return {
        "app_id": "aurasprout",
        "version": manifest_version or pkg_version,
        "skills": [
            {"name": name, "source": str(path)} for name, path in sorted(skill_sources.items())
        ],
    }


def discover_app_skills(
    user_root: Optional[Path] = None,
    app_ids: Optional[List[str]] = None,
) -> Tuple[Path, List[Dict[str, Any]]]:
    """Read AuraSprout installed_apps.json and innate AuraSprout skills per app."""
    root = Path(user_root).resolve() if user_root else default_aurasprout_user_root()
    apps_file = root / "installed_apps.json"
    apps_map: Dict[str, Any] = {}

    if apps_file.is_file():
        try:
            data = json.loads(apps_file.read_text(encoding="utf-8"))
            raw_apps = data.get("apps", {}) if isinstance(data, dict) else {}
            if isinstance(raw_apps, dict):
                apps_map = raw_apps
        except (OSError, json.JSONDecodeError):
            apps_map = {}

    filter_set = {a.strip().lower() for a in (app_ids or []) if a.strip()}
    discovered: List[Dict[str, Any]] = []
    seen_app_ids: set[str] = set()

    for app_id, rec in apps_map.items():
        if not isinstance(rec, dict):
            continue
        if filter_set and app_id.lower() not in filter_set:
            continue

        base_dirs: List[Path] = []
        for key in ("sourcePath", "installPath"):
            val = rec.get(key)
            if val:
                p = Path(str(val))
                if p.is_dir() and p not in base_dirs:
                    base_dirs.append(p)

        skill_sources, manifest_version = _collect_skills_from_paths(
            base_dirs,
            [str(p) for p in (rec.get("registeredSkills", []) or [])],
        )

        if skill_sources:
            seen_app_ids.add(app_id.lower())
            discovered.append(
                {
                    "app_id": app_id,
                    "version": str(rec.get("version") or manifest_version or ""),
                    "skills": [
                        {"name": name, "source": str(path)}
                        for name, path in sorted(skill_sources.items())
                    ],
                }
            )

    if "aurasprout" not in seen_app_ids and (not filter_set or "aurasprout" in filter_set):
        innate_sprout = _discover_innate_aurasprout(
            root,
            allow_package_fallback=(user_root is None or "aurasprout" in filter_set),
        )
        if innate_sprout is not None:
            discovered.append(innate_sprout)

    return apps_file, discovered


def discover_harness_skill_roots(
    *,
    workspace_root: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    target: str = "all",
    include_ancestors: bool = False,
) -> List[Dict[str, str]]:
    """Discover workspace and/or user-home IDE/agentic harness skill directories."""
    roots: List[Dict[str, str]] = []
    seen: set[Path] = set()

    def _add(label: str, path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append({"harness": label, "path": str(resolved)})

    if target in ("workspace", "all"):
        if workspace_root is not None:
            ws = Path(workspace_root).resolve()
            _add("workspace-antigravity", ws / ".agents" / "skills")
            for label, rel in (
                ("workspace-claude", ws / ".claude" / "skills"),
                ("workspace-gemini", ws / ".gemini" / "skills"),
            ):
                if rel.parent.is_dir():
                    _add(label, rel)

        if include_ancestors:
            ws_candidates = [Path.cwd().resolve()]
            ws_env = os.environ.get("AURASPROUT_WORKSPACE_ROOT")
            if ws_env and ws_env.strip():
                ws_candidates.append(Path(ws_env.strip()).resolve())
            for base in ws_candidates:
                cur = base
                visited = set()
                while cur and cur != cur.parent and cur not in visited:
                    visited.add(cur)
                    ws_agents_skills = cur / ".agents" / "skills"
                    if ws_agents_skills.exists() or (cur / ".agents").exists():
                        _add("antigravity_workspace", ws_agents_skills)
                        break
                    cur = cur.parent

    if target in ("user", "all"):
        home = Path(home_dir).resolve() if home_dir else Path.home().resolve()
        candidates = (
            ("user-antigravity", home / ".gemini" / "antigravity" / "skills"),
            ("user-gemini-cli", home / ".gemini" / "config" / "skills"),
            ("user-agents", home / ".agents" / "skills"),
            ("user-claude", home / ".claude" / "skills"),
            ("user-codex", home / ".codex" / "skills"),
            ("user-cursor", home / ".cursor" / "skills"),
            ("user-opencode", home / ".opencode" / "skills"),
        )
        for label, skill_dir in candidates:
            if skill_dir.parent.is_dir():
                _add(label, skill_dir)

    return roots


def get_detected_harness_roots() -> List[Tuple[str, Path]]:
    """Detect installed agent client harness paths on the host system.

    Returns list of (harness_name, skills_directory_path).
    Installs into all discovered harnesses (not just the first one).
    """
    discovered = discover_harness_skill_roots(
        workspace_root=None,
        home_dir=None,
        target="all",
        include_ancestors=True,
    )
    return [(entry["harness"], Path(entry["path"])) for entry in discovered]


def sync_antigravity_global_config(
    skills_source_root: Path,
    *,
    home_dir: Optional[Path] = None,
) -> None:
    """Ensure Antigravity global configuration (~/.gemini/config/skills.json)

    includes the global agent skills directory.
    """
    home = Path(home_dir).resolve() if home_dir else Path.home()
    config_dir = home / ".gemini" / "config"
    if not config_dir.exists():
        return

    skills_json_path = config_dir / "skills.json"
    data: Dict[str, Any] = {"entries": []}
    if skills_json_path.exists():
        try:
            with open(skills_json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            data = {"entries": []}

    entries = data.get("entries", [])
    path_str = str(skills_source_root)
    already_present = any(
        isinstance(e, dict)
        and e.get("path") in (path_str, "~/.agents/skills", str(skills_source_root.resolve()))
        for e in entries
    )
    if not already_present:
        entries.append({"path": str(skills_source_root)})
        data["entries"] = entries
        try:
            with open(skills_json_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            pass


def link_skill_to_harnesses(
    skill_source_dir: Path,
    *,
    mode: str = "auto",
    workspace_root: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> List[Path]:
    """Sync/link a source skill directory to all detected client harness skill roots.

    Uses real directory copies for Antigravity `.agents/skills` (when mode is
    'auto' or 'copy') and directory junctions/symlinks (falling back to copy)
    for other harnesses. Returns list of destination skill paths.
    """
    if not skill_source_dir.is_dir():
        return []

    resolved_home = Path(home_dir).resolve() if home_dir else Path.home().resolve()
    if skill_source_dir.parent:
        sync_antigravity_global_config(skill_source_dir.parent, home_dir=resolved_home)

    skill_name = skill_source_dir.name
    linked_paths: List[Path] = []
    harnesses = discover_harness_skill_roots(
        workspace_root=workspace_root,
        home_dir=resolved_home,
        target="all",
        include_ancestors=(workspace_root is None),
    )

    for entry in harnesses:
        harness_root = Path(entry["path"])
        try:
            if skill_source_dir.resolve().is_relative_to(harness_root.resolve()):
                continue
        except (ValueError, RuntimeError):
            pass

        target_dir = harness_root / skill_name
        try:
            _create_link_or_copy(skill_source_dir, target_dir, mode=mode)
            if target_dir.exists():
                linked_paths.append(target_dir)
        except OSError:
            continue

    return linked_paths


def sync_registered_skills(
    *,
    user_root: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    app_ids: Optional[List[str]] = None,
    target: str = "all",
    mode: str = "copy",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Sync AuraSprout-registered app skills into discovered harness skill roots."""
    apps_file, apps = discover_app_skills(user_root=user_root, app_ids=app_ids)
    ws = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
    resolved_home = Path(home_dir).resolve() if home_dir else Path.home().resolve()
    harness_roots = discover_harness_skill_roots(
        workspace_root=ws,
        home_dir=resolved_home,
        target=target,
    )

    if not dry_run and target in ("user", "all"):
        sync_antigravity_global_config(
            resolved_home / ".agents" / "skills",
            home_dir=resolved_home,
        )

    synced: List[Dict[str, str]] = []
    for app in apps:
        for skill in app["skills"]:
            src = Path(skill["source"])
            for hr in harness_roots:
                dest = Path(hr["path"]) / skill["name"]
                if src.resolve() == dest.resolve():
                    continue
                if dry_run:
                    actual_mode = (
                        "copy"
                        if (
                            mode == "copy"
                            or (mode == "auto" and dest.parent.parent.name == ".agents")
                        )
                        else "junction"
                    )
                else:
                    actual_mode = _create_link_or_copy(src, dest, mode)
                synced.append(
                    {
                        "app_id": app["app_id"],
                        "skill": skill["name"],
                        "harness": hr["harness"],
                        "source": str(src),
                        "dest": str(dest),
                        "mode": actual_mode,
                    }
                )

    return {
        "installed_apps_file": str(apps_file),
        "installed_apps_exists": apps_file.is_file(),
        "apps_matched": [a["app_id"] for a in apps],
        "harness_roots": harness_roots,
        "synced_count": len(synced),
        "dry_run": dry_run,
        "synced": synced,
    }
