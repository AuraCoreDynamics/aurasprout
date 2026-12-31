"""Schema-correct, versioned, transitive intra-Python contract resolution.

Scope (single node, in-venv / cross-workspace Python linkage only):

* Reads ``providesContracts[{id, version}]`` and
  ``dependencies[{contractId, version, preferredImplementationAppId}]`` exactly as
  defined by ``auragrid-api`` ``app.manifest.schema.json``.
* Selects one provider per contract deterministically
  (preferred app > installed over catalog-only > highest version > lexical app id)
  and reports conflicts instead of silently composing every provider.
* Honors per-composition policy (auto / explicit allow-list, excludes, version pins).
* Checks ``pyproject.toml`` requirement pins across the composed apps (heuristic,
  reported as conflicts, never silently ignored).

It deliberately knows nothing about AuraGrid MAS remoting; target applications such
as ``aurarouter`` never import this module.

Version-specifier rules for ``contractDependency.version``:

* ``""`` or ``"*"``: any version.
* Starts with a PEP 440 operator (``>=1.2,<2``, ``==1.4.0``, ``~=1.2``): used verbatim.
* Bare version (``"1.2"`` / ``"1.2.3"``): compatible-release within the same major,
  i.e. ``>=1.2,<2``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry

MODE_AUTO = "auto"
MODE_EXPLICIT = "explicit"

_OPERATOR_CHARS = ("<", ">", "=", "!", "~")


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ProvidedContract:
    contract_id: str
    version: str


@dataclass(frozen=True)
class ContractRequirement:
    contract_id: str
    specifier: str
    preferred_app_id: Optional[str] = None
    optional: bool = False


@dataclass
class ContractNode:
    """An installed or catalog-only application in the contract graph."""

    app_id: str
    version: str
    installed: bool
    source_path: Optional[str] = None
    mvenv_name: Optional[str] = None
    provides: List[ProvidedContract] = field(default_factory=list)
    requires: List[ContractRequirement] = field(default_factory=list)
    exclusions: List[str] = field(default_factory=list)
    excluded: bool = False
    exclusion_reason: Optional[str] = None

    @property
    def status(self) -> str:
        return "installed" if self.installed else "available"


@dataclass(frozen=True)
class ContractConflict:
    kind: str  # unsatisfied | version-mismatch | ambiguous | pin-conflict | invalid-version | not-installed
    contract_id: str
    detail: str
    severity: str = "error"  # "error" | "warning"


@dataclass(frozen=True)
class ResolutionPolicy:
    """Per-composition policy. Defaults to fully automatic."""

    mode: str = MODE_AUTO
    allow_apps: Optional[frozenset] = None
    exclude_apps: frozenset = frozenset()
    pins: Mapping[str, str] = field(default_factory=dict)
    multi_provider_contracts: frozenset = frozenset()

    @classmethod
    def build(
        cls,
        *,
        mode: str = MODE_AUTO,
        allow_apps: Optional[Iterable[str]] = None,
        exclude_apps: Optional[Iterable[str]] = None,
        pins: Optional[Mapping[str, str]] = None,
        multi_provider_contracts: Optional[Iterable[str]] = None,
    ) -> "ResolutionPolicy":
        if mode not in (MODE_AUTO, MODE_EXPLICIT):
            raise ValueError(f"Unknown resolution mode: {mode!r}")
        return cls(
            mode=mode,
            allow_apps=frozenset(a.strip() for a in allow_apps if a and a.strip())
            if allow_apps is not None
            else None,
            exclude_apps=frozenset(a.strip() for a in (exclude_apps or []) if a and a.strip()),
            pins=dict(pins or {}),
            multi_provider_contracts=frozenset(
                c.strip() for c in (multi_provider_contracts or []) if c and c.strip()
            ),
        )


@dataclass
class RuntimeComposition:
    """Result of resolving the transitive contract graph for one root app."""

    root_app_id: str
    mode: str = MODE_AUTO
    nodes: List[ContractNode] = field(default_factory=list)
    selections: Dict[str, str] = field(default_factory=dict)  # contract_id -> primary app_id
    selected_providers: Dict[str, List[str]] = field(default_factory=dict)  # contract_id -> [app_id, ...]
    pythonpath_entries: List[str] = field(default_factory=list)
    unresolved_contracts: List[str] = field(default_factory=list)
    conflicts: List[ContractConflict] = field(default_factory=list)
    cycles: List[List[str]] = field(default_factory=list)

    @property
    def errors(self) -> List[ContractConflict]:
        return [c for c in self.conflicts if c.severity == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors and not self.unresolved_contracts

    def build_env(self, base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Return ``base_env`` with composed ``PYTHONPATH`` entries prepended."""
        env = dict(base_env if base_env is not None else os.environ)
        if not self.pythonpath_entries:
            return env
        parts = list(self.pythonpath_entries)
        existing = env.get("PYTHONPATH", "")
        if existing:
            parts.extend(p for p in existing.split(os.pathsep) if p)
        seen: Set[str] = set()
        deduped: List[str] = []
        for p in parts:
            norm = os.path.normcase(os.path.normpath(p))
            if norm not in seen:
                seen.add(norm)
                deduped.append(p)
        env["PYTHONPATH"] = os.pathsep.join(deduped)
        return env

    def to_dict(self) -> Dict[str, Any]:
        return {
            "root": self.root_app_id,
            "mode": self.mode,
            "ok": self.ok,
            "nodes": [
                {
                    "appId": n.app_id,
                    "version": n.version,
                    "status": n.status,
                    "excluded": n.excluded,
                    "exclusionReason": n.exclusion_reason,
                    "provides": [{"id": p.contract_id, "version": p.version} for p in n.provides],
                    "requires": [
                        {
                            "contractId": r.contract_id,
                            "version": r.specifier,
                            "preferredImplementationAppId": r.preferred_app_id,
                            "optional": r.optional,
                        }
                        for r in n.requires
                    ],
                }
                for n in self.nodes
            ],
            "selections": dict(self.selections),
            "selectedProviders": {k: list(v) for k, v in self.selected_providers.items()},
            "pythonpath": list(self.pythonpath_entries),
            "unresolved": list(self.unresolved_contracts),
            "conflicts": [
                {"kind": c.kind, "contract": c.contract_id, "detail": c.detail, "severity": c.severity}
                for c in self.conflicts
            ],
            "cycles": [list(c) for c in self.cycles],
        }


