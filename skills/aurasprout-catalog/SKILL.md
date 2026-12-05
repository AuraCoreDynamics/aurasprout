---
name: aurasprout-catalog
description: >-
  Manage, publish, push, browse, and install applications from AuraSprout Application Catalogs.
  Covers static web portal deployments (GitLab Pages, GitHub Pages, Confluence), HTTP catalog
  push/hosting, release channels (stable, preview, canary, nightly), and SHA-256 verification.
---

# AuraSprout Application Catalog & Git / Static Web Deployments

Do not hand-author `catalog.json`, channel manifests, HTML portals, or raw Git sync commands. Execute the existing `aurasprout` CLI commands (`aurasprout catalog ...`, `aurasprout package ...`, `aurasprout install ...`) or `scripts/rebuild_and_deploy_catalog.py` (`SproutCatalogManager`, `CatalogSourcesRegistry`, and `aurasprout.ui.desktop.CatalogManagerPanel`).

## 1. Catalog Layout (`catalog.schema.json`)

```text
<catalog_root>/
├── index.html                           # Zero-CDN self-contained static web portal
├── catalog.json                         # Machine-readable unified CatalogManifest
├── channels/
│   └── <channel>/<appId>.manifest.json  # Channel-scoped manifests (stable, preview, canary, nightly)
└── apps/
    └── <appId>/
        ├── <appId>-<version>.manifest.json
        └── <appId>-<version>.apkg       # Verified zip/tar.gz package archive
```

## 2. Browsing, Sources & Querying Catalogs

Use `aurasprout` (installed console script / standalone launcher) or `python -m aurasprout`:

```bash
# Query local catalog store (optional filters: --q, --channel)
aurasprout catalog list --json

# Query remote HTTP, Git repo (`https://`, `ssh://`, `git+...`, local/bare git dir, `file://...`), or shared-filesystem catalog
aurasprout catalog list --remote "http://127.0.0.1:8765/catalog" --json
aurasprout catalog list --remote /path/to/catalog-repo.git --json

# Query locally installed applications
aurasprout catalog list --installed --json

# Attach, list, or detach HTTP, local-FS, or Git catalog sources
aurasprout catalog add-source "http://127.0.0.1:8765/catalog" --label local-ui --default
aurasprout catalog add-source /path/to/catalog-repo.git --label team-git --branch main --default
aurasprout catalog sources --json
aurasprout catalog remove-source "http://127.0.0.1:8765/catalog" --json
```

## 3. Git-Backed Catalogs (Pull, Commit & Push)

For air-gapped networks, offline GitLab/Gitea remotes, or bare local Git remotes:

```bash
# Clone or fast-forward pull updates from a Git catalog into local/target catalog dir
aurasprout catalog pull /path/to/catalog-repo.git --catalog-dir /path/to/work-catalog --branch main --json

# Commit and push staged/published catalog changes to the Git remote
aurasprout catalog git-push --catalog-dir /path/to/work-catalog --remote /path/to/catalog-repo.git --branch main --message "Publish update" --json
```

## 4. Packaging, Publishing & HTTP/SFTP Pushing

```bash
# Package & publish to a directory portal (omit or set --base-url "" to keep relative apps/<appId>/ URLs)
aurasprout package /path/to/app \
  --out ./dist \
  --publish /path/to/catalog-repo \
  --channel stable \
  --json

# Publish an existing .apkg or app directory directly into a catalog directory
aurasprout catalog publish ./dist/my-app-1.0.0.apkg \
  --catalog-dir /path/to/catalog-repo \
  --channel stable \
  --json

# Batch rebuild multiple local repos via existing script
python scripts/rebuild_and_deploy_catalog.py --out ./dist/catalog --catalog-url ""

# Push an .apkg or app directory to a running AuraSprout HTTP UI server
aurasprout catalog push ./dist/my-app-1.0.0.apkg \
  --server "http://127.0.0.1:8765" \
  --token-file /path/to/ui_daemon.json \
  --channel stable \
  --json

# Rebuild static HTML portal or delete an app from the local catalog
aurasprout catalog build /path/to/catalog-repo --title "AuraCore App Store"
aurasprout catalog delete my-app --json
```

## 5. Installing Directly from Any Catalog

```bash
aurasprout install my-app --from-catalog "http://127.0.0.1:8765/catalog" --channel stable --shortcut --json
aurasprout install my-app --from-catalog /path/to/catalog-repo.git --channel stable --shortcut --json
```

AuraSprout verifies SHA-256 digests (`bundleSha256`) before extraction, rejects path traversal/symlink archives, installs non-editably into an isolated sovereign `auraseed` MVenv (or attaches live source workspaces for rapid dev / app-as-source distribution), and runs workloads locally off-grid with `volunteerEnabled = false` by default. For isolated Windows Sandbox clean-room demos and tests backed by a Git catalog, see **`aurasprout-demo-sandbox`**.
