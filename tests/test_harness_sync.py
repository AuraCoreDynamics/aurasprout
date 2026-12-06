"""Tests for aurasprout.installer.harness skill discovery and linking."""

from __future__ import annotations

import json
from pathlib import Path

from aurasprout.installer.harness import (
    link_skill_to_harnesses,
    sync_registered_skills,
)


def test_link_skill_to_harnesses_copies_into_agents_and_links_others(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    ws = tmp_path / "workspace"
    (ws / ".agents").mkdir(parents=True)

    src_skill = tmp_path / "source" / "aurasprout"
    src_skill.mkdir(parents=True)
    (src_skill / "SKILL.md").write_text("---\nname: aurasprout\n---\n", encoding="utf-8")

    linked = link_skill_to_harnesses(
        src_skill,
        mode="auto",
        workspace_root=ws,
        home_dir=home,
    )

    assert (ws / ".agents" / "skills" / "aurasprout" / "SKILL.md").is_file()
    assert not (ws / ".agents" / "skills" / "aurasprout").is_symlink()
    assert (home / ".gemini" / "antigravity" / "skills" / "aurasprout" / "SKILL.md").is_file()
    assert (home / ".claude" / "skills" / "aurasprout" / "SKILL.md").is_file()
    assert len(linked) >= 3

    skills_json = home / ".gemini" / "config" / "skills.json"
    assert skills_json.is_file()
    cfg = json.loads(skills_json.read_text(encoding="utf-8"))
    assert any(isinstance(e, dict) and e.get("path") for e in cfg.get("entries", []))


def test_sync_registered_skills_from_installed_apps(tmp_path: Path) -> None:
    user_root = tmp_path / "AuraSprout"
    user_root.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity").mkdir(parents=True)

    app_dir = tmp_path / "apps" / "auracode"
    (app_dir / "skills" / "black").mkdir(parents=True)
    (app_dir / "skills" / "black" / "SKILL.md").write_text("---\nname: black\n---\n", encoding="utf-8")

    (user_root / "installed_apps.json").write_text(
        json.dumps(
            {
                "apps": {
                    "auracode": {
                        "version": "1.1.0",
                        "registeredSkills": [str(app_dir / "skills" / "black")],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    res = sync_registered_skills(
        user_root=user_root,
        workspace_root=ws,
        home_dir=home,
        app_ids=["auracode"],
        target="all",
        mode="copy",
    )
    assert res["apps_matched"] == ["auracode"]
    assert (ws / ".agents" / "skills" / "black" / "SKILL.md").is_file()
    assert (home / ".gemini" / "antigravity" / "skills" / "black" / "SKILL.md").is_file()