# --------------------------------------------------------------------------- #
# Version handling
# --------------------------------------------------------------------------- #
def normalize_specifier(spec: str) -> SpecifierSet:
    """Translate an ``auragrid-api`` contract version string to a ``SpecifierSet``."""
    text = (spec or "").strip()
    if text in ("", "*"):
        return SpecifierSet("")
    if text.startswith(_OPERATOR_CHARS):
        return SpecifierSet(text)
    base = Version(text)
    return SpecifierSet(f">={base},<{base.major + 1}")


def version_satisfies(version: str, spec: str) -> bool:
    """True when ``version`` satisfies the contract ``spec``; False on invalid input."""
    try:
        return normalize_specifier(spec).contains(Version(version), prereleases=True)
    except (InvalidSpecifier, InvalidVersion):
        return False


def _safe_version(text: str) -> Version:
    try:
        return Version(text)
    except InvalidVersion:
        return Version("0")


# --------------------------------------------------------------------------- #
# Manifest ingestion
# --------------------------------------------------------------------------- #
def _provided(items: Iterable[Any]) -> List[ProvidedContract]:
    out: List[ProvidedContract] = []
    for item in items or []:
        if isinstance(item, Mapping) and item.get("id"):
            out.append(ProvidedContract(str(item["id"]), str(item.get("version", ""))))
    return out


def _required(items: Iterable[Any]) -> List[ContractRequirement]:
    out: List[ContractRequirement] = []
    for item in items or []:
        if isinstance(item, Mapping) and item.get("contractId"):
            pref = item.get("preferredImplementationAppId")
            out.append(
                ContractRequirement(
                    str(item["contractId"]),
                    str(item.get("version", "")),
                    str(pref) if pref else None,
                    bool(item.get("optional", False)),
                )
            )
    return out


