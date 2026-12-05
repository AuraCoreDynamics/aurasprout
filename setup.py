"""Setuptools build hook to bundle AuraSprout manifest and skills into built wheels."""

from __future__ import annotations

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py


class _BuildPyWithSkills(_build_py):
    """Copy root app.manifest.json and skills/ into aurasprout/_bundled in built distributions."""

    def run(self) -> None:
        super().run()
        if getattr(self, "editable_mode", False):
            return
        repo_root = Path(__file__).resolve().parent
        build_lib = Path(self.build_lib).resolve()
        if build_lib == (repo_root / "src").resolve():
            return
        dest_root = build_lib / "aurasprout" / "_bundled"
        dest_root.mkdir(parents=True, exist_ok=True)
        manifest = repo_root / "app.manifest.json"
        if manifest.is_file():
            shutil.copy2(manifest, dest_root / "app.manifest.json")
        skills_src = repo_root / "skills"
        if skills_src.is_dir():
            shutil.copytree(skills_src, dest_root / "skills", dirs_exist_ok=True)


setup(cmdclass={"build_py": _BuildPyWithSkills})
