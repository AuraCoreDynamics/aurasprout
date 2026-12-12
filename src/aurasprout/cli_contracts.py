"""CLI subcommands for intra-Python contract resolution, graphs, and run definitions."""

from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List, Optional

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.catalog_discovery import (
    DiscoveredManifest,
    catalog_install_status,
    discover_catalog_manifests,
    manifests_for_resolver,
)
from aurasprout.installer.contract_resolver import (
    MODE_AUTO,
    MODE_EXPLICIT,
    ResolutionPolicy,
    resolve_contract_graph,
)
from aurasprout.installer.entrypoint_seed import (
    compose_with_entry_points,
    composition_seed_dir,
)
from aurasprout.installer.registry import InstalledAppsRegistry
from aurasprout.installer.run_definitions import (
    RunDefinition,
    RunDefinitionError,
    RunDefinitionStore,
    resolve_run_definition,
)


def register_contracts_commands(subparsers: argparse._SubParsersAction) -> None:
    """Register ``aurasprout contracts <subcommand>`` parsers."""
    p_c = subparsers.add_parser(
        "contracts",
        help="Inspect intra-Python contract graphs, resolve compositions, and manage run definitions",
    )
    c_sub = p_c.add_subparsers(dest="contracts_cmd", required=True)

    p_graph = c_sub.add_parser("graph", help="Show the contract dependency graph for an app")
    p_graph.add_argument("app_id", help="Root application ID")
    p_graph.add_argument("--catalog", default=None, help="Optional catalog path or URL for manifest-only discovery")
    p_graph.add_argument(
        "--all-catalogs",
        action="store_true",
        help="Discover manifests from all configured catalog sources",
    )
    p_graph.add_argument("--channel", default="stable", help="Catalog release channel (default: stable)")
    p_graph.add_argument("--offline", action="store_true", help="Use cached catalog manifests only")
    p_graph.add_argument("--run-def", default=None, help="Optional named run definition")
    p_graph.add_argument("--json", action="store_true", help="Emit JSON output")

    p_res = c_sub.add_parser("resolve", help="Resolve intra-Python composition and optional entry-point seeding")
    p_res.add_argument("app_id", help="Root application ID")
    p_res.add_argument("--run-def", default=None, help="Optional named run definition")
    p_res.add_argument("--mode", choices=[MODE_AUTO, MODE_EXPLICIT], default=MODE_AUTO)
    p_res.add_argument("--allow", action="append", default=[], help="Allow app ID (repeatable, explicit mode)")
    p_res.add_argument("--exclude", action="append", default=[], help="Exclude app ID (repeatable)")
    p_res.add_argument("--seed", action="store_true", help="Materialize dist-info entry-point shims")
    p_res.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rd = c_sub.add_parser("run-def", help="Manage persisted named run definitions")
    rd_sub = p_rd.add_subparsers(dest="run_def_cmd", required=True)

    p_rd_list = rd_sub.add_parser("list", help="List saved run definitions")
    p_rd_list.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rd_show = rd_sub.add_parser("show", help="Show a saved run definition")
    p_rd_show.add_argument("name", help="Run definition name")
    p_rd_show.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rd_save = rd_sub.add_parser("save", help="Save or update a named run definition")
    p_rd_save.add_argument("name", help="Run definition name")
    p_rd_save.add_argument("--root", required=True, dest="root_app_id", help="Root application ID")
    p_rd_save.add_argument("--mode", choices=[MODE_AUTO, MODE_EXPLICIT], default=MODE_AUTO)
    p_rd_save.add_argument("--allow", action="append", default=[], help="Allowed app ID (repeatable)")
    p_rd_save.add_argument("--exclude", action="append", default=[], help="Excluded app ID (repeatable)")
    p_rd_save.add_argument("--pin", action="append", default=[], help="Version pin as app_id=spec (repeatable)")
    p_rd_save.add_argument("--description", default="", help="Optional description")
    p_rd_save.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rd_del = rd_sub.add_parser("delete", help="Delete a saved run definition")
    p_rd_del.add_argument("name", help="Run definition name")
    p_rd_del.add_argument("--json", action="store_true", help="Emit JSON output")


def _parse_pins(raw_pins: List[str]) -> Dict[str, str]:
    pins: Dict[str, str] = {}
    for item in raw_pins:
        if "=" not in item:
            raise RunDefinitionError(f"Invalid --pin {item!r}; expected app_id=specifier")
        app_id, spec = item.split("=", 1)
        pins[app_id.strip()] = spec.strip()
    return pins


