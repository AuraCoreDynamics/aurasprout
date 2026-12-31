"""Cross-platform OS Tray MAS & background catalog sync / update notifier for AuraSprout."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths, windowless_creationflags
from aurasprout.installer.autostart import configure_user_autostart, resolve_windowless_python
from aurasprout.installer.registry import InstalledAppsRegistry

_LOG = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_TRAY_SYNC_INTERVAL_SEC = 600.0


def _ver_key(ver_str: Optional[str]) -> Tuple[Tuple[int, str], ...]:
    parts: List[Tuple[int, str]] = []
    for tok in str(ver_str or "0").replace("-", ".").split("."):
        if tok.isdigit():
            parts.append((0, f"{int(tok):012d}"))
        else:
            parts.append((1, tok.lower()))
    return tuple(parts)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return False
            try:
                WAIT_TIMEOUT = 0x00000102
                res = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
                return res == WAIT_TIMEOUT
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class TraySettingsStore:
    """Manages persistent user preferences and sync state for the AuraSprout Tray MAS."""

    def __init__(self, paths: Optional[SproutPaths] = None) -> None:
        self.paths = paths or SproutPaths()
        self.settings_file = self.paths.user_root / "tray_settings.json"
        self.state_file = self.paths.user_root / "tray_state.json"
        self.pid_file = self.paths.user_root / "tray.pid"
        self._lock = threading.Lock()

    @staticmethod
    def default_settings() -> Dict[str, Any]:
        return {
            "autoStartOnDesktop": True,
            "autoStartOnLogin": False,
            "notificationsEnabled": True,
            "syncIntervalSec": DEFAULT_TRAY_SYNC_INTERVAL_SEC,
        }

    def load_settings(self) -> Dict[str, Any]:
        defaults = self.default_settings()
        with self._lock:
            if not self.settings_file.is_file():
                return defaults
            try:
                raw = json.loads(self.settings_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    defaults.update(
                        {
                            "autoStartOnDesktop": bool(
                                raw.get("autoStartOnDesktop", defaults["autoStartOnDesktop"])
                            ),
                            "autoStartOnLogin": bool(
                                raw.get("autoStartOnLogin", defaults["autoStartOnLogin"])
                            ),
                            "notificationsEnabled": bool(
                                raw.get("notificationsEnabled", defaults["notificationsEnabled"])
                            ),
                            "syncIntervalSec": max(
                                10.0,
                                float(raw.get("syncIntervalSec", defaults["syncIntervalSec"])),
                            ),
                        }
                    )
            except Exception as exc:
                _LOG.debug("Failed reading tray settings %s: %s", self.settings_file, exc)
            return defaults

    def save_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        current = self.load_settings()
        for key in ("autoStartOnDesktop", "autoStartOnLogin", "notificationsEnabled"):
            if key in updates and updates[key] is not None:
                current[key] = bool(updates[key])
        if "syncIntervalSec" in updates and updates["syncIntervalSec"] is not None:
            current["syncIntervalSec"] = max(10.0, float(updates["syncIntervalSec"]))

        with self._lock:
            self.settings_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.settings_file.with_name(f"{self.settings_file.name}.tmp")
            tmp.write_text(json.dumps(current, indent=2), encoding="utf-8")
            os.replace(tmp, self.settings_file)
        return current

    def load_state(self) -> Dict[str, Any]:
        default_state: Dict[str, Any] = {
            "lastSyncAt": None,
            "nextSyncAt": None,
            "syncCount": 0,
            "lastError": None,
            "availableUpdates": [],
            "notifiedVersions": {},
        }
        with self._lock:
            if not self.state_file.is_file():
                return default_state
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    default_state.update(raw)
            except Exception as exc:
                _LOG.debug("Failed reading tray state %s: %s", self.state_file, exc)
            return default_state

    def save_state(self, state: Dict[str, Any]) -> None:
        with self._lock:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(f"{self.state_file.name}.tmp")
            tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)


def apply_login_autostart(
    enabled: bool,
    *,
    autostart_dir: Optional[Path] = None,
    python_executable: Optional[Path] = None,
) -> Optional[Path]:
    """Configure opt-in OS login autostart for the AuraSprout Tray MAS."""
    py_path = Path(python_executable or sys.executable).resolve()
    if os.name == "nt":
        pyw = resolve_windowless_python(py_path)
        if pyw is not None:
            py_path = pyw
    return configure_user_autostart(
        app_id="aurasprout-tray",
        command=[str(py_path), "-m", "aurasprout", "tray"],
        enabled=bool(enabled),
        autostart_dir=autostart_dir,
    )


def is_tray_running(paths: Optional[SproutPaths] = None) -> Optional[int]:
    """Return the active Tray MAS PID if running, else None."""
    store = TraySettingsStore(paths)
    if not store.pid_file.is_file():
        return None
    try:
        pid = int(store.pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if _is_pid_alive(pid):
        return pid
    try:
        store.pid_file.unlink()
    except OSError:
        pass
    return None


def _wait_for_pid_exit(pid: int, timeout: float = 5.0) -> bool:
    """Poll until a terminated process has fully exited and released OS handles."""
    deadline = time.monotonic() + max(0.2, float(timeout))
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _is_pid_alive(pid)


def _find_tray_pids_windows() -> List[int]:
    """Discover running AuraSprout tray processes on Windows even if tray.pid is missing/stale."""
    if os.name != "nt":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.CommandLine -and $_.CommandLine -match 'aurasprout' "
        "-and $_.CommandLine -match '\\btray\\b' } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            shell=False,
            timeout=5.0,
            creationflags=windowless_creationflags(),
        )
        if res.returncode != 0:
            return []
        pids: List[int] = []
        self_pid = os.getpid()
        for line in res.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                val = int(line)
                if val != self_pid and val not in pids:
                    pids.append(val)
        return pids
    except Exception:
        return []


def stop_running_tray(paths: Optional[SproutPaths] = None, timeout: float = 5.0) -> bool:
    """Terminate any running Tray MAS process and wait for exit (used before upgrade/uninstall)."""
    pids: List[int] = []
    pid_from_file = is_tray_running(paths)
    if pid_from_file is not None:
        pids.append(pid_from_file)
    if os.name == "nt":
        for extra_pid in _find_tray_pids_windows():
            if extra_pid not in pids:
                pids.append(extra_pid)
    if not pids:
        return False

    self_pid = os.getpid()
    parent_pid = os.getppid() if hasattr(os, "getppid") else -1
    store = TraySettingsStore(paths)
    stopped_any = False
    for pid in pids:
        if pid == self_pid or pid == parent_pid:
            _LOG.debug("Skipping tray PID %s (current process or parent)", pid)
            continue
        _LOG.info("Stopping tray process PID %s", pid)
        terminated = False
        if os.name == "nt":
            try:
                # Kill only the tray process itself — never pass /T, which would
                # terminate a Desktop GUI launched from the tray/toast notification.
                res = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    text=True,
                    shell=False,
                    timeout=timeout,
                    creationflags=windowless_creationflags(),
                )
                terminated = res.returncode == 0
            except Exception:
                terminated = False
        else:
            import signal

            try:
                os.kill(pid, signal.SIGTERM)
                terminated = True
            except OSError:
                terminated = False
        if terminated:
            _wait_for_pid_exit(pid, timeout=timeout)
            stopped_any = True

    try:
        if store.pid_file.exists():
            store.pid_file.unlink()
    except OSError:
        pass
    return stopped_any


def ensure_tray_running(paths: Optional[SproutPaths] = None) -> bool:
    """Auto-start the Tray MAS in the background when enabled (opt-out via settings or env)."""
    if os.environ.get("AURASPROUT_DISABLE_TRAY", "").strip().lower() in ("1", "true", "yes"):
        return False
    resolved_paths = paths or SproutPaths()
    settings = TraySettingsStore(resolved_paths).load_settings()
    if not settings.get("autoStartOnDesktop", True):
        return False
    if is_tray_running(resolved_paths) is not None:
        return True

    py_exe = Path(sys.executable).resolve()
    if os.name == "nt":
        pyw = resolve_windowless_python(py_exe)
        if pyw is not None:
            py_exe = pyw
    cmd = [
        str(py_exe),
        "-m",
        "aurasprout",
        "--cell-root",
        str(resolved_paths.cell_root),
        "--user-root",
        str(resolved_paths.user_root),
        "tray",
    ]
    env = os.environ.copy()
    env.setdefault("AURASPROUT_HOME", str(resolved_paths.user_root))
    env.setdefault("AURASPROUT_CELL_ROOT", str(resolved_paths.cell_root))
    kwargs: Dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "shell": False,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | windowless_creationflags()
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception as exc:
        _LOG.debug("Failed to spawn background tray agent: %s", exc)
        return False


def check_deployed_app_updates(
    paths: Optional[SproutPaths] = None,
    *,
    catalog_manager: Optional[SproutCatalogManager] = None,
    sources_registry: Optional[CatalogSourcesRegistry] = None,
    apps_registry: Optional[InstalledAppsRegistry] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Sync attached catalogs and return (available_updates, sync_results) for deployed apps."""
    resolved_paths = paths or SproutPaths()
    cat_mgr = catalog_manager or SproutCatalogManager(paths=resolved_paths)
    src_reg = sources_registry or CatalogSourcesRegistry(paths=resolved_paths)
    app_reg = apps_registry or InstalledAppsRegistry(paths=resolved_paths)

    installed_apps = app_reg.list_all()
    sync_results: List[Dict[str, Any]] = []
    remote_manifests: List[Tuple[str, Any]] = []

    for src_item in src_reg.list_sources():
        url = str(src_item.get("url") or "")
        if not url:
            continue
        try:
            manifest = cat_mgr.fetch_remote_manifest(
                url,
                branch=src_item.get("branch"),
                refresh=True,
            )
            remote_manifests.append((url, manifest))
            sync_results.append(
                {
                    "url": url,
                    "kind": src_item.get("kind"),
                    "appCount": len(manifest.apps),
                }
            )
        except Exception as exc:
            _LOG.debug("Tray catalog sync skipped %s: %s", url, exc)
            sync_results.append(
                {
                    "url": url,
                    "kind": src_item.get("kind"),
                    "error": str(exc),
                }
            )

    best_by_app: Dict[str, Dict[str, Any]] = {}
    for rec in installed_apps:
        channel = rec.channel or "stable"
        for src_url, manifest in remote_manifests:
            app_entry = manifest.get_app(rec.app_id)
            if app_entry is None:
                continue
            v_entry = app_entry.get_version(channel=channel) or app_entry.get_version()
            if v_entry is None:
                continue
            if _ver_key(v_entry.version) > _ver_key(rec.version):
                existing = best_by_app.get(rec.app_id)
                if existing is None or _ver_key(v_entry.version) > _ver_key(
                    existing["availableVersion"]
                ):
                    best_by_app[rec.app_id] = {
                        "appId": rec.app_id,
                        "displayName": rec.name or app_entry.display_name or rec.app_id,
                        "installedVersion": rec.version,
                        "availableVersion": v_entry.version,
                        "channel": v_entry.channel,
                        "source": src_url,
                    }

    return sorted(best_by_app.values(), key=lambda x: x["appId"]), sync_results


