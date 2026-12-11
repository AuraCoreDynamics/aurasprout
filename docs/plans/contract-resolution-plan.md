# Plan: AuraSprout intra-Python contract resolution (v2)

Scope (Architect decisions `dec_8fd46ca2` + 2026-12-11 clarifications):
- Single-node, in-venv / cross-workspace Python linkage only. No MAS server/client generation (AuraGrid owns that).
- Respect `auragrid-api` `app.manifest.schema.json` (`providedContract {id, version}`, `contractDependency {contractId, version, preferredImplementationAppId}`) and `pyproject.toml` requirement pins.
- Target apps (e.g. `aurarouter`) never depend on AuraSprout/AuraGrid; discovery is via `importlib.metadata.entry_points`.
- Default `auto`; also support configured/composed run definitions with allow/exclude/pin.
- Catalog discovery is manifest-only (no `.apkg` download); graph shows install status.

## Execution Topology

PHASE 1 (serial): [TG1: schema-correct resolver + version matching]
PHASE 2 (parallel): [TG2: entry-point seeding] [TG3: run definitions + exclusions] [TG4: catalog manifest-only discovery]
PHASE 3 (serial): [TG5: CLI + launch wiring]
PHASE 4 (serial): [TG6: auragrid-api exclusion schema + audit closure]

## Task Group 1: Schema-correct resolver with version matching

**Produces** contract model consumed by TG2, TG3, TG4, TG5.
Reads `providesContracts[{id,version}]`, `dependencies[{contractId,version,preferredImplementationAppId}]`; evaluates PEP 440 / semver-style specifiers; deterministic provider selection (preferred app > highest satisfying version > lexical app_id); reports conflicts and unsatisfied contracts; checks `pyproject.toml` requirement conflicts across composed apps.

## Task Group 2: Entry-point seeding

**Consumes** TG1. Produces a composed path set where `importlib.metadata.entry_points()` finds plugins (generated `.dist-info` shims for non-installed workspaces, never mutating the source repos); proof test with `aurarouter` provider discovery.

## Task Group 3: Run definitions and exclusions

**Consumes** TG1. Persisted named run definitions (auto/explicit, allow, exclude, version pins) under the AuraSprout home; per-composition exclusions, not global.

## Task Group 4: Catalog manifest-only discovery

**Consumes** TG1. Fetches `app.manifest.json` for catalog entries without downloading `.apkg`; graph nodes carry install status (installed / available / version drift).

## Task Group 5: CLI and launch wiring

**Consumes** TG2, TG3, TG4. `aurasprout contracts graph|resolve|run-def ...` and launcher/supervisor environment injection.

## Task Group 6: Schema extension and closure

**Consumes** TG5. Optional `exclusions` field in `auragrid-api` manifest schema (additive), full-suite regression, docs/skill updates, red-team post-delivery.

```json black-manifest
{
  "schema_version": "1.0",
  "task_groups": [
    {"tg_id": "TG1", "wave": 0, "produces": ["contract_model"], "consumes": [], "produces_symbols": [{"file": "src/aurasprout/installer/contract_resolver.py", "symbols": ["resolve_contract_graph", "RuntimeComposition", "ContractNode"]}]},
    {"tg_id": "TG2", "wave": 1, "produces": ["entrypoint_seed"], "consumes": ["contract_model"]},
    {"tg_id": "TG3", "wave": 1, "produces": ["run_definitions"], "consumes": ["contract_model"]},
    {"tg_id": "TG4", "wave": 1, "produces": ["catalog_discovery"], "consumes": ["contract_model"]},
    {"tg_id": "TG5", "wave": 2, "produces": ["cli_launch_wiring"], "consumes": ["entrypoint_seed", "run_definitions", "catalog_discovery"]},
    {"tg_id": "TG6", "wave": 3, "produces": ["closure"], "consumes": ["cli_launch_wiring"]}
  ]
}
```


