"""End-to-end verification of immutable snapshots, branch provenance, collision prompt, rollback & update discovery."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest
import jsonschema
import pytest

from aurasprout.catalog.manager import ReleaseIdCollisionError, SproutCatalogManager
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )
    return proc.stdout.strip()


def _init_app_repo(tmp_path: Path, app_id: str = "demo-snap", version: str = "1.0.0") -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    remote.mkdir(parents=True)
    _git(["init", "--bare", "--initial-branch=main"], remote)
    _git(["config", "uploadpack.allowAnySHA1InWant", "true"], remote)

    work = tmp_path / "author_work"
    work.mkdir(parents=True)
    _git(["init", "--initial-branch=main"], work)
    _git(["config", "user.email", "dev@example.com"], work)
    _git(["config", "user.name", "Dev User"], work)

    (work / "demo_mod.py").write_text("FLAVOR = 'main-v1'\n", encoding="utf-8")
    (work / "pyproject.toml").write_text(
        f'[project]\nname = "{app_id}"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (work / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": app_id,
                "name": "Demo Snapshot App",
                "version": version,
                "services": [{"masId": "svc", "mode": "LocalOnly", "runtime": "Python"}],
                "distribution": {
                    "channels": ["stable", "canary"],
                    "entrypointCommand": "-c \"import demo_mod; print(demo_mod.FLAVOR)\"",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    _git(["add", "-A"], work)
    _git(["commit", "-m", "init main"], work)
    _git(["remote", "add", "origin", str(remote)], work)
    _git(["push", "-u", "origin", "main"], work)
    return remote, work


def test_same_version_multi_branch_deleted_branch_recovery_and_rollback(tmp_path: Path) -> None:
    remote, work = _init_app_repo(tmp_path, app_id="branch-app", version="1.0.0")
    main_sha = _git(["rev-parse", "HEAD"], work)

    _git(["checkout", "-b", "feat/hotfix"], work)
    (work / "demo_mod.py").write_text("FLAVOR = 'hotfix-v1'\n", encoding="utf-8")
    _git(["add", "demo_mod.py"], work)
    _git(["commit", "-m", "hotfix same version"], work)
    hotfix_sha = _git(["rev-parse", "HEAD"], work)
    _git(["push", "-u", "origin", "feat/hotfix"], work)

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    cat = SproutCatalogManager(paths=paths)

    entry_main = cat.publish_git_app(str(remote), branch="main", channel="stable")
    assert entry_main.effective_release_id == "1.0.0"
    assert entry_main.git_commit_sha == main_sha

    entry_feat = cat.publish_git_app(str(remote), branch="feat/hotfix", channel="canary")
    expected_feat_id = f"1.0.0+feat-hotfix-{hotfix_sha[:7]}"
    assert entry_feat.effective_release_id == expected_feat_id
    assert entry_feat.version == "1.0.0"
    assert entry_feat.git_branch == "feat/hotfix"
    assert entry_feat.source_fingerprint == f"git:{hotfix_sha}"

    app_entry = cat.manifest.get_app("branch-app")
    assert app_entry is not None
    assert set(app_entry.versions) == {"1.0.0", expected_feat_id}
    assert app_entry.tracks["stable"] == "1.0.0"
    assert app_entry.tracks["canary"] == expected_feat_id
    assert app_entry.tracks["branch:feat/hotfix"] == expected_feat_id

    # Catalog validates cleanly against auragrid-api catalog.schema.json
    schema_candidates = [
        Path(__file__).resolve().parents[2] / "auragrid-api" / "schemas" / "catalog.schema.json",
        Path(r"C:\projects\auracore\auragrid-api\schemas\catalog.schema.json"),
    ]
    schema_path = next((p for p in schema_candidates if p.is_file()), None)
    assert schema_path is not None, "Expected sibling auragrid-api catalog.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft7Validator(schema).validate(cat.manifest.to_dict())

    # Delete feat/hotfix remotely; commit SHA snapshot install must still succeed
    _git(["branch", "-D", "feat/hotfix"], remote)

    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="branch-app-env", base_python=sys.executable, sovereign=False)
    )
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr, catalog_manager=cat)

    rec1 = engine.install_from_catalog(
        source=str(cat.catalog_dir),
        app_id="branch-app",
        version="1.0.0",
        editable=False,
        mvenv_name="branch-app-env",
    )
    assert rec1.release_key == "1.0.0"
    app_data_file = Path(rec1.install_path) / "app_data" / "state.txt"
    app_data_file.write_text("keep-me", encoding="utf-8")

    rec2 = engine.install_from_catalog(
        source=str(cat.catalog_dir),
        app_id="branch-app",
        track="branch:feat/hotfix",
        editable=False,
        mvenv_name="branch-app-env",
    )
    assert rec2.release_key == expected_feat_id
    assert rec2.git_commit_sha == hotfix_sha
    assert "hotfix-v1" in (Path(rec2.install_path) / "active" / "demo_mod.py").read_text(encoding="utf-8")

    rolled = engine.rollback_app("branch-app", target_version="1.0.0")
    assert rolled.release_key == "1.0.0"
    assert "main-v1" in (Path(rolled.install_path) / "active" / "demo_mod.py").read_text(encoding="utf-8")
    assert app_data_file.read_text(encoding="utf-8") == "keep-me"


def test_rebuilt_apkg_disambiguation_and_collision_prompt_fallback(tmp_path: Path) -> None:
    remote, work = _init_app_repo(tmp_path, app_id="pkg-snap", version="2.0.0")
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    cat = SproutCatalogManager(paths=paths)

    v1 = cat.publish_source_directory(work, channel="stable")
    assert v1.effective_release_id == "2.0.0"
    assert v1.provenance is not None and v1.provenance.git_commit_sha

    (work / "demo_mod.py").write_text("FLAVOR = 'patch-build'\n", encoding="utf-8")
    _git(["add", "demo_mod.py"], work)
    _git(["commit", "-m", "same version rebuild"], work)
    v2 = cat.publish_source_directory(work, channel="canary")
    assert v2.effective_release_id.startswith("2.0.0+")
    assert v2.effective_release_id != "2.0.0"

    (work / "demo_mod.py").write_text("FLAVOR = 'conflict-build'\n", encoding="utf-8")
    # Explicit collision without prompt raises ReleaseIdCollisionError
    with pytest.raises(ReleaseIdCollisionError):
        cat.publish_source_directory(work, channel="canary", release_id=v1.effective_release_id)

    # Interactive prompt_fn resolves collision cleanly
    prompts: list[tuple[str, str]] = []

    def _prompt(app_id: str, candidate: str, old_fp: str, new_fp: str) -> str:
        _ = (old_fp, new_fp)
        prompts.append((app_id, candidate))
        return "2.0.0+manual-hotfix"

    v3 = cat.publish_source_directory(
        work,
        channel="canary",
        release_id=v1.effective_release_id,
        prompt_fn=_prompt,
    )
    assert prompts == [("pkg-snap", "2.0.0")]
    assert v3.effective_release_id == "2.0.0+manual-hotfix"


def test_check_updates_reports_sub_release_and_tag_without_mutating_catalog(tmp_path: Path) -> None:
    remote, work = _init_app_repo(tmp_path, app_id="watch-app", version="1.0.0")
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    cat = SproutCatalogManager(paths=paths)

    cat.publish_git_app(str(remote), branch="main", channel="canary")
    before_bytes = cat.catalog_file.read_bytes()

    (work / "demo_mod.py").write_text("FLAVOR = 'upstream-hotfix'\n", encoding="utf-8")
    _git(["add", "demo_mod.py"], work)
    _git(["commit", "-m", "sub-release commit"], work)
    new_sha = _git(["rev-parse", "HEAD"], work)
    _git(["tag", "v1.1.0"], work)
    _git(["push", "origin", "main", "--tags"], work)

    updates = cat.check_updates("watch-app")
    kinds = {u["kind"]: u for u in updates}
    assert "sub-release-commit" in kinds
    assert kinds["sub-release-commit"]["upstreamFingerprint"] == f"git:{new_sha}"
    assert kinds["sub-release-commit"]["autoPromotable"] is True
    assert "release" in kinds
    assert kinds["release"]["upstreamVersion"] == "1.1.0"
    assert cat.catalog_file.read_bytes() == before_bytes
