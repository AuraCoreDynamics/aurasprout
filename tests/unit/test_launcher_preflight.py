"""Unit tests for stdlib launcher_preflight, .pyw crash guard, drift guard, and Python 3.11+ baseline."""

from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from aurasprout import launcher_preflight as lp
from aurasprout.installer.autostart import write_windowless_pyw_launcher

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PREFLIGHT_FILE = _REPO_ROOT / "src" / "aurasprout" / "launcher_preflight.py"


class _FakeDist:
    def __init__(self, direct_url_payload: dict | None) -> None:
        self._payload = direct_url_payload

    def read_text(self, filename: str) -> str | None:
        if filename == "direct_url.json" and self._payload is not None:
            return json.dumps(self._payload)
        return None


def _make_repo(tmp_path: Path, deps: list[str], extras: dict[str, list[str]] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    dep_lines = ", ".join(json.dumps(d) for d in deps)
    body = f'[project]\nname = "aurasprout"\nversion = "0.4.0"\ndependencies = [{dep_lines}]\n'
    if extras:
        body += "\n[project.optional-dependencies]\n"
        for k, vals in extras.items():
            items = ", ".join(json.dumps(v) for v in vals)
            body += f"{k} = [{items}]\n"
    (repo / "pyproject.toml").write_text(body, encoding="utf-8")
    return repo


# --- 1. AST stdlib purity -------------------------------------------------------- #
def test_launcher_preflight_imports_only_stdlib() -> None:
    source = _PREFLIGHT_FILE.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_PREFLIGHT_FILE))
    stdlib = sys.stdlib_module_names
    imported_roots: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                imported_roots.add(root)
                assert root in stdlib, f"Non-stdlib import {alias.name!r} in launcher_preflight.py"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "Relative imports are forbidden in launcher_preflight.py"
            assert node.module is not None
            root = node.module.split(".")[0]
            imported_roots.add(root)
            assert root in stdlib, f"Non-stdlib import-from {node.module!r} in launcher_preflight.py"

    assert "aurasprout" not in imported_roots
    assert "auraseed" not in imported_roots
    assert "packaging" not in imported_roots


# --- 2. Python 3.11+ baseline in pyproject.toml and CI matrix -------------------- #
def test_pyproject_and_ci_python_311_baseline() -> None:
    with open(_REPO_ROOT / "pyproject.toml", "rb") as fh:
        pyproject = tomllib.load(fh)

    project = pyproject["project"]
    assert project["version"] == "0.4.0"
    assert project["requires-python"] == ">=3.11"
    assert "auraseed>=1.3.0" in project["dependencies"]
    assert not any("tomli" in dep.lower() for dep in project["dependencies"])
    assert pyproject["tool"]["ruff"]["target-version"] == "py311"

    ci_text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert '["3.11", "3.12", "3.13", "3.14"]' in ci_text
    assert '"3.10"' not in ci_text


def test_pyproject_uv_only_in_optional_fast_and_dev_extras() -> None:
    with open(_REPO_ROOT / "pyproject.toml", "rb") as fh:
        pyproject = tomllib.load(fh)

    project = pyproject["project"]
    base_deps = [str(dep).strip() for dep in project["dependencies"]]
    assert not any(dep.lower().startswith(("uv", "uv ")) or dep.lower() == "uv" for dep in base_deps)

    opt_deps = project["optional-dependencies"]
    assert opt_deps["fast"] == ["uv>=0.11,<1.0"]
    assert "uv>=0.11,<1.0" in opt_deps["dev"]
    for extra_name, items in opt_deps.items():
        if extra_name not in ("fast", "dev"):
            assert not any(str(dep).lower().startswith("uv") for dep in items), extra_name


