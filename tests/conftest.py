import os
import shutil
import sys
from pathlib import Path

# Add tests/stubs and src to sys.path and PYTHONPATH so subprocesses and in-process tests resolve auragrid and aurasprout
TESTS_DIR = Path(__file__).resolve().parent
STUBS_DIR = TESTS_DIR / "stubs"
SPROUT_SRC = TESTS_DIR.parent / "src"
SEED_DIR = TESTS_DIR.parent.parent / "auraseed"

for p in (STUBS_DIR, SPROUT_SRC, SEED_DIR):
    if p.exists():
        p_str = str(p)
        if p_str not in sys.path:
            sys.path.insert(0, p_str)

# Prepend to os.environ["PYTHONPATH"] for any subprocesses spawned in tests
current_pythonpath = os.environ.get("PYTHONPATH", "")
paths_to_add = [str(p) for p in (STUBS_DIR, SPROUT_SRC, SEED_DIR) if p.exists()]
if current_pythonpath:
    paths_to_add.append(current_pythonpath)
os.environ["PYTHONPATH"] = os.pathsep.join(paths_to_add)

# Isolate test Start Menu shortcuts into a dedicated subfolder and remove it on session end
TEST_START_MENU_SUBFOLDER = f"AuraCore-Test-{os.getpid()}"
os.environ.setdefault("AURASPROUT_START_MENU_SUBFOLDER", TEST_START_MENU_SUBFOLDER)

# If auragrid is not installed, import stub into sys.modules
try:
    import auragrid  # noqa: F401
except ImportError:
    import tests.stubs.auragrid as auragrid_stub

    sys.modules["auragrid"] = auragrid_stub


def pytest_sessionfinish(session, exitstatus) -> None:
    """Clean up the isolated Start Menu subfolder created during test runs."""
    subfolder = os.environ.get("AURASPROUT_START_MENU_SUBFOLDER", "")
    if not subfolder.startswith("AuraCore-Test-"):
        return
    try:
        from auraseed.lifecycle import refresh_os_shell_cache, resolve_user_start_menu_dir

        sm_root = resolve_user_start_menu_dir()
        test_dir = sm_root / subfolder
        if test_dir.exists() and test_dir.is_dir():
            shutil.rmtree(test_dir, ignore_errors=True)
            refresh_os_shell_cache(sm_root)
    except OSError:
        return
