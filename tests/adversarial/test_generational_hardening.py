"""Zero-stub adversarial and conformance verification for AuraSprout v0.4.0.

Exercises all seven generational hardening acceptance criteria end-to-end using
real temp directories, real subprocesses, real loopback HTTP/1.1 servers, real
OS file locks, real stdlib-built wheels, and real CLI/server entrypoints.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import http.server
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
import pytest
from auraseed.mvenv.manager import MvenvManager
from auraseed.provision.backend import (
    IndexSpec,
    PackageBackend,
    PackageBackendError,
    PipBackend,
    UvBackend,
    discover_uv_binary,
    probe_uv_binary,
)
from auraseed.provision.resolver import IndexResolver

from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.autostart import write_windowless_pyw_launcher
from aurasprout.installer.doctor import doctor_exit_code, run_doctor
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.mvenv_graph import compute_relink_drift
from aurasprout.installer.registry import InstalledAppRecord
from aurasprout.launcher_preflight import (
    compute_editable_deps_sha256,
    deps_stamp_path,
    write_deps_stamp_atomic,
)
from aurasprout.ui.server import ManagementServerState, SproutManagementServer

REPO_ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT_PATH = REPO_ROOT / "src" / "aurasprout" / "launcher_preflight.py"
STATIC_DIR = REPO_ROOT / "src" / "aurasprout" / "ui" / "static"
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
BINARY_SUFFIXES = frozenset({".exe", ".dll", ".so", ".whl", ".pyd"})


def _is_full_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(HEX_DIGEST_RE.match(value))


def _norm_module_name(dist_name: str) -> str:
    return re.sub(r"[-_.]+", "_", dist_name.strip()).lower()


def _build_wheel(
    wheelhouse: Path,
    dist_name: str,
    version: str = "0.1.0",
    *,
    requires_dist: Sequence[str] = (),
    marker_value: str = "OK",
) -> Path:
    """Build a valid pure-Python wheel strictly using Python stdlib ``zipfile``."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    mod_name = _norm_module_name(dist_name)
    whl_path = wheelhouse / f"{mod_name}-{version}-py3-none-any.whl"
    dist_info = f"{mod_name}-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
    ]
    for dep in requires_dist:
        meta_lines.append(f"Requires-Dist: {dep}")
    files: Dict[str, bytes] = {
        f"{mod_name}/__init__.py": (
            f"VERSION = {version!r}\nMARKER = {marker_value!r}\n"
        ).encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(meta_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: aurasprout-adversarial-suite\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ).encode("utf-8"),
        f"{dist_info}/top_level.txt": f"{mod_name}\n".encode("utf-8"),
    }
    records: List[str] = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc_name, data in files.items():
            zf.writestr(arc_name, data)
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            records.append(f"{arc_name},sha256={digest},{len(data)}")
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))
    return whl_path


def _register_app(
    engine: SproutInstallerEngine,
    app_id: str,
    *,
    mvenv_name: str,
    version: str = "1.0.0",
    pyproject_deps: Optional[List[str]] = None,
    manifest_smoke: Optional[List[str]] = None,
    python_path: str = "",
    mvenv_path: str = "",
    with_launchers: bool = False,
) -> InstalledAppRecord:
    install_root = engine.registry.apps_dir / app_id
    version_dir = install_root / "versions" / version
    src_dir = version_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    manifest_dict: Dict[str, Any] = {
        "appId": app_id,
        "name": app_id,
        "version": version,
        "distribution": {
            "managedVenvName": mvenv_name,
            "entrypointCommand": f"-m {_norm_module_name(app_id)}",
        },
    }
    if manifest_smoke is not None:
        manifest_dict["smokeImports"] = list(manifest_smoke)
    (version_dir / "app.manifest.json").write_text(
        json.dumps(manifest_dict, indent=2), encoding="utf-8"
    )

    if pyproject_deps is not None:
        deps_toml = ", ".join(json.dumps(dep) for dep in pyproject_deps)
        (src_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{app_id}"\nversion = "{version}"\n'
            f"dependencies = [{deps_toml}]\n",
            encoding="utf-8",
        )

    launchers = {"bat": str(install_root / f"launch-{app_id}.bat")} if with_launchers else {}
    rec = InstalledAppRecord(
        app_id=app_id,
        name=app_id,
        version=version,
        install_path=str(install_root),
        mvenv_name=mvenv_name,
        mvenv_path=mvenv_path,
        python_path=python_path,
        source_path=str(src_dir),
        launchers=launchers,
    )
    engine.registry.register(rec)
    return rec


def _require_uv_binary() -> Path:
    uv_bin = discover_uv_binary()
    assert uv_bin is not None, (
        "Expected a real runnable uv binary in the test environment (no skip allowed)."
    )
    probed, _version, warning = probe_uv_binary(uv_bin)
    assert probed is not None, f"Discovered uv binary failed execution probe: {warning}"
    return probed


def _make_backend(backend_kind: str, tmp_path: Path, *, cache_name: str = "uv-cache") -> PackageBackend:
    if backend_kind == "uv":
        return UvBackend(_require_uv_binary(), cache_dir=tmp_path / cache_name)
    if backend_kind == "pip":
        return PipBackend(python_exe=Path(sys.executable))
    raise AssertionError(f"Unsupported backend_kind: {backend_kind!r}")