# --- 3. Logging, dialogs & crash guard ------------------------------------------- #
def test_default_desktop_log_path_windows_and_posix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(lp.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    assert lp.default_desktop_log_path() == tmp_path / "LocalApp" / "AuraSprout" / "logs" / "aurasprout-desktop.log"

    monkeypatch.setattr(lp.sys, "platform", "linux")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    assert lp.default_desktop_log_path() == tmp_path / "xdg_state" / "aurasprout" / "logs" / "aurasprout-desktop.log"


def test_show_native_error_dialog_suppression_and_windows_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AURASPROUT_NO_DIALOG", "1")
    assert lp.show_native_error_dialog("Title", "Msg") is False

    monkeypatch.delenv("AURASPROUT_NO_DIALOG", raising=False)
    monkeypatch.setenv("CI", "true")
    assert lp.show_native_error_dialog("Title", "Msg") is False

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "something")
    assert lp.show_native_error_dialog("Title", "Msg") is False

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(lp.sys, "platform", "linux")
    assert lp.show_native_error_dialog("Title", "Msg") is False

    msgbox = MagicMock(return_value=1)
    fake_windll = SimpleNamespace(user32=SimpleNamespace(MessageBoxW=msgbox))
    monkeypatch.setattr(lp.sys, "platform", "win32")
    monkeypatch.setattr(lp.ctypes, "windll", fake_windll, raising=False)
    assert lp.show_native_error_dialog("Err Title", "Err Body") is True
    msgbox.assert_called_once_with(None, "Err Body", "Err Title", 0x10)


def test_run_with_crash_guard_logs_and_returns_exit_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_file = tmp_path / "logs" / "desktop.log"
    monkeypatch.setenv("AURASPROUT_NO_DIALOG", "1")
    dialogs: list[tuple[str, str]] = []
    monkeypatch.setattr(lp, "show_native_error_dialog", lambda t, m: dialogs.append((t, m)) or False)

    assert lp.run_with_crash_guard(lambda: 0, log_path=log_file) == 0
    assert lp.run_with_crash_guard(lambda: (_ for _ in ()).throw(SystemExit(0)), log_path=log_file) == 0
    assert not log_file.exists()
    assert dialogs == []

    rc = lp.run_with_crash_guard(lambda: (_ for _ in ()).throw(RuntimeError("kaboom")), log_path=log_file)
    assert rc == 1
    assert log_file.is_file()
    text = log_file.read_text(encoding="utf-8")
    assert "RuntimeError: kaboom" in text
    assert sys.executable in text
    assert sys.prefix in text
    assert len(dialogs) == 1 and str(log_file) in dialogs[0][1]

    rc_exit = lp.run_with_crash_guard(lambda: (_ for _ in ()).throw(SystemExit(7)), log_path=log_file)
    assert rc_exit == 7
    assert len(dialogs) == 2


