# AuraSprout Windows Sandbox Demo & Automated Testing Guide

Use **`aurasprout.demo.sandbox`** to turn your host machine into a bare-Git "remote" software catalog and launch any number of clean, isolated **Windows Sandbox** instances (`WindowsSandbox.exe`) without building or maintaining heavy virtual machines.

Every Sandbox boots from a clean Windows image, receives **read-only** host mounts for the Git demo catalog and bootstrapper sources, installs `auraseed` + `aurasprout` **non-editably** as an ordinary end user, and installs `.apkg` distributions directly from the catalog.

This guide is split into two execution tracks backed by the same underlying code:
- **[Part 1 — Human Step-by-Step Guide (GUI & Manual CLI)](#part-1--human-step-by-step-guide)**: Launch interactive clean-room demos cleanly.
- **[Part 2 — Agent & Automated Testing Guide (Existing Scripts & APIs)](#part-2--agent--automated-testing-guide)**: Drive reproducible non-interactive lifecycle tests using `aurasprout demo sandbox ... --json`, Python APIs (`DemoCatalogHost`, `SandboxSpawner`), and `pytest`.

---

## Architecture & Directory Layout

On the **host** (`<demo_root>`, default `%LOCALAPPDATA%\AuraSprout\demo_sandbox`):

```text
<demo_root>/
├── remote/demo-catalog.git/     # Host bare Git remote (mounted READ-ONLY inside Sandbox)
├── catalog/                     # Host working catalog checkout (catalog.json, channels/, apps/, index.html)
├── dist/                        # Staging folder for built <appId>-<version>.apkg archives
├── bootstrap_cache/             # Optional cached python-*.exe & Git-*.exe installers (speeds up Sandbox boot)
├── registered_apps.json         # Workspace apps registered for demo packaging/publishing
├── demo_sources.json            # Catalog source registry pointing to the working demo catalog
└── instances/
    └── <instanceId>/
        ├── <instanceId>.wsb     # Generated Windows Sandbox XML configuration
        ├── bootstrap.ps1        # Generated in-Sandbox provisioning & test/UI runner
        ├── <instanceId>.record.json
        └── output/              # Mounted WRITABLE inside Sandbox (C:\AuraDemo\output)
            ├── bootstrap.log    # Full PowerShell Start-Transcript log from inside Sandbox
            └── result.json      # Structured JSON summary / pass-fail result
```

Inside each **Windows Sandbox** container, folders map cleanly as:

| Host Folder | Sandbox Folder | Access | Purpose |
| :--- | :--- | :--- | :--- |
| `remote\demo-catalog.git` | `C:\AuraDemo\remote\demo-catalog.git` | Read-Only | Bare Git catalog remote (`aurasprout catalog list --remote ...`) |
| `bootstrap\` (staged `src\aurasprout` + `src\auraseed`) | `C:\AuraDemo\bootstrap` | Read-Only | Cleanroom installer sources copied to writable `$env:TEMP` inside Sandbox |
| `bootstrap_cache\` | `C:\AuraDemo\cache` | Read-Only | Pre-cached Python/Git installers so Sandboxes skip downloading them |
| `instances\<id>\` | `C:\AuraDemo\instance` | Read-Only | Hosts `bootstrap.ps1` executed automatically via `<LogonCommand>` |
| `instances\<id>\output\` | `C:\AuraDemo\output` | **Read-Write** | Receives `bootstrap.log`, `result.json`, and optional `ui_session.json` |
| *(Optional)* `<wheelhouse>` | `C:\AuraDemo\wheelhouse` | Read-Only | Offline Python wheels (`PIP_FIND_LINKS` / `--wheelhouse`) |

---

## Prerequisites

1. **Windows 10/11 Pro, Enterprise, or Education** with the **Windows Sandbox** optional feature enabled (`WindowsSandbox.exe` available on the host). Virtualization must be enabled in BIOS/UEFI.
2. **Git** (`git`) installed on the host.
3. **AuraSprout** installed on the host (either via `aurasprout self-install --editable ...` or inside your Python environment). Verify with:
   ```powershell
   aurasprout demo sandbox --help
   ```
4. *(Recommended)* Run one dry-run or pre-populate `bootstrap_cache\` with `python-3.12.8-amd64.exe` and `Git-2.47.1-64-bit.exe` if running offline or spawning many instances back-to-back. Otherwise `bootstrap.ps1` downloads them automatically inside the Sandbox when networking is enabled.

---

## Part 1 — Human Step-by-Step Guide

You can operate everything through the **Host Demo Console GUI** or via **Manual CLI commands**. Both execute the exact same `DemoCatalogHost` and `SandboxSpawner` classes.

### Option A: Using the Host GUI Console (`aurasprout demo sandbox gui`)

Launch the host GUI:

```powershell
aurasprout demo sandbox gui
```

The window composes three tabs plus a top toolbar (`Init Demo Git Catalog`, `Pull`, `Commit & Push`, `Open Demo Root`):

1. **Initialize the Host Demo Catalog**
   - Click **`Init Demo Git Catalog`** in the top bar (creates `remote/demo-catalog.git`, clones the working checkout into `catalog/`, builds an empty catalog, pushes the initial commit on `main`, and binds `demo_sources.json`).
2. **Register, Build & Publish Apps (`1. Demo Apps & Distributions` tab)**
   - Click **`Discover Workspace Apps`** to auto-scan parent workspace directories for repos containing `app.manifest.json`, or click **`Register App Dir...`** to pick a specific project folder.
   - Select one or more apps and use either:
     - **`Build .apkg`**: Packages the app into `dist/<appId>-<version>.apkg` (non-editable release artifact) without publishing yet.
     - **`Build + Move to Catalog & Push`**: Builds the selected app's `.apkg`, moves it into `catalog/apps/<appId>/`, regenerates `catalog.json` / `channels/` / `index.html`, commits, and pushes to `remote/demo-catalog.git`.
     - **`Build & Publish All -> Push`**: Packages, moves, and pushes **all** registered apps in one click.
3. **Inspect or Manage the Demo Catalog (`2. Demo Catalog Manager` tab)**
   - Reuses AuraSprout's built-in `CatalogManagerPanel` pointed at your demo Git catalog: browse apps/versions/channels, inspect SHA-256 metadata, push/publish additional packages, or remove test versions before demoing.
4. **Spawn Sandbox Instances (`3. Windows Sandbox Spawner` tab)**
   - Configure the launch options:
     - **Mode**: `interactive` (leaves Sandbox running with UI open for live demos) or `noninteractive` (executes automated verification and records `result.json`).
     - **UI**: `desktop` (opens AuraSprout Tkinter Desktop Hub), `web` (starts Tier 3 Management Web UI and opens browser), or `none`.
     - **Memory (MB)**: Default `4096` (increase e.g. to `6144`–`8192` for heavy PySide6/WebView apps).
     - **Networking**: Checked by default so Windows Sandbox can fetch Python/Git or pip dependencies unless you supply a cached `bootstrap_cache` + offline `--wheelhouse`.
     - **Prepare .wsb Only (Dry Run)**: Generates `.wsb` and `bootstrap.ps1` without calling `WindowsSandbox.exe`.
     - **Preinstall App IDs (optional, comma-sep)**: e.g. `bijou,benchwarmer` — automatically installs those apps non-editably from the Git catalog during Sandbox boot.
   - Click **`Spawn Sandbox`** (repeat as many times as needed for parallel instances).
   - Select any row under **Spawned Sandbox Instances** and click **`Open Selected Output`** to inspect `bootstrap.log` or `result.json`.

### Option B: Step-by-Step CLI Workflow (Manual)

```powershell
# 1. Initialize the host bare Git remote & working catalog
aurasprout demo sandbox init --name "AuraCore Sandbox Demo Catalog"

# 2. Discover & register local apps (or register specific repos)
aurasprout demo sandbox discover --register
aurasprout demo sandbox register C:\projects\bijou
aurasprout demo sandbox apps

# 3. Build non-editable .apkg archives, move them into the catalog, and push to the Git remote
aurasprout demo sandbox publish --channel stable

# 4. Spawn an interactive clean-room Windows Sandbox opening AuraSprout Desktop Hub
aurasprout demo sandbox spawn --mode interactive --ui desktop

#    Or open the Web UI with specific apps pre-installed non-editably from the demo catalog:
aurasprout demo sandbox spawn --mode interactive --ui web --preinstall bijou --memory-mb 6144

# 5. Inspect prepared/launched instances and output folders
aurasprout demo sandbox instances
```

### Live Demo Script (What to Show Inside the Sandbox)

1. Wait ~30–90 seconds after Windows Sandbox opens for `bootstrap.ps1` to finish provisioning Python, Git, `auraseed`, `aurasprout` (`self-install`, non-editable), and attaching `C:\AuraDemo\remote\demo-catalog.git`. (Monitor progress live in `%LOCALAPPDATA%\AuraSprout\demo_sandbox\instances\<id>\output\bootstrap.log` on the host.)
2. When **AuraSprout Desktop Hub** (or **Web UI**) opens automatically inside the Sandbox:
   - Point out that `auraseed` and `aurasprout` are running cleanly in `%LOCALAPPDATA%\AuraSprout\standalone` with zero admin privileges and **no host source repos mounted**.
   - Browse the **Catalog** tab -> install an app (e.g. `benchwarmer` or `bijou`) non-editably into its sovereign MVenv.
   - Launch the installed app from **Installed Apps -> Launch Default** (or Windows Start Menu -> `AuraSprout`).
3. **Demonstrate live catalog updates from the host**:
   - Bump an app version on the host and run `aurasprout demo sandbox publish <app_id>` (or click **Build + Move to Catalog & Push** in the host GUI).
   - Inside the Sandbox, click **Refresh Catalog** -> upgrade the app -> verify `app_data/` preserves state and rollback works cleanly.
4. Close Windows Sandbox to wipe the container completely, leaving your host clean.

---

## Part 2 — Agent & Automated Testing Guide

> **Execution Rule for Coding Agents**: **Never** hand-author `.wsb` XML, `bootstrap.ps1` scripts, `catalog.json`, or raw `git` catalog commits. Always invoke `aurasprout demo sandbox ... --json` CLI commands or import `DemoCatalogHost` and `SandboxSpawner` from `aurasprout.demo.sandbox`.

### 1. Reproducible CLI Automation (`--mode noninteractive --json`)

Use `--json` on every subcommand for deterministic machine-readable outputs:

```powershell
# Isolated demo root keeps automated test runs separate from interactive human demos
$DemoRoot = "C:\temp\sprout_auto_demo"

# 1. Initialize host Git remote + working catalog
aurasprout demo sandbox --demo-root $DemoRoot init --force --json

# 2. Register target repos, package .apkg archives, move into catalog, push to bare Git remote
aurasprout demo sandbox --demo-root $DemoRoot register C:\projects\auracore\benchwarmer --json
aurasprout demo sandbox --demo-root $DemoRoot publish --channel stable --json

# 3. Spawn a non-interactive container executing default install+cleanup lifecycle verification
$spawn = aurasprout demo sandbox --demo-root $DemoRoot spawn `
  --mode noninteractive `
  --ui none `
  --memory-mb 4096 `
  --json | ConvertFrom-Json

# 4. Poll the host-writable result file until bootstrap.ps1 completes
$resultFile = $spawn.result_file
while (-not (Test-Path $resultFile)) { Start-Sleep -Seconds 2 }
$result = Get-Content $resultFile -Raw | ConvertFrom-Json
if (-not $result.success) { throw "Sandbox test failed: $($result.error)" }
$result | ConvertTo-Json -Depth 6
```

#### Custom Automated Verification Commands (`--command`)

Pass `--command "<powershell script>"` in `noninteractive` mode to execute any custom assertion inside the freshly provisioned Sandbox (where `$SproutCmd`, `$StandalonePy`, `$RemoteGitRepo`, `$ResultFile`, and `$OutputDir` are already initialized in scope):

```powershell
aurasprout demo sandbox --demo-root $DemoRoot spawn `
  --mode noninteractive `
  --ui none `
  --preinstall benchwarmer `
  --command "& `$StandalonePy -m pytest C:\AuraDemo\extra_tests\smoke.py -v" `
  --json
```

#### Understanding `result.json`

`bootstrap.ps1` writes UTF-8 JSON to `instances\<id>\output\result.json` (read from Python with `encoding="utf-8-sig"` because Windows PowerShell `Set-Content -Encoding UTF8` emits a BOM):

```json
{
  "instanceId": "sbx-20261205-072200-ab12cd",
  "mode": "noninteractive",
  "startedAt": "2026-12-05T12:22:01.0000000Z",
  "finishedAt": "2026-12-05T12:23:14.0000000Z",
  "auraseedReady": true,
  "aurasproutReady": true,
  "catalogAppCount": 1,
  "verifiedAppId": "benchwarmer",
  "installedApps": ["benchwarmer"],
  "standaloneDir": "C:\\Users\\WDAGUtilityAccount\\AppData\\Local\\AuraSprout\\standalone",
  "standalonePython": "C:\\Users\\WDAGUtilityAccount\\AppData\\Local\\AuraSprout\\standalone\\Scripts\\python.exe",
  "launcher": "C:\\Users\\WDAGUtilityAccount\\AppData\\Local\\AuraSprout\\standalone\\bin\\aurasprout.bat",
  "success": true,
  "error": null
}
```

### 2. Python API Automation (`DemoCatalogHost` & `SandboxSpawner`)

For parameterized test harnesses or custom CI drivers:

```python
import json
import time
from pathlib import Path

from aurasprout.contracts.paths import SproutPaths
from aurasprout.demo.sandbox import DemoCatalogHost, SandboxLaunchSpec, SandboxSpawner

demo_root = Path("C:/temp/custom_sandbox_e2e")
host = DemoCatalogHost(
    demo_root=demo_root,
    paths=SproutPaths(cell_root=demo_root / "cell", user_root=demo_root / "user"),
)
host.init_catalog(catalog_name="Automated Test Catalog", branch="main", force_reinit=True)
host.register_app(Path("C:/projects/auracore/benchwarmer"))
host.build_and_publish_all(channel="stable", move_staged=True, push=True)

spawner = SandboxSpawner(host)
rec = spawner.spawn(
    SandboxLaunchSpec(
        instance_id="auto-test-01",
        mode="noninteractive",
        ui_mode="none",
        networking=True,
        memory_mb=4096,
        preinstall_apps=["benchwarmer"],
        noninteractive_command='& $SproutCmd install benchwarmer --from-catalog $RemoteGitRepo --json | Out-Null',
    ),
    dry_run=False,  # Set True in CI to inspect .wsb & bootstrap.ps1 without launching WindowsSandbox.exe
)

result_path = Path(rec.result_file)
deadline = time.time() + 300.0
while time.time() < deadline and not result_path.is_file():
    time.sleep(2.0)

summary = json.loads(result_path.read_text(encoding="utf-8-sig"))
assert summary["success"] is True, summary["error"]
```

### 3. Existing Test Suites & CI Execution

Use the built-in test suites in `c:\projects\auracore\aurasprout\tests\`:

```powershell
# 1. Host demo catalog, multi-instance .wsb generation, CLI, and GUI composition tests
python -m pytest -p no:napari tests/test_demo_sandbox.py -v

# 2. Cleanroom E2E suite (deploys aurasprout cleanly, verifies auraseed+aurasprout,
#    tests catalog self-update v0.2.0 -> v0.2.1, mock app upgrade, and executes bootstrap.ps1 locally)
python -m pytest -p no:napari tests/test_demo_sandbox_e2e.py -v

# 3. Opt-in real WindowsSandbox.exe container boot E2E test (Windows hosts with Windows Sandbox enabled)
$env:AURASPROUT_LIVE_SANDBOX_E2E = "1"
python -m pytest -p no:napari tests/test_demo_sandbox_e2e.py -k live_windows_sandbox -v
```

*(Note: `-p no:napari` avoids globally installed `napari` pytest plugin conflicts on some developer machines and is safe to omit in clean virtualenvs.)*

---

## Offline / Air-Gapped Operation & Performance Tips

- **Pre-cached runtime installers**: Place `python-3.12.8-amd64.exe` and `Git-2.47.1-64-bit.exe` in `<demo_root>/bootstrap_cache/`. `bootstrap.ps1` automatically detects `python-*.exe` and `Git-*.exe` under `C:\AuraDemo\cache` and skips downloading them.
- **Offline wheelhouse + `--no-network`**: Pass `--wheelhouse <dir>` to `aurasprout demo sandbox build` / `publish` when packaging apps, and set `SandboxLaunchSpec(wheelhouse_dir=Path("<dir>"), networking=False)` in Python (or `--no-network` on `aurasprout demo sandbox spawn`) so `pip` resolves from `C:\AuraDemo\wheelhouse` inside an air-gapped Sandbox.
- **Keep host `.git` history clean**: Remember that mapped `C:\AuraDemo\remote\demo-catalog.git` is read-only inside the container, so Sandboxes cannot accidentally push back to or mutate your host workspace or catalog.

---

## Troubleshooting

| Symptom | Cause & Check | Resolution |
| :--- | :--- | :--- |
| **`WindowsSandbox.exe` not found on spawn** | Windows Sandbox optional feature is disabled or host OS edition is Home. | Enable **Windows Sandbox** in Windows Features (`optionalfeatures`), reboot, or pass `--dry-run` to inspect generated files without launching. |
| **JSON parse error reading `result.json` from Python** | PowerShell 5.1 inside Windows Sandbox writes UTF-8 with BOM (`\ufeff`). | Always decode `result.json` using `encoding="utf-8-sig"` in Python. |
| **Git `dubious ownership` inside Sandbox** | `C:\AuraDemo\remote\demo-catalog.git` is owned by the host SID, not `WDAGUtilityAccount`. | `bootstrap.ps1` already runs `git config --global --add safe.directory '*'`. If running manual Git commands, ensure `-SkipToolInstall` wasn't passed on a bare session. |
| **Custom `--command` didn't fail the run** | PowerShell native commands set `$LASTEXITCODE` without throwing. | `bootstrap.ps1` checks `$LASTEXITCODE`; for PowerShell cmdlets add `-ErrorAction Stop` or `throw` on assertion failure. |
| **Sandbox boot timed out or install failed** | Network/firewall or missing dependency in offline `--wheelhouse`. | Inspect `<demo_root>\instances\<id>\output\bootstrap.log` (full PowerShell transcript) and `result.json` (`"error"` field). |