def _load_tray_image():
    from PIL import Image, ImageDraw

    for candidate in (_STATIC_DIR / "aurasprout.png", _STATIC_DIR / "aurasprout.ico"):
        if candidate.is_file():
            try:
                return Image.open(candidate).convert("RGBA")
            except Exception:
                pass
    img = Image.new("RGBA", (64, 64), (16, 185, 129, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse((14, 14, 50, 50), fill=(255, 255, 255, 255))
    return img


class SproutTrayAgent:
    """Cross-platform pystray Tray MAS managing periodic catalog sync and update toasts."""

    def __init__(
        self,
        paths: Optional[SproutPaths] = None,
        *,
        catalog_manager: Optional[SproutCatalogManager] = None,
        sources_registry: Optional[CatalogSourcesRegistry] = None,
        apps_registry: Optional[InstalledAppsRegistry] = None,
        notify_callback: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.paths = paths or SproutPaths()
        self.store = TraySettingsStore(self.paths)
        self.catalog_manager = catalog_manager or SproutCatalogManager(paths=self.paths)
        self.sources_registry = sources_registry or CatalogSourcesRegistry(paths=self.paths)
        self.apps_registry = apps_registry or InstalledAppsRegistry(paths=self.paths)
        self._notify_callback = notify_callback
        self._stop_event = threading.Event()
        self._sync_thread: Optional[threading.Thread] = None
        self._icon: Any = None

    def _send_notification(self, title: str, message: str) -> None:
        if self._notify_callback is not None:
            self._notify_callback(title, message)
            return
        if self._icon is not None:
            try:
                self._icon.notify(message, title)
            except Exception as exc:
                _LOG.debug("Tray notification failed: %s", exc)

    def sync_and_notify(self) -> Dict[str, Any]:
        """Run one catalog sync + update check and emit OS toast for newly discovered updates."""
        settings = self.store.load_settings()
        prev_state = self.store.load_state()
        notified: Dict[str, str] = dict(prev_state.get("notifiedVersions") or {})

        updates, sync_results = check_deployed_app_updates(
            self.paths,
            catalog_manager=self.catalog_manager,
            sources_registry=self.sources_registry,
            apps_registry=self.apps_registry,
        )

        new_updates: List[Dict[str, Any]] = []
        for upd in updates:
            aid = upd["appId"]
            avail = upd["availableVersion"]
            if notified.get(aid) != avail:
                new_updates.append(upd)
                notified[aid] = avail

        if new_updates and settings.get("notificationsEnabled", True):
            if len(new_updates) == 1:
                u = new_updates[0]
                self._send_notification(
                    "AuraSprout App Update Available",
                    f"{u['displayName']}: v{u['installedVersion']} -> v{u['availableVersion']}",
                )
            else:
                names = ", ".join(f"{u['appId']} v{u['availableVersion']}" for u in new_updates[:3])
                extra = f" (+{len(new_updates) - 3} more)" if len(new_updates) > 3 else ""
                self._send_notification(
                    f"AuraSprout: {len(new_updates)} App Updates Available",
                    f"{names}{extra}",
                )

        now = datetime.now(timezone.utc)
        interval = float(settings.get("syncIntervalSec", DEFAULT_TRAY_SYNC_INTERVAL_SEC))
        next_at = (now + timedelta(seconds=interval)).isoformat()
        errors = [s["error"] for s in sync_results if s.get("error")]
        new_state = {
            "lastSyncAt": now.isoformat(),
            "nextSyncAt": next_at,
            "syncCount": int(prev_state.get("syncCount", 0)) + 1,
            "lastError": errors[0] if errors else None,
            "availableUpdates": updates,
            "notifiedVersions": notified,
        }
        self.store.save_state(new_state)
        if self._icon is not None:
            try:
                self._icon.update_menu()
            except Exception:
                pass
        return new_state

    def _sync_loop(self) -> None:
        try:
            self.sync_and_notify()
        except Exception as exc:
            _LOG.debug("Initial tray sync failed: %s", exc)
        while not self._stop_event.is_set():
            interval = float(
                self.store.load_settings().get("syncIntervalSec", DEFAULT_TRAY_SYNC_INTERVAL_SEC)
            )
            if self._stop_event.wait(interval):
                break
            try:
                self.sync_and_notify()
            except Exception as exc:
                _LOG.debug("Periodic tray sync failed: %s", exc)

    def _open_desktop(self, _icon: Any = None, _item: Any = None) -> None:
        py_exe = Path(sys.executable).resolve()
        if os.name == "nt":
            pyw = resolve_windowless_python(py_exe)
            if pyw is not None:
                py_exe = pyw
        cmd = [
            str(py_exe),
            "-m",
            "aurasprout",
            "--cell-root",
            str(self.paths.cell_root),
            "--user-root",
            str(self.paths.user_root),
            "desktop",
        ]
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = windowless_creationflags()
        subprocess.Popen(cmd, **kwargs)

    def _sync_now(self, _icon: Any = None, _item: Any = None) -> None:
        threading.Thread(target=self.sync_and_notify, daemon=True).start()

    def _toggle_notifications(self, _icon: Any = None, _item: Any = None) -> None:
        cur = self.store.load_settings()
        self.store.save_settings({"notificationsEnabled": not cur.get("notificationsEnabled", True)})

    def _toggle_desktop_autostart(self, _icon: Any = None, _item: Any = None) -> None:
        cur = self.store.load_settings()
        self.store.save_settings({"autoStartOnDesktop": not cur.get("autoStartOnDesktop", True)})

    def _toggle_login_autostart(self, _icon: Any = None, _item: Any = None) -> None:
        cur = self.store.load_settings()
        new_val = not cur.get("autoStartOnLogin", False)
        apply_login_autostart(new_val)
        self.store.save_settings({"autoStartOnLogin": new_val})

    def _status_label(self, _item: Any = None) -> str:
        st = self.store.load_state()
        last = st.get("lastSyncAt")
        upd_cnt = len(st.get("availableUpdates") or [])
        if not last:
            return "Sync: pending..."
        hhmm = str(last)[11:16]
        upd_txt = f"{upd_cnt} update(s)" if upd_cnt else "up to date"
        return f"Synced {hhmm} UTC ({upd_txt})"

    def _quit(self, icon: Any = None, _item: Any = None) -> None:
        self._stop_event.set()
        target = icon or self._icon
        if target is not None:
            target.stop()

    def run(self) -> int:
        existing = is_tray_running(self.paths)
        if existing is not None and existing != os.getpid():
            _LOG.info("AuraSprout Tray MAS already running (PID %d).", existing)
            return 0

        import pystray

        self.store.pid_file.parent.mkdir(parents=True, exist_ok=True)
        self.store.pid_file.write_text(str(os.getpid()), encoding="utf-8")

        menu = pystray.Menu(
            pystray.MenuItem("Open AuraSprout", self._open_desktop, default=True),
            pystray.MenuItem("Sync Catalogs Now", self._sync_now),
            pystray.MenuItem(self._status_label, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Update Notifications",
                self._toggle_notifications,
                checked=lambda _item: bool(
                    self.store.load_settings().get("notificationsEnabled", True)
                ),
            ),
            pystray.MenuItem(
                "Start Tray with Desktop",
                self._toggle_desktop_autostart,
                checked=lambda _item: bool(
                    self.store.load_settings().get("autoStartOnDesktop", True)
                ),
            ),
            pystray.MenuItem(
                "Start at OS Login",
                self._toggle_login_autostart,
                checked=lambda _item: bool(
                    self.store.load_settings().get("autoStartOnLogin", False)
                ),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit Tray Agent", self._quit),
        )

        self._icon = pystray.Icon("aurasprout", _load_tray_image(), "AuraSprout", menu)
        self._sync_thread = threading.Thread(
            target=self._sync_loop,
            name="aurasprout-tray-sync",
            daemon=True,
        )
        self._sync_thread.start()
        try:
            self._icon.run()
        finally:
            self._stop_event.set()
            try:
                if self.store.pid_file.is_file():
                    self.store.pid_file.unlink()
            except OSError:
                pass
        return 0


def launch_tray_agent(paths: Optional[SproutPaths] = None) -> int:
    """Launch the AuraSprout OS Tray MAS."""
    agent = SproutTrayAgent(paths=paths)
    return agent.run()

