# Shadow / Rogue Pip-Install Audit & Remediation

AuraSprout provides a headless, GUI-independent capability to detect and safely remove catalog applications (such as `aurarouter` or `grdl`) that were accidentally installed via `pip` (editable, wheel, or sdist) inside unmanaged or wrong virtual environments.

Discovery scans each environment's `site-packages` directly (`*.dist-info/METADATA`, `direct_url.json`, `*.egg-link`, and editable `.pth` files) without shelling out to `pip list`, so audits remain fast and work even when `pip` is absent.

---

## Classification Semantics

| Classification | Meaning | Bulk Removal (`--remove-shadow` / `scope="app"|"all"`) |
| :--- | :--- | :--- |
| `managed` | Installed inside the expected MVenv registered for that app in `InstalledAppsRegistry`. | Excluded by default (`status="skipped"`). Requires explicit single-item `allow_managed=True`. |
| `shadow` | Installed in a venv outside the app's expected MVenv, or belonging to a catalog app not currently registered as installed. | Eligible for removal unless `isActiveInterpreter` is `True`. |

**Hard Safety Guard (`sys.prefix`):** AuraSprout never allows uninstalling from its own active running interpreter (`sys.prefix` / `sys.executable` prefix). Any attempt returns `status="blocked"`, even when targeting a single instance with `allow_managed=True`.

---

## Public Python API

Exported directly from `aurasprout` and `aurasprout.installer.pip_audit`:

- `audit_shadow_installs(...) -> PipAuditReport`
- `remove_shadow_install(findings, *, app_name, venv_path, allow_managed=False) -> RemovalItemResult`
- `remove_shadow_installs(findings, *, scope="all", app_name=None, venv_path=None, allow_managed=False, progress_callback=None, cancel_token=None) -> RemovalBatchResult`
- Typed models: `PipAuditReport`, `PipInstallFinding`, `RemovalBatchResult`, `RemovalItemResult`, `CancelToken`, `ProgressCallback`

```python
from aurasprout import (
    CancelToken,
    audit_shadow_installs,
    remove_shadow_install,
    remove_shadow_installs,
)

# 1. Read-only audit (optional app_name filter, progress callback, CancelToken)
report = audit_shadow_installs(app_name="aurarouter")
payload = report.to_dict()

# 2. Remove all shadow installs across all apps (managed & active interpreter protected)
if report.shadow_findings:
    batch = remove_shadow_installs(report.findings, scope="all")
    print(batch.to_dict()["summary"])

# 3. Remove a single targeted instance
item = remove_shadow_install(
    report.findings,
    app_name="aurarouter",
    venv_path="/path/to/rogue-venv",
)
print(item.to_dict())
```

### Return Schema (`.to_dict()`)

`PipAuditReport.to_dict()` returns:

```json
{
  "findings": [
    {
      "appName": "aurarouter",
      "packageName": "aurarouter",
      "installedVersion": "0.9.1",
      "venvPath": "/path/to/rogue-venv",
      "sitePackagesPath": "/path/to/rogue-venv/Lib/site-packages",
      "installType": "editable",
      "targetPath": "/path/to/src/aurarouter",
      "classification": "shadow",
      "pythonPath": "/path/to/rogue-venv/Scripts/python.exe",
      "isActiveInterpreter": false,
      "reason": "Installed outside the app's expected managed MVenv.",
      "source": "dist-info"
    }
  ],
  "catalogApps": ["aurarouter", "grdl"],
  "scannedVenvs": ["/path/to/rogue-venv"],
  "errors": [],
  "cancelled": false,
  "summary": {
    "totalFindings": 1,
    "shadowCount": 1,
    "managedCount": 0,
    "scannedVenvCount": 1,
    "catalogAppCount": 2,
    "errorCount": 0
  }
}
```

`RemovalBatchResult.to_dict()` returns `scope`, `cancelled`, `results`, `succeeded`, `failed`, `blocked`, `skipped`, and `summary` (`total`, `removedCount`, `failedCount`, `blockedCount`, `skippedCount`).

---

## CLI Usage (`aurasprout audit`)

`aurasprout audit` delegates directly to the public Python API (single source of truth).

| Flag | Description |
| :--- | :--- |
| *(none)* | Read-only audit across all discovered venvs/MVenvs with human-readable table output. |
| `--app <name>` | Restrict audit or removal to a single catalog app (PEP 503 matched). |
| `--json` | Emit machine-readable JSON (`PipAuditReport` in audit mode, `{"audit": ..., "removal": ...}` in removal mode). |
| `--remove-shadow` | Remove detected `shadow` installs (never touches `managed` or active interpreter). |
| `--remove-venv <path>` | Restrict removal to `shadow` installs inside the specified venv path. |
| `--yes` | Skip interactive confirmation prompt for automated/agent workflows. |

### Exit Codes

| Mode | Exit `0` | Exit `1` |
| :--- | :--- | :--- |
| Read-only audit | Clean (zero `shadow` installs detected). | One or more `shadow` installs detected. |
| Removal (`--remove-shadow` / `--remove-venv`) | All targeted removals succeeded (or no matching shadow installs found). | Any removal failed, was blocked (e.g. active interpreter), or was cancelled. |

### Examples

```powershell
# Read-only audit
aurasprout audit
aurasprout audit --json
aurasprout audit --app aurarouter --json

# Unattended cleanup of all shadow installs
aurasprout audit --remove-shadow --yes --json

# Unattended cleanup of one app in one specific venv
aurasprout audit --app aurarouter --remove-venv C:\path\to\rogue-venv --yes --json
```

---

## Agentic Skill Entry

The bundled `aurasprout` skill (`skills/aurasprout/SKILL.md` and `.agents/skills/aurasprout/SKILL.md`) documents the shadow-install audit workflow, exact `--json` invocations, and agent safety rules so agents always inspect `classification` and `isActiveInterpreter` via read-only `aurasprout audit --json` before invoking `--remove-shadow --yes`.
