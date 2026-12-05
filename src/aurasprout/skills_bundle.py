"""Helpers for resolving and staging AuraSprout's bundled skills and manifest."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional


def _has_skill_tree(root: Path) -> bool:
    """Return True when root contains a skills/ directory with at least one SKILL.md."""
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        return False
    return any((child / "SKILL.md").is_file() for child in skills_dir.iterdir() if child.is_dir())


def resolve_aurasprout_bundle_root(source_dir: Optional[Path] = None) -> Optional[Path]:
    """Locate AuraSprout's bundle root containing app.manifest.json and/or skills/."""
    candidates: List[Path] = []
    if source_dir is not None:
        candidates.append(Path(source_dir).resolve())

    pkg_dir = Path(__file__).resolve().parent
    # Packaged wheel / standalone staged layout: aurasprout/_bundled
    candidates.append(pkg_dir / "_bundled")
    # Editable checkout layout: <repo>/src/aurasprout -> <repo>
    if len(pkg_dir.parents) >= 2:
        candidates.append(pkg_dir.parents[1])

    for cand in candidates:
        if _has_skill_tree(cand):
            return cand
    for cand in candidates:
        if (cand / "app.manifest.json").is_file() and (cand / "skills").is_dir():
            return cand
    return None


def discover_aurasprout_skills(source_dir: Optional[Path] = None) -> Dict[str, Path]:
    """Return ordered {skill_name: skill_dir} for AuraSprout from bundle/checkout."""
    root = resolve_aurasprout_bundle_root(source_dir=source_dir)
    if root is None:
        return {}

    discovered: Dict[str, Path] = {}
    manifest_file = root / "app.manifest.json"
    if manifest_file.is_file():
        try:
            payload = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        dist = payload.get("distribution") if isinstance(payload, dict) else None
        raw_skills = dist.get("skills", []) if isinstance(dist, dict) else []
        if isinstance(raw_skills, list):
            for entry in raw_skills:
                rel = str(entry).strip()
                if not rel:
                    continue
                cand = (root / rel).resolve()
                try:
                    cand.relative_to(root.resolve())
                except ValueError:
                    continue
                if cand.is_dir() and (cand / "SKILL.md").is_file():
                    discovered[cand.name] = cand

    skills_dir = root / "skills"
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / "SKILL.md").is_file() and child.name not in discovered:
                discovered[child.name] = child.resolve()

    return discovered


def stage_aurasprout_bundle(
    dest_dir: Path,
    source_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Stage app.manifest.json and skills/ into dest_dir (used for standalone installs)."""
    bundle_root = resolve_aurasprout_bundle_root(source_dir=source_dir)
    resolved_dest = Path(dest_dir).resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)
    if bundle_root is None:
        return {"bundle_root": None, "manifest_path": None, "skill_dirs": {}}

    skills = discover_aurasprout_skills(source_dir=bundle_root)
    manifest_src = bundle_root / "app.manifest.json"
    manifest_dest = resolved_dest / "app.manifest.json"
    if manifest_src.is_file() and manifest_src.resolve() != manifest_dest:
        shutil.copy2(manifest_src, manifest_dest)

    staged_skills: Dict[str, Path] = {}
    skills_dest_root = resolved_dest / "skills"
    skills_dest_root.mkdir(parents=True, exist_ok=True)
    for skill_name, skill_src in skills.items():
        skill_dest = (skills_dest_root / skill_name).resolve()
        if skill_src.resolve() != skill_dest:
            shutil.copytree(skill_src, skill_dest, dirs_exist_ok=True)
        staged_skills[skill_name] = skill_dest

    return {
        "bundle_root": bundle_root,
        "manifest_path": manifest_dest if manifest_dest.is_file() else None,
        "skill_dirs": staged_skills,
    }
