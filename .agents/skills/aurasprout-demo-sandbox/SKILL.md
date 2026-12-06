---
name: aurasprout-demo-sandbox
description: >-
  Executable workflow for host-managed Git demo catalogs and multi-instance Windows Sandbox
  demos/E2E testing (`aurasprout.demo.sandbox`). Always delegates catalog creation, `.apkg`
  publishing, `.wsb` generation, and sandbox spawning to `aurasprout demo sandbox` and the
  `aurasprout-catalog` workflow.
---

# AuraSprout Demo Catalog & Windows Sandbox Orchestration

Never hand-author `.wsb` XML, PowerShell `bootstrap.ps1` scripts, bare Git catalog remotes, or manual `.apkg` staging copies. Execute `aurasprout demo sandbox ...` (or call `aurasprout.demo.sandbox` Python classes `DemoCatalogHost` and `SandboxSpawner`) directly.

Builds on **`aurasprout-catalog`** (`SproutCatalogManager`, `CatalogSourcesRegistry`, Git pull/push, `.apkg` packaging, and the reusable `aurasprout.ui.desktop.CatalogManagerPanel` GUI component).

> For complete human GUI/CLI step-by-step walkthroughs, architecture diagrams, `result.json` schemas, and troubleshooting, see [`docs/windows-sandbox-demo-and-testing.md`](../../docs/windows-sandbox-demo-and-testing.md).

## 1. Initialize Host Demo Git Remote & Working Catalog

Creates a host bare Git remote (`demo-catalog.git`), a connected working catalog checkout (relative `bundleUrl`), and registers them in `demo_sources.json`:

```powershell
aurasprout demo sandbox init --json
# Optional custom workspace root or re-init:
aurasprout demo sandbox init --demo-root C:\path\to\demo_root --branch main --json
aurasprout demo sandbox status --json
```

## 2. Register Apps, Build `.apkg`, Move & Push to Demo Git Catalog

```powershell
# Auto-discover workspace projects containing app.manifest.json and register them
aurasprout demo sandbox discover --register --json

# Or register/unregister explicitly
aurasprout demo sandbox register C:\projects\bijou --json
aurasprout demo sandbox apps --json

# Build non-editable .apkg archives into dist/, move them into the catalog, and push to bare Git remote
aurasprout demo sandbox build --json
aurasprout demo sandbox publish --json

# Or pull/push the demo catalog manually (uses aurasprout-catalog Git helpers)
aurasprout demo sandbox pull --json
aurasprout demo sandbox push --message "chore: update demo catalog" --json
```

## 3. Spawn Interactive or Non-Interactive Windows Sandbox Instances

Each spawn generates an isolated per-instance folder, read-only mounts for `demo-catalog.git` and bootstrap runtime sources, and a writable output directory (`bootstrap.log` + `result.json`):

```powershell
# Launch interactive clean-room Windows Sandbox opening AuraSprout Desktop Hub
aurasprout demo sandbox spawn --mode interactive --ui desktop --json

# Interactive Web UI demo with an app pre-installed non-editably from the Git remote
aurasprout demo sandbox spawn --mode interactive --ui web --preinstall bijou --json

# Automated non-interactive E2E lifecycle test (writes instances/<id>/output/result.json)
aurasprout demo sandbox spawn --mode noninteractive --ui none --json

# Prepare .wsb and bootstrap.ps1 without launching WindowsSandbox.exe
aurasprout demo sandbox spawn --mode interactive --dry-run --json

# Inspect spawned instances and non-interactive test outcomes
aurasprout demo sandbox instances --json
```

## 4. Launch Host GUI Console (Composes `CatalogManagerPanel`)

```powershell
aurasprout demo sandbox gui
```

## 5. Run Automated Cleanroom & Sandbox E2E Tests

```powershell
# Runs cleanroom deploy + auraseed/aurasprout verify + self-update + mock app upgrade + bootstrap.ps1 execution
python -m pytest tests/test_demo_sandbox.py tests/test_demo_sandbox_e2e.py -v

# Opt-in live WindowsSandbox.exe container smoke test
$env:AURASPROUT_LIVE_SANDBOX_E2E = "1"
python -m pytest tests/test_demo_sandbox_e2e.py -k live_windows_sandbox -v
```
