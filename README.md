# AuraSprout

Zero-privilege, user-space application distribution, local supervision, and shared-filesystem coordination layer for **AuraCore**.

## Architecture Boundaries

- **`auragrid-api`**: Canonical OpenAPI (`ipc-bridge.openapi.json`) and JSON Schemas (`app.manifest.schema.json`, `catalog.schema.json`, `lease-collaboration.schema.json`, `ops-telemetry.schema.json`, `service-descriptor.schema.json`).
- **`auragrid-py`**: Typed Python SDK (`GridContext`, `ManagementClient`, `AsyncManagementClient`) consumed by MAS workloads and external tools to inspect and manage live **AuraGrid** cells (telemetry, services, leases, deployments, logs) without re-implementing grid server state.
- **`auraseed`**: Strictly Python discovery & sovereign virtual environment (`mvenv`) management (`aurasprout` composes `auraseed.gui.MvenvManagerPanel`).
- **`aurasprout`**: Off-grid single-machine **`auragrid-api` runtime & packager**: `.apkg` packaging, HTTP/Git/FS catalog hosting and app-as-source distribution, user-space installation/updates/rollback (`active_version.json` + preserved `app_data/`), cleanroom standalone self-install/cleanup, local `SproutSupervisor` process & MAS runner with `ops.*` SQLite telemetry (`PRAGMA journal_mode = TRUNCATE`), Tier 2 loopback IPC shim, Tier 3 loopback Management Web UI (`aurasprout_session` + `X-CSRF-Token`), and Tkinter Desktop Hub. (Multi-node cell execution, volunteering, and cluster health belong to **AuraGrid** itself.)

## Quick Start

Both `aurasprout` (installed console script / standalone launcher), the zero-config root bootstrappers (`./aurasprout.ps1` on Windows, `./aurasprout.sh` on Linux/macOS), and `python -m aurasprout` expose the full CLI (supporting global `--cell-root` and `--user-root` flags):

```powershell
# Zero-configuration cleanroom install from source checkout (no PYTHONPATH needed)
.\aurasprout.ps1 self-install --add-to-path --shortcut --json
# (POSIX: ./aurasprout.sh self-install --add-to-path --shortcut --json)

# Install AuraSprout standalone into %LOCALAPPDATA%\AuraSprout\standalone
python -m aurasprout self-install --add-to-path --shortcut --json

# Package & publish an app to a static zero-CDN catalog (supports --wheelhouse, --format zip|tar.gz)
aurasprout package .\my_app --out .\dist --publish .\catalog --channel stable --json

# Push an .apkg or source directory to a running AuraSprout HTTP server
aurasprout catalog push .\dist\my-app-1.0.0.apkg --server http://127.0.0.1:8765 --token-file ui_daemon.json --json

# Install locally from directory, .apkg, or HTTP/FS catalog (user-space only, zero admin privileges)
aurasprout install my-app --from-catalog http://127.0.0.1:8765/catalog --channel stable --shortcut --json

# Manage catalog entries & attached sources
aurasprout catalog list --installed --json
aurasprout catalog sources --json
aurasprout catalog add-source https://example.internal/catalog --default
aurasprout catalog remove-source https://example.internal/catalog
aurasprout catalog delete my-app --json

# Audit discovered venvs/MVenvs for shadow or rogue pip installs of catalog apps
aurasprout audit --json
aurasprout audit --app aurarouter --json
aurasprout audit --remove-shadow --yes --json
aurasprout audit --app aurarouter --remove-venv C:\path\to\rogue-venv --yes --json

# Rollback, self-update, uninstall, or clean up user state completely
aurasprout self-update --channel stable --json
aurasprout rollback my-app --json
aurasprout uninstall my-app --remove-mvenv --json
aurasprout self-uninstall --yes --json

# Inspect or opt in to cell volunteering (opt-in default: false) & resolve conflicts
aurasprout volunteer status --json
aurasprout volunteer enable my-service --mode CellSingleton --json
aurasprout volunteer disable my-service --json
aurasprout conflicts list --json
aurasprout conflicts resolve <conflictId> TakeOverStaleLock --json

# Start Tier 3 loopback Management Web UI (plus /catalog hosting), Tier 2 IPC bridge, or Desktop Hub
aurasprout ui --port 8765 --token-file ui_daemon.json --json
aurasprout ipc --port 8766
aurasprout desktop

# Host-backed bare Git demo catalog & Windows Sandbox clean-room demos / automated E2E tests
aurasprout demo sandbox gui
aurasprout demo sandbox init --json
aurasprout demo sandbox discover --register --json
aurasprout demo sandbox publish --json
aurasprout demo sandbox spawn --mode interactive --ui desktop --json
```

See [`docs/windows-sandbox-demo-and-testing.md`](docs/windows-sandbox-demo-and-testing.md) for the complete step-by-step human demo walkthrough and agent/CI non-interactive testing guide, and [`docs/shadow-pip-audit.md`](docs/shadow-pip-audit.md) for the Shadow / Rogue Pip-Install Audit Python API, `aurasprout audit` CLI, exit codes, and agentic skill workflow.

## HTTP Endpoints & Storage

