"""User-space CLI entrypoint shim registration for AuraSprout apps."""

from __future__ import annotations

import os
import platform
import re
import shlex
import stat
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from aurasprout.catalog.models import CliEntryPoint
from aurasprout.contracts.paths import SproutPaths

_VALID_SHIM_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


def resolve_user_bin_dir(paths: SproutPaths) -> Path:
    """Return the user-space bin directory managed on PATH.

    Prefers ``<user_root>/standalone/bin`` when present (so installed app shims
    automatically share the same PATH entry as ``aurasprout`` and ``auraseed``),
    otherwise falls back to ``<user_root>/bin``.
    """
    standalone_bin = paths.user_root / "standalone" / "bin"
    if standalone_bin.is_dir():
        return standalone_bin
    return paths.user_root / "bin"


def _build_python_invocation_args(
    entry_command: str,
    app_root: Path,
) -> List[str]:
    """Translate a Python ``entryCommand`` into argv tokens following the python executable."""
    cmd = entry_command.strip()
    if cmd.lower().startswith("python "):
        cmd = cmd[7:].strip()
    elif cmd.lower().startswith("python3 "):
        cmd = cmd[8:].strip()

    if cmd.startswith("-m "):
        return shlex.split(cmd, posix=(os.name != "nt"))

    if ":" in cmd and not cmd.startswith("-") and "/" not in cmd and "\\" not in cmd:
        mod_part, func_part = cmd.split(":", 1)
        mod_part = mod_part.strip()
        func_part = func_part.strip()
        if mod_part and func_part:
            bootstrap = (
                f"import sys; from {mod_part} import {func_part} as _ep; "
                "sys.exit(_ep() or 0)"
            )
            return ["-c", bootstrap]

    parts = shlex.split(cmd, posix=(os.name != "nt"))
    if parts:
        script_path = Path(parts[0])
        if not script_path.is_absolute():
            script_path = (app_root / script_path).resolve()
        return [str(script_path), *parts[1:]]
    return []


def register_cli_entrypoints(
    cli_entry_points: Sequence[CliEntryPoint],
    *,
    app_root: Path,
    python_exe: Optional[Path],
    paths: SproutPaths,
    env_overrides: Optional[Dict[str, str]] = None,
    bin_dir: Optional[Path] = None,
) -> List[str]:
    """Generate user-space CLI shims on PATH for declared ``cliEntryPoints``."""
    if not cli_entry_points:
        return []

    target_bin = Path(bin_dir) if bin_dir is not None else resolve_user_bin_dir(paths)
    target_bin.mkdir(parents=True, exist_ok=True)
    is_win = platform.system().lower() == "windows"
    created: List[str] = []

    for ep in cli_entry_points:
        if not _VALID_SHIM_NAME_RE.match(ep.name):
            raise ValueError(f"Invalid CLI entrypoint name: {ep.name!r}")

        env_lines_bat = [
            f'set "{k}={v}"' for k, v in (env_overrides or {}).items()
        ]
        env_lines_ps1 = [
            f'$env:{k} = "{v}"' for k, v in (env_overrides or {}).items()
        ]
        env_lines_sh = [
            f"export {k}={shlex.quote(v)}" for k, v in (env_overrides or {}).items()
        ]

        if ep.context == "Python":
            if python_exe is None:
                raise ValueError(
                    f"CLI entrypoint {ep.name!r} requires a Python executable."
                )
            py_args = _build_python_invocation_args(ep.entry_command, app_root)
            if is_win:
                bat_args = " ".join(f'"{a}"' if " " in a or ";" in a else a for a in py_args)
                bat_path = target_bin / f"{ep.name}.bat"
                bat_lines = [
                    "@echo off",
                    "setlocal",
                    *env_lines_bat,
                    f'"{python_exe}" {bat_args} %*',
                ]
                bat_path.write_text("\r\n".join(bat_lines) + "\r\n", encoding="utf-8")
                created.append(str(bat_path))

                ps1_args = " ".join(
                    "'" + a.replace("'", "''") + "'" for a in py_args
                )
                ps1_path = target_bin / f"{ep.name}.ps1"
                ps1_lines = [
                    *env_lines_ps1,
                    f'& "{python_exe}" {ps1_args} @args',
                ]
                ps1_path.write_text("\n".join(ps1_lines) + "\n", encoding="utf-8")
                created.append(str(ps1_path))
            else:
                sh_args = " ".join(shlex.quote(a) for a in py_args)
                sh_path = target_bin / ep.name
                sh_lines = [
                    "#!/usr/bin/env bash",
                    *env_lines_sh,
                    f'exec {shlex.quote(str(python_exe))} {sh_args} "$@"',
                ]
                sh_path.write_text("\n".join(sh_lines) + "\n", encoding="utf-8")
                sh_path.chmod(sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                created.append(str(sh_path))
        else:
            raw_cmd = ep.entry_command.strip()
            if is_win:
                bat_path = target_bin / f"{ep.name}.bat"
                bat_lines = ["@echo off", "setlocal", *env_lines_bat, f"{raw_cmd} %*"]
                bat_path.write_text("\r\n".join(bat_lines) + "\r\n", encoding="utf-8")
                created.append(str(bat_path))
            else:
                sh_path = target_bin / ep.name
                sh_lines = ["#!/usr/bin/env bash", *env_lines_sh, f'exec {raw_cmd} "$@"']
                sh_path.write_text("\n".join(sh_lines) + "\n", encoding="utf-8")
                sh_path.chmod(sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                created.append(str(sh_path))

    return created


def remove_cli_entrypoints(shim_paths: Sequence[str]) -> None:
    """Best-effort removal of previously registered CLI shim files."""
    for raw in shim_paths:
        try:
            p = Path(raw)
            if p.exists() or p.is_symlink():
                p.unlink(missing_ok=True)
        except OSError:
            pass