# --- 4. Standalone uv probe precedence ------------------------------------------- #
def test_discover_uv_standalone_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uv_env_sprout = tmp_path / "sprout-uv.exe"
    uv_env_seed = tmp_path / "seed-uv.exe"
    uv_local = tmp_path / "LocalApp" / "AuraCore" / "tools" / "uv.exe"
    uv_prefix = tmp_path / "prefix" / "Scripts" / "uv.exe"
    uv_which = tmp_path / "path-uv.exe"
    for f in (uv_env_sprout, uv_env_seed, uv_local, uv_prefix, uv_which):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("", encoding="utf-8")

    monkeypatch.setattr(lp.sys, "platform", "win32")
    monkeypatch.setattr(lp.sys, "prefix", str(tmp_path / "prefix"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    monkeypatch.setattr(shutil, "which", lambda name: str(uv_which) if name == "uv" else None)

    monkeypatch.setenv("AURASPROUT_UV_PATH", str(uv_env_sprout))
    monkeypatch.setenv("AURASEED_UV_PATH", str(uv_env_seed))
    assert lp.discover_uv_standalone() == uv_env_sprout

    monkeypatch.delenv("AURASPROUT_UV_PATH")
    assert lp.discover_uv_standalone() == uv_env_seed

    monkeypatch.delenv("AURASEED_UV_PATH")
    assert lp.discover_uv_standalone() == uv_local

    uv_local.unlink()
    assert lp.discover_uv_standalone() == uv_prefix

    uv_prefix.unlink()
    assert lp.discover_uv_standalone() == uv_which


# --- 5. Direct-path .pyw wrapper fallback ---------------------------------------- #
def test_pyw_wrapper_structure_and_crash_logging(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "aurasprout-desktop.log"
    pyw_missing_mod = write_windowless_pyw_launcher(
        pyw_path=tmp_path / "launch-missing.pyw",
        python_exe=Path(sys.executable),
        entry_command="-m definitely_missing_aurasprout_dep_xyz",
        log_path=log_file,
        preflight_path=_PREFLIGHT_FILE,
        dist_name=None,
    )
    generated = pyw_missing_mod.read_text(encoding="utf-8")
    ast.parse(generated, filename=str(pyw_missing_mod))
    assert "except BaseException" in generated
    assert "MessageBoxW" in generated
    assert "spec_from_file_location" in generated
    assert generated.index("spec_from_file_location") < generated.index("runpy.run_module")
    assert "import aurasprout" not in generated
    assert "import auraseed" not in generated

    env = os.environ.copy()
    env["AURASPROUT_NO_DIALOG"] = "1"
    env.pop("PYTHONPATH", None)
    proc = subprocess.run([sys.executable, str(pyw_missing_mod)], env=env, capture_output=True, text=True)
    assert proc.returncode != 0
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "definitely_missing_aurasprout_dep_xyz" in log_text
    assert sys.executable in log_text
    assert sys.prefix in log_text

    # Inline fallback works even when preflight_path does not exist.
    inline_log = tmp_path / "logs" / "inline.log"
    boom_script = tmp_path / "boom.py"
    boom_script.write_text('raise RuntimeError("inline fallback triggered")\n', encoding="utf-8")
    pyw_no_preflight = write_windowless_pyw_launcher(
        pyw_path=tmp_path / "launch-inline.pyw",
        python_exe=Path(sys.executable),
        entry_command=f'"{boom_script}"',
        log_path=inline_log,
        preflight_path=tmp_path / "does_not_exist.py",
    )
    proc2 = subprocess.run([sys.executable, str(pyw_no_preflight)], env=env, capture_output=True, text=True)
    assert proc2.returncode != 0
    inline_text = inline_log.read_text(encoding="utf-8")
    assert "inline fallback triggered" in inline_text
    assert sys.executable in inline_text
    assert sys.prefix in inline_text

    # Inline fallback even catches a broken/corrupted preflight file.
    corrupt_preflight = tmp_path / "corrupt_preflight.py"
    corrupt_preflight.write_text("def broken(:\n", encoding="utf-8")
    corrupt_log = tmp_path / "logs" / "corrupt.log"
    pyw_corrupt = write_windowless_pyw_launcher(
        pyw_path=tmp_path / "launch-corrupt.pyw",
        python_exe=Path(sys.executable),
        entry_command=f'"{boom_script}"',
        log_path=corrupt_log,
        preflight_path=corrupt_preflight,
    )
    proc3 = subprocess.run([sys.executable, str(pyw_corrupt)], env=env, capture_output=True, text=True)
    assert proc3.returncode != 0
    corrupt_text = corrupt_log.read_text(encoding="utf-8")
    assert "SyntaxError" in corrupt_text


# --- 6. Editable drift detection & < 10 ms steady-state latency ------------------ #
def test_editable_drift_detection_and_latency(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prefix = tmp_path / "venv"
    prefix.mkdir()
    repo = _make_repo(tmp_path, ["pydantic>=2.0.0", " httpx>=0.25.0 "], extras={"sftp": ["paramiko>=3.0.0"]})

    # Non-editable cases return None
    monkeypatch.setattr(importlib.metadata, "distribution", lambda _: _FakeDist(None))
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is None

    monkeypatch.setattr(
        importlib.metadata,
        "distribution",
        lambda _: _FakeDist({"url": repo.as_uri(), "dir_info": {"editable": False}}),
    )
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is None

    def _not_found(_: str) -> None:
        raise importlib.metadata.PackageNotFoundError("aurasprout")

    monkeypatch.setattr(importlib.metadata, "distribution", _not_found)
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is None

    # Editable install checks
    monkeypatch.setattr(
        importlib.metadata,
        "distribution",
        lambda _: _FakeDist({"url": repo.as_uri(), "dir_info": {"editable": True}}),
    )
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is False

    expected = hashlib.sha256(b"httpx>=0.25.0\npydantic>=2.0.0").hexdigest()
    assert lp.compute_editable_deps_sha256(repo / "pyproject.toml") == expected

    # Malformed / mismatched stamp -> False
    lp.deps_stamp_path(prefix).write_text("deadbeef\n", encoding="utf-8")
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is False
    lp.write_deps_stamp_atomic("0" * 64, prefix=prefix)
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is False

    # Matching stamp -> True, steady-state < 10 ms, zero subprocesses
    lp.write_deps_stamp_atomic(expected, prefix=prefix)
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is True
    assert lp.check_editable_deps_drift("aurasprout", prefix=prefix, extras=("sftp",)) is False

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected subprocess.Popen"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected subprocess.run"))
    start = time.perf_counter()
    for _ in range(10):
        assert lp.check_editable_deps_drift("aurasprout", prefix=prefix) is True
    avg_ms = ((time.perf_counter() - start) / 10.0) * 1000.0
    assert avg_ms < 10.0, f"Steady-state drift check too slow: {avg_ms:.2f} ms"


# --- 7. Visible-console tee runner contract -------------------------------------- #
def test_build_self_heal_command_uv_and_pip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wh = tmp_path / "wheelhouse"
    uv_local = tmp_path / "LocalApp" / "AuraCore" / "tools" / "uv.exe"
    uv_prefix = tmp_path / "prefix" / "Scripts" / "uv.exe"
    for f in (uv_local, uv_prefix):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("", encoding="utf-8")
    pyw = tmp_path / "Scripts" / "pythonw.exe"
    py = tmp_path / "Scripts" / "python.exe"

    monkeypatch.setattr(lp.sys, "platform", "win32")
    monkeypatch.setattr(lp.sys, "prefix", str(tmp_path / "prefix"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    monkeypatch.delenv("AURASPROUT_UV_PATH", raising=False)
    monkeypatch.delenv("AURASEED_UV_PATH", raising=False)

    # Prefers %LOCALAPPDATA%\AuraCore\tools\uv.exe over <sys.prefix>\Scripts\uv.exe
    # and passes Windows self-overwrite guard (--excludes <file containing uv>) plus --no-python-downloads.
    cmd_uv = lp.build_self_heal_command(repo, python_exe=pyw, extras=("sftp",), find_links=wh, offline=True)
    excludes_file = tmp_path / "LocalApp" / "AuraSprout" / "uv-self-heal-excludes.txt"
    assert excludes_file.is_file()
    assert excludes_file.read_text(encoding="utf-8") == "uv\n"
    assert cmd_uv == [
        str(uv_local),
        "pip",
        "install",
        "--python",
        str(py),
        "--no-python-downloads",
        "--excludes",
        str(excludes_file),
        "--offline",
        "--no-index",
        "--find-links",
        str(wh),
        "-e",
        f"{repo}[sftp]",
    ]

    # POSIX omits Windows --excludes while keeping --no-python-downloads
    posix_uv = tmp_path / "posix-uv"
    posix_uv.write_text("", encoding="utf-8")
    monkeypatch.setattr(lp.sys, "platform", "linux")
    monkeypatch.setattr(lp, "discover_uv_standalone", lambda: posix_uv)
    cmd_uv_posix = lp.build_self_heal_command(repo, python_exe=pyw, extras=("sftp",), find_links=wh, offline=True)
    assert "--no-python-downloads" in cmd_uv_posix
    assert "--excludes" not in cmd_uv_posix

    monkeypatch.setattr(lp, "discover_uv_standalone", lambda: None)
    cmd_pip = lp.build_self_heal_command(repo, python_exe=pyw, index_url="https://example.invalid/simple")
    assert cmd_pip == [str(py), "-m", "pip", "install", "--index-url", "https://example.invalid/simple", "-e", str(repo)]


def test_trigger_visible_self_heal_windows_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict = {}

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lp.sys, "platform", "win32")
    monkeypatch.setattr(lp.sys, "executable", str(tmp_path / "venv" / "Scripts" / "pythonw.exe"))
    monkeypatch.setattr(lp, "discover_uv_standalone", lambda: None)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    sha = "a" * 64
    rc = lp.trigger_visible_self_heal(
        tmp_path / "repo",
        expected_sha256=sha,
        prefix=tmp_path / "venv",
        log_path=tmp_path / "sync.log",
    )
    assert rc == 0
    assert captured["cmd"][0].endswith("python.exe")
    assert not captured["cmd"][0].lower().endswith("pythonw.exe")
    assert "--tee-sync" in captured["cmd"]
    assert captured["kwargs"]["stdout"] is None
    assert captured["kwargs"]["stderr"] is None
    assert captured["kwargs"]["creationflags"] == getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)


def test_tee_sync_streams_output_and_writes_stamp_only_on_success(tmp_path: Path) -> None:
    log_file = tmp_path / "tee.log"
    stamp_file = tmp_path / ".aurasprout-deps.sha256"
    digest_ok = "b" * 64
    digest_fail = "c" * 64

    # Success writes stdout, log, and stamp
    res_ok = subprocess.run(
        [
            sys.executable,
            str(_PREFLIGHT_FILE),
            "--tee-sync",
            "--log",
            str(log_file),
            "--stamp",
            str(stamp_file),
            "--hash",
            digest_ok,
            "--",
            sys.executable,
            "-c",
            'import os; print("sync-line-ok"); print("UV_DL=" + os.environ.get("UV_PYTHON_DOWNLOADS", ""))',
        ],
        capture_output=True,
        text=True,
    )
    assert res_ok.returncode == 0
    assert "sync-line-ok" in res_ok.stdout
    assert "UV_DL=never" in res_ok.stdout
    assert "sync-line-ok" in log_file.read_text(encoding="utf-8")
    assert stamp_file.read_text(encoding="utf-8").strip() == digest_ok

    # Failure streams output to stdout & log, leaves stamp UNCHANGED
    res_fail = subprocess.run(
        [
            sys.executable,
            str(_PREFLIGHT_FILE),
            "--tee-sync",
            "--log",
            str(log_file),
            "--stamp",
            str(stamp_file),
            "--hash",
            digest_fail,
            "--",
            sys.executable,
            "-c",
            'import sys; print("sync-line-fail"); sys.exit(3)',
        ],
        capture_output=True,
        text=True,
    )
    assert res_fail.returncode == 3
    assert "sync-line-fail" in res_fail.stdout
    assert "sync-line-fail" in log_file.read_text(encoding="utf-8")
    assert stamp_file.read_text(encoding="utf-8").strip() == digest_ok


def test_ensure_editable_deps_synced_skip_and_abort(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prefix = tmp_path / "venv"
    repo = _make_repo(tmp_path, ["pydantic>=2.0.0"])
    monkeypatch.setattr(
        importlib.metadata,
        "distribution",
        lambda _: _FakeDist({"url": repo.as_uri(), "dir_info": {"editable": True}}),
    )

    monkeypatch.setenv("AURASPROUT_SKIP_SELF_HEAL", "1")
    assert lp.ensure_editable_deps_synced("aurasprout", prefix=prefix) is None

    monkeypatch.delenv("AURASPROUT_SKIP_SELF_HEAL", raising=False)
    monkeypatch.setattr(lp, "trigger_visible_self_heal", lambda *a, **kw: 2)
    with pytest.raises(RuntimeError, match="exit code 2"):
        lp.ensure_editable_deps_synced("aurasprout", prefix=prefix)


# --- 8. self_install wires preflight_path and dist_name cleanly ------------------ #
def test_self_install_wires_preflight_without_stamp_collision() -> None:
    src = (_REPO_ROOT / "src" / "aurasprout" / "installer" / "self_install.py").read_text(encoding="utf-8")
    assert "preflight_path=sprout_preflight" in src
    assert 'dist_name="aurasprout"' in src
    assert "log_path=default_desktop_log_path()" in src
    assert 'dist_name="auraseed"' not in src
