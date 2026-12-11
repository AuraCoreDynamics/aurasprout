"""Entry-point seeding: make ``importlib.metadata.entry_points`` see composed workspaces.

``PYTHONPATH`` alone is not enough for plugin discovery: ``importlib.metadata``
only reports distributions that have a ``*.dist-info`` / ``*.egg-info`` directory
on ``sys.path``. Editable/dev workspaces that were never ``pip install``-ed have
none. This module generates minimal ``*.dist-info`` shims, derived from each
composed app's static ``pyproject.toml`` (``[project.entry-points.*]``), into an
AuraSprout-owned directory. Source repositories are never modified, and target
applications (e.g. ``aurarouter``) need no dependency on AuraSprout or AuraGrid.

Limits (explicit, by design):

* Only static ``[project.entry-points]`` tables are read; ``setup.py`` /
  ``setup.cfg`` / dynamic metadata are not evaluated (no code execution).
* A workspace that already ships ``*.dist-info`` / ``*.egg-info`` next to its
  importable root (for example from ``pip install -e``) is used as-is, not shimmed.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from aurasprout.installer.contract_resolver import ContractNode, RuntimeComposition

SEED_MARKER = "aurasprout-seed"
_INSTALLER_FILE = "INSTALLER"
_NAME_NORMALIZE_RE = re.compile(r"[-_.]+")


@dataclass
class SeededDistribution:
    app_id: str
    dist_name: str
    version: str
    dist_info: Optional[str] = None  # shim path, or None when pre-existing metadata is used
    existing_metadata: Optional[str] = None
    entry_points: Dict[str, Dict[str, str]] = field(default_factory=dict)


@dataclass
class SeedResult:
    seed_dir: str
    distributions: List[SeededDistribution] = field(default_factory=list)
    removed_stale: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)  # app ids without usable pyproject

    @property
    def path_entry(self) -> str:
        return self.seed_dir

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seedDir": self.seed_dir,
            "distributions": [
                {
                    "appId": d.app_id,
                    "name": d.dist_name,
                    "version": d.version,
                    "distInfo": d.dist_info,
                    "existingMetadata": d.existing_metadata,
                    "entryPoints": d.entry_points,
                }
                for d in self.distributions
            ],
            "removedStale": list(self.removed_stale),
            "skipped": list(self.skipped),
        }


def _normalize(name: str) -> str:
    return _NAME_NORMALIZE_RE.sub("_", name).lower()


def composition_seed_dir(root: Path, comp: RuntimeComposition) -> Path:
    """Deterministic seed directory for a composition under ``root``.

    The key covers the root app and every composed node's identity and source
    path, so different compositions never share (or clobber) shims.
    """
    h = hashlib.sha256()
    h.update(comp.root_app_id.encode())
    for n in sorted(comp.nodes, key=lambda x: x.app_id):
        if n.installed and not n.excluded:
            h.update(f"|{n.app_id}@{n.version}@{n.source_path or ''}".encode())
    return Path(root) / "compositions" / _normalize(comp.root_app_id) / h.hexdigest()[:16] / "site"


def _load_pyproject(source_path: Optional[str]) -> Optional[Mapping[str, Any]]:
    if not source_path:
        return None
    pp = Path(source_path) / "pyproject.toml"
    if not pp.is_file():
        return None
    try:
        try:
            import tomllib
        except ImportError:  # pragma: no cover - Python 3.10
            import tomli as tomllib  # type: ignore[no-redef]
        return tomllib.loads(pp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _existing_metadata(source_path: Optional[str]) -> Optional[Path]:
    if not source_path:
        return None
    base = Path(source_path)
    for root in (base / "src", base):
        if not root.is_dir():
            continue
        for pattern in ("*.dist-info", "*.egg-info"):
            found = sorted(root.glob(pattern))
            if found:
                return found[0]
    return None


def _entry_points_of(project: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    tables = project.get("entry-points") or {}
    if isinstance(tables, Mapping):
        for group, entries in sorted(tables.items()):
            if isinstance(entries, Mapping):
                out[str(group)] = {str(k): str(v) for k, v in sorted(entries.items())}
    for group, key in (("console_scripts", "scripts"), ("gui_scripts", "gui-scripts")):
        entries = project.get(key)
        if isinstance(entries, Mapping) and entries:
            out.setdefault(group, {}).update({str(k): str(v) for k, v in sorted(entries.items())})
    return out


def _render_metadata(name: str, version: str) -> str:
    return f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"


def _render_entry_points(groups: Mapping[str, Mapping[str, str]]) -> str:
    lines: List[str] = []
    for group, entries in groups.items():
        lines.append(f"[{group}]")
        lines.extend(f"{k} = {v}" for k, v in entries.items())
        lines.append("")
    return "\n".join(lines)


def _write_if_changed(path: Path, text: str) -> None:
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    path.write_text(text, encoding="utf-8", newline="\n")


def seed_entry_points(comp: RuntimeComposition, seed_dir: Path) -> SeedResult:
    """Create/refresh ``*.dist-info`` shims for every composed installed app.

    Idempotent. Shims previously generated by AuraSprout in ``seed_dir`` that no
    longer belong to the composition are removed; foreign directories are never
    touched.
    """
    seed = Path(seed_dir)
    seed.mkdir(parents=True, exist_ok=True)
    result = SeedResult(seed_dir=str(seed))
    wanted: set = set()

    for node in comp.nodes:
        if not node.installed or node.excluded:
            continue
        existing = _existing_metadata(node.source_path)
        project_doc = _load_pyproject(node.source_path)
        project = (project_doc or {}).get("project") if project_doc else None
        if existing is not None:
            result.distributions.append(
                SeededDistribution(
                    app_id=node.app_id,
                    dist_name=node.app_id,
                    version=node.version,
                    existing_metadata=str(existing),
                )
            )
            continue
        if not isinstance(project, Mapping):
            result.skipped.append(node.app_id)
            continue
        dist_name = str(project.get("name") or node.app_id)
        version = str(project.get("version") or node.version or "0")
        groups = _entry_points_of(project)
        dist_dir = seed / f"{_normalize(dist_name)}-{version}.dist-info"
        wanted.add(dist_dir.name)
        dist_dir.mkdir(parents=True, exist_ok=True)
        _write_if_changed(dist_dir / "METADATA", _render_metadata(dist_name, version))
        _write_if_changed(dist_dir / "entry_points.txt", _render_entry_points(groups))
        _write_if_changed(dist_dir / _INSTALLER_FILE, SEED_MARKER + "\n")
        result.distributions.append(
            SeededDistribution(
                app_id=node.app_id,
                dist_name=dist_name,
                version=version,
                dist_info=str(dist_dir),
                entry_points=groups,
            )
        )

    for child in sorted(seed.glob("*.dist-info")):
        marker = child / _INSTALLER_FILE
        owned = marker.is_file() and marker.read_text(encoding="utf-8").strip() == SEED_MARKER
        if owned and child.name not in wanted:
            shutil.rmtree(child)
            result.removed_stale.append(child.name)
    return result


def compose_with_entry_points(comp: RuntimeComposition, seed_dir: Path) -> SeedResult:
    """Seed shims and put ``seed_dir`` first on the composition's ``PYTHONPATH`` entries."""
    result = seed_entry_points(comp, seed_dir)
    entry = result.path_entry
    comp.pythonpath_entries = [entry] + [p for p in comp.pythonpath_entries if p != entry]
    return result
