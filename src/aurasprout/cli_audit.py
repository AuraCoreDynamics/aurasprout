"""CLI subcommand for Shadow / Rogue Pip-Install Audit & Remediation (`aurasprout audit`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from auraseed.mvenv.manager import MvenvManager

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.pip_audit import (
    PipAuditReport,
    PipInstallFinding,
    RemovalBatchResult,
    audit_shadow_installs,
    normalize_package_name,
    remove_shadow_install,
    remove_shadow_installs,
)
from aurasprout.installer.registry import InstalledAppsRegistry


def _norm_path_key(path_str: str) -> str:
    try:
        resolved = str(Path(path_str).resolve())
    except OSError:
        resolved = os.path.abspath(path_str)
    return resolved.lower() if os.name == "nt" else resolved


def _print_audit_table(report: PipAuditReport) -> None:
    print(
        f"Scanned {len(report.scanned_venvs)} environment(s) across "
        f"{len(report.catalog_apps)} catalog app(s)."
    )
    if report.errors:
        for err in report.errors:
            print(f"  [warning] {err}")
    if not report.findings:
        print("Clean: no shadow or managed pip installs of catalog apps detected.")
        return

    print(
        f"{'STATUS':<10} {'APP':<20} {'VERSION':<12} {'TYPE':<10} {'VENV'}"
    )
    print("-" * 92)
    for f in report.findings:
        status = f.classification.upper()
        if f.is_active_interpreter:
            status = f"{status}*"
        print(
            f"{status:<10} {f.app_name:<20} {f.installed_version:<12} "
            f"{f.install_type:<10} {f.venv_path}"
        )
        if f.target_path:
            print(f"{'':<10} -> target: {f.target_path}")

    print(
        f"\nSummary: {len(report.shadow_findings)} shadow, "
        f"{len(report.managed_findings)} managed."
    )
    if any(f.is_active_interpreter for f in report.findings):
        print("(*) Active running AuraSprout interpreter (protected from removal).")


def _print_removal_summary(batch: RemovalBatchResult) -> None:
    for item in batch.results:
        tag = item.status.upper()
        line = f"[{tag}] {item.package_name} in {item.venv_path}"
        if item.error:
            line = f"{line} — {item.error}"
        print(line)
    print(
        f"\nRemoval summary: removed={len(batch.succeeded)}, "
        f"failed={len(batch.failed)}, blocked={len(batch.blocked)}, "
        f"skipped={len(batch.skipped)}."
    )


def _confirm_removal(targets: List[PipInstallFinding]) -> bool:
    print(f"The following {len(targets)} shadow install(s) will be removed:")
    for item in targets:
        print(f"  - {item.package_name} ({item.installed_version}, {item.install_type}) in {item.venv_path}")
    reply = input("Proceed with removal? [y/N]: ").strip().lower()
    return reply in ("y", "yes")


def register_audit_commands(subparsers: argparse._SubParsersAction) -> None:
    """Register ``aurasprout audit`` parser."""
    p_audit = subparsers.add_parser(
        "audit",
        help="Audit discovered venvs/MVenvs for shadow or rogue pip installs of catalog apps",
    )
    p_audit.add_argument(
        "--app",
        default=None,
        dest="app_name",
        help="Restrict audit or removal to a single catalog app name/ID",
    )
    p_audit.add_argument(
        "--remove-shadow",
        action="store_true",
        help="Remove detected shadow/rogue installs (never removes managed or active interpreter)",
    )
    p_audit.add_argument(
        "--remove-venv",
        default=None,
        dest="remove_venv",
        help="Restrict removal to shadow installs inside a specific venv path",
    )
    p_audit.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt for automated/agent runs",
    )
    p_audit.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )


def handle_audit_command(args: argparse.Namespace, paths: SproutPaths) -> Optional[int]:
    """Execute ``aurasprout audit``; returns ``None`` if not an audit command."""
    if getattr(args, "command", None) != "audit":
        return None

    mvenv_mgr = MvenvManager()
    catalog_mgr = SproutCatalogManager(paths=paths)
    sources_reg = CatalogSourcesRegistry(paths=paths)
    installed_reg = InstalledAppsRegistry(paths=paths)

    app_filter: Optional[str] = getattr(args, "app_name", None)
    remove_shadow: bool = bool(getattr(args, "remove_shadow", False))
    remove_venv: Optional[str] = getattr(args, "remove_venv", None)
    assume_yes: bool = bool(getattr(args, "yes", False))
    as_json: bool = bool(getattr(args, "json", False))

    report = audit_shadow_installs(
        app_name=app_filter,
        mvenv_manager=mvenv_mgr,
        catalog_manager=catalog_mgr,
        sources_registry=sources_reg,
        registry=installed_reg,
    )

    wants_removal = remove_shadow or bool(remove_venv)
    if not wants_removal:
        if as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            _print_audit_table(report)
        return 1 if report.shadow_findings else 0

    # Determine targeted shadow findings strictly excluding managed instances
    targets = [f for f in report.findings if f.classification == "shadow"]
    if remove_venv:
        venv_key = _norm_path_key(remove_venv)
        targets = [f for f in targets if _norm_path_key(f.venv_path) == venv_key]

    if not targets:
        empty_batch = RemovalBatchResult(scope="single" if (remove_venv and app_filter) else ("app" if app_filter else "all"))
        if as_json:
            print(
                json.dumps(
                    {
                        "audit": report.to_dict(),
                        "removal": empty_batch.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            print("No matching shadow installs found to remove.")
        return 0

    if not assume_yes and sys.stdin.isatty():
        if not _confirm_removal(targets):
            if as_json:
                print(
                    json.dumps(
                        {
                            "audit": report.to_dict(),
                            "removal": {
                                "cancelled": True,
                                "summary": {
                                    "total": 0,
                                    "removedCount": 0,
                                    "failedCount": 0,
                                    "blockedCount": 0,
                                    "skippedCount": 0,
                                },
                            },
                        },
                        indent=2,
                    )
                )
            else:
                print("[AuraSprout] Shadow removal cancelled.")
            return 1

    if remove_venv and app_filter:
        item_res = remove_shadow_install(
            report.findings,
            app_name=app_filter,
            venv_path=remove_venv,
            allow_managed=False,
        )
        batch = RemovalBatchResult(scope="single", results=[item_res])
    elif remove_venv:
        batch_results = []
        for f in targets:
            batch_results.append(
                remove_shadow_install(
                    report.findings,
                    app_name=f.app_name,
                    venv_path=remove_venv,
                    allow_managed=False,
                )
            )
        batch = RemovalBatchResult(scope="single", results=batch_results)
    elif app_filter:
        norm_app = normalize_package_name(app_filter)
        app_targets = [
            f
            for f in report.findings
            if norm_app in (normalize_package_name(f.app_name), normalize_package_name(f.package_name))
        ]
        batch = remove_shadow_installs(app_targets, scope="app", app_name=app_filter)
    else:
        batch = remove_shadow_installs(report.findings, scope="all")

    if as_json:
        print(
            json.dumps(
                {
                    "audit": report.to_dict(),
                    "removal": batch.to_dict(),
                },
                indent=2,
            )
        )
    else:
        _print_audit_table(report)
        print()
        _print_removal_summary(batch)

    has_failure = bool(batch.failed or batch.blocked or batch.cancelled)
    return 1 if has_failure else 0
