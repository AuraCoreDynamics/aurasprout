# AuraSprout Backlog

Tracked design questions and future enhancements intentionally deferred from the current release.

## 1. Discover / Explicitly Register `pip`- or `conda`-Installed AuraSprout-Capable Packages

**Question:** Should AuraSprout support discovering or explicitly registering packages already installed via `pip` or `conda` that ship an `app.manifest.json` (or AuraSprout metadata) into the local AuraSprout registry?

**Scope to evaluate:**
- Scan active/selected Python environments (sovereign MVenvs, system Python, conda envs) for distributions containing `app.manifest.json`.
- Allow explicit registration (e.g., `aurasprout register --env <name> <package>`) without reinstalling via `pip`.
- Wire launchers, CLI shims (`cliEntryPoints`), desktop shortcuts, and agent skills (`distribution.skills`) for discovered/registered apps.
- Track ownership so `aurasprout uninstall` unregisters AuraSprout metadata cleanly without unexpectedly deleting externally managed `conda`/`pip` packages.

## 2. Auto- or Semi-Manual Uplift of Non-AuraCore Python Packages

**Question:** Should AuraSprout provide tooling to uplift third-party (non-AuraCore) Python packages into AuraSprout apps?

**Scope to evaluate:**
- Inspect package metadata (`pyproject.toml`, `METADATA`, `console_scripts`, `gui_scripts`) to generate a draft `app.manifest.json` (including `cliEntryPoints` and `guiEntryPoints`).
- Modes to consider:
  1. **Local-only registration** (generate manifest locally and manage/launch inside AuraSprout).
  2. **Catalog publishing** (publish generated manifest + metadata into a user/team catalog).
  3. **Wrap & publish** (bundle the generated manifest and hooks into a standalone `.apkg` wrapper and publish it as a new catalog app).

## 3. Split `auracore.yaml` MVenv Profile (Runtime vs. Dev)

**Context:** The unified `auracore` MVenv currently bundles runtime and development tooling together (~1.15 GB).

**Scope to evaluate:**
- Offer a leaner runtime `auracore` profile alongside an `auracore-dev` profile (adding `pytest`, `ruff`, `build`, `twine`, `pip-audit`, etc.) to reduce install footprint for non-developer users.
