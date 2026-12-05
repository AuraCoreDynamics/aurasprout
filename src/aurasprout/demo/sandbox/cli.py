"""CLI subcommands for `aurasprout demo sandbox ...`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from aurasprout.contracts.paths import SproutPaths
from aurasprout.demo.sandbox.catalog_host import DemoCatalogHost
from aurasprout.demo.sandbox.gui import launch_demo_sandbox_gui
from aurasprout.demo.sandbox.wsb import SandboxLaunchSpec, SandboxSpawner


def register_demo_commands(subparsers: argparse._SubParsersAction) -> None:
    p_demo = subparsers.add_parser("demo", help="Demo catalog and Windows Sandbox orchestration")
    demo_sub = p_demo.add_subparsers(dest="demo_cmd", required=True)

    p_sbx = demo_sub.add_parser(
        "sandbox", help="Manage host Git demo catalog and spawn Windows Sandbox instances"
    )
    p_sbx.add_argument(
        "--demo-root",
        default=None,
        help="Host demo sandbox workspace root (default: <user_root>/demo_sandbox)",
    )
    sbx_sub = p_sbx.add_subparsers(dest="sandbox_cmd", required=True)

    p_init = sbx_sub.add_parser("init", help="Initialize host bare Git remote & working catalog")
    p_init.add_argument("--name", default="AuraCore Sandbox Demo Catalog", help="Catalog title")
    p_init.add_argument("--branch", default="main", help="Git branch name")
    p_init.add_argument("--force", action="store_true", help="Re-initialize remote and catalog")
    p_init.add_argument("--json", action="store_true", help="Emit JSON output")

    p_stat = sbx_sub.add_parser("status", help="Show demo Git catalog and remote status")
    p_stat.add_argument("--json", action="store_true", help="Emit JSON output")

    p_disc = sbx_sub.add_parser("discover", help="Discover workspace apps with app.manifest.json")
    p_disc.add_argument(
        "--root", action="append", default=None, help="Search root directory (repeatable)"
    )
    p_disc.add_argument(
        "--register", action="store_true", help="Register discovered apps automatically"
    )
    p_disc.add_argument("--json", action="store_true", help="Emit JSON output")

    p_reg = sbx_sub.add_parser("register", help="Register an app source directory for demo builds")
    p_reg.add_argument("app_dir", help="Path containing app.manifest.json")
    p_reg.add_argument("--app-id", default=None, help="Optional appId override")
    p_reg.add_argument("--json", action="store_true", help="Emit JSON output")

    p_unreg = sbx_sub.add_parser("unregister", help="Unregister an app from demo builds")
    p_unreg.add_argument("app_id", help="Registered application ID")
    p_unreg.add_argument("--json", action="store_true", help="Emit JSON output")

    p_apps = sbx_sub.add_parser("apps", help="List registered demo apps and package state")
    p_apps.add_argument("--json", action="store_true", help="Emit JSON output")

    p_build = sbx_sub.add_parser("build", help="Build .apkg distributions for registered apps")
    p_build.add_argument("targets", nargs="*", help="App IDs or paths (omit for all registered)")
    p_build.add_argument("--wheelhouse", default=None, help="Optional offline wheelhouse directory")
    p_build.add_argument("--json", action="store_true", help="Emit JSON output")

    p_pub = sbx_sub.add_parser(
        "publish", help="Build/move .apkg into demo catalog and push to Git remote"
    )
    p_pub.add_argument("targets", nargs="*", help="App IDs, dirs, or .apkg paths (omit for all)")
    p_pub.add_argument("--channel", default="stable", help="Release channel")
    p_pub.add_argument("--no-push", action="store_true", help="Do not push to bare Git remote")
    p_pub.add_argument("--keep-staged", action="store_true", help="Keep staged .apkg in dist/")
    p_pub.add_argument("--wheelhouse", default=None, help="Optional offline wheelhouse directory")
    p_pub.add_argument("--message", default=None, help="Git commit message")
    p_pub.add_argument("--json", action="store_true", help="Emit JSON output")

    p_push = sbx_sub.add_parser("push", help="Commit and push demo catalog changes to Git remote")
    p_push.add_argument("--message", default=None, help="Git commit message")
    p_push.add_argument("--json", action="store_true", help="Emit JSON output")

    p_pull = sbx_sub.add_parser("pull", help="Pull demo catalog from bare Git remote")
    p_pull.add_argument("--json", action="store_true", help="Emit JSON output")

    p_spawn = sbx_sub.add_parser("spawn", help="Spawn a new Windows Sandbox instance")
    p_spawn.add_argument(
        "--mode",
        choices=["interactive", "noninteractive"],
        default="interactive",
        help="Interactive desktop/web demo or non-interactive test execution",
    )
    p_spawn.add_argument(
        "--ui",
        choices=["desktop", "web", "none"],
        default="desktop",
        help="UI to launch automatically in interactive mode",
    )
    p_spawn.add_argument(
        "--id", default=None, help="Explicit instance ID (auto-generated if omitted)"
    )
    p_spawn.add_argument("--memory-mb", type=int, default=4096, help="Sandbox MemoryInMB")
    p_spawn.add_argument(
        "--no-network",
        action="store_true",
        help="Disable Sandbox networking (<Networking>Disable</Networking>)",
    )
    p_spawn.add_argument(
        "--preinstall", action="append", default=None, help="Pre-install catalog appId (repeatable)"
    )
    p_spawn.add_argument(
        "--command",
        dest="noninteractive_command",
        default=None,
        help="Custom PowerShell command for noninteractive mode",
    )
    p_spawn.add_argument(
        "--dry-run",
        action="store_true",
        help="Prepare .wsb and bootstrap.ps1 without launching EXE",
    )
    p_spawn.add_argument("--json", action="store_true", help="Emit JSON output")

    p_inst = sbx_sub.add_parser("instances", help="List prepared/spawned Sandbox instances")
    p_inst.add_argument("--json", action="store_true", help="Emit JSON output")

    sbx_sub.add_parser("gui", help="Launch Demo Git Catalog & Windows Sandbox Console GUI")


def handle_demo_command(args: argparse.Namespace, paths: SproutPaths) -> Optional[int]:
    if getattr(args, "command", None) != "demo":
        return None
    if getattr(args, "demo_cmd", None) != "sandbox":
        return 2

    demo_root = Path(args.demo_root).resolve() if getattr(args, "demo_root", None) else None
    scmd = args.sandbox_cmd

    if scmd == "gui":
        return launch_demo_sandbox_gui(demo_root=demo_root, paths=paths)

    host = DemoCatalogHost(demo_root=demo_root, paths=paths)

    if scmd == "init":
        res = host.init_catalog(
            catalog_name=args.name, branch=args.branch, force_reinit=bool(args.force)
        )
        print(
            json.dumps(res, indent=2) if args.json else f"Demo catalog ready: {res['remoteRepo']}"
        )
        return 0

    if scmd == "status":
        res = host.status()
        print(
            json.dumps(res, indent=2)
            if args.json
            else f"Remote={res['remoteRepo']} apps={res['appCount']} sha={res['headSha'][:8]}"
        )
        return 0

    if scmd == "discover":
        roots = [Path(r) for r in args.root] if args.root else None
        found = host.discover_workspace_apps(search_roots=roots)
        if args.register:
            for item in found:
                host.register_app(Path(item["sourceDir"]))
        if args.json:
            print(json.dumps({"apps": found}, indent=2))
        else:
            for item in found:
                print(f"{item['appId']}@{item['version']} -> {item['sourceDir']}")
        return 0

    if scmd == "register":
        entry = host.register_app(Path(args.app_dir), app_id=args.app_id)
        print(
            json.dumps(entry, indent=2)
            if args.json
            else f"Registered {entry['appId']} v{entry['version']}"
        )
        return 0

    if scmd == "unregister":
        ok = host.unregister_app(args.app_id)
        print(json.dumps({"appId": args.app_id, "removed": ok}, indent=2) if args.json else str(ok))
        return 0 if ok else 1

    if scmd == "apps":
        items = host.list_registered_apps()
        if args.json:
            print(json.dumps({"apps": items}, indent=2))
        else:
            for item in items:
                print(
                    f"{item['appId']}@{item['version']} published={item['publishedVersions']} dir={item['sourceDir']}"
                )
        return 0

    if scmd == "build":
        wh = Path(args.wheelhouse) if args.wheelhouse else None
        targets = args.targets or [item["appId"] for item in host.list_registered_apps()]
        built = [host.build_distribution(t, wheelhouse_dir=wh) for t in targets]
        if args.json:
            print(json.dumps({"built": built}, indent=2))
        else:
            for b in built:
                print(f"Built {b['apkgPath']}")
        return 0

    if scmd == "publish":
        wh = Path(args.wheelhouse) if args.wheelhouse else None
        if not args.targets:
            res = host.build_and_publish_all(
                channel=args.channel,
                move_staged=not args.keep_staged,
                push=not args.no_push,
                commit_message=args.message,
                wheelhouse_dir=wh,
            )
            print(
                json.dumps(res, indent=2)
                if args.json
                else f"Published {res['publishedCount']} app(s)"
            )
            return 0
        results = [
            host.publish_distribution(
                t,
                channel=args.channel,
                move_staged=not args.keep_staged,
                push=not args.no_push,
                commit_message=args.message,
                wheelhouse_dir=wh,
            )
            for t in args.targets
        ]
        print(
            json.dumps({"published": results}, indent=2)
            if args.json
            else f"Published {len(results)} target(s)"
        )
        return 0

    if scmd == "push":
        res = host.push_catalog(commit_message=args.message)
        print(json.dumps(res, indent=2) if args.json else f"Pushed {res.get('commitSha', '')[:8]}")
        return 0

    if scmd == "pull":
        res = host.pull_catalog()
        print(json.dumps(res, indent=2) if args.json else f"Pulled {res.get('commitSha', '')[:8]}")
        return 0

    if scmd == "spawn":
        spawner = SandboxSpawner(host)
        inst_id = args.id or SandboxSpawner._new_instance_id()
        spec = SandboxLaunchSpec(
            instance_id=inst_id,
            mode=args.mode,
            ui_mode=args.ui,
            networking=not args.no_network,
            memory_mb=args.memory_mb,
            branch=host.branch,
            preinstall_apps=list(args.preinstall or []),
            noninteractive_command=args.noninteractive_command,
        )
        rec = spawner.spawn(spec, dry_run=bool(args.dry_run))
        print(
            json.dumps(rec.to_dict(), indent=2)
            if args.json
            else f"Spawned {rec.instance_id}: {rec.wsb_path}"
        )
        return 0

    if scmd == "instances":
        spawner = SandboxSpawner(host)
        items = spawner.list_instances()
        if args.json:
            print(json.dumps({"instances": items}, indent=2))
        else:
            for item in items:
                print(
                    f"{item['instance_id']} [{item['state']}] mode={item['mode']} -> {item['wsb_path']}"
                )
        return 0

    return 2