def _make_offline_engine(
    tmp_path: Path, backend_kind: str = "pip"
) -> Tuple[SproutInstallerEngine, MvenvManager]:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(
        tmp_path / "mvenvs",
        backend=_make_backend(backend_kind, tmp_path),
    )
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    return engine, mvenv_mgr


def _probe_import(
    python_exe: str | Path, module_name: str, expr: str = ""
) -> subprocess.CompletedProcess[str]:
    code = f"import {module_name}"
    if expr:
        code = f"{code}; print({expr})"
    return subprocess.run(
        [str(python_exe), "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _child_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    if extra:
        env.update(extra)
    return env


def _force_writable_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            target = Path(dirpath) / name
            try:
                os.chmod(target, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
            except OSError:
                pass
        for name in filenames:
            target = Path(dirpath) / name
            try:
                os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Criterion 1: Zero Silent Crash Under .pyw & Visible Tee Self-Heal Contract
# ---------------------------------------------------------------------------


def test_criterion1_pyw_crash_logging_and_inline_fallback(tmp_path: Path) -> None:
    env = _child_env(
        {
            "AURASPROUT_NO_DIALOG": "1",
            "CI": "1",
            "AURASPROUT_SKIP_SELF_HEAL": "1",
        }
    )

    # Case A: Real preflight module present, target module missing
    log_a = tmp_path / "logs" / "desktop-preflight.log"
    pyw_a = write_windowless_pyw_launcher(
        pyw_path=tmp_path / "launch-missing.pyw",
        python_exe=Path(sys.executable),
        entry_command="-m aurasprout_adv_missing_target_mod",
        mvenv_root=tmp_path,
        log_path=log_a,
        preflight_path=PREFLIGHT_PATH,
    )
    proc_a = subprocess.run(
        [sys.executable, str(pyw_a)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_a.returncode != 0
    assert log_a.is_file()
    text_a = log_a.read_text(encoding="utf-8")
    assert "Traceback" in text_a
    assert "ImportError" in text_a or "ModuleNotFoundError" in text_a
    assert "aurasprout_adv_missing_target_mod" in text_a
    assert f"executable={sys.executable}" in text_a
    assert f"prefix={sys.prefix}" in text_a

    # Case B: Missing preflight_path triggers inline BaseException crash report
    log_b = tmp_path / "logs" / "desktop-missing-preflight.log"
    pyw_b = write_windowless_pyw_launcher(
        pyw_path=tmp_path / "launch-inline-missing.pyw",
        python_exe=Path(sys.executable),
        entry_command="-m aurasprout_adv_inline_missing_mod",
        mvenv_root=tmp_path,
        log_path=log_b,
        preflight_path=tmp_path / "no_such_preflight.py",
    )
    proc_b = subprocess.run(
        [sys.executable, str(pyw_b)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_b.returncode != 0
    assert log_b.is_file()
    text_b = log_b.read_text(encoding="utf-8")
    assert "Traceback" in text_b
    assert "ImportError" in text_b or "ModuleNotFoundError" in text_b
    assert "aurasprout_adv_inline_missing_mod" in text_b
    assert f"executable={sys.executable}" in text_b
    assert f"prefix={sys.prefix}" in text_b

    # Case C: Corrupt preflight_path triggers inline BaseException crash report
    corrupt_pf = tmp_path / "corrupt_preflight.py"
    corrupt_pf.write_text("def broken(:\n    return 1\n", encoding="utf-8")
    log_c = tmp_path / "logs" / "desktop-corrupt-preflight.log"
    pyw_c = write_windowless_pyw_launcher(
        pyw_path=tmp_path / "launch-inline-corrupt.pyw",
        python_exe=Path(sys.executable),
        entry_command="-m aurasprout_adv_unreachable_mod",
        mvenv_root=tmp_path,
        log_path=log_c,
        preflight_path=corrupt_pf,
    )
    proc_c = subprocess.run(
        [sys.executable, str(pyw_c)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_c.returncode != 0
    assert log_c.is_file()
    text_c = log_c.read_text(encoding="utf-8")
    assert "Traceback" in text_c
    assert "SyntaxError" in text_c
    assert f"executable={sys.executable}" in text_c
    assert f"prefix={sys.prefix}" in text_c


def test_criterion1_tee_sync_atomicity_and_create_new_console_contract(tmp_path: Path) -> None:
    log_file = tmp_path / "tee.log"
    stamp_file = tmp_path / ".aurasprout-deps.sha256"
    digest_new = "a" * 64
    digest_old = "b" * 64

    # Failing child must tee output to stdout AND log, and never create stamp
    fail_proc = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PATH),
            "--tee-sync",
            "--log",
            str(log_file),
            "--stamp",
            str(stamp_file),
            "--hash",
            digest_new,
            "--",
            sys.executable,
            "-c",
            "import sys; print('sync boom'); sys.exit(1)",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert fail_proc.returncode == 1
    assert "sync boom" in fail_proc.stdout
    assert "sync boom" in log_file.read_text(encoding="utf-8")
    assert not stamp_file.exists()

    # Failing child must also never overwrite an existing stamp
    stamp_file.write_text(digest_old + "\n", encoding="utf-8")
    fail_again = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PATH),
            "--tee-sync",
            "--log",
            str(log_file),
            "--stamp",
            str(stamp_file),
            "--hash",
            digest_new,
            "--",
            sys.executable,
            "-c",
            "import sys; print('second boom'); sys.exit(1)",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert fail_again.returncode == 1
    assert "second boom" in fail_again.stdout
    assert "second boom" in log_file.read_text(encoding="utf-8")
    assert stamp_file.read_text(encoding="utf-8").strip() == digest_old

    # Succeeding child tees output and writes stamp atomically
    ok_proc = subprocess.run(
        [
            sys.executable,
            str(PREFLIGHT_PATH),
            "--tee-sync",
            "--log",
            str(log_file),
            "--stamp",
            str(stamp_file),
            "--hash",
            digest_new,
            "--",
            sys.executable,
            "-c",
            "print('sync complete')",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ok_proc.returncode == 0
    assert "sync complete" in ok_proc.stdout
    assert "sync complete" in log_file.read_text(encoding="utf-8")
    assert stamp_file.read_text(encoding="utf-8") == digest_new + "\n"

    # AST contract check: trigger_visible_self_heal passes CREATE_NEW_CONSOLE without PIPE
    tree = ast.parse(PREFLIGHT_PATH.read_text(encoding="utf-8"))
    fn_node = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "trigger_visible_self_heal"
    )
    run_kwargs_dict: Optional[ast.Dict] = None
    sets_creationflags = False
    subproc_calls: List[ast.Call] = []
    for node in ast.walk(fn_node):
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "run_kwargs"
            and isinstance(node.value, ast.Dict)
        ):
            run_kwargs_dict = node.value
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "run_kwargs":
                    if isinstance(node.value, ast.Dict):
                        run_kwargs_dict = node.value
                elif (
                    isinstance(tgt, ast.Subscript)
                    and isinstance(tgt.value, ast.Name)
                    and tgt.value.id == "run_kwargs"
                    and isinstance(tgt.slice, ast.Constant)
                    and tgt.slice.value == "creationflags"
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "_CREATE_NEW_CONSOLE"
                ):
                    sets_creationflags = True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
            and node.func.attr == "run"
        ):
            subproc_calls.append(node)

    assert sets_creationflags, "trigger_visible_self_heal must set creationflags=_CREATE_NEW_CONSOLE"
    assert run_kwargs_dict is not None, "run_kwargs dict literal missing"
    kv_map = {
        k.value: v
        for k, v in zip(run_kwargs_dict.keys, run_kwargs_dict.values)
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    }
    assert isinstance(kv_map.get("stdout"), ast.Constant) and kv_map["stdout"].value is None
    assert isinstance(kv_map.get("stderr"), ast.Constant) and kv_map["stderr"].value is None
    assert len(subproc_calls) == 1
    for kw in subproc_calls[0].keywords:
        if kw.arg in ("stdout", "stderr"):
            assert isinstance(kw.value, ast.Constant) and kw.value.value is None
        if kw.arg == "capture_output":
            assert isinstance(kw.value, ast.Constant) and kw.value.value is False


# ---------------------------------------------------------------------------
# Criterion 2: AST Stdlib Purity & < 10 ms Steady-State Drift Check
# ---------------------------------------------------------------------------


def test_criterion2_preflight_stdlib_purity_and_sub_10ms_drift_check(tmp_path: Path) -> None:
    source = PREFLIGHT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(PREFLIGHT_PATH))

    imported_roots: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.append(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Relative import forbidden in launcher_preflight.py: {node}"
            assert node.module is not None
            imported_roots.append(node.module.split(".")[0])

    assert imported_roots
    non_stdlib = sorted(
        {name for name in imported_roots if name not in sys.stdlib_module_names}
    )
    assert non_stdlib == [], f"Non-stdlib imports in launcher_preflight.py: {non_stdlib}"
    assert "auraseed" not in imported_roots
    assert "aurasprout" not in imported_roots

    # Write realistic pyproject.toml and matching stamp in temp prefix
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "adv-sample"\nversion = "0.4.0"\n'
        'dependencies = ["httpx>=0.27", "pydantic>=2.6", "pyyaml>=6.0"]\n',
        encoding="utf-8",
    )
    prefix = tmp_path / "venv-prefix"
    expected = compute_editable_deps_sha256(pyproject)
    assert _is_full_sha256_hex(expected)
    stamp = write_deps_stamp_atomic(expected, prefix=prefix)
    assert stamp == deps_stamp_path(prefix)

    # Warm up once, then measure median of 3 steady-state hash + stamp comparisons
    _ = compute_editable_deps_sha256(pyproject) == stamp.read_text(encoding="utf-8").strip().lower()
    timings_ms: List[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        recorded = stamp.read_text(encoding="utf-8").strip().lower()
        recomputed = compute_editable_deps_sha256(pyproject)
        ok = len(recorded) == 64 and recorded == recomputed
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert ok is True
        timings_ms.append(elapsed_ms)

    timings_ms.sort()
    median_ms = timings_ms[1]
    assert median_ms < 10.0, f"Steady-state drift check took {median_ms:.3f} ms (limit < 10 ms)"

    with pytest.raises(ValueError, match="64-char"):
        write_deps_stamp_atomic("deadbeef", prefix=prefix)


# ---------------------------------------------------------------------------
# Criterion 3: Zero Orphaned Transitives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["uv", "pip"])
def test_criterion3_generational_rebuild_prunes_orphaned_transitives(
    tmp_path: Path, backend_kind: str
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_wheel(wheelhouse, "adv-sprout-a", "0.1.0", marker_value="A1")
    _build_wheel(wheelhouse, "adv-b-only-dep", "0.1.0", marker_value="BDEP")
    _build_wheel(
        wheelhouse,
        "adv-sprout-b",
        "0.1.0",
        requires_dist=["adv-b-only-dep==0.1.0"],
        marker_value="B1",
    )

    engine, mvenv_mgr = _make_offline_engine(tmp_path, backend_kind=backend_kind)
    _register_app(
        engine,
        "adv-sprout-a",
        mvenv_name="adv-shared",
        pyproject_deps=["adv-sprout-a==0.1.0"],
        manifest_smoke=["adv_sprout_a"],
    )
    _register_app(
        engine,
        "adv-sprout-b",
        mvenv_name="adv-shared",
        pyproject_deps=["adv-sprout-b==0.1.0"],
        manifest_smoke=["adv_sprout_b"],
    )

    gen1 = engine.sync_mvenv_generational(
        "adv-shared",
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    assert gen1["action"] == "created"
    assert _is_full_sha256_hex(gen1["lock_sha256"])
    assert _probe_import(gen1["python_path"], "adv_sprout_a").returncode == 0
    assert _probe_import(gen1["python_path"], "adv_sprout_b").returncode == 0
    assert _probe_import(gen1["python_path"], "adv_b_only_dep").returncode == 0
    assert compute_relink_drift(engine.registry, mvenv_mgr, "adv-shared") == 0

    # Rebuild Gen 2 with App A only -> transitive dep from App B must be completely absent
    engine.registry.unregister("adv-sprout-b")
    gen2 = engine.sync_mvenv_generational(
        "adv-shared",
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
        retain_retired_count=1,
    )
    assert gen2["generation_id"] != gen1["generation_id"]
    assert _is_full_sha256_hex(gen2["lock_sha256"])
    assert _probe_import(gen2["python_path"], "adv_sprout_a").returncode == 0

    dep_probe = _probe_import(gen2["python_path"], "adv_b_only_dep")
    assert dep_probe.returncode != 0
    assert "ModuleNotFoundError" in dep_probe.stderr
    b_probe = _probe_import(gen2["python_path"], "adv_sprout_b")
    assert b_probe.returncode != 0
    assert "ModuleNotFoundError" in b_probe.stderr

    reg = mvenv_mgr.list_generations("adv-shared")
    assert reg is not None
    assert reg.active_generation_id == gen2["generation_id"]
    assert reg.generations[gen1["generation_id"]].state == "retired"
    assert compute_relink_drift(engine.registry, mvenv_mgr, "adv-shared") == 0


# ---------------------------------------------------------------------------
# Criterion 4: Conflict Safety, Smoke Gate, Transactional Relink & Drift
# ---------------------------------------------------------------------------


class _FailingRelinkEngine(SproutInstallerEngine):
    """Real subclass that aborts relinking a chosen app for a non-prior generation."""

    def __init__(self, *args: Any, fail_app_id: str, safe_gen_fragment: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fail_app_id = fail_app_id
        self.safe_gen_fragment = safe_gen_fragment
        self.relink_trace: List[Tuple[str, str]] = []

    def relink_app(
        self,
        app_id: str,
        target_mvenv: str,
        *,
        generation_path: Optional[Path] = None,
    ) -> InstalledAppRecord:
        gen_str = str(generation_path or "")
        self.relink_trace.append((app_id, gen_str))
        if (
            app_id == self.fail_app_id
            and generation_path is not None
            and self.safe_gen_fragment not in gen_str
        ):
            raise RuntimeError(f"induced relink failure for {app_id}")
        return super().relink_app(
            app_id, target_mvenv, generation_path=generation_path
        )


@pytest.mark.parametrize("backend_kind", ["uv", "pip"])
def test_criterion4_conflict_smoke_gate_transactional_relink_rollback_and_drift(
    tmp_path: Path, backend_kind: str
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_wheel(wheelhouse, "adv-core", "1.0.0", marker_value="CORE1")
    _build_wheel(wheelhouse, "adv-core", "2.0.0", marker_value="CORE2")
    _build_wheel(wheelhouse, "adv-app-x", "1.0.0", requires_dist=["adv-core==1.0.0"])
    _build_wheel(wheelhouse, "adv-app-y", "1.0.0", requires_dist=["adv-core==2.0.0"])

    engine, mvenv_mgr = _make_offline_engine(tmp_path, backend_kind=backend_kind)
    _register_app(
        engine,
        "adv-app-a",
        mvenv_name="adv-tx",
        pyproject_deps=["adv-core==1.0.0"],
    )
    _register_app(
        engine,
        "adv-app-b",
        mvenv_name="adv-tx",
        pyproject_deps=["adv-core==1.0.0"],
    )

    gen1 = engine.sync_mvenv_generational(
        "adv-tx",
        requirements=["adv-core==1.0.0"],
        apps=["adv-app-a", "adv-app-b"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    gen1_id = gen1["generation_id"]
    gen1_py = gen1["python_path"]
    assert _probe_import(gen1_py, "adv_core", "adv_core.VERSION").stdout.strip() == "1.0.0"

    # (a) Cross-app version conflict fails at compile time with active generation untouched
    with pytest.raises(PackageBackendError):
        engine.sync_mvenv_generational(
            "adv-tx",
            requirements=["adv-app-x==1.0.0", "adv-app-y==1.0.0"],
            apps=["adv-app-a", "adv-app-b"],
            wheelhouse=wheelhouse,
            offline=True,
            base_python=sys.executable,
        )
    reg_after_conflict = mvenv_mgr.list_generations("adv-tx")
    assert reg_after_conflict is not None
    assert reg_after_conflict.active_generation_id == gen1_id
    assert list(reg_after_conflict.generations.keys()) == [gen1_id]

    # (b) Failing smoke_imports marks candidate failed with active generation untouched
    with pytest.raises(PackageBackendError, match="Smoke import"):
        engine.sync_mvenv_generational(
            "adv-tx",
            requirements=["adv-core==2.0.0"],
            apps=["adv-app-a", "adv-app-b"],
            smoke_imports=["nonexistent_adv_smoke_gate_module"],
            wheelhouse=wheelhouse,
            offline=True,
            base_python=sys.executable,
        )
    reg_after_smoke = mvenv_mgr.list_generations("adv-tx")
    assert reg_after_smoke is not None
    assert reg_after_smoke.active_generation_id == gen1_id
    assert any(
        g.state in ("failed", "tombstoned")
        for gid, g in reg_after_smoke.generations.items()
        if gid != gen1_id
    )

    # (c) Mid-promotion relink failure on app-b triggers compensating on_relink for app-a
    failing_engine = _FailingRelinkEngine(
        paths=engine.paths,
        mvenv_manager=mvenv_mgr,
        registry=engine.registry,
        fail_app_id="adv-app-b",
        safe_gen_fragment=gen1_id,
    )
    with pytest.raises(RuntimeError, match="induced relink failure for adv-app-b"):
        failing_engine.sync_mvenv_generational(
            "adv-tx",
            requirements=["adv-core==2.0.0"],
            apps=["adv-app-a", "adv-app-b"],
            wheelhouse=wheelhouse,
            offline=True,
            base_python=sys.executable,
        )
    # Trace proves adv-app-a was relinked to candidate, adv-app-b failed, then both compensated to gen1
    assert any(a == "adv-app-a" and gen1_id not in p for a, p in failing_engine.relink_trace)
    assert any(a == "adv-app-a" and gen1_id in p for a, p in failing_engine.relink_trace)
    reg_after_tx = mvenv_mgr.list_generations("adv-tx")
    assert reg_after_tx is not None
    assert reg_after_tx.active_generation_id == gen1_id
    assert engine.registry.get("adv-app-a").python_path == gen1_py  # type: ignore[union-attr]
    assert engine.registry.get("adv-app-b").python_path == gen1_py  # type: ignore[union-attr]
    assert compute_relink_drift(engine.registry, mvenv_mgr, "adv-tx") == 0

    # (d) Clean Gen 2 build then rollback restores retired Gen 1 and updates bound app python_path
    gen2 = engine.sync_mvenv_generational(
        "adv-tx",
        requirements=["adv-core==2.0.0"],
        apps=["adv-app-a", "adv-app-b"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
        retain_retired_count=1,
    )
    gen2_id = gen2["generation_id"]
    gen2_py = gen2["python_path"]
    assert gen2_id != gen1_id
    assert _probe_import(gen2_py, "adv_core", "adv_core.VERSION").stdout.strip() == "2.0.0"

    rolled = engine.rollback_mvenv("adv-tx")
    assert rolled["action"] == "rolled_back"
    assert rolled["generation_id"] == gen1_id
    assert engine.registry.get("adv-app-a").python_path == gen1_py  # type: ignore[union-attr]
    assert engine.registry.get("adv-app-b").python_path == gen1_py  # type: ignore[union-attr]
    assert compute_relink_drift(engine.registry, mvenv_mgr, "adv-tx") == 0

    # (e) Manually pointing app-a at retired Gen 2 triggers relink_drift == 1 and doctor exit 1
    stale_a = engine.registry.get("adv-app-a")
    assert stale_a is not None
    stale_a.python_path = gen2_py
    engine.registry.register(stale_a)

    report = run_doctor(
        paths=engine.paths,
        mvenv_manager=mvenv_mgr,
        registry=engine.registry,
        offline=True,
    )
    tx_prof = next(p for p in report.profiles if p["profile_name"] == "adv-tx")
    assert tx_prof["relink_drift"] == 1
    assert doctor_exit_code(report) == 1


# ---------------------------------------------------------------------------
# Criterion 5: Cross-Process Lock Resilience & Read-Only Tombstone GC
# ---------------------------------------------------------------------------


def test_criterion5_cross_process_lock_contention_and_readonly_tombstone_gc(
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_wheel(wheelhouse, "adv-gc-pkg", "1.0.0")
    engine, mvenv_mgr = _make_offline_engine(tmp_path)

    engine.sync_mvenv_generational(
        "adv-gc",
        requirements=["adv-gc-pkg==1.0.0"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    lock_file = mvenv_mgr.root_path / "adv-gc" / ".profile.lock"

    holder_script = (
        "import os, sys\n"
        f"lock_path = {str(lock_file)!r}\n"
        "fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "if os.fstat(fd).st_size == 0:\n"
        "    os.lseek(fd, 0, os.SEEK_SET)\n"
        "    os.write(fd, b'0')\n"
        "os.lseek(fd, 0, os.SEEK_SET)\n"
        "if os.name == 'nt':\n"
        "    import msvcrt\n"
        "    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)\n"
        "else:\n"
        "    import fcntl\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "sys.stdout.write('LOCKED\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n"
        "os.lseek(fd, 0, os.SEEK_SET)\n"
        "if os.name == 'nt':\n"
        "    import msvcrt\n"
        "    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)\n"
        "else:\n"
        "    import fcntl\n"
        "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "os.close(fd)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        ready = holder.stdout.readline().strip()
        assert ready == "LOCKED", f"Lock holder failed: {holder.stderr.read() if holder.stderr else ''}"

        t0 = time.perf_counter()
        busy_results = engine.gc_mvenvs("adv-gc", blocking=False)
        elapsed_s = time.perf_counter() - t0
        assert len(busy_results) == 1
        assert busy_results[0]["profile_name"] == "adv-gc"
        assert busy_results[0]["skipped_busy"] is True
        assert elapsed_s < 2.0
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=10)

    # Create a tombstoned generation containing a read-only file and confirm GC deletes it cleanly
    profile_dir = mvenv_mgr.root_path / "adv-gc"
    tomb_id = "gen-0099-readonly"
    tomb_dir = profile_dir / tomb_id
    tomb_dir.mkdir(parents=True, exist_ok=True)
    ro_file = tomb_dir / "locked_readonly.txt"
    ro_file.write_text("readonly tombstone artifact", encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)

    reg_path = profile_dir / "registry.json"
    reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
    reg_data["generations"][tomb_id] = {
        "generation_id": tomb_id,
        "path": str(tomb_dir),
        "state": "tombstoned",
        "lock_sha256": "f" * 64,
        "apps": [],
        "backend": "pip",
        "index_source": "local_wheelhouse",
        "created_at_ms": 1,
        "promoted_at_ms": None,
        "retired_at_ms": None,
        "gc_deferred": False,
        "last_gc_error": None,
        "hash_enforced": True,
        "lock_mode": "pip-hashed",
    }
    reg_path.write_text(json.dumps(reg_data, indent=2), encoding="utf-8")

    try:
        gc_res = engine.gc_mvenvs("adv-gc", blocking=True)
        assert len(gc_res) == 1
        assert gc_res[0]["skipped_busy"] is False
        assert tomb_id in gc_res[0]["deleted"]
        assert not tomb_dir.exists()
        after_data = json.loads(reg_path.read_text(encoding="utf-8"))
        assert tomb_id not in after_data["generations"]
    finally:
        _force_writable_tree(tomb_dir)


# ---------------------------------------------------------------------------
# Criterion 6: Loopback PEP 503 Tampered Wheel Rejection & Stale Gateway Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_kind", ["uv", "pip"])
def test_criterion6_loopback_pep503_tampered_wheel_and_stale_gateway(
    tmp_path: Path, backend_kind: str
) -> None:
    whl_dir = tmp_path / "source_wheels"
    whl_path = _build_wheel(whl_dir, "adv-hash-pkg", "1.0.0", marker_value="GENUINE")
    raw_bytes = whl_path.read_bytes()
    orig_sha = hashlib.sha256(raw_bytes).hexdigest()
    state: Dict[str, Any] = {
        "wheel_name": whl_path.name,
        "wheel_bytes": raw_bytes,
        "include_html_hash": True,
    }

    class _Pep503Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_HEAD(self) -> None:
            self._handle_request(send_body=False)

        def do_GET(self) -> None:
            self._handle_request(send_body=True)

        def _handle_request(self, *, send_body: bool) -> None:
            wname = state["wheel_name"]
            if self.path in ("/simple", "/simple/"):
                body = (
                    '<!DOCTYPE html><html><body>'
                    '<a href="adv-hash-pkg/">adv-hash-pkg</a>'
                    "</body></html>"
                ).encode("utf-8")
                self._respond(200, "text/html; charset=utf-8", body, send_body=send_body)
                return
            if self.path in ("/simple/adv-hash-pkg", "/simple/adv-hash-pkg/"):
                frag = f"#sha256={orig_sha}" if state["include_html_hash"] else ""
                body = (
                    "<!DOCTYPE html><html><body>"
                    f'<a href="/wheels/{wname}{frag}">{wname}</a>'
                    "</body></html>"
                ).encode("utf-8")
                self._respond(200, "text/html; charset=utf-8", body, send_body=send_body)
                return
            if self.path == f"/wheels/{wname}":
                payload = state["wheel_bytes"]
                self._respond(200, "application/octet-stream", payload, send_body=send_body)
                return
            if self.path in ("/plain", "/plain/"):
                self._respond(200, "text/plain; charset=utf-8", b"not a pep503 index", send_body=send_body)
                return
            self._respond(404, "text/plain; charset=utf-8", b"not found", send_body=send_body)

        def _respond(
            self, code: int, content_type: str, body: bytes, *, send_body: bool = True
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if send_body:
                self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pep503Handler)
    httpd.daemon_threads = True
    port = int(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        index_url = f"http://127.0.0.1:{port}/simple/"
        index_spec = IndexSpec(
            source="grid_gateway",
            index_url=index_url,
            trusted_hosts=("127.0.0.1",),
        )
        backend = _make_backend(backend_kind, tmp_path, cache_name="uv-cache-compile")
        compiled = backend.compile_lock(
            ["adv-hash-pkg==1.0.0"],
            index=index_spec,
            include_hashes=True,
        )
        assert compiled.hash_enforced is True
        assert f"--hash=sha256:{orig_sha}" in compiled.lock_content
        lock_file = tmp_path / "profile.lock"
        lock_file.write_text(compiled.lock_content, encoding="utf-8")

        # Flip 1 byte in the served wheel bytes and remove HTML fragment so lockfile hash enforces
        tampered = bytearray(raw_bytes)
        tampered[len(tampered) // 2] ^= 0x01
        state["wheel_bytes"] = bytes(tampered)
        state["include_html_hash"] = False

        sync_backend = _make_backend(backend_kind, tmp_path, cache_name="uv-cache-sync")
        fresh_venv = tmp_path / "fresh_venv"
        venv_py = sync_backend.create_venv(fresh_venv)
        with pytest.raises(PackageBackendError):
            sync_backend.sync_lock(
                fresh_venv,
                lock_file,
                index=index_spec,
                require_hashes=True,
            )
        probe = _probe_import(venv_py, "adv_hash_pkg")
        assert probe.returncode != 0
        assert "ModuleNotFoundError" in probe.stderr

        # Stale gateway.json returning 200 text/plain must be rejected by IndexResolver
        beacon_file = tmp_path / "gateway.json"
        beacon_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "simple_index_url": f"http://127.0.0.1:{port}/plain/",
                }
            ),
            encoding="utf-8",
        )
        fallback_wh = tmp_path / "fallback_wh"
        fallback_wh.mkdir()
        resolver_with_wh = IndexResolver(
            local_wheelhouse=fallback_wh,
            beacon_path=beacon_file,
            offline=True,
            connect_timeout_s=1.0,
            total_timeout_s=2.0,
        )
        resolved = resolver_with_wh.resolve(force_probe=True)
        assert resolved.source == "local_wheelhouse"
        assert any("non-PEP503" in w for w in resolved.warnings)

        resolver_no_wh = IndexResolver(
            local_wheelhouse=None,
            beacon_path=beacon_file,
            offline=True,
            connect_timeout_s=1.0,
            total_timeout_s=2.0,
        )
        with pytest.raises(RuntimeError, match="non-PEP503"):
            resolver_no_wh.resolve(force_probe=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Criterion 7: Zero-Binary Git Guard, Doctor Wire Parity & Rule 18 Telemetry
# ---------------------------------------------------------------------------


def test_criterion7_zero_binaries_doctor_wire_parity_audit_compat_and_no_cdn(
    tmp_path: Path,
) -> None:
    # 1. Zero tracked binary artifacts in git
    ls_proc = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    tracked_binaries = [
        line.strip()
        for line in ls_proc.stdout.splitlines()
        if Path(line.strip()).suffix.lower() in BINARY_SUFFIXES
    ]
    assert tracked_binaries == [], f"Tracked binary files found: {tracked_binaries}"

    # 2. Zero external HTTP(S) CDN references in ui/static
    ext_ref_re = re.compile(r"""(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE)
    cdn_hits: List[str] = []
    for asset in sorted(STATIC_DIR.iterdir()):
        if asset.is_file() and asset.suffix.lower() in {".html", ".js", ".css"}:
            text = asset.read_text(encoding="utf-8", errors="ignore")
            for match in ext_ref_re.finditer(text):
                cdn_hits.append(f"{asset.name}:{match.group(0)}")
    assert cdn_hits == [], f"External CDN URLs found in ui/static: {cdn_hits}"

    # 3. Build a real generational profile using discovered uv backend so telemetry & doctor match
    prev_uv_cache_dir = os.environ.get("UV_CACHE_DIR")
    os.environ["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
    try:
        wheelhouse = tmp_path / "wheelhouse"
        _build_wheel(wheelhouse, "adv-doc-pkg", "1.0.0")
        engine, mvenv_mgr = _make_offline_engine(tmp_path, backend_kind="uv")
        _register_app(
            engine,
            "adv-doc-app",
            mvenv_name="adv-doc-prof",
            pyproject_deps=["adv-doc-pkg==1.0.0"],
        )
        gen1 = engine.sync_mvenv_generational(
            "adv-doc-prof",
            wheelhouse=wheelhouse,
            offline=True,
            base_python=sys.executable,
        )
        profile_dir = mvenv_mgr.root_path / "adv-doc-prof"
        registry_doc = json.loads((profile_dir / "registry.json").read_text(encoding="utf-8"))
        gen_id = gen1["generation_id"]
        gen_entry = registry_doc["generations"][gen_id]
        receipt_doc = json.loads(
            (profile_dir / gen_id / ".generation.json").read_text(encoding="utf-8")
        )
        for doc in (gen_entry, receipt_doc):
            assert _is_full_sha256_hex(doc["lock_sha256"])
            assert type(doc["created_at_ms"]) is int and doc["created_at_ms"] > 0
            assert type(doc["promoted_at_ms"]) is int and doc["promoted_at_ms"] > 0
            assert doc["retired_at_ms"] is None or type(doc["retired_at_ms"]) is int

        # 4. Run real CLI `aurasprout doctor --offline --json` and live SproutManagementServer
        env = _child_env(
            {
                "AURASEED_MVENV_ROOT": str(mvenv_mgr.root_path),
                "AURASPROUT_CELL_ROOT": str(engine.paths.cell_root),
                "AURASPROUT_HOME": str(engine.paths.user_root),
                "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            }
        )
        cli_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "aurasprout",
                "--cell-root",
                str(engine.paths.cell_root),
                "--user-root",
                str(engine.paths.user_root),
                "doctor",
                "--offline",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert cli_proc.returncode in (0, 1), cli_proc.stderr
        cli_doc = json.loads(cli_proc.stdout)

        state = ManagementServerState(
            paths=engine.paths,
            mvenv_manager=mvenv_mgr,
            registry=engine.registry,
        )
        with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
            with httpx.Client(base_url=srv.base_url, timeout=60.0) as client:
                auth_resp = client.post(
                    "/api/v1/auth/session", json={"token": srv.bootstrap_token}
                )
                assert auth_resp.status_code == 200
                csrf_token = auth_resp.json()["csrfToken"]
                doc_resp = client.get(
                    "/api/v1/runtimes/doctor?offline=true",
                    headers={"X-CSRF-Token": csrf_token},
                )
                assert doc_resp.status_code == 200
                api_doc = doc_resp.json()
    finally:
        if prev_uv_cache_dir is None:
            os.environ.pop("UV_CACHE_DIR", None)
        else:
            os.environ["UV_CACHE_DIR"] = prev_uv_cache_dir

    expected_top_keys = {"schema_version", "runtime", "profiles", "pip_audit"}
    assert set(cli_doc.keys()) == expected_top_keys
    assert set(api_doc.keys()) == expected_top_keys
    assert cli_doc["schema_version"] == 1
    assert api_doc["schema_version"] == 1

    # Rule 11 casing split: snake_case under runtime & profiles, camelCase under pip_audit
    expected_runtime_keys = {
        "backend_kind",
        "backend_path",
        "backend_version",
        "uv_cache_dir",
        "cache_same_volume",
        "active_index_source",
        "active_index_url",
        "editable_deps_hash_ok",
        "warnings",
    }
    assert set(cli_doc["runtime"].keys()) == expected_runtime_keys
    assert set(api_doc["runtime"].keys()) == expected_runtime_keys
    assert cli_doc["runtime"]["editable_deps_hash_ok"] is None or isinstance(
        cli_doc["runtime"]["editable_deps_hash_ok"], bool
    )
    assert cli_doc["runtime"]["backend_kind"] == "uv"
    assert api_doc["runtime"]["backend_kind"] == "uv"
    assert cli_doc["runtime"] == api_doc["runtime"]

    assert cli_doc["profiles"] == api_doc["profiles"]
    prof_entry = next(p for p in cli_doc["profiles"] if p["profile_name"] == "adv-doc-prof")
    assert set(prof_entry.keys()) == {
        "profile_name",
        "active_generation_id",
        "retired_count",
        "tombstoned_count",
        "gc_deferred_count",
        "relink_drift",
        "hash_enforced",
        "lock_mode",
    }
    assert prof_entry["relink_drift"] == 0

    for payload in (cli_doc["pip_audit"], api_doc["pip_audit"]):
        assert "catalogApps" in payload
        assert "scannedVenvs" in payload
        assert "catalog_apps" not in payload
        assert "scanned_venvs" not in payload
        assert set(payload["summary"].keys()) == {
            "totalFindings",
            "shadowCount",
            "managedCount",
            "scannedVenvCount",
            "catalogAppCount",
            "errorCount",
        }

    expected_rc = (
        1
        if (
            int(cli_doc["pip_audit"]["summary"]["shadowCount"]) > 0
            or sum(int(p.get("relink_drift") or 0) for p in cli_doc["profiles"]) > 0
            or cli_doc["runtime"]["editable_deps_hash_ok"] is False
        )
        else 0
    )
    assert cli_proc.returncode == expected_rc

    # 5. Backward-compatibility check for `aurasprout audit --json`
    audit_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "aurasprout",
            "--cell-root",
            str(engine.paths.cell_root),
            "--user-root",
            str(engine.paths.user_root),
            "audit",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert audit_proc.returncode in (0, 1), audit_proc.stderr
    audit_doc = json.loads(audit_proc.stdout)
    assert set(audit_doc.keys()) == {
        "findings",
        "catalogApps",
        "scannedVenvs",
        "errors",
        "cancelled",
        "summary",
    }
    assert audit_proc.returncode == (1 if audit_doc["summary"]["shadowCount"] > 0 else 0)