def _exclusions(payload: Mapping[str, Any]) -> List[str]:
    """Manifest-declared exclusions: top-level ``exclusions`` or ``custom.exclusions``."""
    raw: Any = payload.get("exclusions")
    if raw is None and isinstance(payload.get("custom"), Mapping):
        raw = payload["custom"].get("exclusions")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _payload_of(manifest: Any) -> Dict[str, Any]:
    if isinstance(manifest, Mapping):
        return dict(manifest)
    if hasattr(manifest, "to_dict"):
        return dict(manifest.to_dict())
    return {}


def _read_installed_manifest(rec: InstalledAppRecord) -> Dict[str, Any]:
    root = Path(rec.install_path)
    candidates = [
        root / "versions" / rec.version / "app.manifest.json",
        root / "active" / "app.manifest.json",
    ]
    if rec.source_path:
        candidates.insert(0, Path(rec.source_path) / "app.manifest.json")
    for cand in candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                return data
    return {}


def _python_root(rec: InstalledAppRecord) -> Optional[str]:
    candidates: List[Path] = []
    if rec.source_path:
        sp = Path(rec.source_path)
        candidates += [sp / "src", sp]
    root = Path(rec.install_path)
    candidates += [
        root / "versions" / rec.version / "src",
        root / "active" / "src",
        root / "active",
    ]
    for cand in candidates:
        if cand.is_dir():
            return str(cand)
    return None


def node_from_payload(
    payload: Mapping[str, Any],
    *,
    installed: bool,
    fallback_id: str = "",
    fallback_version: str = "",
    source_path: Optional[str] = None,
    mvenv_name: Optional[str] = None,
) -> ContractNode:
    return ContractNode(
        app_id=str(payload.get("appId") or fallback_id),
        version=str(payload.get("version") or fallback_version),
        installed=installed,
        source_path=source_path,
        mvenv_name=mvenv_name,
        provides=_provided(payload.get("providesContracts") or []),
        requires=_required(payload.get("dependencies") or []),
        exclusions=_exclusions(payload),
    )


# --------------------------------------------------------------------------- #
# pyproject.toml requirement pin checks
# --------------------------------------------------------------------------- #
def _pyproject_requirements(source_path: Optional[str]) -> List[Requirement]:
    if not source_path:
        return []
    pyproject = Path(source_path) / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        try:
            import tomllib  # Python 3.11+
        except ImportError:  # pragma: no cover - Python 3.10 path
            import tomli as tomllib  # type: ignore[no-redef]

        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    reqs: List[Requirement] = []
    for raw in (data.get("project") or {}).get("dependencies") or []:
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            continue
        if req.marker is not None and not req.marker.evaluate():
            continue
        reqs.append(req)
    return reqs


