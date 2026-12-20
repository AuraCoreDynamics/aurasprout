"""CLI subcommands for shared MVenv profiles, sync, and App-MVenv graph management."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, Optional

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import GenerationState

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import MvenvProfileSpec
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.mvenv_graph import compute_relink_drift


def register_mvenv_commands(subparsers: argparse._SubParsersAction) -> None:
    """Register ``aurasprout mvenv <subcommand>`` parsers."""
    p_mv = subparsers.add_parser(
        "mvenv",
        help="Manage shared MVenv profiles, versioned updates, and the App-MVenv graph",
    )
    mv_sub = p_mv.add_subparsers(dest="mvenv_cmd", required=True)

    p_list = mv_sub.add_parser("list", help="List managed virtual environments")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")

    p_graph = mv_sub.add_parser("graph", help="Show the App <-> MVenv dependency graph")
    p_graph.add_argument(
        "--from-catalog", default=None, help="Optional catalog URL/path to compare profile versions"
    )
    p_graph.add_argument("--json", action="store_true", help="Emit JSON output")

    p_sync = mv_sub.add_parser(
        "sync", help="Install or update a version-controlled shared MVenv from a catalog"
    )
    p_sync.add_argument("name", help="MVenv profile name (e.g. auracore)")
    p_sync.add_argument(
        "--from-catalog", default=None, help="Catalog URL, Git repo, or local directory"
    )
    p_sync.add_argument("--branch", default=None, help="Optional Git branch")
    p_sync.add_argument("--base-python", default=None, help="Optional base Python executable")
    p_sync.add_argument("--json", action="store_true", help="Emit JSON output")

    p_relink = mv_sub.add_parser("relink", help="Relink an installed app to a target MVenv")
    p_relink.add_argument("app_id", help="Installed application ID")
    p_relink.add_argument("--to", required=True, dest="target_mvenv", help="Target MVenv name")
    p_relink.add_argument("--json", action="store_true", help="Emit JSON output")

    p_reconcile = mv_sub.add_parser(
        "reconcile",
        help="Resolve any apps with missing MVenvs to an available curated/compatible MVenv",
    )
    p_reconcile.add_argument("--preferred", default=None, help="Preferred curated MVenv name")
    p_reconcile.add_argument("--json", action="store_true", help="Emit JSON output")

    p_def = mv_sub.add_parser(
        "define", help="Define a shared MVenv profile configuration (YAML/catalog/local)"
    )
    p_def.add_argument("name", help="MVenv profile name")
    p_def.add_argument("--version", default="1.0.0", help="Profile version (semver)")
    p_def.add_argument("--description", default="", help="Profile description")
    p_def.add_argument("--python", default=">=3.12,<3.15", help="Python version specifier")
    p_def.add_argument("--preferred-python", default="3.12", help="Preferred Python version")
    p_def.add_argument("--no-sovereign", action="store_true", help="Disable host isolation")
    p_def.add_argument("--packages", nargs="*", default=[], help="Initial/shared packages")
    p_def.add_argument("--constraints", nargs="*", default=[], help="Pip constraint specs")
    p_def.add_argument(
        "--compatible-apps", nargs="*", default=[], help="Compatible AuraCore appIds"
    )
    p_def.add_argument(
        "--out", default=None, help="Output .yaml file path or catalog directory to publish to"
    )
    p_def.add_argument(
        "--apply", action="store_true", help="Also create/update the local MVenv immediately"
    )
    p_def.add_argument("--json", action="store_true", help="Emit JSON output")

    p_rollback = mv_sub.add_parser(
        "rollback",
        help="Roll back a generational MVenv profile to a previous retired generation",
    )
    p_rollback.add_argument("name", help="MVenv profile name")
    p_rollback.add_argument(
        "--to",
        default=None,
        dest="target_generation_id",
        help="Target retired generation ID (defaults to most recent retired generation)",
    )
    p_rollback.add_argument(
        "--smoke-import",
        nargs="+",
        action="extend",
        default=[],
        dest="smoke_imports",
        help="Module name(s) to smoke-import before promoting the rolled-back generation",
    )
    p_rollback.add_argument("--json", action="store_true", help="Emit JSON output")

    p_gc = mv_sub.add_parser(
        "gc",
        help="Garbage-collect stale generational MVenv builds for one profile or all profiles",
    )
    p_gc.add_argument(
        "name",
        nargs="?",
        default=None,
        help="Optional MVenv profile name (defaults to all generational profiles)",
    )
    p_gc.add_argument(
        "--retain-retired",
        type=int,
        default=None,
        dest="retain_retired_count",
        help="Number of retired generations to keep per profile",
    )
    p_gc.add_argument(
        "--blocking",
        action="store_true",
        help="Wait for profile file locks instead of skipping busy profiles",
    )
    p_gc.add_argument("--json", action="store_true", help="Emit JSON output")


def handle_mvenv_command(args: argparse.Namespace, paths: SproutPaths) -> Optional[int]:
    """Execute ``aurasprout mvenv`` subcommands; returns ``None`` if not an mvenv command."""
    if getattr(args, "command", None) != "mvenv":
        return None

    mvenv_mgr = MvenvManager()
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    cmd = getattr(args, "mvenv_cmd", None)

    if cmd == "list":
        venvs = []
        for r in mvenv_mgr.list_venvs():
            item = r.to_dict()
            gen_reg = (
                mvenv_mgr.list_generations(r.name)
                if callable(getattr(mvenv_mgr, "list_generations", None))
                else None
            )
            if gen_reg is not None:
                item["active_generation_id"] = gen_reg.active_generation_id
                item["retired_count"] = sum(
                    1
                    for g in gen_reg.generations.values()
                    if g.state == GenerationState.RETIRED.value
                )
                item["tombstoned_count"] = sum(
                    1
                    for g in gen_reg.generations.values()
                    if g.state == GenerationState.TOMBSTONED.value
                )
                item["gc_deferred_count"] = sum(
                    1 for g in gen_reg.generations.values() if g.gc_deferred
                )
                item["relink_drift"] = compute_relink_drift(
                    engine.registry, mvenv_mgr, r.name
                )
            venvs.append(item)
        if args.json:
            print(json.dumps({"mvenvs": venvs}, indent=2))
        else:
            for v in venvs:
                base = (
                    f"{v['name']}  v{v.get('version', '1.0.0')}  "
                    f"py={v.get('python_version')}  pkgs={len(v.get('packages', []))}"
                )
                if "retired_count" in v:
                    base += (
                        f"  gen={v.get('active_generation_id') or '-'}"
                        f"  retired={v.get('retired_count', 0)}"
                        f"  tombstoned={v.get('tombstoned_count', 0)}"
                        f"  gc_deferred={v.get('gc_deferred_count', 0)}"
                        f"  drift={v.get('relink_drift', 0)}"
                    )
                print(base)
        return 0

    if cmd == "graph":
        profiles: Dict[str, MvenvProfileSpec] = {}
        if args.from_catalog:
            cat_mgr = SproutCatalogManager(paths=paths)
            manifest = cat_mgr.fetch_remote_manifest(args.from_catalog, refresh=True)
            mvenvs_map = manifest.custom.get("mvenvs") if isinstance(manifest.custom, dict) else {}
            if isinstance(mvenvs_map, dict):
                for mv_name in mvenvs_map:
                    prof = cat_mgr.resolve_mvenv_profile(
                        args.from_catalog, mv_name, manifest=manifest, refresh=False
                    )
                    if prof is not None:
                        profiles[prof.name] = prof
        graph = engine.get_mvenv_graph(catalog_profiles=profiles or None)
        if args.json:
            print(json.dumps(graph, indent=2))
        else:
            print("MVenvs:")
            for m in graph["mvenvs"]:
                apps_str = ", ".join(m["appIds"]) or "none"
                upd = " [UPDATE AVAILABLE]" if m.get("updateAvailable") else ""
                print(
                    f"  - {m['name']} (v{m['version']}, py={m['pythonVersion']}) -> apps: [{apps_str}]{upd}"
                )
            print("Apps:")
            for a in graph["apps"]:
                print(f"  - {a['appId']} ({a['version']}) -> {a['mvenvName']} [{a['status']}]")
        return 0

    if cmd == "sync":
        res = engine.sync_mvenv(
            args.name,
            source=args.from_catalog,
            branch=args.branch,
            base_python=args.base_python,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"MVenv {res['mvenv']} ({res['action']}) -> v{res['version']} "
                f"(affected apps: {', '.join(res['affectedApps']) or 'none'})"
            )
        return 0

    if cmd == "relink":
        rec = engine.relink_app(args.app_id, args.target_mvenv)
        payload = {"appId": rec.app_id, "mvenvName": rec.mvenv_name, "pythonPath": rec.python_path}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Relinked {rec.app_id} -> {rec.mvenv_name}")
        return 0

    if cmd == "reconcile":
        relinked = engine.resolve_missing_mvenvs(preferred_mvenv=args.preferred)
        if args.json:
            print(json.dumps({"relinkedApps": relinked, "count": len(relinked)}, indent=2))
        else:
            for item in relinked:
                print(f"Resolved {item['appId']}: {item['fromMvenv']} -> {item['toMvenv']}")
            if not relinked:
                print("No missing-MVenv apps needed resolution.")
        return 0

    if cmd == "define":
        spec = MvenvProfileSpec(
            name=args.name,
            version=args.version,
            description=args.description,
            python_version=args.python,
            preferred_python=args.preferred_python,
            sovereign=not args.no_sovereign,
            constraints=list(args.constraints or []),
            packages=list(args.packages or []),
            compatible_apps=list(args.compatible_apps or []),
        )
        result: Dict[str, object] = {"profile": spec.to_dict()}
        if args.out:
            out_path = Path(args.out).resolve()
            if out_path.suffix.lower() in {".yaml", ".yml"}:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(spec.to_yaml(), encoding="utf-8")
                result["writtenFile"] = str(out_path)
            else:
                cat_mgr = SproutCatalogManager(catalog_dir=out_path, paths=paths)
                entry = cat_mgr.publish_mvenv_profile(spec)
                result["publishedCatalogEntry"] = entry
        if args.apply:
            result["sync"] = engine.sync_mvenv(spec.name, profile=spec)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(spec.to_yaml())
        return 0

    if cmd == "rollback":
        res = engine.rollback_mvenv(
            args.name,
            target_generation_id=args.target_generation_id,
            smoke_imports=tuple(args.smoke_imports or ()),
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"Rolled back {res['mvenv']} -> {res['generation_id']} "
                f"(affected apps: {', '.join(res['affected_apps']) or 'none'})"
            )
        return 0

    if cmd == "gc":
        results = engine.gc_mvenvs(
            args.name,
            retain_retired_count=args.retain_retired_count,
            blocking=bool(args.blocking),
        )
        if args.json:
            print(json.dumps({"results": results}, indent=2))
        else:
            if not results:
                print("No generational MVenv profiles found to garbage-collect.")
            for item in results:
                print(
                    f"{item['profile_name']}: deleted={len(item.get('deleted') or [])} "
                    f"deferred={len(item.get('deferred') or [])} "
                    f"skipped_busy={item.get('skipped_busy', False)} "
                    f"errors={len(item.get('errors') or {})}"
                )
        return 0

    return None

