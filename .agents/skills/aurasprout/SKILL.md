---
name: aurasprout
description: >-
  Zero-privilege user-space application packaging (.apkg), catalog/source distribution,
  off-grid local auragrid-api execution, process/MAS supervision, and clean install/uninstall
  lifecycle using AuraSprout.
---

# AuraSprout: Off-Grid App Hub, Packager & Installer

**AuraSprout** is the zero-privilege `.apkg` packager, catalog/source distributor (used both standalone and by AuraGrid for app-as-source distribution), non-admin installer, and off-grid single-machine `auragrid-api` process & MAS runner for AuraCore applications (such as `aurarouter`, `auracode`, `bijou`, and `auraseed`). Production multi-node MAS execution, volunteering, and cell health belong to **AuraGrid** itself (and **auragrid-py**'s `ManagementClient` / `GridContext` provides Python SDK access to live AuraGrid cells).

---

## 1. Zero-Configuration Bootstrappers (No `PYTHONPATH` Required)

From a source checkout, invoke the root Level-0 bootstrapper for your OS:

```powershell
# Windows PowerShell
& ".\aurasprout.ps1" self-install --add-to-path --shortcut --json
```

```bash
# Linux / macOS
./aurasprout.sh self-install --add-to-path --shortcut --json
```

Once installed, invoke `aurasprout` directly or via its standalone launcher (`%LOCALAPPDATA%\AuraSprout\standalone\bin\aurasprout.ps1` on Windows, `bin/aurasprout` on POSIX).

---

## 2. Clean User & OS Reset / Uninstall

Always pass `--yes --json` for unattended agent execution:

```powershell
# Full cleanup of AuraSprout, installed apps, mvenvs, shortcuts, registry, and PATH
aurasprout self-uninstall --yes --json
# Or via root bootstrapper:
& ".\aurasprout.ps1" self-uninstall --yes --json

# Clean up a single installed app and its sovereign mvenv
aurasprout cleanup app <appId> --json
```

---

## 3. Common Agent Workflows (`--json` Recommended)

| Task | Command |
| :--- | :--- |
| **Standalone self-install** | `aurasprout self-install --add-to-path --shortcut --json` |
| **Standalone self-update** | `aurasprout self-update --channel stable --json` |
| **Standalone self-uninstall** | `aurasprout self-uninstall --yes --json` |
| **Install from local repo or `.apkg`** | `aurasprout install <path_or_apkg> --shortcut --json` |
| **Attach live workspace** | `aurasprout attach <workspace_dir> --json` |
| **Install from catalog** | `aurasprout install <appId> --from-catalog <url_or_dir> --channel stable --json` |
| **Package app into `.apkg`** | `aurasprout package <app_dir> --out ./dist --json` |
| **List installed apps** | `aurasprout catalog list --installed --json` |
| **Rollback app version** | `aurasprout rollback <appId> --json` |
| **Uninstall app + mvenv** | `aurasprout uninstall <appId> --remove-mvenv --json` |
| **Cleanup single app (`cleanup app`)** | `aurasprout cleanup app <appId> --json` |
| **Cleanup AuraSprout (`cleanup self`)** | `aurasprout cleanup self --yes --json` |
| **Audit shadow pip installs (read-only)** | `aurasprout audit --json` |
| **Audit single catalog app** | `aurasprout audit --app <appId> --json` |
| **Remove all shadow installs** | `aurasprout audit --remove-shadow --yes --json` |
| **Remove shadow installs for one app/venv** | `aurasprout audit --app <appId> --remove-venv <venvPath> --yes --json` |
| **Unified 3-stage diagnostics (`doctor`)** | `aurasprout doctor --json` |
| **List MVenvs with generational status** | `aurasprout mvenv list --json` |
| **Rollback generational MVenv** | `aurasprout mvenv rollback <name> --to <gen_id> --json` |
| **Garbage-collect stale MVenv generations** | `aurasprout mvenv gc [name] --retain-retired <N> --json` |
| **Start Management Web UI (`ui`)** | `aurasprout ui --port 8765 --json` |
| **Launch Desktop Hub (`desktop`)** | `aurasprout desktop` |
| **Launch Legacy Tkinter Hub (`tk`)** | `aurasprout tk` |
| **Start Tier 2 IPC Bridge (`ipc`)** | `aurasprout ipc --port 0` |
| **Start Tray & Catalog Sync Agent (`tray`)** | `aurasprout tray` |

### CLI Subcommand Reference

- `self-install`: Cleanroom standalone user-space installation of AuraSprout.
- `self-update`: Update an existing standalone AuraSprout installation in-place from an attached or specified `.apkg` or Git catalog (`--check` supported; also triggered when updating `aurasprout` from the Web/Desktop Hub UI, which displays a restart prompt on completion).
- `self-uninstall`: Full cleanup/uninstall of AuraSprout user & OS state (automatically stops any running Tray MAS process first to avoid file locks, then removes apps, mvenvs, shortcuts, registry, and standalone files).
- `cleanup` (`app`, `self`): Clean up an installed `app` (`aurasprout cleanup app <appId>`) or AuraSprout `self` (`aurasprout cleanup self --yes`).
- `app`: Subcommand under `cleanup` (`aurasprout cleanup app <appId> --json`).
- `audit`: Read-only scan (by default) of all discovered venvs/MVenvs' `site-packages` (`*.dist-info/METADATA`, `direct_url.json`, `*.egg-link`, editable `.pth`) for shadow/rogue pip installs of catalog apps, with optional safe remediation via `--remove-shadow` / `--remove-venv` / `--yes`.
- `doctor`: Unified 3-stage read-only diagnostics (`aurasprout doctor [--app <name>] [--offline] [--json]`, mirrored at `GET /api/v1/runtimes/doctor`). Emits Contract 4.3 `schema_version: 1` envelope with:
  1. `runtime` (`snake_case`: `backend_kind`, `backend_path`, `backend_version`, `uv_cache_dir`, `cache_same_volume`, `active_index_source`, `active_index_url`, nullable `editable_deps_hash_ok` (`null` on wheel/standalone installs), `warnings`),
  2. `profiles` (`snake_case` per-profile generational counts and `relink_drift`, `hash_enforced`, `lock_mode`), and
  3. `pip_audit` (untouched `camelCase` payload from `audit_shadow_installs().to_dict()`, including `catalogApps`, `scannedVenvs`, `totalFindings`, `shadowCount`).
  Exits `0` when shadow installs are zero, `relink_drift` is zero, and `editable_deps_hash_ok` is not `false`; exits `1` otherwise.
- `mvenv` (`list`, `graph`, `sync`, `relink`, `reconcile`, `define`, `rollback`, `gc`): Manage shared MVenvs. `mvenv list` adds generational summary fields (`active_generation_id`, `retired_count`, `tombstoned_count`, `gc_deferred_count`, `relink_drift`) when `registry.json` exists; `mvenv rollback <name> [--to <gen_id>] [--smoke-import <mod> ...] [--json]` rolls back and atomically relinks bound apps; `mvenv gc [name] [--retain-retired <N>] [--blocking] [--json]` reclaims stale generations.
- `ui`: Start Tier 3 loopback Management Web UI server (app/catalog management, **Operations** tab for simultaneous install/update jobs via `/api/v1/apps/install-jobs`, installed-app update badges across all attached catalogs, manual MAS launch, process monitor, log tailing, and OS tree-kill).
- `desktop`: Launch AuraSprout Desktop Hub (`pywebview` with browser fallback; `--tk` for legacy Tkinter).
- `tk`: Launch legacy AuraSprout Tkinter Desktop Hub.
- `ipc`: Start standalone Tier 2 loopback off-grid IPC bridge server and SQLite event store (`ops.logs.error`, `ops.lifecycle.crash`, `ops.perf.anomaly`).
- `tray`: Start the AuraSprout system tray & background catalog sync agent.

---

## 4. Shadow / Rogue Pip-Install Audit & Remediation

Catalog apps (e.g., `aurarouter`, `grdl`) can occasionally be installed via `pip` into unmanaged or wrong virtual environments, causing silent version drift and import shadowing. Always audit before mutating:

```powershell
# 1. Read-only audit (exit 0 = clean, exit 1 = shadow installs detected)
aurasprout audit --json

# 2. Scope read-only audit to one catalog app
aurasprout audit --app aurarouter --json

# 3. Unattended removal of all shadow/rogue installs (skips managed & active interpreter)
aurasprout audit --remove-shadow --yes --json

# 4. Unattended removal scoped to one app and/or specific venv
aurasprout audit --app aurarouter --remove-venv C:\path\to\rogue-venv --yes --json
```

### Agent Safety Rules for `aurasprout audit`
- **Never** uninstall from AuraSprout's active running interpreter (`sys.prefix`); the engine blocks it automatically (`status: "blocked"`).
- **Never** remove `managed` instances during bulk cleanup; `--remove-shadow` strictly targets `shadow` findings only.
- **Always** run read-only `aurasprout audit --json` first and inspect `findings[].classification` (`"managed"` vs. `"shadow"`), `findings[].isActiveInterpreter`, and `findings[].targetPath` before passing `--remove-shadow --yes`.
- Treat exit code `1` in read-only mode as "shadow installs detected", and exit code `1` in removal mode as "one or more removals failed, were blocked, or were cancelled".

---

## 5. Storage Locations by OS

- **Override**: `$AURASPROUT_HOME`
- **Windows**: `%LOCALAPPDATA%\AuraSprout` (+ `HKCU\Software\AuraCore\AuraSprout`, `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\AuraSprout`, Start Menu `AuraSprout\`)
- **macOS**: `~/Library/Application Support/aurasprout`
- **Linux**: `$XDG_DATA_HOME/aurasprout` or `~/.local/share/aurasprout`