def _print_composition(payload: Dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Contract Composition: {payload['root']} (mode={payload['mode']}, ok={payload['ok']})")
        for node in payload.get("nodes", []):
            excl = f" [EXCLUDED: {node['exclusionReason']}]" if node.get("excluded") else ""
            print(f"  - {node['appId']}@{node['version']} ({node['status']}){excl}")
        for cid, provider in sorted(payload.get("selections", {}).items()):
            print(f"  selection: {cid} -> {provider}")
        for st in payload.get("installStatus", []):
            inst_ver = st.get("installedVersion") or "-"
            print(f"  catalog status: {st['appId']} catalog={st['catalogVersion']} installed={inst_ver} ({st['state']})")
        for c in payload.get("conflicts", []):
            print(f"  [{c['severity'].upper()}] {c['kind']} ({c['contract']}): {c['detail']}")
    return 0 if payload.get("ok") else 1


def handle_contracts_command(args: argparse.Namespace, paths: SproutPaths) -> Optional[int]:
    """Execute ``aurasprout contracts`` subcommands; returns ``None`` if not a contracts command."""
    if getattr(args, "command", None) != "contracts":
        return None

    registry = InstalledAppsRegistry(paths=paths)
    store = RunDefinitionStore(paths=paths)
    cmd = getattr(args, "contracts_cmd", None)

    if cmd == "graph":
        catalog_manifests: List[Dict[str, Any]] = []
        discovered_all: List[DiscoveredManifest] = []
        catalog_sources: List[str] = []
        if args.catalog:
            catalog_sources.append(args.catalog)
        elif getattr(args, "all_catalogs", False):
            src_reg = CatalogSourcesRegistry(paths=paths)
            catalog_sources = [str(s["url"]) for s in src_reg.list_sources() if s.get("url")]

        if catalog_sources:
            mgr = SproutCatalogManager(paths=paths)
            for src_url in catalog_sources:
                try:
                    cat_manifest = mgr.fetch_remote_manifest(src_url, refresh=not args.offline)
                    discovered = discover_catalog_manifests(
                        cat_manifest,
                        cache_dir=paths.catalog_cache_dir,
                        channel=args.channel,
                        offline=args.offline,
                    )
                    discovered_all.extend(discovered)
                except Exception:
                    continue
            catalog_manifests = manifests_for_resolver(discovered_all)

        if args.run_def:
            definition = store.get(args.run_def)
            if definition is None:
                raise RunDefinitionError(f"Run definition not found: {args.run_def!r}")
            comp = resolve_run_definition(definition, registry, catalog_manifests=catalog_manifests)
        else:
            comp = resolve_contract_graph(
                args.app_id, registry, catalog_manifests=catalog_manifests
            )
        payload = comp.to_dict()
        if discovered_all:
            statuses = catalog_install_status(registry, discovered_all)
            payload["installStatus"] = [
                {
                    "appId": s.app_id,
                    "catalogVersion": s.catalog_version,
                    "installedVersion": s.installed_version,
                    "state": s.state.value,
                }
                for s in statuses
            ]
        return _print_composition(payload, bool(args.json))

    if cmd == "resolve":
        if args.run_def:
            definition = store.get(args.run_def)
            if definition is None:
                raise RunDefinitionError(f"Run definition not found: {args.run_def!r}")
            comp = resolve_run_definition(definition, registry)
        else:
            policy = ResolutionPolicy.build(
                mode=args.mode,
                allow_apps=args.allow if args.mode == MODE_EXPLICIT else None,
                exclude_apps=args.exclude,
            )
            comp = resolve_contract_graph(args.app_id, registry, policy=policy)

        seed_payload: Optional[Dict[str, Any]] = None
        if args.seed and comp.ok:
            seed_dir = composition_seed_dir(paths.user_root, comp)
            seed_payload = compose_with_entry_points(comp, seed_dir).to_dict()

        payload = comp.to_dict()
        if seed_payload is not None:
            payload["seed"] = seed_payload
        return _print_composition(payload, bool(args.json))

    if cmd == "run-def":
        sub = getattr(args, "run_def_cmd", None)
        if sub == "list":
            defs = [d.to_dict() for d in store.list()]
            if args.json:
                print(json.dumps({"definitions": defs, "count": len(defs)}, indent=2))
            else:
                for d in defs:
                    print(f"  {d['name']}: root={d['rootAppId']} mode={d['mode']}")
            return 0
        if sub == "show":
            d = store.get(args.name)
            if d is None:
                print(json.dumps({"error": f"Run definition not found: {args.name}"}) if args.json else f"Not found: {args.name}")
                return 1
            print(json.dumps(d.to_dict(), indent=2) if args.json else f"{d.name}: root={d.root_app_id} mode={d.mode}")
            return 0
        if sub == "save":
            definition = RunDefinition.from_dict(
                {
                    "name": args.name,
                    "rootAppId": args.root_app_id,
                    "mode": args.mode,
                    "allowApps": list(args.allow or []),
                    "excludeApps": list(args.exclude or []),
                    "pins": _parse_pins(list(args.pin or [])),
                    "description": args.description,
                }
            )
            store.save(definition)
            if args.json:
                print(json.dumps(definition.to_dict(), indent=2))
            else:
                print(f"Saved run definition '{definition.name}' for {definition.root_app_id}")
            return 0
        if sub == "delete":
            deleted = store.delete(args.name)
            if args.json:
                print(json.dumps({"name": args.name, "deleted": deleted}, indent=2))
            else:
                print(f"Deleted '{args.name}': {deleted}")
            return 0 if deleted else 1

    return None