- **Tier 3 Management UI & Hosted Catalog (`aurasprout ui`)**:
  - Public: `GET /`, `GET /api/health`, `GET /api/v1/health`, `GET /catalog/`, `GET /catalog/index.html`, `GET /catalog/catalog.json`, `GET /catalog/apps/<path>`, `GET /catalog/channels/<path>`.
  - Auth & CSRF (`POST /api/v1/auth/session`): `/api/v1/apps`, `/api/v1/apps/install`, `/api/v1/apps/install-jobs`, `/api/v1/apps/install-jobs/{jobId}`, `/api/v1/apps/{appId}`, `/api/v1/apps/{appId}/launch`, `/api/v1/apps/{appId}/services/{masId}/{start|stop|restart}`, `/api/v1/self/restart`, `/api/v1/processes`, `/api/v1/processes/{processId}/{logs|stop|restart}`, `/api/v1/processes/clear`, `/api/v1/catalog`, `/api/v1/catalog/sources`, `POST /api/v1/catalog/publish` (binary/multipart/base64/path), `/api/v1/catalog/apps/{appId}/download`, `/api/v1/runtimes`, `/api/v1/runtimes/pip-audit/{start|status|cancel|remove}`, `/api/v1/tray/settings`, `/api/v1/tray/sync` (plus deprecated `/api/v1/volunteer*` and `/api/v1/conflicts*`).
- **Desktop Hub & Operations Queue (`aurasprout desktop` / `aurasprout ui`)**: Multi-operation **Operations** tab for tracking simultaneous installs/updates, automatic update badges in **Installed Applications** across all attached catalogs, in-place standalone self-update from `.apkg` or Git catalogs with a persistent restart prompt, and automatic Tray MAS shutdown during upgrade/uninstall.
- **Tier 2 IPC Bridge (`aurasprout ipc`)**: Off-grid loopback `X-AuraGrid-IPC-Token` bridge (`/health`, `/ready`, `/cell/config*`, `/cell/members*`, `/cell/governance*`, `/cell/events*`, `/cell/lease*`, `/cell/collaboration*`, `/cell/registry*`, `/cell/storage*`, `/cell/tattle`, `/cell/chaos*`) enabling `auragrid-api`-compatible apps to run locally off-grid with `ops.*` SQLite telemetry (`events.sqlite`).
- **Process & MAS Monitoring (`SproutSupervisor` / `processes.json`)**: Persistent PID tracking across UI restarts, bounded `stdout`/`stderr` log tailing, OS process-tree stop/kill (`taskkill /T /F` on Windows, `killpg` on POSIX), and manual off-grid MAS service launching in both Desktop Hub and Web UI.
- **User Data Roots**: Resolved via `AURASPROUT_HOME` -> `%LOCALAPPDATA%\AuraSprout` (Windows), `~/Library/Application Support/aurasprout` (macOS), or `$XDG_DATA_HOME/aurasprout` / `~/.local/share/aurasprout` (Linux).
- **Environment Variables**: `AURASPROUT_HOME`, `AURASPROUT_CELL_ROOT`, `AURAGRID_CELL_ROOT`, `AURASPROUT_STANDALONE_DIR`, `AURASPROUT_UI_HOST`, `AURASPROUT_UI_PORT`, `AURASPROUT_UI_TOKEN`, `AURASPROUT_DEFAULT_CATALOG`, `AURAGRID_IPC_TOKEN`, `AURAGRID_NODE_ID`.

## Proprietary AuraGrid Boundary & Offline Isolation

AuraSprout coordinates with the proprietary **AuraGrid** runtime infrastructure. Because `auragrid` is proprietary software not distributed on public PyPI or available on standard CI runners:

- **Optional Dependency**: AuraSprout lists `auragrid` under optional extras: `pip install -e ".[grid]"`.
- **Zero Hard Lock**: In standard open-source and CI runner environments, AuraSprout functions and installs cleanly without requiring proprietary `auragrid` binaries.
- **Cleanroom Test Isolation**: The test suite includes cleanroom SDK interface stubs (`tests/stubs/auragrid`) adhering to the 10 core interfaces (`IpcOptions`, `IpcClient`, `ConflictError`, `ConflictResolutionAction`, `GovernanceClient`, `EventClient`, `LeaseClient`, `StorageClient`, `RegistryClient`, `CollaborationClient`), allowing all tests and sub-process supervisor tests to run 100% offline and self-contained.

## Testing & Local CI Verification

To guarantee CI/CD parity, all changes must pass the exact same checks locally before pushing that GitHub Actions executes in CI:

1. **All-in-One Pre-Push Verification Runner**:
   ```bash
   python scripts/run_ci_checks.py
   ```
2. **Individual Verification Steps**:
   ```bash
   # Linting
   ruff check .

   # Unit and integration tests (fully offline, using cleanroom stubs)
   pytest tests/ -v

   # Cleanroom Windows Sandbox E2E suite (add AURASPROUT_LIVE_SANDBOX_E2E=1 for real container boot)
   pytest tests/test_demo_sandbox.py tests/test_demo_sandbox_e2e.py -v

   # Package distribution build
   python -m build

   # Distribution metadata validation
   twine check dist/*
   ```

### CI/CD Architecture & GitHub Workflows
- **`.github/workflows/ci.yml`**: Runs on all pushes and pull requests to `main`. Tests matrix across Python `3.10`, `3.11`, `3.12`, and `3.13` on Ubuntu runners, validates linting via `ruff`, and verifies package build integrity via `twine`.
- **`.github/workflows/publish.yml`**: Triggers on GitHub Release publication and manual `workflow_dispatch`. Uses PyPA Trusted Publishing (OIDC) with `skip-existing: true` and a dedicated build validation step before uploading to PyPI.

