"""Rebuild and optionally deploy an AuraSprout application catalog."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from aurasprout import __version__
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import AppManifest, MvenvProfileSpec
from aurasprout.catalog.remote_sync import SftpCatalogDeployer
from aurasprout.installer.bundle import (
    build_native_installer_exe,
    build_native_installer_msi,
    build_native_installer_zip,
)


def _default_apps(workspace_root: Path) -> List[Path]:
    candidates = [
        workspace_root / "aurasprout",
        workspace_root / "auraseed",
        workspace_root / "aurarouter",
        workspace_root / "auracode",
        workspace_root / "benchwarmer",
    ]
    return [p for p in candidates if (p / "app.manifest.json").is_file()]


def main(argv: Optional[List[str]] = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    workspace_root = repo_root.parent

    parser = argparse.ArgumentParser(description="Rebuild and deploy AuraSprout application catalog")
    parser.add_argument(
        "--out",
        default=str(repo_root / "dist" / "catalog"),
        help="Output catalog directory",
    )
    parser.add_argument(
        "--catalog-url",
        default=os.environ.get("AURASPROUT_CATALOG_URL", "https://auracoredynamics.com/aurasprout/catalog"),
        help="Public catalog baseUrl",
    )
    parser.add_argument(
        "--workspace-root",
        default=str(workspace_root),
        help="Root directory containing sibling AuraCore app repositories",
    )
    parser.add_argument(
        "--app-dir",
        action="append",
        default=None,
        help="Explicit application directory containing app.manifest.json (repeatable)",
    )
    parser.add_argument(
        "--schema-path",
        default=os.environ.get(
            "AURAGRID_CATALOG_SCHEMA",
            str(workspace_root / "auragrid-api" / "schemas" / "catalog.schema.json"),
        ),
        help="Optional path to catalog.schema.json for validation",
    )
    parser.add_argument(
        "--creds-file",
        default=os.environ.get("AURASPROUT_DEPLOY_CREDS"),
        help="Optional SFTP credentials file for remote catalog sync",
    )
    parser.add_argument(
        "--remote-host",
        default=os.environ.get("AURASPROUT_DEPLOY_HOST", "auracoredynamics.com"),
        help="Remote SFTP hostname",
    )
    parser.add_argument(
        "--remote-dir",
        default=os.environ.get("AURASPROUT_DEPLOY_DIR", "auracoredynamics.com/aurasprout/catalog"),
        help="Remote SFTP target directory",
    )
    args = parser.parse_args(argv)

    ws_root = Path(args.workspace_root).resolve()
    dist_dir = Path(args.out).resolve()
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    manager = SproutCatalogManager(catalog_dir=dist_dir, base_url=args.catalog_url)
    manager.manifest.catalog_name = "AuraCore Application Catalog"

    mvenvs_dir = repo_root / "mvenvs"
    if mvenvs_dir.is_dir():
        for mv_yaml in sorted(mvenvs_dir.glob("*.yaml")):
            spec = MvenvProfileSpec.from_yaml(
                mv_yaml.read_text(encoding="utf-8"), default_name=mv_yaml.stem
            )
            mv_entry = manager.publish_mvenv_profile(spec)
            print(
                f"Published MVenv profile {spec.name} v{spec.version} "
                f"(SHA-256: {mv_entry['sha256'][:12]}...)"
            )

    app_dirs = [Path(p).resolve() for p in args.app_dir] if args.app_dir else _default_apps(ws_root)
    for app_dir in app_dirs:
        if not (app_dir / "app.manifest.json").is_file():
            raise FileNotFoundError(f"Missing app.manifest.json in {app_dir}")
        app_manifest = AppManifest.from_file(app_dir / "app.manifest.json")
        v_entry = manager.publish_source_directory(app_dir, channel="stable")
        if app_manifest.distribution.managed_venv_name:
            mv_name = app_manifest.distribution.managed_venv_name
            cat_app = manager.manifest.get_app(app_manifest.app_id)
            if cat_app is not None:
                cat_app.custom["mvenv"] = mv_name
            v_entry.custom["mvenv"] = mv_name
            manager.save()
        print(f"Published {app_dir.name} v{v_entry.version} (SHA-256: {v_entry.bundle_sha256[:12]}...)")

    auraseed_dir = ws_root / "auraseed"
    if auraseed_dir.is_dir():
        zip_path = build_native_installer_zip(
            out_dir=dist_dir / "installers",
            aurasprout_dir=repo_root,
            auraseed_dir=auraseed_dir,
            version=__version__,
        )
        print(f"Built installer: {zip_path.name} ({zip_path.stat().st_size} bytes)")
        manager.publish_distribution_artifact(
            "aurasprout",
            zip_path,
            kind="zip",
            version=__version__,
            channel="stable",
            label="Native Installer (.zip)",
        )

        exe_path = build_native_installer_exe(
            out_dir=dist_dir / "installers",
            aurasprout_dir=repo_root,
            auraseed_dir=auraseed_dir,
            version=__version__,
            zip_path=zip_path,
            optional=True,
        )
        if exe_path is not None:
            print(f"Built installer: {exe_path.name} ({exe_path.stat().st_size} bytes)")
            manager.publish_distribution_artifact(
                "aurasprout",
                exe_path,
                kind="exe",
                version=__version__,
                channel="stable",
                platform_name="windows",
                label="Windows Installer (.exe)",
            )

        msi_path = build_native_installer_msi(
            out_dir=dist_dir / "installers",
            aurasprout_dir=repo_root,
            auraseed_dir=auraseed_dir,
            version=__version__,
            zip_path=zip_path,
            optional=True,
        )
        if msi_path is not None:
            print(f"Built installer: {msi_path.name} ({msi_path.stat().st_size} bytes)")
            manager.publish_distribution_artifact(
                "aurasprout",
                msi_path,
                kind="msi",
                version=__version__,
                channel="stable",
                platform_name="windows",
                label="Windows MSI (.msi)",
            )

    html_path = manager.build_static_site(title="AuraCore Application Catalog")
    print(f"Generated {html_path.name}")

    schema_file = Path(args.schema_path)
    if schema_file.is_file():
        from jsonschema import validate

        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        catalog_data = json.loads((dist_dir / "catalog.json").read_text(encoding="utf-8"))
        validate(instance=catalog_data, schema=schema)
        print("catalog.json schema validation PASSED")

    if args.creds_file:
        creds_file = Path(args.creds_file)
        if not creds_file.is_file():
            raise FileNotFoundError(f"Credentials file not found: {creds_file}")
        deployer = SftpCatalogDeployer.from_credentials_file(
            creds_file=creds_file,
            default_host=args.remote_host,
        )
        res = deployer.sync_catalog(
            local_catalog_dir=dist_dir,
            remote_catalog_dir=args.remote_dir,
            catalog_base_url=args.catalog_url,
        )
        print(f"SFTP upload complete: {len(res.uploaded_files)} files -> {res.host}:{res.remote_dir}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
