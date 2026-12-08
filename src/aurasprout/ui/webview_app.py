"""Primary AuraSprout Desktop Hub using pywebview (no TCP) with loopback browser fallback."""

from __future__ import annotations

import inspect
import logging
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional

from aurasprout.contracts.paths import SproutPaths
from aurasprout.ui.server import (
    ManagementServerState,
    SproutManagementServer,
    dispatch_api_json,
)

_LOG = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).resolve().parent / "static"


class PyWebViewApi:
    """In-process JavaScript bridge exposed to pywebview (`window.pywebview.api`)."""

    def __init__(self, ui_state: ManagementServerState) -> None:
        self.ui_state = ui_state
        self._window: Any = None

    def attach_window(self, window: Any) -> None:
        self._window = window

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Dispatch a management API request in-memory without any TCP socket."""
        status, data = dispatch_api_json(self.ui_state, method, path, body=body)
        return {"status": status, "data": data}

    def pick_file(self, title: str = "Select .apkg or Package File") -> Optional[str]:
        """Open a native file picker dialog and return the chosen path, if any."""
        if self._window is None:
            return None
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "OPEN", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "OPEN_DIALOG", 10)
            result = self._window.create_file_dialog(dialog_type)
            if isinstance(result, (list, tuple)) and result:
                return str(result[0])
            if isinstance(result, str) and result:
                return result
        except Exception as exc:
            _LOG.debug("pick_file failed: %s", exc)
        return None

    def pick_directory(self, title: str = "Select Application Directory") -> Optional[str]:
        """Open a native folder picker dialog and return the chosen path, if any."""
        if self._window is None:
            return None
        try:
            import webview

            dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dialog_type is None:
                dialog_type = getattr(webview, "FOLDER_DIALOG", 30)
            result = self._window.create_file_dialog(dialog_type)
            if isinstance(result, (list, tuple)) and result:
                return str(result[0])
            if isinstance(result, str) and result:
                return result
        except Exception as exc:
            _LOG.debug("pick_directory failed: %s", exc)
        return None

    def open_path(self, path_str: str) -> bool:
        """Open a local directory or file in the OS file manager."""
        target = Path(str(path_str)).resolve()
        if not target.exists():
            return False
        try:
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return True
        except Exception as exc:
            _LOG.debug("open_path failed for %s: %s", target, exc)
            return False


def _launch_browser_fallback(ui_state: ManagementServerState) -> int:
    """Start loopback TCP management server and open the Web UI in the system browser."""
    with SproutManagementServer(host="127.0.0.1", port=0, state=ui_state) as srv:
        url = srv.auth_url
        print(f"[AuraSprout GUI] Web UI listening on {url} (Ctrl+C to stop)", flush=True)
        try:
            webbrowser.open(url)
        except Exception as exc:
            _LOG.warning("Failed to open browser automatically: %s", exc)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
    return 0


def _set_windows_app_user_model_id() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "AuraCoreDynamics.AuraSprout"
        )
    except Exception:
        pass


def launch_pywebview_hub(
    paths: Optional[SproutPaths] = None,
    *,
    fallback_to_browser: bool = True,
    force_browser: bool = False,
) -> int:
    """Launch AuraSprout Desktop Hub via pywebview (no TCP), falling back to browser on error."""
    _set_windows_app_user_model_id()
    try:
        from aurasprout.ui.tray import ensure_tray_running

        ensure_tray_running(paths)
    except Exception as exc:
        _LOG.debug("Tray auto-start skipped: %s", exc)
    ui_state = ManagementServerState(paths=paths)

    if force_browser:
        return _launch_browser_fallback(ui_state)

    index_path = (_STATIC_DIR / "index.html").resolve()
    if not index_path.is_file():
        print(f"[AuraSprout GUI] Missing Web UI asset: {index_path}", file=sys.stderr)
        return 1

    ico_path = (_STATIC_DIR / "aurasprout.ico").resolve()
    try:
        import webview

        api = PyWebViewApi(ui_state=ui_state)
        window = webview.create_window(
            "AuraSprout - Off-Grid Local App Hub",
            url=index_path.as_uri(),
            js_api=api,
            width=1280,
            height=840,
            min_size=(900, 620),
        )
        api.attach_window(window)
        start_kwargs: Dict[str, Any] = {}
        if ico_path.is_file():
            try:
                if "icon" in inspect.signature(webview.start).parameters:
                    start_kwargs["icon"] = str(ico_path)
            except Exception:
                pass
        ui_state.start_auto_sync()
        try:
            webview.start(**start_kwargs)
        finally:
            ui_state.stop_auto_sync()
        return 0
    except Exception as exc:
        if not fallback_to_browser:
            print(
                f"[AuraSprout GUI] pywebview failed to start ({exc}).",
                file=sys.stderr,
            )
            return 1
        print(
            f"[AuraSprout GUI] pywebview unavailable ({exc}); falling back to loopback Web UI in browser.",
            file=sys.stderr,
            flush=True,
        )
        return _launch_browser_fallback(ui_state)
