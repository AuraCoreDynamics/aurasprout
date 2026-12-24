"""CLI subcommands for AuraSprout install-pinned encrypted secrets (`aurasprout secret`)."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Optional

from aurasprout.contracts.paths import SproutPaths


def register_secret_commands(subparsers: argparse._SubParsersAction) -> None:
    """Register ``aurasprout secret`` subcommand group."""
    p_secret = subparsers.add_parser(
        "secret",
        help="Manage secrets in the install-pinned encrypted vault (AES-256-GCM)",
    )
    sec_sub = p_secret.add_subparsers(dest="secret_cmd", required=True)

    p_set = sec_sub.add_parser(
        "set",
        help="Store or update a secret (prompts interactively or reads from --stdin; never accepts value as CLI arg)",
    )
    p_set.add_argument("name", help="Logical secret name")
    p_set.add_argument(
        "--stdin",
        action="store_true",
        help="Read secret value from stdin instead of prompting interactively",
    )
    p_set.add_argument("--json", action="store_true", help="Emit JSON metadata output")

    p_list = sec_sub.add_parser(
        "list",
        help="List secret metadata (names, versions, updatedAt; never prints values)",
    )
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")

    p_del = sec_sub.add_parser("delete", help="Delete a secret by logical name")
    p_del.add_argument("name", help="Logical secret name")
    p_del.add_argument("--json", action="store_true", help="Emit JSON output")

    p_status = sec_sub.add_parser(
        "status",
        help="Show encrypted vault path, algorithm, secret count, install-root binding, and keyfile permissions",
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")


def handle_secret_command(args: argparse.Namespace, paths: SproutPaths) -> Optional[int]:
    """Execute ``aurasprout secret ...``; returns ``None`` if not a secret command."""
    if getattr(args, "command", None) != "secret":
        return None

    from aurasprout.secrets.store import SecretVaultError, SproutSecretStore

    store = SproutSecretStore(paths=paths)
    sub = getattr(args, "secret_cmd", None)
    as_json = bool(getattr(args, "json", False))

    try:
        if sub == "set":
            if getattr(args, "stdin", False):
                raw = sys.stdin.read()
                if raw.endswith("\r\n"):
                    raw = raw[:-2]
                elif raw.endswith("\n"):
                    raw = raw[:-1]
                value = raw
            else:
                value = getpass.getpass(f"Enter secret value for '{args.name}': ")
            meta = store.set(args.name, value)
            if as_json:
                print(json.dumps(meta, indent=2))
            else:
                print(
                    f"Stored secret '{meta['name']}' (version={meta['version']}, updatedAt={meta['updatedAt']})"
                )
            return 0

        if sub == "list":
            items = store.list_metadata()
            if as_json:
                print(json.dumps(items, indent=2))
            elif not items:
                print("(no secrets stored)")
            else:
                print(f"{'NAME':<32} {'VERSION':<9} {'UPDATED AT'}")
                print("-" * 72)
                for item in items:
                    print(
                        f"{item['name']:<32} {item['version']:<9} {item['updatedAt']}"
                    )
            return 0

        if sub == "delete":
            removed = store.delete(args.name)
            if as_json:
                print(json.dumps({"name": args.name, "removed": removed}, indent=2))
            elif removed:
                print(f"Deleted secret '{args.name}'")
            else:
                print(f"Secret '{args.name}' not found")
            return 0 if removed else 1

        if sub == "status":
            st = store.status()
            if as_json:
                print(json.dumps(st, indent=2))
            else:
                kp = st["keyPermissions"]
                print(f"Vault path:      {st['vaultPath']}")
                print(f"Key path:        {st['keyPath']}")
                print(f"Algorithm:       {st['algorithm']} (v{st['version']})")
                print(f"Initialized:     {st['initialized']}")
                print(f"Secret count:    {st['secretCount']}")
                print(f"Install root:    {st['installRoot']}")
                print(
                    f"Key permissions: {kp['mode']} (ownerOnly={kp['ownerOnly']})"
                )
            return 0
    except (SecretVaultError, ValueError) as exc:
        if as_json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    return 2