def check_requirement_pins(nodes: Iterable[ContractNode]) -> List[ContractConflict]:
    """Heuristic cross-app ``pyproject.toml`` pin conflict detection.

    Merges every composed app's specifier for each distribution and flags the
    distribution when no version mentioned by any bound satisfies the merged set.
    """
    per_dist: Dict[str, List[Tuple[str, SpecifierSet]]] = {}
    for node in nodes:
        if not node.installed or node.excluded:
            continue
        for req in _pyproject_requirements(node.source_path):
            if str(req.specifier):
                per_dist.setdefault(canonicalize_name(req.name), []).append(
                    (node.app_id, req.specifier)
                )
    conflicts: List[ContractConflict] = []
    for dist, entries in sorted(per_dist.items()):
        if len(entries) < 2:
            continue
        merged = SpecifierSet()
        candidates: Set[Version] = set()
        for _, spec in entries:
            merged &= spec
            for s in spec:
                try:
                    candidates.add(Version(s.version.rstrip(".*")))
                except InvalidVersion:
                    continue
        if candidates:
            probe_versions: Set[Version] = set(candidates)
            for v in candidates:
                try:
                    probe_versions.add(Version(f"{v.major}.{v.minor}.{v.micro + 1}"))
                    probe_versions.add(Version(f"{v.major}.{v.minor}.0.post1"))
                except InvalidVersion:
                    continue
            if not any(merged.contains(v, prereleases=True) for v in probe_versions):
                who = ", ".join(f"{app}: {spec}" for app, spec in entries)
                conflicts.append(
                    ContractConflict(
                        "pin-conflict",
                        dist,
                        f"No version satisfies all composed apps ({who}); merged '{merged}'",
                    )
                )
    return conflicts


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #
def resolve_contract_graph(
    root_app_id: str,
    registry: InstalledAppsRegistry,
    *,
    catalog_manifests: Optional[Iterable[Any]] = None,
    policy: Optional[ResolutionPolicy] = None,
    mode: str = MODE_AUTO,
    exclude_apps: Optional[Iterable[str]] = None,
    allow_apps: Optional[Iterable[str]] = None,
    pins: Optional[Mapping[str, str]] = None,
    multi_provider_contracts: Optional[Iterable[str]] = None,
) -> RuntimeComposition:
    """Resolve the transitive contract DAG for ``root_app_id``.

    ``catalog_manifests`` are manifest-only catalog entries (``AppManifest`` or
    plain ``dict`` in ``app.manifest.json`` shape); they appear in the graph with
    ``status == "available"`` and never contribute to ``PYTHONPATH``.
    """
    pol = policy or ResolutionPolicy.build(
        mode=mode,
        allow_apps=allow_apps,
        exclude_apps=exclude_apps,
        pins=pins,
        multi_provider_contracts=multi_provider_contracts,
    )

    nodes: Dict[str, ContractNode] = {}
    pythonpaths: Dict[str, str] = {}
    for rec in registry.list_all():
        node = node_from_payload(
            _read_installed_manifest(rec),
            installed=True,
            fallback_id=rec.app_id,
            fallback_version=rec.version,
            source_path=rec.source_path,
            mvenv_name=rec.mvenv_name,
        )
        node.app_id, node.version = rec.app_id, rec.version
        nodes[rec.app_id] = node
        pp = _python_root(rec)
        if pp:
            pythonpaths[rec.app_id] = pp
    for manifest in catalog_manifests or []:
        payload = _payload_of(manifest)
        cand = node_from_payload(payload, installed=False)
        if cand.app_id and cand.app_id not in nodes:
            nodes[cand.app_id] = cand

    comp = RuntimeComposition(root_app_id=root_app_id, mode=pol.mode)
    if root_app_id not in nodes:
        comp.unresolved_contracts.append(f"app:{root_app_id}")
        return comp

    # Exclusions: policy + manifest-declared (manifest exclusions only apply when
    # declared by an app that is itself part of this composition).
    def _blocked(app_id: str) -> Optional[str]:
        if app_id == root_app_id:
            return None
        if app_id in pol.exclude_apps:
            return "excluded by policy"
        if pol.mode == MODE_EXPLICIT and (pol.allow_apps is None or app_id not in pol.allow_apps):
            return "not in explicit allow-list"
        pin = pol.pins.get(app_id)
        if pin and not version_satisfies(nodes[app_id].version, pin):
            return f"version {nodes[app_id].version} does not satisfy pin '{pin}'"
        return None

    providers: Dict[str, List[Tuple[ProvidedContract, str]]] = {}
    for app_id in sorted(nodes):
        for pc in nodes[app_id].provides:
            providers.setdefault(pc.contract_id, []).append((pc, app_id))

    manifest_excluded: Set[str] = set()

    def _pick(req: ContractRequirement, requirer: str) -> List[str]:
        cid = req.contract_id
        already = comp.selected_providers.get(cid)
        if already is not None:
            for chosen in already:
                prov = next((p for p, a in providers.get(cid, []) if a == chosen), None)
                if prov is None or not version_satisfies(prov.version, req.specifier):
                    comp.conflicts.append(
                        ContractConflict(
                            "version-mismatch",
                            cid,
                            f"{requirer} needs '{req.specifier}' but already-selected provider "
                            f"{chosen} offers {prov.version if prov else '?'}",
                            severity="warning" if req.optional else "error",
                        )
                    )
            return list(already)
        cands: List[Tuple[ProvidedContract, str]] = []
        rejected: List[str] = []
        for pc, app_id in providers.get(cid, []):
            reason = _blocked(app_id) or (
                "excluded by a composed app's manifest" if app_id in manifest_excluded else None
            )
            if reason:
                nodes[app_id].excluded = True
                nodes[app_id].exclusion_reason = reason
                if nodes[app_id] not in comp.nodes:
                    comp.nodes.append(nodes[app_id])
                rejected.append(f"{app_id} ({reason})")
                continue
            if not version_satisfies(pc.version, req.specifier):
                rejected.append(f"{app_id} (offers {pc.version}, needs '{req.specifier}')")
                continue
            cands.append((pc, app_id))
        if not cands:
            if req.optional:
                comp.conflicts.append(
                    ContractConflict(
                        "optional-unsatisfied",
                        cid,
                        f"{requirer} optionally uses {cid} '{req.specifier}'"
                        + (f"; rejected: {'; '.join(rejected)}" if rejected else "; no provider known"),
                        severity="warning",
                    )
                )
                return []
            if cid not in comp.unresolved_contracts:
                comp.unresolved_contracts.append(cid)
            comp.conflicts.append(
                ContractConflict(
                    "unsatisfied",
                    cid,
                    f"{requirer} needs {cid} '{req.specifier}'"
                    + (f"; rejected: {'; '.join(rejected)}" if rejected else "; no provider known"),
                )
            )
            return []

        # Stable multi-pass sort, lowest priority first:
        # lexical app id < highest version < installed < preferred implementation.
        cands.sort(key=lambda it: it[1])
        cands.sort(key=lambda it: _safe_version(it[0].version), reverse=True)
        cands.sort(key=lambda it: 0 if nodes[it[1]].installed else 1)
        cands.sort(key=lambda it: 0 if it[1] == req.preferred_app_id else 1)

        allow_multi = cid in pol.multi_provider_contracts or (
            pol.mode == MODE_EXPLICIT and pol.allow_apps is not None and len(cands) > 1
        )
        if allow_multi:
            selected = [a for _, a in cands]
            comp.selected_providers[cid] = selected
            comp.selections[cid] = selected[0]
            return selected

        winner = cands[0][1]
        if len(cands) > 1 and req.preferred_app_id != winner:
            comp.conflicts.append(
                ContractConflict(
                    "ambiguous",
                    cid,
                    f"{len(cands)} providers satisfy '{req.specifier}' "
                    f"({', '.join(a for _, a in cands)}); selected {winner}. "
                    "Set preferredImplementationAppId, a pin, or an exclusion to make explicit.",
                    severity="warning",
                )
            )
        comp.selections[cid] = winner
        comp.selected_providers[cid] = [winner]
        return [winner]

    visited: Set[str] = set()
    stack: List[str] = []
    order: List[str] = []

    def _visit(app_id: str) -> None:
        if app_id in stack:
            comp.cycles.append(stack[stack.index(app_id):] + [app_id])
            return
        if app_id in visited:
            return
        visited.add(app_id)
        node = nodes[app_id]
        stack.append(app_id)
        for req in node.requires:
            for winner in _pick(req, app_id):
                _visit(winner)
        stack.pop()
        order.append(app_id)

    for _ in range(len(nodes) + 1):
        for n in nodes.values():
            n.excluded = False
            n.exclusion_reason = None
        comp.nodes.clear()
        comp.selections.clear()
        comp.selected_providers.clear()
        comp.conflicts.clear()
        comp.unresolved_contracts.clear()
        comp.cycles.clear()
        visited.clear()
        stack.clear()
        order.clear()

        _visit(root_app_id)

        new_excl = set(manifest_excluded)
        for app_id in visited:
            new_excl.update(nodes[app_id].exclusions)
        if new_excl == manifest_excluded:
            break
        manifest_excluded = new_excl

    for app_id in order:
        node = nodes[app_id]
        if node not in comp.nodes:
            comp.nodes.append(node)
        if node.installed and not node.excluded:
            if app_id in pythonpaths:
                comp.pythonpath_entries.append(pythonpaths[app_id])
        elif not node.installed:
            comp.conflicts.append(
                ContractConflict(
                    "not-installed",
                    app_id,
                    f"{app_id} {node.version} is available in a catalog but not installed",
                    severity="warning",
                )
            )

    mvenvs = {
        n.mvenv_name
        for n in comp.nodes
        if n.installed and not n.excluded and n.mvenv_name
    }
    if len(mvenvs) > 1:
        comp.conflicts.append(
            ContractConflict(
                "mvenv-mismatch",
                root_app_id,
                f"Composed apps span multiple mvenvs ({', '.join(sorted(mvenvs))}); verify dependency compatibility",
                severity="warning",
            )
        )

    comp.conflicts.extend(check_requirement_pins(n for n in comp.nodes if not n.excluded))
    return comp


