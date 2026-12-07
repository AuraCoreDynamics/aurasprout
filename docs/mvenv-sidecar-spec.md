# AuraSprout Python MVenv Sidecar Specification (`mvenvs/<name>.yaml`)

AuraGrid's core contracts (`auragrid-api/schemas/catalog.schema.json` and `app.manifest.schema.json`) are language-agnostic. To let multiple Python AuraCore applications share a single known-working managed virtual environment (MVenv) instead of creating redundant per-app venvs, AuraSprout defines a Python-specific sidecar convention layered on top of `custom`:

## 1. Catalog Layout (HTTP, Git, and Local/Shared FS)

```text
<catalog_root>/
├── catalog.json
├── index.html
├── channels/
│   └── <channel>/<appId>.manifest.json
└── mvenvs/
    └── <mvenvName>.yaml          # Python-specific MVenv profile sidecar
```

Because `mvenvs/<mvenvName>.yaml` is a relative path alongside `catalog.json`, it resolves identically across:
- **HTTP/HTTPS:** `<baseUrl>/mvenvs/<mvenvName>.yaml`
- **Git:** `<git_checkout>/mvenvs/<mvenvName>.yaml`
- **Filesystem:** `<catalog_dir>/mvenvs/<mvenvName>.yaml`

## 2. `catalog.json` Registration (`custom.mvenvs`)

Catalogs declare available shared MVenv profiles under `CatalogManifest.custom.mvenvs`:

```json
{
  "catalogName": "AuraCore Application Catalog",
  "version": "1.0.0",
  "custom": {
    "mvenvs": {
      "auracore-py312": {
        "specUri": "mvenvs/auracore-py312.yaml",
        "sha256": "<64-hex-sha256>"
      }
    }
  },
  "apps": {
    "benchwarmer": {
      "appId": "benchwarmer",
      "custom": { "mvenv": "auracore-py312" }
    }
  }
}
```

## 3. Sidecar YAML Format (`mvenvs/<name>.yaml`)

```yaml
name: "auracore-py312"
description: "Shared Python 3.12 runtime for AuraCore apps"
sovereign: true
pythonVersion: ">=3.11,<3.14"
preferredPython: "3.12"
constraints:
  - "auraseed>=1.2.0"
  - "pydantic>=2.0.0,<3.0.0"
  - "httpx>=0.25.0"
packages:
  - "fastapi"
  - "uvicorn"
compatibleApps:
  - "aurasprout"
  - "auracode"
  - "aurarouter"
  - "benchwarmer"
```

## 4. Resolution Order During Install

1. Explicit `mvenv_name` passed via CLI/UI
2. `app.manifest.json` -> `distribution.managedVenvName` or `distribution.custom.mvenv`
3. `app.manifest.json` -> `services[*].pythonConfig.managedVenv`
4. Catalog `appVersionEntry.custom.mvenv` or `catalogAppEntry.custom.mvenv`
5. Fallback: `sprout-<appId>`

When a catalog sidecar exists for the resolved MVenv name, AuraSprout verifies its `sha256` (if declared), creates/reuses the shared MVenv using `preferredPython` / `pythonVersion` and `packages`, and passes `constraints` via `pip install --constraint` when installing each app into it.
