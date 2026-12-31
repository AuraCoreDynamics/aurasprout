"""Catalog, Packaging, Install, Rollback, and Uninstall CLI subcommands for AuraSprout."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.packager import SproutPackager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine


def register_catalog_and_install_commands(subparsers: argparse._SubParsersAction) -> None:
    # package
    p_pkg = subparsers.add_parser(
        "package", help="Package an app directory into <appId>-<version>.apkg"
    )
    p_pkg.add_argument("app_dir", help="Path to application root containing app.manifest.json")
    p_pkg.add_argument("--out", default="./dist", help="Output directory for .apkg")
    p_pkg.add_argument("--wheelhouse", default=None, help="Optional offline wheelhouse directory")
    p_pkg.add_argument("--format", choices=["zip", "tar.gz"], default="zip", help="Archive format")
    p_pkg.add_argument("--publish", default=None, help="Optional catalog directory to publish into")
    p_pkg.add_argument("--channel", default="stable", help="Release channel when publishing")
    p_pkg.add_argument(
        "--base-url", default=None, help="Optional catalog baseUrl for static HTML portal"
    )
    p_pkg.add_argument("--json", action="store_true", help="Emit JSON output")

    # install
    p_inst = subparsers.add_parser(
        "install", help="Install an app from directory, .apkg, or catalog"
    )
    p_inst.add_argument(
        "target", help="App directory, .apkg path, or appId (when using --from-catalog)"
    )
    p_inst.add_argument("--from-catalog", default=None, help="Catalog directory path or URL")
    p_inst.add_argument("--version", default=None, help="Specific catalog version or releaseId")
    p_inst.add_argument("--track", default=None, help="Channel or branch track pointer (e.g. stable, branch:feat/x)")
    p_inst.add_argument("--channel", default="stable", help="Catalog release channel")
    p_inst.add_argument("--dest", default=None, help="Custom installation directory")
    p_inst.add_argument("--mvenv", default=None, help="Explicit AuraSeed managed venv name")
    p_inst.add_argument(
        "--editable",
        dest="editable",
        action="store_const",
        const=True,
        default=None,
        help="Editable install (default for Git catalog apps; attaches live workspace)",
    )
    p_inst.add_argument(
        "--no-editable",
        dest="editable",
        action="store_const",
        const=False,
        help="Install Git catalog app as a copied non-editable version instead of workspace",
    )
    p_inst.add_argument("--shortcut", action="store_true", help="Create user desktop shortcut")
    p_inst.add_argument("--port", type=int, default=None, help="Override default service port")
    p_inst.add_argument(
        "--with-deps",
        action="store_true",
        help="Also install or upgrade compatible companion apps declared in dependencies",
    )
    p_inst.add_argument(
        "--no-deps",
        action="store_true",
        help="Skip pre-flight companion app dependency resolution",
    )
    p_inst.add_argument("--json", action="store_true", help="Emit JSON output")

    # attach
    p_att = subparsers.add_parser(
        "attach", help="Attach a local workspace directory directly to AuraSprout for live dev"
    )
    p_att.add_argument("workspace", help="Path to workspace directory containing app.manifest.json")
    p_att.add_argument("--app-id", default=None, help="Override application ID")
    p_att.add_argument("--mvenv", default=None, help="Explicit AuraSeed managed venv name")
    p_att.add_argument("--shortcut", action="store_true", help="Create user desktop shortcut")
    p_att.add_argument("--port", type=int, default=None, help="Override default service port")
    p_att.add_argument("--json", action="store_true", help="Emit JSON output")

    # detach
    p_det = subparsers.add_parser(
        "detach", help="Detach an attached workspace app, reverting to extracted package"
    )
    p_det.add_argument("app_id", help="Attached application ID")
    p_det.add_argument("--json", action="store_true", help="Emit JSON output")

    # uninstall
    p_uninst = subparsers.add_parser("uninstall", help="Uninstall a locally installed application")
    p_uninst.add_argument("app_id", help="Installed application ID")
    p_uninst.add_argument("--remove-mvenv", action="store_true", help="Also delete the app's mvenv")
    p_uninst.add_argument("--json", action="store_true", help="Emit JSON output")

    # rollback
    p_rb = subparsers.add_parser(
        "rollback", help="Roll back an installed application to a previous version"
    )
    p_rb.add_argument("app_id", help="Installed application ID")
    p_rb.add_argument("--to-version", default=None, help="Specific previous version tag")
    p_rb.add_argument("--json", action="store_true", help="Emit JSON output")

    # catalog
    p_cat = subparsers.add_parser("catalog", help="Manage local, remote, and static HTML catalogs")
    cat_sub = p_cat.add_subparsers(dest="catalog_cmd", required=True)

    p_clist = cat_sub.add_parser("list", help="List catalog apps or locally installed apps")
    p_clist.add_argument("--remote", default=None, help="Query remote catalog path or URL")
    p_clist.add_argument(
        "--installed", action="store_true", help="List locally installed applications"
    )
    p_clist.add_argument("--q", default=None, help="Search filter")
    p_clist.add_argument("--channel", default=None, help="Channel filter")
    p_clist.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cpub = cat_sub.add_parser(
        "publish",
        help="Publish an .apkg or app source directory into the catalog or push to HTTP server",
    )
    p_cpub.add_argument("source", help="Path to .apkg file or application directory")
    p_cpub.add_argument("--catalog-dir", default=None, help="Target catalog root directory")
    p_cpub.add_argument(
        "--server", default=None, help="Optional remote AuraSprout HTTP UI server URL to push to"
    )
    p_cpub.add_argument(
        "--token", default=None, help="Bootstrap token for AuraSprout HTTP UI server"
    )
    p_cpub.add_argument(
        "--token-file", default=None, help="File containing AuraSprout HTTP UI bootstrap token"
    )
    p_cpub.add_argument("--channel", default="stable", help="Release channel")
    p_cpub.add_argument("--release-id", default=None, help="Explicit immutable snapshot releaseId")
    p_cpub.add_argument("--track", default=None, help="Track pointer to update (e.g. stable, branch:feat)")
    p_cpub.add_argument("--base-url", default=None, help="Optional baseUrl")
    p_cpub.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cpush = cat_sub.add_parser(
        "push", help="Push an .apkg or app source directory to a running AuraSprout HTTP server"
    )
    p_cpush.add_argument("source", help="Path to .apkg file or application directory")
    p_cpush.add_argument(
        "--server", required=True, help="AuraSprout HTTP server URL (e.g. http://<host>:<port>)"
    )
    p_cpush.add_argument(
        "--token", default=None, help="Bootstrap token (or include #<token> in --server)"
    )
    p_cpush.add_argument(
        "--token-file", default=None, help="Path to file containing bootstrap token"
    )
    p_cpush.add_argument("--channel", default="stable", help="Release channel")
    p_cpush.add_argument("--json", action="store_true", help="Emit JSON output")

    p_caddgit = cat_sub.add_parser(
        "add-git",
        help="Add a Git-hosted app repository pointer (editable source distribution) to a catalog",
    )
    p_caddgit.add_argument("git_url", help="Git repository URL or path containing app.manifest.json")
    p_caddgit.add_argument("--catalog-dir", default=None, help="Target catalog root directory")
    p_caddgit.add_argument("--branch", default=None, help="Optional Git branch/ref")
    p_caddgit.add_argument("--subdir", default=None, help="Optional repository subdirectory")
    p_caddgit.add_argument("--channel", default="stable", help="Release channel")
    p_caddgit.add_argument("--release-id", default=None, help="Explicit immutable snapshot releaseId")
    p_caddgit.add_argument("--track", default=None, help="Track pointer to update")
    p_caddgit.add_argument("--changelog", default="", help="Optional release notes")
    p_caddgit.add_argument("--json", action="store_true", help="Emit JSON output")

    p_ccheck = cat_sub.add_parser(
        "check-updates",
        help="Read-only check for newer upstream Git release tags or sub-release branch commits",
    )
    p_ccheck.add_argument("--catalog-dir", default=None, help="Target catalog root directory")
    p_ccheck.add_argument("--app-id", default=None, help="Filter check to a single appId")
    p_ccheck.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cbuild = cat_sub.add_parser(
        "build", help="Rebuild static zero-CDN index.html portal for a catalog"
    )
    p_cbuild.add_argument("catalog_dir", help="Catalog root directory")
    p_cbuild.add_argument("--title", default=None, help="Catalog HTML portal title")
    p_cbuild.add_argument("--base-url", default=None, help="Base URL embedded in links")

    p_csrc_add = cat_sub.add_parser(
        "add-source", help="Attach a remote, Git, or shared-FS catalog source"
    )
    p_csrc_add.add_argument("url", help="Catalog URL, Git repository URL/path, or shared path")
    p_csrc_add.add_argument("--label", default=None, help="Friendly label")
    p_csrc_add.add_argument("--branch", default=None, help="Optional Git branch/ref")
    p_csrc_add.add_argument("--default", action="store_true", help="Mark as default source")
    p_csrc_add.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cpull = cat_sub.add_parser(
        "pull", help="Clone or pull updates for a Git-backed catalog directory"
    )
    p_cpull.add_argument(
        "source",
        nargs="?",
        default=None,
        help="Git repository URL/path (defaults to configured origin in catalog dir)",
    )
    p_cpull.add_argument("--catalog-dir", default=None, help="Target catalog root directory")
    p_cpull.add_argument("--branch", default=None, help="Git branch/ref to pull")
    p_cpull.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cgpush = cat_sub.add_parser(
        "git-push", help="Commit and push local catalog updates to a Git remote"
    )
    p_cgpush.add_argument("--catalog-dir", default=None, help="Target catalog root directory")
    p_cgpush.add_argument("--remote", default=None, help="Git remote URL/path (defaults to origin)")
    p_cgpush.add_argument("--branch", default=None, help="Target Git branch")
    p_cgpush.add_argument("--message", default=None, help="Commit message")
    p_cgpush.add_argument("--json", action="store_true", help="Emit JSON output")

    p_csrc_list = cat_sub.add_parser("sources", help="List attached catalog sources")
    p_csrc_list.add_argument("--json", action="store_true", help="Emit JSON output")

    p_csrc_rm = cat_sub.add_parser("remove-source", help="Detach a catalog source by URL or path")
    p_csrc_rm.add_argument("url", help="Catalog URL or shared path")
    p_csrc_rm.add_argument("--json", action="store_true", help="Emit JSON output")

    p_cdel = cat_sub.add_parser("delete", help="Delete an application from the local catalog")
    p_cdel.add_argument("app_id", help="Application ID to remove")
    p_cdel.add_argument("--catalog-dir", default=None, help="Target catalog root directory")
    p_cdel.add_argument("--json", action="store_true", help="Emit JSON output")

    # catalog sync / deploy
    p_csync = cat_sub.add_parser(
        "sync",
        help="Deploy/synchronize a catalog to a remote server via SFTP (e.g. DreamHost, Linux host)",
    )
    p_csync.add_argument(
        "local_catalog", help="Local catalog directory containing catalog.json, index.html, apps/"
    )
    p_csync.add_argument(
        "--host", default=None, help="Remote SFTP hostname or IP (defaults to value in creds file)"
    )
    p_csync.add_argument(
        "--remote-dir",
        required=True,
        help="Remote web directory (e.g. auracoredynamics.com/aurasprout/catalog)",
    )
    p_csync.add_argument(
        "--creds-file",
        default=None,
        help="Path to credentials file (e.g. username: foo, password: bar)",
    )
    p_csync.add_argument("--username", default=None, help="SFTP username")
    p_csync.add_argument("--password", default=None, help="SFTP password")
    p_csync.add_argument("--key-file", default=None, help="Optional SSH private key path")
    p_csync.add_argument("--port", type=int, default=22, help="SFTP SSH port (default: 22)")
    p_csync.add_argument(
        "--base-url",
        default=None,
        help="Public catalog URL (e.g. https://auracoredynamics.com/aurasprout/catalog)",
    )
    p_csync.add_argument("--json", action="store_true", help="Emit JSON output")

    # catalog serve
    p_cserve = cat_sub.add_parser(
        "serve", help="Serve a web catalog via Python HTTP/WSGI with unique-check telemetry"
    )
    p_cserve.add_argument("--catalog-dir", required=True, help="Directory containing catalog.json")
    p_cserve.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_cserve.add_argument("--port", type=int, default=8080, help="Bind port (default 8080)")
    p_cserve.add_argument("--db", default=None, help="Path to SQLite telemetry database")
    p_cserve.add_argument("--prefix", default="", help="Optional URL path prefix (e.g. /aurasprout/catalog)")
    p_cserve.add_argument("--enable-stats-endpoint", action="store_true", help="Expose /_telemetry/stats")

    # catalog stats
    p_cstats = cat_sub.add_parser(
        "stats", help="Display unique-check telemetry statistics from a catalog telemetry DB"
    )
    p_cstats.add_argument("--db", required=True, help="Path to SQLite telemetry database")
    p_cstats.add_argument("--limit", type=int, default=50, help="Recent checks limit")
    p_cstats.add_argument("--json", action="store_true", help="Emit JSON output")


def handle_catalog_and_install_command(
    args: argparse.Namespace, paths: SproutPaths
) -> Optional[int]:
    cmd = args.command

    if cmd == "package":
        packager = SproutPackager(Path(args.app_dir))
        wheelhouse = Path(args.wheelhouse) if args.wheelhouse else None
        apkg_path, sha256_hex, size_bytes = packager.package(
            Path(args.out), wheelhouse_dir=wheelhouse, archive_format=args.format
        )
        payload = {
            "appId": packager.manifest.app_id,
            "version": packager.manifest.version,
            "packagePath": str(apkg_path),
            "sha256": sha256_hex,
            "sizeBytes": size_bytes,
        }
        if args.publish:
            cat = SproutCatalogManager(
                catalog_dir=Path(args.publish),
                base_url=args.base_url,
                paths=paths,
            )
            ver = cat.publish_package(apkg_path, channel=args.channel)
            payload["publishedChannel"] = ver.channel
            payload["catalogIndex"] = str(cat.catalog_dir / "index.html")
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Packaged {payload['appId']}@{payload['version']} -> {apkg_path} ({sha256_hex})")
        return 0

    if cmd == "install":
        engine = SproutInstallerEngine(paths=paths)
        dest = Path(args.dest) if args.dest else None
        if args.from_catalog:
            installed_deps = []
            linked_deps = []
            if not getattr(args, "no_deps", False):
                from aurasprout.ui.server import ManagementServerState

                st = ManagementServerState(paths=paths, installer=engine)
                plan = st.preflight_install(
                    {
                        "appId": args.target,
                        "version": args.version,
                        "channel": args.channel,
                        "source": args.from_catalog,
                    }
                )
                for entry in plan.get("entries") or []:
                    dep_id = str(entry.get("appId") or "")
                    status = str(entry.get("status") or "")
                    if not dep_id or dep_id == args.target:
                        continue
                    if status == "installed":
                        linked_deps.append(
                            {
                                "appId": dep_id,
                                "version": entry.get("installedVersion") or "",
                                "status": "linked",
                            }
                        )
                    elif getattr(args, "with_deps", False) and status in (
                        "install_available",
                        "upgrade_available",
                    ):
                        dep_src = str(entry.get("sourceUrl") or args.from_catalog)
                        dep_rec = engine.install_from_catalog(
                            source=dep_src,
                            app_id=dep_id,
                            version=entry.get("availableVersion") or None,
                            channel=args.channel,
                            mvenv_name=args.mvenv,
                            editable=args.editable,
                            create_shortcut=args.shortcut,
                        )
                        installed_deps.append(
                            {
                                "appId": dep_rec.app_id,
                                "version": dep_rec.version,
                                "status": "upgraded" if status == "upgrade_available" else "installed",
                            }
                        )
                    elif status in ("install_available", "upgrade_available") and not args.json:
                        opt_lbl = "optional " if entry.get("optional") else ""
                        print(
                            f"Hint: {opt_lbl}companion app '{dep_id}' "
                            f"({entry.get('availableVersion') or ''}) is available; "
                            "re-run with --with-deps to install it."
                        )
            rec = engine.install_from_catalog(
                source=args.from_catalog,
                app_id=args.target,
                version=args.version,
                channel=args.channel,
                dest_dir=dest,
                mvenv_name=args.mvenv,
                editable=args.editable,
                create_shortcut=args.shortcut,
                port=args.port,
                track=getattr(args, "track", None),
            )
            if args.json:
                out_payload = rec.to_dict()
                if installed_deps:
                    out_payload["installedDependencies"] = installed_deps
                if linked_deps:
                    out_payload["linkedDependencies"] = linked_deps
                print(json.dumps(out_payload, indent=2))
            else:
                print(f"Installed {rec.app_id}@{rec.version} -> {rec.install_path}")
                for ld in linked_deps:
                    print(f"  Linked existing companion: {ld['appId']}@{ld['version']}")
                for idp in installed_deps:
                    print(f"  Companion {idp['status']}: {idp['appId']}@{idp['version']}")
            return 0
        else:
            target_path = Path(args.target)
            if target_path.is_dir():
                rec = engine.install_from_directory(
                    source_dir=target_path,
                    dest_dir=dest,
                    mvenv_name=args.mvenv,
                    editable=bool(args.editable),
                    create_shortcut=args.shortcut,
                    port=args.port,
                    channel=args.channel,
                )
            else:
                rec = engine.install_from_package(
                    package_path=target_path,
                    dest_dir=dest,
                    mvenv_name=args.mvenv,
                    create_shortcut=args.shortcut,
                    port=args.port,
                    channel=args.channel,
                )
        if args.json:
            print(json.dumps(rec.to_dict(), indent=2))
        else:
            print(f"Installed {rec.app_id}@{rec.version} -> {rec.install_path}")
        return 0

    if cmd == "attach":
        engine = SproutInstallerEngine(paths=paths)
        rec = engine.attach_workspace(
            workspace_dir=Path(args.workspace),
            app_id=args.app_id,
            mvenv_name=args.mvenv,
            create_shortcut=args.shortcut,
            port=args.port,
        )
        if args.json:
            print(json.dumps(rec.to_dict(), indent=2))
        else:
            repo_info = f" [repo: {rec.repository_url}]" if rec.repository_url else ""
            print(
                f"Attached {rec.app_id}@{rec.version} (workspace: {rec.source_path}){repo_info} -> {rec.install_path}"
            )
        return 0

    if cmd == "detach":
        engine = SproutInstallerEngine(paths=paths)
        rec = engine.detach_workspace(args.app_id)
        if args.json:
            print(json.dumps(rec.to_dict(), indent=2))
        else:
            print(f"Detached {rec.app_id} (active mode: {rec.attached_mode})")
        return 0

    if cmd == "uninstall":
        engine = SproutInstallerEngine(paths=paths)
        removed = engine.uninstall_app(args.app_id, remove_mvenv=args.remove_mvenv)
        if args.json:
            print(json.dumps({"appId": args.app_id, "uninstalled": removed}, indent=2))
        else:
            print(f"Uninstalled {args.app_id}: {removed}")
        return 0 if removed else 1

    if cmd == "rollback":
        engine = SproutInstallerEngine(paths=paths)
        rec = engine.rollback_app(args.app_id, target_version=args.to_version)
        if args.json:
            print(json.dumps(rec.to_dict(), indent=2))
        else:
            print(f"Rolled back {rec.app_id} to version {rec.version}")
        return 0

    if cmd == "catalog":
        if args.catalog_cmd == "list":
            engine = SproutInstallerEngine(paths=paths)
            if args.installed:
                items = [r.to_summary_dict() for r in engine.registry.list_all()]
                if args.json:
                    print(json.dumps({"apps": items}, indent=2))
                else:
                    for it in items:
                        print(f"{it['appId']}@{it['version']} ({it['installPath']})")
                return 0

            cat = SproutCatalogManager(paths=paths)
            if args.remote:
                manifest = cat.fetch_remote_manifest(args.remote)
                apps = list(manifest.apps.values())
            else:
                apps = cat.list_apps(query=args.q, channel=args.channel)
            out = [a.to_dict() for a in apps]
            if args.json:
                print(json.dumps({"apps": out}, indent=2))
            else:
                for a in out:
                    print(f"{a['appId']} latest={a['latestVersion']} channel={a['channel']}")
            return 0

        if args.catalog_cmd == "publish":
            if getattr(args, "server", None):
                cat = SproutCatalogManager(paths=paths)
                resp = cat.push_package_http(
                    server_url=args.server,
                    package_source=Path(args.source),
                    bootstrap_token=args.token,
                    channel=args.channel,
                    token_file=Path(args.token_file) if getattr(args, "token_file", None) else None,
                )
                if args.json:
                    print(json.dumps(resp, indent=2))
                else:
                    print(
                        f"Pushed {resp.get('appId')}@{resp.get('latestVersion')} -> {args.server}"
                    )
                return 0
            cat_dir = Path(args.catalog_dir) if args.catalog_dir else None
            cat = SproutCatalogManager(catalog_dir=cat_dir, base_url=args.base_url, paths=paths)
            import sys

            def _prompt_release_id(app_id: str, candidate: str, old_fp: str, new_fp: str) -> Optional[str]:
                if not sys.stdin.isatty():
                    return None
                return input(
                    f"Collision on {app_id!r} releaseId {candidate!r} ({old_fp} != {new_fp}). "
                    "Enter a unique releaseId: "
                ).strip()

            ver = cat.publish_package(
                Path(args.source),
                channel=args.channel,
                release_id=getattr(args, "release_id", None),
                track=getattr(args, "track", None),
                prompt_fn=_prompt_release_id if sys.stdin.isatty() else None,
            )
            if args.json:
                print(json.dumps(ver.to_dict(), indent=2))
            else:
                print(f"Published snapshot {ver.effective_release_id} (v{ver.version}, {ver.bundle_sha256})")
            return 0

        if args.catalog_cmd == "push":
            cat = SproutCatalogManager(paths=paths)
            resp = cat.push_package_http(
                server_url=args.server,
                package_source=Path(args.source),
                bootstrap_token=args.token,
                channel=args.channel,
                token_file=Path(args.token_file) if args.token_file else None,
            )
            if args.json:
                print(json.dumps(resp, indent=2))
            else:
                print(
                    f"Pushed {resp.get('appId')}@{resp.get('latestVersion')} ({resp.get('bundleSha256')}) -> {resp.get('catalogUrl', args.server)}"
                )
            return 0

        if args.catalog_cmd == "add-git":
            cat_dir = Path(args.catalog_dir) if args.catalog_dir else None
            cat = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
            import sys

            def _prompt_git_release_id(app_id: str, candidate: str, old_fp: str, new_fp: str) -> Optional[str]:
                if not sys.stdin.isatty():
                    return None
                return input(
                    f"Collision on {app_id!r} releaseId {candidate!r} ({old_fp} != {new_fp}). "
                    "Enter a unique releaseId: "
                ).strip()

            ver = cat.publish_git_app(
                args.git_url,
                branch=args.branch,
                subdir=args.subdir,
                channel=args.channel,
                changelog=args.changelog,
                release_id=getattr(args, "release_id", None),
                track=getattr(args, "track", None),
                prompt_fn=_prompt_git_release_id if sys.stdin.isatty() else None,
            )
            if args.json:
                print(json.dumps(ver.to_dict(), indent=2))
            else:
                print(
                    f"Published Git snapshot {ver.effective_release_id} (v{ver.version}) -> {ver.git_url}"
                    + (f" ({ver.git_ref})" if ver.git_ref else "")
                )
            return 0

        if args.catalog_cmd == "check-updates":
            cat_dir = Path(args.catalog_dir) if args.catalog_dir else None
            cat = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
            updates = cat.check_updates(app_id=getattr(args, "app_id", None))
            if args.json:
                print(json.dumps({"updates": updates}, indent=2))
            else:
                if not updates:
                    print("No upstream updates detected.")
                for u in updates:
                    print(
                        f"[{u['kind']}] {u['appId']}: {u.get('currentVersion')} -> "
                        f"{u.get('upstreamVersion') or u.get('upstreamFingerprint')}"
                    )
            return 0

        if args.catalog_cmd == "build":
            cat = SproutCatalogManager(
                catalog_dir=Path(args.catalog_dir), base_url=args.base_url, paths=paths
            )
            idx = cat.build_static_site(title=args.title)
            print(str(idx))
            return 0

        if args.catalog_cmd == "add-source":
            reg = CatalogSourcesRegistry(paths=paths)
            saved = reg.attach_source(
                args.url,
                label=args.label,
                set_default=args.default,
                branch=getattr(args, "branch", None),
            )
            print(json.dumps(saved, indent=2))
            return 0

        if args.catalog_cmd == "pull":
            cat_dir = Path(args.catalog_dir) if args.catalog_dir else None
            cat = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
            res = cat.pull_git(source=args.source, branch=args.branch)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"Pulled catalog ({res.get('action')}) at {res.get('repoDir')} "
                    f"[{res.get('branch') or 'HEAD'}@{str(res.get('commitSha', ''))[:8]}] "
                    f"({res.get('appCount', 0)} apps)"
                )
            return 0

        if args.catalog_cmd == "git-push":
            cat_dir = Path(args.catalog_dir) if args.catalog_dir else None
            cat = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
            res = cat.push_git(
                remote_url=args.remote,
                branch=args.branch,
                commit_message=args.message,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"Pushed catalog to {res.get('remoteUrl')} "
                    f"[{res.get('branch')}@{str(res.get('commitSha', ''))[:8]}]"
                )
            return 0

        if args.catalog_cmd == "sources":
            reg = CatalogSourcesRegistry(paths=paths)
            sources = reg.list_sources()
            if getattr(args, "json", False):
                print(json.dumps({"sources": sources}, indent=2))
            else:
                for src in sources:
                    marker = " (default)" if src.get("isDefault") else ""
                    print(f"{src.get('url')}{marker}")
            return 0

        if args.catalog_cmd == "remove-source":
            reg = CatalogSourcesRegistry(paths=paths)
            removed = reg.remove_source(args.url)
            if getattr(args, "json", False):
                print(json.dumps({"url": args.url, "removed": removed}, indent=2))
            else:
                print(f"Removed {args.url}: {removed}")
            return 0 if removed else 1

        if args.catalog_cmd == "delete":
            cat_dir = Path(args.catalog_dir) if args.catalog_dir else None
            cat = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
            deleted = cat.delete_app(args.app_id)
            if getattr(args, "json", False):
                print(json.dumps({"appId": args.app_id, "deleted": deleted}, indent=2))
            else:
                print(f"Deleted {args.app_id} from catalog: {deleted}")
            return 0 if deleted else 1

        if args.catalog_cmd == "serve":
            import time as _time
            from aurasprout.catalog.web_server import CatalogWebServer

            db_p = Path(args.db) if args.db else None
            with CatalogWebServer(
                catalog_dir=Path(args.catalog_dir),
                host=args.host,
                port=args.port,
                db_path=db_p,
                url_prefix=args.prefix,
                enable_stats_endpoint=args.enable_stats_endpoint,
            ) as srv:
                print(
                    f"[AuraSprout Catalog Server] Serving {srv.catalog_dir} on {srv.base_url} "
                    f"(telemetry DB: {srv.db_path})",
                    flush=True,
                )
                try:
                    while True:
                        _time.sleep(1.0)
                except KeyboardInterrupt:
                    pass
            return 0

        if args.catalog_cmd == "stats":
            from aurasprout.catalog.web_server import CatalogTelemetryStore

            store = CatalogTelemetryStore(Path(args.db))
            stats = store.get_stats(limit=args.limit)
            if getattr(args, "json", False):
                print(json.dumps(stats, indent=2))
            else:
                print(f"Unique computers: {stats['uniqueClients']} | Total checks: {stats['totalChecks']}")
                print(f"OS breakdown: {stats['byOs']}")
                print(f"Python versions: {stats['byPythonVersion']}")
            return 0

        if args.catalog_cmd == "sync":
            from aurasprout.catalog.remote_sync import SftpCatalogDeployer

            if args.creds_file:
                deployer = SftpCatalogDeployer.from_credentials_file(
                    creds_file=args.creds_file,
                    default_host=args.host,
                    default_port=args.port,
                )
            else:
                if not args.host or not args.username:
                    raise ValueError(
                        "Must provide either --creds-file or both --host and --username"
                    )
                deployer = SftpCatalogDeployer(
                    host=args.host,
                    username=args.username,
                    password=args.password,
                    key_filename=args.key_file,
                    port=args.port,
                )
            res = deployer.sync_catalog(
                local_catalog_dir=args.local_catalog,
                remote_catalog_dir=args.remote_dir,
                catalog_base_url=args.base_url,
            )
            if getattr(args, "json", False):
                print(json.dumps(res.to_dict(), indent=2))
            else:
                print(
                    f"Successfully synchronized {res.file_count if hasattr(res, 'file_count') else len(res.uploaded_files)} "
                    f"files ({res.total_bytes_transferred} bytes) to {res.host}:{res.remote_dir}"
                )
                if res.catalog_url:
                    print(f"Catalog URL: {res.catalog_url}")
            return 0

    return None