# --------------------------------------------------------------------------- #
# Install pre-flight dependency planning
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DependencyPlanEntry:
    """One companion app resolved during install pre-flight."""

    app_id: str
    contract_id: str
    specifier: str
    optional: bool
    status: str  # "installed" | "upgrade_available" | "install_available" | "missing"
    required_by: str
    installed_version: Optional[str] = None
    available_version: Optional[str] = None
    source_url: Optional[str] = None
    compatible: bool = False
    recommended: bool = False
    name: str = ""
    description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "appId": self.app_id,
            "contractId": self.contract_id,
            "specifier": self.specifier,
            "optional": self.optional,
            "status": self.status,
            "requiredBy": self.required_by,
            "installedVersion": self.installed_version,
            "availableVersion": self.available_version,
            "sourceUrl": self.source_url,
            "compatible": self.compatible,
            "recommended": self.recommended,
            "name": self.name,
            "description": self.description,
        }


@dataclass
class DependencyInstallPlan:
    """Pre-flight companion app dependency plan for installing one root app."""

    root_app_id: str
    root_version: str
    entries: List[DependencyPlanEntry] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def has_actionable(self) -> bool:
        return any(
            e.status in ("install_available", "upgrade_available", "installed")
            for e in self.entries
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "appId": self.root_app_id,
            "version": self.root_version,
            "hasActionable": self.has_actionable,
            "entries": [e.to_dict() for e in self.entries],
            "warnings": list(self.warnings),
        }


