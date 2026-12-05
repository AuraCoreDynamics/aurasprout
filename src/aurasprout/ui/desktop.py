"""Tkinter Desktop Hub for AuraSprout composing `auraseed.gui.MvenvManagerPanel`."""

from __future__ import annotations

import logging
import os
import platform
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    HAS_TK = True
except ImportError:
    HAS_TK = False
    tk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    simpledialog = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]

from auraseed.gui import MvenvManagerPanel
from auraseed.mvenv.manager import MvenvManager

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import CatalogManifest
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths, split_command_tokens
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.registry import InstalledAppsRegistry
from aurasprout.supervisor.runner import SproutSupervisor
from aurasprout.ui.server import ManagementServerState, SproutManagementServer

_FrameBase = ttk.Frame if HAS_TK and ttk is not None else object
_LOG = logging.getLogger(__name__)


def _open_folder_in_explorer(folder: Path) -> None:
    target = str(Path(folder).resolve())
    sys_name = platform.system().lower()
    if sys_name == "windows" and hasattr(os, "startfile"):
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys_name == "darwin":
        subprocess.Popen(["open", target], shell=False)
    else:
        subprocess.Popen(["xdg-open", target], shell=False)


class CatalogManagerPanel(_FrameBase):
    """Composable Tkinter panel for browsing, attaching, installing, and publishing AuraSprout catalogs."""

    def __init__(
        self,
        master: Any = None,
        *,
        paths: Optional[SproutPaths] = None,
        catalog_manager: Optional[SproutCatalogManager] = None,
        sources_registry: Optional[CatalogSourcesRegistry] = None,
        registry: Optional[InstalledAppsRegistry] = None,
        installer: Optional[SproutInstallerEngine] = None,
        on_apps_changed: Optional[Callable[[], None]] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        run_async_callback: Optional[Callable[[str, Any, Any], None]] = None,
        on_publish_callback: Optional[Callable[[], None]] = None,
        on_git_push_callback: Optional[Callable[[], None]] = None,
        show_install_actions: bool = True,
        show_manage_actions: bool = False,
    ) -> None:
        if not HAS_TK:
            raise RuntimeError("Tkinter is not available in the current Python environment.")
        super().__init__(master, padding=8)
        self.paths = paths or SproutPaths()
        self.catalog_manager = catalog_manager or SproutCatalogManager(paths=self.paths)
        self.sources_registry = sources_registry or CatalogSourcesRegistry(paths=self.paths)
        self.registry = registry or InstalledAppsRegistry(paths=self.paths)
        self.installer = installer
        self.on_apps_changed = on_apps_changed
        self.status_callback = status_callback
        self.run_async_callback = run_async_callback
        self.on_publish_callback = on_publish_callback
        self.on_git_push_callback = on_git_push_callback
        self.show_install_actions = show_install_actions and (installer is not None)
        self.show_manage_actions = show_manage_actions
        self._loaded_catalog: Optional[CatalogManifest] = None
        self._source_choices: List[Dict[str, Any]] = []
        self._busy = False
        self._destroyed = False

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh_sources()

    def _on_destroy(self, event: Any) -> None:
        if getattr(event, "widget", None) is self:
            self._destroyed = True
            self.on_apps_changed = None
            self.status_callback = None
            self.run_async_callback = None
            self.on_publish_callback = None
            self.on_git_push_callback = None

    def _emit_status(self, text: str) -> None:
        if self.status_callback is not None:
            self.status_callback(text)

    def _safe_after(self, delay: int, callback: Callable[[], None]) -> None:
        try:
            if not self._destroyed and self.winfo_exists():
                self.after(delay, callback)
        except Exception as exc:
            _LOG.debug("Skipping CatalogManagerPanel callback after disposal: %s", exc)

    def _build_ui(self) -> None:
        src_frame = ttk.LabelFrame(self, text="Connected Catalogs", padding=6)
        src_frame.pack(fill=tk.X, pady=(0, 6))

        self.source_var = tk.StringVar(master=self)
        self.source_combo = ttk.Combobox(
            src_frame, textvariable=self.source_var, state="readonly", width=64
        )
        self.source_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.source_combo.bind("<<ComboboxSelected>>", lambda _e: self.refresh_catalog())

        ttk.Button(src_frame, text="Refresh", command=self.refresh_catalog).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(src_frame, text="Attach...", command=self.attach_catalog_source).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(src_frame, text="Set Default", command=self.set_default_catalog_source).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(src_frame, text="Remove", command=self.remove_catalog_source).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        filter_bar = ttk.Frame(self)
        filter_bar.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(filter_bar, text="Filter:").pack(side=tk.LEFT)
        self.catalog_query_var = tk.StringVar(master=self)
        query_entry = ttk.Entry(filter_bar, textvariable=self.catalog_query_var, width=28)
        query_entry.pack(side=tk.LEFT, padx=(4, 10))
        query_entry.bind("<KeyRelease>", lambda _e: self._render_catalog_rows())

        ttk.Label(filter_bar, text="Channel:").pack(side=tk.LEFT)
        self.channel_var = tk.StringVar(master=self, value="all")
        ch_combo = ttk.Combobox(
            filter_bar,
            textvariable=self.channel_var,
            state="readonly",
            values=("all", "stable", "preview", "canary", "nightly"),
            width=12,
        )
        ch_combo.pack(side=tk.LEFT, padx=(4, 10))
        ch_combo.bind("<<ComboboxSelected>>", lambda _e: self._render_catalog_rows())

        if self.show_install_actions:
            self.install_btn = ttk.Button(
                filter_bar,
                text="Install / Update Latest",
                command=self.install_selected_catalog_app,
            )
            self.install_btn.pack(side=tk.RIGHT)
        if self.show_manage_actions:
            if self.on_git_push_callback is not None:
                ttk.Button(
                    filter_bar,
                    text="Commit & Push Git",
                    command=self.on_git_push_callback,
                ).pack(side=tk.RIGHT, padx=(0, 6))
            ttk.Button(
                filter_bar,
                text="Publish .apkg / Dir...",
                command=self._handle_publish_action,
            ).pack(side=tk.RIGHT, padx=(0, 6))

        cat_paned = ttk.PanedWindow(self, orient=tk.VERTICAL)
        cat_paned.pack(fill=tk.BOTH, expand=True)

        cat_top = ttk.Frame(cat_paned)
        cat_paned.add(cat_top, weight=2)

        cat_cols = ("appId", "name", "latestVersion", "channels", "installed")
        self.catalog_tree = ttk.Treeview(
            cat_top, columns=cat_cols, show="headings", selectmode="browse", height=7
        )
        self.catalog_tree.heading("appId", text="App ID")
        self.catalog_tree.heading("name", text="Name")
        self.catalog_tree.heading("latestVersion", text="Latest")
        self.catalog_tree.heading("channels", text="Channels")
        self.catalog_tree.heading("installed", text="Installed")
        self.catalog_tree.column("appId", width=150)
        self.catalog_tree.column("name", width=340)
        self.catalog_tree.column("latestVersion", width=100)
        self.catalog_tree.column("channels", width=150)
        self.catalog_tree.column("installed", width=110)
        self.catalog_tree.pack(fill=tk.BOTH, expand=True)
        self.catalog_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_catalog_app_selected())

        cat_detail = ttk.LabelFrame(cat_paned, text="Catalog App Details & Versions", padding=6)
        cat_paned.add(cat_detail, weight=2)

        self.cat_detail_var = tk.StringVar(
            master=self,
            value="Select an application from the catalog to view versions and details.",
        )
        hdr_row = ttk.Frame(cat_detail)
        hdr_row.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(hdr_row, textvariable=self.cat_detail_var, justify=tk.LEFT, wraplength=780).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        if self.show_install_actions:
            ttk.Button(
                hdr_row,
                text="Install Selected Version",
                command=self.install_selected_catalog_version,
            ).pack(side=tk.RIGHT, padx=(8, 0))

        ver_cols = ("version", "channel", "port", "size", "sha256", "changelog")
        self.catalog_versions_tree = ttk.Treeview(
            cat_detail, columns=ver_cols, show="headings", selectmode="browse", height=5
        )
        for col, title, width in (
            ("version", "Version", 95),
            ("channel", "Channel", 90),
            ("port", "Default Port", 90),
            ("size", "Bundle Bytes", 100),
            ("sha256", "SHA-256", 150),
            ("changelog", "Changelog", 320),
        ):
            self.catalog_versions_tree.heading(col, text=title)
            self.catalog_versions_tree.column(col, width=width)
        self.catalog_versions_tree.pack(fill=tk.BOTH, expand=True)

    def _selected_source_entry(self) -> Optional[Dict[str, Any]]:
        idx = self.source_combo.current()
        if 0 <= idx < len(self._source_choices):
            return self._source_choices[idx]
        return None

    def refresh_sources(self, select_url: Optional[str] = None) -> None:
        self._source_choices = self.sources_registry.list_sources()
        display_vals = [
            f"{s.get('label') or s['url']} — {s['url']}"
            + (" [default]" if s.get("isDefault") else "")
            for s in self._source_choices
        ]
        self.source_combo["values"] = display_vals
        if not self._source_choices:
            self.source_var.set("")
            self._loaded_catalog = None
            self._render_catalog_rows()
            return
        target_idx = 0
        if select_url:
            for i, s in enumerate(self._source_choices):
                if s["url"] == select_url:
                    target_idx = i
                    break
        else:
            for i, s in enumerate(self._source_choices):
                if s.get("isDefault"):
                    target_idx = i
                    break
        self.source_combo.current(target_idx)

    def refresh_catalog(self) -> None:
        entry = self._selected_source_entry()
        if entry is None:
            self._loaded_catalog = None
            self._render_catalog_rows()
            return
        source_url = str(entry["url"])
        self._emit_status(f"Loading catalog: {source_url} ...")

        def _worker() -> None:
            try:
                manifest = self.catalog_manager.fetch_remote_manifest(source_url)
                self._safe_after(0, lambda: self._on_catalog_loaded(manifest, source_url))
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(0, lambda: self._on_catalog_error(source_url, err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_catalog_loaded(self, manifest: CatalogManifest, source_url: str) -> None:
        if self._destroyed:
            return
        self._loaded_catalog = manifest
        self._render_catalog_rows()
        self._emit_status(f"Loaded {len(manifest.apps)} app(s) from {source_url}")

    def _on_catalog_error(self, source_url: str, err_msg: str) -> None:
        if self._destroyed:
            return
        self._loaded_catalog = None
        self._render_catalog_rows()
        self._emit_status(f"Failed to load catalog {source_url}: {err_msg}")

    def _render_catalog_rows(self) -> None:
        if not hasattr(self, "catalog_tree"):
            return
        self.catalog_tree.delete(*self.catalog_tree.get_children())
        if self._loaded_catalog is None:
            self._on_catalog_app_selected()
            return
        query = (self.catalog_query_var.get() or "").strip().lower()
        channel = self.channel_var.get()
        installed_map = {rec.app_id: rec.version for rec in self.registry.list_all()}
        for app in sorted(self._loaded_catalog.apps.values(), key=lambda a: a.app_id):
            versions = app.versions.values()
            if channel != "all" and not any(v.channel == channel for v in versions):
                continue
            if query:
                haystack = " ".join(
                    [app.app_id, app.name, app.display_name, app.description, *app.tags]
                ).lower()
                if query not in haystack:
                    continue
            channels = sorted({v.channel for v in versions}) or ["stable"]
            latest = app.latest_version or (max(app.versions.keys()) if app.versions else "-")
            inst_ver = installed_map.get(app.app_id, "-")
            self.catalog_tree.insert(
                "",
                tk.END,
                iid=app.app_id,
                values=(
                    app.app_id,
                    app.display_name or app.name,
                    latest,
                    ", ".join(channels),
                    inst_ver,
                ),
            )
        self._on_catalog_app_selected()

    def _on_catalog_app_selected(self) -> None:
        if not hasattr(self, "catalog_versions_tree"):
            return
        self.catalog_versions_tree.delete(*self.catalog_versions_tree.get_children())
        sel = self.catalog_tree.selection()
        if not sel or self._loaded_catalog is None:
            self.cat_detail_var.set(
                "Select an application from the catalog to view versions and details."
            )
            return
        app_id = str(sel[0])
        app = self._loaded_catalog.apps.get(app_id)
        if app is None:
            return
        tags = ", ".join(app.tags) or "none"
        self.cat_detail_var.set(
            f"{app.display_name or app.name} ({app.app_id})  |  Tags: {tags}\n"
            f"{app.description or 'No description provided.'}"
        )
        for ver_key, ve in sorted(app.versions.items(), reverse=True):
            self.catalog_versions_tree.insert(
                "",
                tk.END,
                iid=ver_key,
                values=(
                    ve.version,
                    ve.channel,
                    ve.default_port or "-",
                    ve.bundle_size_bytes or "-",
                    (ve.bundle_sha256[:12] + "...") if ve.bundle_sha256 else "-",
                    ve.changelog or "",
                ),
            )
        children = self.catalog_versions_tree.get_children()
        if children:
            self.catalog_versions_tree.selection_set(children[0])

    def attach_catalog_source(self) -> None:
        parent_win = self.winfo_toplevel()
        url = simpledialog.askstring(
            "Attach Catalog",
            "Enter catalog URL (http://...), Git repo, or local folder path:",
            parent=parent_win,
        )
        if not url or not url.strip():
            return
        label = simpledialog.askstring(
            "Catalog Label",
            "Optional display label for this catalog:",
            parent=parent_win,
        )
        entry = self.sources_registry.attach_source(
            url.strip(), label=(label.strip() if label else None)
        )
        self.refresh_sources(select_url=entry["url"])
        self.refresh_catalog()

    def remove_catalog_source(self) -> None:
        entry = self._selected_source_entry()
        if entry is None:
            return
        if not messagebox.askyesno(
            "Remove Catalog", f"Disconnect catalog '{entry['url']}'?", parent=self.winfo_toplevel()
        ):
            return
        self.sources_registry.remove_source(entry["url"])
        self.refresh_sources()
        self.refresh_catalog()

    def set_default_catalog_source(self) -> None:
        entry = self._selected_source_entry()
        if entry is None:
            return
        self.sources_registry.attach_source(entry["url"], set_default=True)
        self.refresh_sources(select_url=entry["url"])

    def _run_op(self, label: str, fn: Any, on_done: Any) -> None:
        if self.run_async_callback is not None:
            self.run_async_callback(label, fn, on_done)
            return
        if self._busy:
            messagebox.showinfo(
                "Busy", "Another operation is already in progress.", parent=self.winfo_toplevel()
            )
            return
        self._busy = True
        self._emit_status(label)

        def _worker() -> None:
            try:
                result = fn()
                self._safe_after(0, lambda: self._finish_op(result, None, on_done))
            except Exception as exc:
                err = str(exc)
                self._safe_after(0, lambda: self._finish_op(None, err, on_done))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_op(self, result: Any, error: Optional[str], on_done: Any) -> None:
        self._busy = False
        if error:
            self._emit_status(f"Error: {error}")
            messagebox.showerror("AuraSprout", error, parent=self.winfo_toplevel())
            return
        if self.on_apps_changed is not None:
            self.on_apps_changed()
        self._render_catalog_rows()
        on_done(result)

    def _handle_publish_action(self) -> None:
        if self.on_publish_callback is not None:
            self.on_publish_callback()
            return
        parent_win = self.winfo_toplevel()
        apkg = filedialog.askopenfilename(
            title="Select .apkg package to publish (Cancel to choose an app directory)",
            filetypes=[("AuraSprout Packages", "*.apkg"), ("All Files", "*.*")],
            parent=parent_win,
        )
        target_str = apkg or filedialog.askdirectory(
            title="Select application directory containing app.manifest.json",
            parent=parent_win,
        )
        if not target_str:
            return
        target = Path(target_str)
        self._run_op(
            f"Publishing {target.name} ...",
            lambda: self.catalog_manager.publish_package(target, channel="stable"),
            lambda ve: (
                self.refresh_catalog(),
                self._emit_status(f"Published {target.name} v{ve.version}"),
            ),
        )

    def install_selected_catalog_app(self) -> None:
        if self.installer is None:
            return
        entry = self._selected_source_entry()
        sel = self.catalog_tree.selection()
        if entry is None or not sel:
            messagebox.showinfo(
                "Install App",
                "Select a catalog and an application first.",
                parent=self.winfo_toplevel(),
            )
            return
        app_id = str(sel[0])
        ch = self.channel_var.get()
        channel = None if ch == "all" else ch
        source_url = str(entry["url"])
        installer = self.installer
        self._run_op(
            f"Installing {app_id} from {source_url} ...",
            lambda: installer.install_from_catalog(
                source=source_url, app_id=app_id, channel=channel
            ),
            lambda rec: self._emit_status(f"Installed {rec.app_id} v{rec.version}"),
        )

    def install_selected_catalog_version(self) -> None:
        if self.installer is None:
            return
        entry = self._selected_source_entry()
        app_sel = self.catalog_tree.selection()
        ver_sel = self.catalog_versions_tree.selection()
        if entry is None or not app_sel or not ver_sel:
            messagebox.showinfo(
                "Install Version",
                "Select a catalog application and version first.",
                parent=self.winfo_toplevel(),
            )
            return
        app_id = str(app_sel[0])
        ver_key = str(ver_sel[0])
        source_url = str(entry["url"])
        app_entry = self._loaded_catalog.apps.get(app_id) if self._loaded_catalog else None
        ver_entry = app_entry.versions.get(ver_key) if app_entry else None
        channel = ver_entry.channel if ver_entry else None
        version = ver_entry.version if ver_entry else ver_key
        installer = self.installer
        self._run_op(
            f"Installing {app_id} v{version} from {source_url} ...",
            lambda: installer.install_from_catalog(
                source=source_url, app_id=app_id, version=version, channel=channel
            ),
            lambda rec: self._emit_status(f"Installed {rec.app_id} v{rec.version}"),
        )


class SproutDesktopHub:
    """Unified Desktop Hub for managing catalogs, inspecting app details, launching entry points, and MVenvs."""

    def __init__(
        self,
        root: Optional[Any] = None,
        paths: Optional[SproutPaths] = None,
        mvenv_manager: Optional[MvenvManager] = None,
        installer_engine: Optional[SproutInstallerEngine] = None,
        supervisor: Optional[SproutSupervisor] = None,
    ) -> None:
        if not HAS_TK:
            raise RuntimeError("Tkinter is not available in the current Python environment.")

        self.paths = paths or SproutPaths()
        self.mvenv_manager = mvenv_manager or MvenvManager()
        self.registry = InstalledAppsRegistry(paths=self.paths)
        self.sources_registry = CatalogSourcesRegistry(paths=self.paths)
        self.catalog_manager = SproutCatalogManager(paths=self.paths)
        self.installer = installer_engine or SproutInstallerEngine(
            paths=self.paths,
            mvenv_manager=self.mvenv_manager,
            registry=self.registry,
        )
        self._owns_supervisor = supervisor is None
        self.supervisor = supervisor or SproutSupervisor(
            paths=self.paths,
            registry=self.registry,
            mvenv_manager=self.mvenv_manager,
        )
        self.root = root or tk.Tk()
        self.root.title("AuraSprout - User-Space Cell & Application Hub")
        self.root.geometry("1180x800")
        self.root.minsize(920, 620)
        try:
            ico_path = Path(__file__).resolve().parent / "static" / "aurasprout.ico"
            if ico_path.exists():
                self.root.iconbitmap(str(ico_path))
        except Exception as exc:
            _LOG.debug("Window iconbitmap skipped: %s", exc)
        self._web_server: Optional[SproutManagementServer] = None
        self._loaded_catalog: Optional[CatalogManifest] = None
        self._source_choices: List[Dict[str, Any]] = []
        self._current_app_details: Optional[Dict[str, Any]] = None
        self._launched_procs: List[Dict[str, Any]] = []
        self._active_log_process_id: Optional[str] = None
        self._poll_after_id: Optional[str] = None
        self._closed = False
        self._busy = False

        self._build_ui()
        self.refresh_apps()
        self.refresh_sources()
        self._refresh_process_tree()
        self._schedule_process_poll()

    def close(self) -> None:
        self._closed = True
        if self._poll_after_id is not None and self.root is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        if self._web_server is not None:
            try:
                self._web_server.stop()
            finally:
                self._web_server = None
        if self._owns_supervisor and self.supervisor is not None:
            try:
                self.supervisor.ipc_server.stop()
            except Exception as exc:
                _LOG.debug("Supervisor IPC stop skipped: %s", exc)
        if self.root is not None:
            try:
                self.root.destroy()
            except Exception as exc:
                _LOG.debug("Tk root destroy skipped: %s", exc)
            finally:
                self.root = None

    def _set_status(self, text: str) -> None:
        if hasattr(self, "status_var"):
            self.status_var.set(text)

    def _build_ui(self) -> None:
        header = ttk.Frame(self.root, padding=(12, 10))
        header.pack(fill=tk.X)
        ttk.Label(header, text="AuraSprout", font=("Segoe UI", 16, "bold")).pack(side=tk.LEFT)
        ttk.Label(
            header,
            text="  Off-Grid Local App Hub & Runner (Single Machine)",
            font=("Segoe UI", 10),
        ).pack(side=tk.LEFT, pady=(4, 0))
        ttk.Button(header, text="Open Web Portal", command=self.open_web_portal).pack(side=tk.RIGHT)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 4))

        self._build_installed_apps_tab()
        self._build_processes_tab()
        self._build_catalog_tab()

        # Tab 4: Composed AuraSeed MVenv Manager Panel with relink callback
        mvenv_tab = ttk.Frame(self.notebook, padding=4)
        self.notebook.add(mvenv_tab, text="Runtimes & MVenvs (AuraSeed)")
        self.mvenv_panel = MvenvManagerPanel(
            mvenv_tab,
            mvenv_manager=self.mvenv_manager,
            repoint_callback=self.installer.relink_app_mvenv,
            on_mvenv_changed=self.refresh_apps,
        )
        self.mvenv_panel.pack(fill=tk.BOTH, expand=True)

        self.status_var = tk.StringVar(value="Ready")
        status_bar = ttk.Label(
            self.root, textvariable=self.status_var, anchor=tk.W, padding=(12, 4)
        )
        status_bar.pack(fill=tk.X)

    def _build_installed_apps_tab(self) -> None:
        apps_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(apps_tab, text="Installed Applications")

        paned = ttk.PanedWindow(apps_tab, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True)

        # Top pane: list + primary actions
        top_pane = ttk.Frame(paned)
        paned.add(top_pane, weight=2)

        top_apps = ttk.Frame(top_pane)
        top_apps.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(top_apps, text="Refresh", command=self.refresh_apps).pack(side=tk.LEFT)
        ttk.Button(top_apps, text="Launch Default", command=self.launch_selected_app).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(top_apps, text="Rollback", command=self.rollback_selected_app).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(top_apps, text="Uninstall", command=self.uninstall_selected_app).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(top_apps, text="Install Local...", command=self.install_local_package).pack(
            side=tk.RIGHT
        )

        cols = ("appId", "name", "version", "channel", "port", "mvenv")
        self.apps_tree = ttk.Treeview(
            top_pane, columns=cols, show="headings", selectmode="browse", height=7
        )
        self.apps_tree.heading("appId", text="App ID")
        self.apps_tree.heading("name", text="Name")
        self.apps_tree.heading("version", text="Version")
        self.apps_tree.heading("channel", text="Channel")
        self.apps_tree.heading("port", text="Port")
        self.apps_tree.heading("mvenv", text="Managed MVenv")
        self.apps_tree.column("appId", width=130)
        self.apps_tree.column("name", width=320)
        self.apps_tree.column("version", width=90)
        self.apps_tree.column("channel", width=90)
        self.apps_tree.column("port", width=70)
        self.apps_tree.column("mvenv", width=160)
        self.apps_tree.pack(fill=tk.BOTH, expand=True)
        self.apps_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_app_selected())

        # Bottom pane: App Details & Entry Points
        detail_pane = ttk.LabelFrame(paned, text="Application Details & Entry Points", padding=6)
        paned.add(detail_pane, weight=3)

        self.detail_notebook = ttk.Notebook(detail_pane)
        self.detail_notebook.pack(fill=tk.BOTH, expand=True)

        # Detail sub-tab 1: Entry Points & Summary
        ep_tab = ttk.Frame(self.detail_notebook, padding=6)
        self.detail_notebook.add(ep_tab, text="GUI Entry Points & Overview")

        meta_grid = ttk.Frame(ep_tab)
        meta_grid.pack(fill=tk.X, pady=(0, 6))

        self.detail_title_var = tk.StringVar(
            value="Select an installed application to view details."
        )
        ttk.Label(
            meta_grid, textvariable=self.detail_title_var, font=("Segoe UI", 10, "bold")
        ).grid(row=0, column=0, columnspan=3, sticky=tk.W)

        self.detail_meta_var = tk.StringVar(value="")
        ttk.Label(
            meta_grid, textvariable=self.detail_meta_var, justify=tk.LEFT, wraplength=820
        ).grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(2, 4))

        folder_btns = ttk.Frame(meta_grid)
        folder_btns.grid(row=1, column=2, sticky=tk.NE, padx=(8, 0))
        ttk.Button(
            folder_btns, text="Open Install Dir", command=self.open_selected_install_dir
        ).pack(fill=tk.X, pady=(0, 3))
        ttk.Button(folder_btns, text="Open App Data", command=self.open_selected_app_data_dir).pack(
            fill=tk.X
        )
        meta_grid.columnconfigure(1, weight=1)

        ep_ctrl = ttk.Frame(ep_tab)
        ep_ctrl.pack(fill=tk.X, pady=(2, 4))
        ttk.Label(ep_ctrl, text="GUI Entry Points:", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT
        )
        ttk.Label(ep_ctrl, text="Port:").pack(side=tk.LEFT, padx=(14, 2))
        self.launch_port_var = tk.StringVar()
        ttk.Entry(ep_ctrl, textvariable=self.launch_port_var, width=8).pack(side=tk.LEFT)
        ttk.Label(ep_ctrl, text="Extra Args:").pack(side=tk.LEFT, padx=(10, 2))
        self.launch_args_var = tk.StringVar()
        ttk.Entry(ep_ctrl, textvariable=self.launch_args_var, width=28).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(
            ep_ctrl, text="Launch Entry Point", command=self.launch_selected_entry_point
        ).pack(side=tk.RIGHT)

        ep_cols = ("name", "context", "entryCommand", "description", "iconPath")
        self.entry_points_tree = ttk.Treeview(
            ep_tab, columns=ep_cols, show="headings", selectmode="browse", height=5
        )
        self.entry_points_tree.heading("name", text="Entry Point")
        self.entry_points_tree.heading("context", text="Runtime")
        self.entry_points_tree.heading("entryCommand", text="Command")
        self.entry_points_tree.heading("description", text="Description")
        self.entry_points_tree.heading("iconPath", text="Icon")
        self.entry_points_tree.column("name", width=130)
        self.entry_points_tree.column("context", width=85)
        self.entry_points_tree.column("entryCommand", width=270)
        self.entry_points_tree.column("description", width=260)
        self.entry_points_tree.column("iconPath", width=140)
        self.entry_points_tree.pack(fill=tk.BOTH, expand=True)
        self.entry_points_tree.bind("<Double-1>", lambda _e: self.launch_selected_entry_point())

        # Detail sub-tab 2: MAS Services & Launchers
        svc_tab = ttk.Frame(self.detail_notebook, padding=6)
        self.detail_notebook.add(svc_tab, text="MAS Services & Launchers")

        svc_ctrl = ttk.Frame(svc_tab)
        svc_ctrl.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(svc_ctrl, text="Declared MAS Services:", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT
        )
        ttk.Button(
            svc_ctrl,
            text="Start Service",
            command=self.start_selected_service,
        ).pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(
            svc_ctrl,
            text="Stop",
            command=lambda: self.stop_selected_service(force=False),
        ).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(
            svc_ctrl,
            text="Force Kill",
            command=lambda: self.stop_selected_service(force=True),
        ).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(
            svc_ctrl,
            text="Restart",
            command=self.restart_selected_service,
        ).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(
            svc_ctrl,
            text="View Logs",
            command=self.view_selected_service_logs,
        ).pack(side=tk.LEFT, padx=(6, 0))

        svc_cols = ("masId", "displayName", "mode", "runtime", "pid", "state")
        self.services_tree = ttk.Treeview(
            svc_tab, columns=svc_cols, show="headings", selectmode="browse", height=5
        )
        for col, title, width in (
            ("masId", "MAS ID", 170),
            ("displayName", "Display Name", 240),
            ("mode", "Declared Mode", 120),
            ("runtime", "Runtime", 90),
            ("pid", "PID", 80),
            ("state", "Live State", 130),
        ):
            self.services_tree.heading(col, text=title)
            self.services_tree.column(col, width=width)
        self.services_tree.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.services_tree.bind(
            "<Double-1>", lambda _e: self.start_selected_service(allow_local_override=True)
        )

        self.launchers_var = tk.StringVar(value="Shortcuts: none")
        ttk.Label(svc_tab, textvariable=self.launchers_var, justify=tk.LEFT, wraplength=900).pack(
            fill=tk.X, pady=(2, 0)
        )

    def _build_processes_tab(self) -> None:
        proc_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(proc_tab, text="Processes & Monitor")

        proc_hdr = ttk.Frame(proc_tab)
        proc_hdr.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(
            proc_hdr,
            text="Supervised Entrypoints & MAS Processes:",
            font=("Segoe UI", 10, "bold"),
        ).pack(side=tk.LEFT)

        self.auto_refresh_var = tk.BooleanVar(master=self.root, value=True)
        ttk.Checkbutton(
            proc_hdr, text="Auto-Refresh (1.5s)", variable=self.auto_refresh_var
        ).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(proc_hdr, text="Refresh", command=self._refresh_process_tree).pack(
            side=tk.LEFT, padx=(8, 0)
        )

        ttk.Button(proc_hdr, text="Clear Exited", command=self.clear_exited_processes).pack(
            side=tk.RIGHT
        )
        ttk.Button(proc_hdr, text="Stop All", command=self.stop_all_processes).pack(
            side=tk.RIGHT, padx=(0, 6)
        )
        ttk.Button(
            proc_hdr,
            text="Force Kill Tree",
            command=lambda: self.stop_selected_process(force=True),
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(
            proc_hdr,
            text="Stop",
            command=lambda: self.stop_selected_process(force=False),
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(proc_hdr, text="Restart", command=self.restart_selected_process).pack(
            side=tk.RIGHT, padx=(0, 6)
        )
        ttk.Button(proc_hdr, text="View Logs", command=self.view_selected_process_logs).pack(
            side=tk.RIGHT, padx=(0, 6)
        )

        proc_paned = ttk.PanedWindow(proc_tab, orient=tk.VERTICAL)
        proc_paned.pack(fill=tk.BOTH, expand=True)

        top_frame = ttk.Frame(proc_paned)
        proc_paned.add(top_frame, weight=3)

        self.processes_tree = ttk.Treeview(
            top_frame,
            columns=("kind", "appId", "entryPoint", "pid", "port", "status", "uptime", "rss", "detail"),
            show="headings",
            selectmode="browse",
            height=9,
        )
        for col, title, width in (
            ("kind", "Kind", 80),
            ("appId", "App", 120),
            ("entryPoint", "Target / MAS ID", 150),
            ("pid", "PID", 70),
            ("port", "Port", 65),
            ("status", "Status", 95),
            ("uptime", "Uptime / Exit", 95),
            ("rss", "RSS (MB)", 75),
            ("detail", "Command", 360),
        ):
            self.processes_tree.heading(col, text=title)
            self.processes_tree.column(col, width=width)
        self.processes_tree.pack(fill=tk.BOTH, expand=True)
        self.processes_tree.bind("<<TreeviewSelect>>", lambda _e: self._on_process_selected())

        log_frame = ttk.LabelFrame(proc_paned, text="Live Process Output (stdout / stderr)", padding=6)
        proc_paned.add(log_frame, weight=2)

        self.log_header_var = tk.StringVar(value="Select a process above and click 'View Logs' to inspect output.")
        ttk.Label(log_frame, textvariable=self.log_header_var).pack(anchor=tk.W, pady=(0, 4))
        self.log_text = tk.Text(
            log_frame,
            height=10,
            wrap=tk.NONE,
            state=tk.DISABLED,
            font=("Consolas", 9),
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_catalog_tab(self) -> None:
        self.catalog_panel = CatalogManagerPanel(
            self.notebook,
            paths=self.paths,
            catalog_manager=self.catalog_manager,
            sources_registry=self.sources_registry,
            registry=self.registry,
            installer=self.installer,
            on_apps_changed=self.refresh_apps,
            status_callback=self._set_status,
            run_async_callback=self._run_async_op,
            show_install_actions=True,
            show_manage_actions=False,
        )
        self.notebook.add(self.catalog_panel, text="Catalogs & App Store")

    @property
    def catalog_tree(self) -> Any:
        return self.catalog_panel.catalog_tree

    @property
    def catalog_versions_tree(self) -> Any:
        return self.catalog_panel.catalog_versions_tree

    @property
    def source_combo(self) -> Any:
        return self.catalog_panel.source_combo

    @property
    def source_var(self) -> Any:
        return self.catalog_panel.source_var

    @property
    def _loaded_catalog(self) -> Optional[CatalogManifest]:
        return self.catalog_panel._loaded_catalog

    @_loaded_catalog.setter
    def _loaded_catalog(self, val: Optional[CatalogManifest]) -> None:
        if hasattr(self, "catalog_panel"):
            self.catalog_panel._loaded_catalog = val

    @property
    def _source_choices(self) -> List[Dict[str, Any]]:
        if hasattr(self, "catalog_panel"):
            return self.catalog_panel._source_choices
        return []

    @_source_choices.setter
    def _source_choices(self, val: List[Dict[str, Any]]) -> None:
        if hasattr(self, "catalog_panel"):
            self.catalog_panel._source_choices = val

    def refresh_apps(self) -> None:
        prev_selected = self._selected_app_id()
        self.apps_tree.delete(*self.apps_tree.get_children())
        records = self.registry.list_all()
        for rec in records:
            self.apps_tree.insert(
                "",
                tk.END,
                iid=rec.app_id,
                values=(
                    rec.app_id,
                    rec.name,
                    rec.version,
                    rec.channel,
                    rec.port,
                    rec.mvenv_name or "-",
                ),
            )
        target_sel = (
            prev_selected if (prev_selected and self.apps_tree.exists(prev_selected)) else None
        )
        if not target_sel and records:
            target_sel = records[0].app_id
        if target_sel:
            self.apps_tree.selection_set(target_sel)
            self.apps_tree.focus(target_sel)
        self._on_app_selected()
        if hasattr(self, "catalog_panel"):
            self.catalog_panel._render_catalog_rows()

    def _selected_app_id(self) -> Optional[str]:
        if not hasattr(self, "apps_tree"):
            return None
        sel = self.apps_tree.selection()
        return str(sel[0]) if sel else None

    def _on_app_selected(self) -> None:
        app_id = self._selected_app_id()
        if not hasattr(self, "entry_points_tree"):
            return
        self.entry_points_tree.delete(*self.entry_points_tree.get_children())
        self.services_tree.delete(*self.services_tree.get_children())
        if not app_id:
            self._current_app_details = None
            self.detail_title_var.set("Select an installed application to view details.")
            self.detail_meta_var.set("")
            self.launch_port_var.set("")
            self._refresh_process_tree()
            return

        try:
            details = self.installer.get_app_details(app_id)
        except Exception as exc:
            self._current_app_details = None
            self.detail_title_var.set(f"{app_id}: unable to load details")
            self.detail_meta_var.set(str(exc))
            return

        self._current_app_details = details
        self.launch_port_var.set(str(details.get("port") or 8000))
        prev_vers = ", ".join(details.get("previousVersions") or []) or "none"
        tags_str = ", ".join(details.get("tags") or []) or "none"
        self.detail_title_var.set(f"{details['name']} ({details['appId']} v{details['version']})")
        meta_lines = [
            f"Channel: {details['channel']}   |   Default Port: {details['port']}   |   MVenv: {details['mvenvName'] or '-'}   |   Rollback versions: {prev_vers}",
            f"Tags: {tags_str}   |   Install Path: {details['installPath']}",
            f"Description: {details.get('description') or 'No description provided.'}",
        ]
        self.detail_meta_var.set("\n".join(meta_lines))

        eps = details.get("guiEntryPoints") or []
        for idx, ep in enumerate(eps):
            ep_name = ep.get("name") or f"ep-{idx}"
            self.entry_points_tree.insert(
                "",
                tk.END,
                iid=ep_name,
                values=(
                    ep_name,
                    ep.get("context", "Python"),
                    ep.get("entryCommand", ""),
                    ep.get("description", ""),
                    ep.get("iconPath", ""),
                ),
            )
        if eps:
            first_ep = eps[0].get("name") or "ep-0"
            self.entry_points_tree.selection_set(first_ep)
            self.entry_points_tree.focus(first_ep)

        self._refresh_services_tree()
        launchers = details.get("launchers") or {}
        if hasattr(self, "launchers_var"):
            if launchers:
                summary = ", ".join(f"{k}: {v}" for k, v in launchers.items())
                self.launchers_var.set(f"Generated Launchers: {summary}")
            else:
                self.launchers_var.set("Generated Launchers: none")
        self._refresh_process_tree()

    def _refresh_services_tree(self) -> None:
        if not hasattr(self, "services_tree"):
            return
        sel = self.services_tree.selection()
        prev_mas = str(sel[0]) if sel else None
        self.services_tree.delete(*self.services_tree.get_children())
        if not self._current_app_details:
            return
        app_id = self._current_app_details["appId"]
        for svc in self._current_app_details.get("services") or []:
            mas_id = str(svc.get("masId", ""))
            live = self.supervisor.get_service_live_state(app_id, mas_id)
            live_state = live.get("state") if live else svc.get("state", "Stopped")
            pid_disp = str(live.get("pid")) if live and live.get("pid") else "-"
            self.services_tree.insert(
                "",
                tk.END,
                iid=mas_id,
                values=(
                    mas_id,
                    svc.get("displayName") or "",
                    svc.get("mode", ""),
                    svc.get("runtime", ""),
                    pid_disp,
                    live_state,
                ),
            )
        if prev_mas and self.services_tree.exists(prev_mas):
            self.services_tree.selection_set(prev_mas)

    @staticmethod
    def _format_uptime(uptime_seconds: Optional[float], exit_code: Optional[int], state: str) -> str:
        if state == "Running" and uptime_seconds is not None:
            sec = max(0, int(uptime_seconds))
            if sec < 60:
                return f"{sec}s"
            mins, rem = divmod(sec, 60)
            if mins < 60:
                return f"{mins}m {rem}s"
            hrs, mins = divmod(mins, 60)
            return f"{hrs}h {mins}m"
        if exit_code is not None:
            return f"exit {exit_code}"
        return "-"

    def _schedule_process_poll(self) -> None:
        if self._closed or self.root is None:
            return
        try:
            if not self.root.winfo_exists():
                return
            if hasattr(self, "auto_refresh_var") and self.auto_refresh_var.get():
                self._refresh_process_tree()
                self._refresh_services_tree()
                if self._active_log_process_id:
                    self._render_process_logs(self._active_log_process_id)
            self._poll_after_id = self.root.after(1500, self._schedule_process_poll)
        except Exception as exc:
            _LOG.debug("Process polling stopped: %s", exc)

    def _refresh_process_tree(self) -> None:
        if not hasattr(self, "processes_tree"):
            return
        sel = self.processes_tree.selection()
        prev_pid = str(sel[0]) if sel else None
        self.processes_tree.delete(*self.processes_tree.get_children())
        for item in self.supervisor.list_processes():
            proc_id = item["processId"]
            target = item.get("entryPoint") if item.get("kind") == "entrypoint" else item.get("masId")
            uptime_str = self._format_uptime(
                item.get("uptimeSeconds"), item.get("exitCode"), str(item.get("state"))
            )
            rss_str = f"{item['rssMb']:.1f}" if item.get("rssMb") is not None else "-"
            self.processes_tree.insert(
                "",
                tk.END,
                iid=proc_id,
                values=(
                    item.get("kind", "service"),
                    item.get("appId", ""),
                    target or item.get("masId", ""),
                    item.get("pid") if item.get("pid") is not None else "-",
                    item.get("port") if item.get("port") is not None else "-",
                    item.get("state", "Stopped"),
                    uptime_str,
                    rss_str,
                    item.get("command", ""),
                ),
            )
        if prev_pid and self.processes_tree.exists(prev_pid):
            self.processes_tree.selection_set(prev_pid)

    def _on_process_selected(self) -> None:
        sel = self.processes_tree.selection()
        if sel:
            self._render_process_logs(str(sel[0]))

    def _render_process_logs(self, process_id: str) -> None:
        if not hasattr(self, "log_text"):
            return
        try:
            logs = self.supervisor.get_process_logs(process_id, tail=200)
        except KeyError:
            return
        self._active_log_process_id = process_id
        self.log_header_var.set(
            f"{logs['appId']} / {logs['masId']} (PID {logs.get('pid') or '-'} · {logs['state']})"
        )
        lines: List[str] = []
        if logs.get("stdout"):
            lines.append("--- STDOUT ---")
            lines.extend(logs["stdout"])
        if logs.get("stderr"):
            lines.append("--- STDERR ---")
            lines.extend(logs["stderr"])
        content = "\n".join(lines) if lines else "(no output captured yet)"
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.insert("1.0", content)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def refresh_sources(self, select_url: Optional[str] = None) -> None:
        self.catalog_panel.refresh_sources(select_url=select_url)

    def refresh_catalog(self) -> None:
        self.catalog_panel.refresh_catalog()

    def _on_catalog_loaded(self, manifest: CatalogManifest, source_url: str) -> None:
        self.catalog_panel._on_catalog_loaded(manifest, source_url)

    def _render_catalog_rows(self) -> None:
        self.catalog_panel._render_catalog_rows()

    def attach_catalog_source(self) -> None:
        self.catalog_panel.attach_catalog_source()

    def remove_catalog_source(self) -> None:
        self.catalog_panel.remove_catalog_source()

    def set_default_catalog_source(self) -> None:
        self.catalog_panel.set_default_catalog_source()

    def install_selected_catalog_app(self) -> None:
        self.catalog_panel.install_selected_catalog_app()

    def install_selected_catalog_version(self) -> None:
        self.catalog_panel.install_selected_catalog_version()

    def _run_async_op(self, label: str, fn: Any, on_done: Any) -> None:
        if self._busy:
            messagebox.showinfo(
                "Busy", "Another operation is already in progress.", parent=self.root
            )
            return
        self._busy = True
        self._set_status(label)

        def _worker() -> None:
            try:
                result = fn()
                if self.root is not None:
                    self.root.after(0, lambda: self._finish_async_op(result, None, on_done))
            except Exception as exc:
                err = str(exc)
                if self.root is not None:
                    self.root.after(0, lambda: self._finish_async_op(None, err, on_done))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_async_op(self, result: Any, error: Optional[str], on_done: Any) -> None:
        self._busy = False
        if error:
            self._set_status(f"Error: {error}")
            messagebox.showerror("AuraSprout", error, parent=self.root)
            return
        self.refresh_apps()
        if hasattr(self, "mvenv_panel"):
            self.mvenv_panel.refresh()
        on_done(result)

    def install_local_package(self) -> None:
        apkg = filedialog.askopenfilename(
            title="Select .apkg package (Cancel to choose a directory)",
            filetypes=[("AuraSprout Packages", "*.apkg"), ("All Files", "*.*")],
            parent=self.root,
        )
        target_str = apkg or filedialog.askdirectory(
            title="Select application directory containing app.manifest.json",
            parent=self.root,
        )
        if not target_str:
            return
        target = Path(target_str)
        fn = (
            (lambda: self.installer.install_from_directory(target))
            if target.is_dir()
            else (lambda: self.installer.install_from_package(target))
        )
        self._run_async_op(
            f"Installing from {target.name} ...",
            fn,
            lambda rec: self._set_status(f"Installed {rec.app_id} v{rec.version}"),
        )

    def launch_selected_app(self) -> None:
        app_id = self._selected_app_id()
        if not app_id:
            return
        self._launch_entry_point_for(app_id, entry_point_name=None)

    def launch_selected_entry_point(self) -> None:
        app_id = self._selected_app_id()
        if not app_id:
            return
        sel = self.entry_points_tree.selection()
        ep_name = str(sel[0]) if sel else None
        self._launch_entry_point_for(app_id, entry_point_name=ep_name)

    def _launch_entry_point_for(self, app_id: str, entry_point_name: Optional[str]) -> None:
        port_override: Optional[int] = None
        raw_port = self.launch_port_var.get().strip() if hasattr(self, "launch_port_var") else ""
        if raw_port:
            try:
                port_override = int(raw_port)
            except ValueError:
                messagebox.showerror(
                    "Invalid Port", f"Port must be an integer, got {raw_port!r}", parent=self.root
                )
                return

        extra_args: Optional[List[str]] = None
        raw_args = self.launch_args_var.get().strip() if hasattr(self, "launch_args_var") else ""
        if raw_args:
            extra_args = split_command_tokens(raw_args)

        try:
            proc_state = self.supervisor.start_app_entrypoint(
                app_id=app_id,
                entrypoint_name=entry_point_name,
                port=port_override,
                extra_args=extra_args,
            )
        except Exception as exc:
            messagebox.showerror("Launch Failed", str(exc), parent=self.root)
            self._set_status(f"Launch failed for {app_id}: {exc}")
            return

        if proc_state is None or proc_state.process is None:
            messagebox.showinfo(
                "Launch App",
                f"No launchable entry point or LocalOnly service found for {app_id}.",
                parent=self.root,
            )
            return

        ep_label = entry_point_name or proc_state.entry_point or "default"
        cmd_preview = " ".join(str(x) for x in proc_state.command)
        self._launched_procs.append(
            {
                "appId": app_id,
                "entryPoint": ep_label,
                "proc": proc_state.process,
                "command": cmd_preview,
                "processId": proc_state.instance_id,
            }
        )
        self._refresh_process_tree()
        self._refresh_services_tree()
        self._set_status(f"Launched {app_id} ({ep_label}) as PID {proc_state.pid}")

    def _selected_service_id(self) -> Optional[str]:
        if not hasattr(self, "services_tree"):
            return None
        sel = self.services_tree.selection()
        return str(sel[0]) if sel else None

    def start_selected_service(self, allow_local_override: bool = True) -> None:
        app_id = self._selected_app_id()
        mas_id = self._selected_service_id()
        if not app_id or not mas_id:
            messagebox.showinfo(
                "Start Service",
                "Select an application and a MAS service first.",
                parent=self.root,
            )
            return
        port_override: Optional[int] = None
        raw_port = self.launch_port_var.get().strip() if hasattr(self, "launch_port_var") else ""
        if raw_port:
            try:
                port_override = int(raw_port)
            except ValueError:
                port_override = None
        try:
            st = self.supervisor.start_installed_service(
                app_id=app_id,
                mas_id=mas_id,
                allow_local_override=allow_local_override,
                port=port_override,
            )
        except Exception as exc:
            messagebox.showerror("Start Service Failed", str(exc), parent=self.root)
            self._set_status(f"Failed to start {mas_id}: {exc}")
            return
        self._refresh_services_tree()
        self._refresh_process_tree()
        self._render_process_logs(st.instance_id)
        self._set_status(f"Started service {mas_id} (PID {st.pid})")

    def stop_selected_service(self, force: bool = False) -> None:
        app_id = self._selected_app_id()
        mas_id = self._selected_service_id()
        if not app_id or not mas_id:
            return
        live = self.supervisor.get_service_live_state(app_id, mas_id)
        if live is not None:
            self.supervisor.stop_process(live["processId"], force=force)
        else:
            self.supervisor.stop_service(mas_id, force=force)
        self._refresh_services_tree()
        self._refresh_process_tree()
        self._set_status(f"{'Killed' if force else 'Stopped'} service {mas_id}")

    def restart_selected_service(self) -> None:
        app_id = self._selected_app_id()
        mas_id = self._selected_service_id()
        if not app_id or not mas_id:
            return
        live = self.supervisor.get_service_live_state(app_id, mas_id)
        allow_local = bool(live.get("allowLocalOverride")) if live else True
        if live is not None and live.get("state") == "Running":
            self.supervisor.stop_process(live["processId"], force=False)
        try:
            st = self.supervisor.start_installed_service(
                app_id=app_id,
                mas_id=mas_id,
                allow_local_override=allow_local,
            )
        except Exception as exc:
            messagebox.showerror("Restart Service Failed", str(exc), parent=self.root)
            return
        self._refresh_services_tree()
        self._refresh_process_tree()
        self._render_process_logs(st.instance_id)
        self._set_status(f"Restarted service {mas_id} (PID {st.pid})")

    def view_selected_service_logs(self) -> None:
        app_id = self._selected_app_id()
        mas_id = self._selected_service_id()
        if not app_id or not mas_id:
            return
        live = self.supervisor.get_service_live_state(app_id, mas_id)
        if live is None:
            messagebox.showinfo(
                "Service Logs",
                f"No process run recorded yet for service '{mas_id}'.",
                parent=self.root,
            )
            return
        self._render_process_logs(live["processId"])
        self.notebook.select(1)

    def toggle_selected_service_volunteer(self) -> None:
        app_id = self._selected_app_id()
        mas_id = self._selected_service_id()
        if not app_id or not mas_id:
            return
        rec = self.registry.get(app_id)
        if rec is None:
            return
        updated_svc = None
        for svc in rec.services:
            if svc.mas_id == mas_id:
                if svc.mode == "LocalOnly":
                    messagebox.showinfo(
                        "Volunteer Mode",
                        f"Service '{mas_id}' is LocalOnly and does not use cell volunteering.",
                        parent=self.root,
                    )
                    return
                svc.volunteer_enabled = not svc.volunteer_enabled
                updated_svc = svc
                break
        if updated_svc is None:
            return
        self.registry.register(rec)
        self.supervisor.ipc_server.state.lease_manager.set_volunteer_enabled(
            mas_id=mas_id,
            enabled=updated_svc.volunteer_enabled,
            mode=updated_svc.mode,
        )
        self._on_app_selected()
        self._set_status(
            f"Volunteer {'enabled' if updated_svc.volunteer_enabled else 'disabled'} for {mas_id}"
        )

    def view_selected_process_logs(self) -> None:
        sel = self.processes_tree.selection()
        if not sel:
            return
        self._render_process_logs(str(sel[0]))

    def restart_selected_process(self) -> None:
        sel = self.processes_tree.selection()
        if not sel:
            return
        proc_id = str(sel[0])
        try:
            st = self.supervisor.restart_process(proc_id)
        except Exception as exc:
            messagebox.showerror("Restart Failed", str(exc), parent=self.root)
            return
        self._refresh_process_tree()
        self._refresh_services_tree()
        self._render_process_logs(st.instance_id)
        self._set_status(f"Restarted {st.mas_id} (PID {st.pid})")

    def stop_all_processes(self) -> None:
        running = self.supervisor.list_processes(state="Running")
        for item in running:
            self.supervisor.stop_process(item["processId"], force=False)
        self._refresh_process_tree()
        self._refresh_services_tree()
        self._set_status(f"Stopped {len(running)} running process(es)")

    def clear_exited_processes(self) -> None:
        cleared = self.supervisor.clear_exited_processes()
        self._refresh_process_tree()
        self._set_status(f"Cleared {cleared} exited process record(s)")

    def stop_selected_process(self, force: bool = False) -> None:
        sel = self.processes_tree.selection()
        if not sel:
            return
        proc_id = str(sel[0])
        if proc_id.startswith("proc-"):
            idx = int(proc_id.split("-", 1)[1])
            if 0 <= idx < len(self._launched_procs):
                proc: subprocess.Popen[Any] = self._launched_procs[idx]["proc"]
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                self._refresh_process_tree()
                self._set_status(f"Stopped PID {proc.pid}")
            return
        res = self.supervisor.stop_process(proc_id, force=force)
        self._refresh_process_tree()
        self._refresh_services_tree()
        if self._active_log_process_id == proc_id:
            self._render_process_logs(proc_id)
        self._set_status(
            f"{'Killed' if force else 'Stopped'} PID {res.get('pid') or '-'}"
        )

    def open_selected_install_dir(self) -> None:
        if self._current_app_details and self._current_app_details.get("installPath"):
            _open_folder_in_explorer(Path(self._current_app_details["installPath"]))

    def open_selected_app_data_dir(self) -> None:
        if self._current_app_details and self._current_app_details.get("appDataDir"):
            _open_folder_in_explorer(Path(self._current_app_details["appDataDir"]))

    def rollback_selected_app(self) -> None:
        app_id = self._selected_app_id()
        if not app_id:
            return
        if not messagebox.askyesno(
            "Rollback App", f"Roll back '{app_id}' to its previous version?", parent=self.root
        ):
            return
        self._run_async_op(
            f"Rolling back {app_id} ...",
            lambda: self.installer.rollback_app(app_id),
            lambda rec: self._set_status(f"Rolled back {rec.app_id} to v{rec.version}"),
        )

    def uninstall_selected_app(self) -> None:
        app_id = self._selected_app_id()
        if not app_id:
            return
        if not messagebox.askyesno("Uninstall App", f"Uninstall '{app_id}'?", parent=self.root):
            return
        remove_mvenv = messagebox.askyesno(
            "Remove MVenv",
            f"Also delete the managed virtual environment for '{app_id}'?",
            parent=self.root,
        )
        self._run_async_op(
            f"Uninstalling {app_id} ...",
            lambda: self.installer.uninstall_app(app_id, remove_mvenv=remove_mvenv),
            lambda ok: self._set_status(
                f"Uninstalled {app_id}" if ok else f"{app_id} was not installed"
            ),
        )

    def open_web_portal(self) -> str:
        if self._web_server is None:
            st = ManagementServerState(
                paths=self.paths,
                mvenv_manager=self.mvenv_manager,
                registry=self.registry,
                installer=self.installer,
                supervisor=self.supervisor,
            )
            self._web_server = SproutManagementServer(state=st).start()
        url = self._web_server.auth_url
        try:
            webbrowser.open(url)
        except Exception as exc:
            _LOG.debug("Could not open browser for %s: %s", url, exc)
            messagebox.showinfo("AuraSprout Web Portal", f"Portal URL:\n{url}", parent=self.root)
        return url


def launch_desktop_hub(paths: Optional[SproutPaths] = None) -> int:
    if not HAS_TK:
        print(
            "[AuraSprout GUI] Tkinter is not available in this Python environment.", file=sys.stderr
        )
        return 1
    root = tk.Tk()
    hub = SproutDesktopHub(root=root, paths=paths)

    def _on_close() -> None:
        try:
            hub.close()
        finally:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    root.mainloop()
    return 0