def plan_app_dependencies(
    root_manifest: Mapping[str, Any],
    registry: InstalledAppsRegistry,
    *,
    catalog_entries: Optional[Iterable[Mapping[str, Any]]] = None,
) -> DependencyInstallPlan:
    """Plan direct and transitive companion app dependencies prior to installation.

    Each item in ``catalog_entries`` is a mapping containing:
    ``appId``, ``version``, ``sourceUrl``, optional ``name``, ``description``,
    and ``manifest`` (an ``app.manifest.json``-shaped mapping).
    """
    root_id = str(root_manifest.get("appId") or "")
    root_ver = str(root_manifest.get("version") or "")
    plan = DependencyInstallPlan(root_app_id=root_id, root_version=root_ver)

    installed_records: Dict[str, InstalledAppRecord] = {}
    installed_nodes: Dict[str, ContractNode] = {}
    for rec in registry.list_all():
        installed_records[rec.app_id] = rec
        node = node_from_payload(
            _read_installed_manifest(rec),
            installed=True,
            fallback_id=rec.app_id,
            fallback_version=rec.version,
            source_path=rec.source_path,
            mvenv_name=rec.mvenv_name,
        )
        node.app_id, node.version = rec.app_id, rec.version
        installed_nodes[rec.app_id] = node

    # Index catalog entries (keep newest version per app_id if multiple sources provide it)
    cat_by_app: Dict[str, Dict[str, Any]] = {}
    cat_nodes: Dict[str, ContractNode] = {}
    for raw in catalog_entries or []:
        payload = _payload_of(raw.get("manifest") if isinstance(raw.get("manifest"), Mapping) else raw)
        app_id = str(raw.get("appId") or payload.get("appId") or "")
        if not app_id:
            continue
        ver = str(raw.get("version") or payload.get("version") or "")
        prev = cat_by_app.get(app_id)
        if prev is not None and _safe_version(ver) <= _safe_version(str(prev.get("version") or "")):
            continue
        entry_dict = {
            "appId": app_id,
            "version": ver,
            "sourceUrl": str(raw.get("sourceUrl") or ""),
            "name": str(raw.get("name") or payload.get("name") or app_id),
            "description": str(raw.get("description") or payload.get("description") or ""),
            "manifest": payload,
        }
        cat_by_app[app_id] = entry_dict
        node = node_from_payload(
            payload,
            installed=False,
            fallback_id=app_id,
            fallback_version=ver,
        )
        node.app_id, node.version = app_id, ver
        cat_nodes[app_id] = node

    def _find_providers(
        node_map: Mapping[str, ContractNode], contract_id: str
    ) -> List[Tuple[ProvidedContract, ContractNode]]:
        hits: List[Tuple[ProvidedContract, ContractNode]] = []
        for n in node_map.values():
            for pc in n.provides:
                if pc.contract_id == contract_id:
                    hits.append((pc, n))
        return hits

    def _sort_providers(
        items: List[Tuple[ProvidedContract, ContractNode]], preferred: Optional[str]
    ) -> List[Tuple[ProvidedContract, ContractNode]]:
        ranked = list(items)
        ranked.sort(key=lambda it: it[1].app_id)
        ranked.sort(key=lambda it: _safe_version(it[0].version), reverse=True)
        ranked.sort(key=lambda it: 0 if it[1].app_id == preferred else 1)
        return ranked

    seen_contracts: Set[str] = set()
    queue: List[Tuple[ContractRequirement, str]] = [
        (r, root_id) for r in _required(root_manifest.get("dependencies") or [])
    ]

    while queue:
        req, requirer = queue.pop(0)
        if req.contract_id in seen_contracts:
            continue
        seen_contracts.add(req.contract_id)

        inst_all = _sort_providers(_find_providers(installed_nodes, req.contract_id), req.preferred_app_id)
        cat_all = _sort_providers(_find_providers(cat_nodes, req.contract_id), req.preferred_app_id)
        inst_ok = [(pc, n) for pc, n in inst_all if version_satisfies(pc.version, req.specifier)]
        cat_ok = [(pc, n) for pc, n in cat_all if version_satisfies(pc.version, req.specifier)]

        chosen_node: Optional[ContractNode] = None

        if inst_ok:
            inst_pc, inst_node = inst_ok[0]
            if inst_node.app_id == root_id:
                continue
            chosen_node = inst_node
            cat_match = next((pc for pc, n in cat_ok if n.app_id == inst_node.app_id), None)
            cat_meta = cat_by_app.get(inst_node.app_id)
            if (
                cat_match is not None
                and cat_meta is not None
                and _safe_version(cat_match.version) > _safe_version(inst_pc.version)
            ):
                plan.entries.append(
                    DependencyPlanEntry(
                        app_id=inst_node.app_id,
                        contract_id=req.contract_id,
                        specifier=req.specifier,
                        optional=req.optional,
                        status="upgrade_available",
                        required_by=requirer,
                        installed_version=inst_node.version,
                        available_version=cat_meta["version"],
                        source_url=cat_meta["sourceUrl"],
                        compatible=True,
                        recommended=False,
                        name=cat_meta["name"],
                        description=cat_meta["description"],
                    )
                )
            else:
                plan.entries.append(
                    DependencyPlanEntry(
                        app_id=inst_node.app_id,
                        contract_id=req.contract_id,
                        specifier=req.specifier,
                        optional=req.optional,
                        status="installed",
                        required_by=requirer,
                        installed_version=inst_node.version,
                        available_version=cat_meta["version"] if cat_meta else None,
                        source_url=cat_meta["sourceUrl"] if cat_meta else None,
                        compatible=True,
                        recommended=False,
                        name=(cat_meta["name"] if cat_meta else installed_records[inst_node.app_id].name),
                        description=(cat_meta["description"] if cat_meta else ""),
                    )
                )
        elif inst_all and cat_ok:
            inst_pc, inst_node = inst_all[0]
            cat_pc, cat_node = cat_ok[0]
            cat_meta = cat_by_app.get(cat_node.app_id, {})
            chosen_node = cat_node
            plan.entries.append(
                DependencyPlanEntry(
                    app_id=cat_node.app_id,
                    contract_id=req.contract_id,
                    specifier=req.specifier,
                    optional=req.optional,
                    status="upgrade_available" if cat_node.app_id == inst_node.app_id else "install_available",
                    required_by=requirer,
                    installed_version=inst_node.version if cat_node.app_id == inst_node.app_id else None,
                    available_version=cat_meta.get("version") or cat_node.version,
                    source_url=cat_meta.get("sourceUrl") or None,
                    compatible=False,
                    recommended=not req.optional,
                    name=cat_meta.get("name") or cat_node.app_id,
                    description=cat_meta.get("description") or "",
                )
            )
        elif cat_ok:
            cat_pc, cat_node = cat_ok[0]
            if cat_node.app_id == root_id:
                continue
            cat_meta = cat_by_app.get(cat_node.app_id, {})
            chosen_node = cat_node
            plan.entries.append(
                DependencyPlanEntry(
                    app_id=cat_node.app_id,
                    contract_id=req.contract_id,
                    specifier=req.specifier,
                    optional=req.optional,
                    status="install_available",
                    required_by=requirer,
                    installed_version=None,
                    available_version=cat_meta.get("version") or cat_node.version,
                    source_url=cat_meta.get("sourceUrl") or None,
                    compatible=False,
                    recommended=not req.optional,
                    name=cat_meta.get("name") or cat_node.app_id,
                    description=cat_meta.get("description") or "",
                )
            )
        else:
            msg = (
                f"No compatible provider found for {'optional ' if req.optional else ''}"
                f"contract '{req.contract_id}' ({req.specifier}) required by {requirer}"
            )
            plan.warnings.append(msg)
            plan.entries.append(
                DependencyPlanEntry(
                    app_id=req.preferred_app_id or req.contract_id,
                    contract_id=req.contract_id,
                    specifier=req.specifier,
                    optional=req.optional,
                    status="missing",
                    required_by=requirer,
                    installed_version=inst_all[0][1].version if inst_all else None,
                    compatible=False,
                    recommended=False,
                    name=req.preferred_app_id or req.contract_id,
                )
            )

        if chosen_node is not None:
            for sub_req in chosen_node.requires:
                if sub_req.contract_id not in seen_contracts:
                    queue.append((sub_req, chosen_node.app_id))

    # Order entries topologically so transitive dependencies install before dependents
    # (e.g. benchwarmer -> aurarouter -> root auracode).
    if len(plan.entries) > 1:
        by_app: Dict[str, DependencyPlanEntry] = {e.app_id: e for e in plan.entries}
        ordered: List[DependencyPlanEntry] = []
        visiting: Set[str] = set()
        visited_apps: Set[str] = set()

        def _topo_visit(entry: DependencyPlanEntry) -> None:
            if entry.app_id in visited_apps or entry.app_id in visiting:
                return
            visiting.add(entry.app_id)
            for child in plan.entries:
                if child.required_by == entry.app_id and child.app_id in by_app:
                    _topo_visit(child)
            visiting.discard(entry.app_id)
            visited_apps.add(entry.app_id)
            ordered.append(entry)

        for entry in plan.entries:
            _topo_visit(entry)
        plan.entries = ordered

    return plan
