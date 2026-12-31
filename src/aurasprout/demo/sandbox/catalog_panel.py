"""Reusable Tkinter CatalogManagerPanel used by DemoSandboxConsole."""

from __future__ import annotations

import logging
import os
import platform
import subprocess
import threading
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


from aurasprout.catalog.git_catalog import git_repo_status, is_git_source
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import RELEASE_CHANNELS, CatalogManifest
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.registry import InstalledAppsRegistry
from aurasprout.installer.self_install import self_update_from_catalog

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
        busy_callback: Optional[Callable[[bool, str], None]] = None,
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
        self.busy_callback = busy_callback
        self.run_async_callback = run_async_callback
        self.on_publish_callback = on_publish_callback
        self.on_git_push_callback = on_git_push_callback
        self.show_install_actions = show_install_actions and (installer is not None)
        self.show_manage_actions = show_manage_actions
        self._loaded_catalog: Optional[CatalogManifest] = None
        self._loaded_source_url: Optional[str] = None
        self._loaded_work_dir: Optional[Path] = None
        self._source_choices: List[Dict[str, Any]] = []
        self._busy = False
        self._destroyed = False

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh_sources()
        self._schedule_auto_sync()

    AUTO_SYNC_INTERVAL_MS = 600_000

    def _schedule_auto_sync(self) -> None:
        self._safe_after(self.AUTO_SYNC_INTERVAL_MS, self._auto_sync_tick)

    def _auto_sync_tick(self) -> None:
        if self._destroyed:
            return
        try:
            self.refresh_catalog()
        except Exception as exc:
            _LOG.debug("CatalogManagerPanel auto-sync error: %s", exc)
        self._schedule_auto_sync()

    def _on_destroy(self, event: Any) -> None:
        if getattr(event, "widget", None) is self:
            self._destroyed = True
            self.on_apps_changed = None
            self.status_callback = None
            self.busy_callback = None
            self.run_async_callback = None
            self.on_publish_callback = None
            self.on_git_push_callback = None

    def _emit_status(self, text: str) -> None:
        if self.status_callback is not None:
            self.status_callback(text)

    def _set_panel_busy(self, busy: bool, label: str = "") -> None:
        if self._destroyed:
            return
        if self.busy_callback is not None:
            self.busy_callback(busy, label)
            return
        if label:
            self._emit_status(label)
        if hasattr(self, "panel_progress"):
            if busy:
                if not self.panel_progress.winfo_ismapped():
                    self.panel_progress.pack(side=tk.LEFT, padx=(8, 0))
                self.panel_progress.start(12)
            else:
                self.panel_progress.stop()
                if self.panel_progress.winfo_ismapped():
                    self.panel_progress.pack_forget()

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
        self.panel_progress = ttk.Progressbar(src_frame, mode="indeterminate", length=110)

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
            self.install_editable_var = tk.BooleanVar(master=self, value=True)
            ttk.Button(
                filter_bar,
                text="Install to Folder...",
                command=lambda: self.install_selected_catalog_app(choose_folder=True),
            ).pack(side=tk.RIGHT, padx=(6, 0))
            self.install_btn = ttk.Button(
                filter_bar,
                text="Install / Update Latest",
                command=self.install_selected_catalog_app,
            )
            self.install_btn.pack(side=tk.RIGHT)
            ttk.Checkbutton(
                filter_bar,
                text="Editable (Git)",
                variable=self.install_editable_var,
            ).pack(side=tk.RIGHT, padx=(0, 8))

        if self.show_manage_actions:
            manage_bar = ttk.Frame(self)
            manage_bar.pack(fill=tk.X, pady=(0, 6))
            ttk.Button(
                manage_bar,
                text="Add Git App...",
                command=self.add_git_app_to_catalog,
            ).pack(side=tk.LEFT)
            ttk.Button(
                manage_bar,
                text="Publish .apkg / Dir...",
                command=self._handle_publish_action,
            ).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(
                manage_bar,
                text="Remove App",
                command=self.remove_selected_catalog_app,
            ).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(
                manage_bar,
                text="Commit & Push Git",
                command=self._handle_git_push_action,
            ).pack(side=tk.LEFT, padx=(6, 0))
            self.catalog_git_status_var = tk.StringVar(master=self, value="")
            ttk.Label(
                manage_bar,
                textvariable=self.catalog_git_status_var,
                anchor=tk.E,
            ).pack(side=tk.RIGHT, fill=tk.X, expand=True)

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

        ver_cols = ("version", "channel", "source", "port", "size", "sha256", "changelog")
        self.catalog_versions_tree = ttk.Treeview(
            cat_detail, columns=ver_cols, show="headings", selectmode="browse", height=5
        )
        for col, title, width in (
            ("version", "Version", 90),
            ("channel", "Channel", 80),
            ("source", "Source", 105),
            ("port", "Default Port", 80),
            ("size", "Ref / Size", 115),
            ("sha256", "Commit / SHA-256", 145),
            ("changelog", "Changelog / Target", 260),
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

    def _update_git_status_label(self, entry: Optional[Dict[str, Any]], work_dir: Optional[Path]) -> None:
        if not hasattr(self, "catalog_git_status_var"):
            return
        if entry is None:
            self.catalog_git_status_var.set("")
            return
        source_url = str(entry["url"])
        if is_git_source(source_url):
            if work_dir is not None and (work_dir / ".git").is_dir():
                st = git_repo_status(work_dir)
                if st["dirty"] or st["ahead"] > 0:
                    self.catalog_git_status_var.set("Git: local changes pending push")
                else:
                    br = st.get("branch") or entry.get("branch") or "HEAD"
                    self.catalog_git_status_var.set(f"Git ({br}): synced")
            else:
                self.catalog_git_status_var.set("Git: ready")
        elif source_url.lower().startswith(("http://", "https://")):
            self.catalog_git_status_var.set("HTTP (read-only)")
        else:
            local_dir = Path(source_url).resolve()
            if (local_dir / ".git").is_dir():
                st = git_repo_status(local_dir)
                suffix = "local changes pending push" if (st["dirty"] or st["ahead"] > 0) else "synced"
                self.catalog_git_status_var.set(f"Local Git: {suffix}")
            else:
                self.catalog_git_status_var.set("Local Folder (writable)")

    def _resolve_writable_manager(self, entry: Optional[Dict[str, Any]] = None) -> SproutCatalogManager:
        target_entry = entry if entry is not None else self._selected_source_entry()
        if target_entry is None:
            return self.catalog_manager
        source_url = str(target_entry["url"])
        return self.catalog_manager.open_writable_catalog(
            source_url,
            branch=target_entry.get("branch"),
            pull_if_clean=True,
        )

    def _effective_install_source(self, entry: Dict[str, Any]) -> str:
        source_url = str(entry["url"])
        if (
            self._loaded_work_dir is not None
            and self._loaded_source_url == source_url
            and (self._loaded_work_dir / "catalog.json").is_file()
        ):
            if (self._loaded_work_dir / ".git").is_dir():
                st = git_repo_status(self._loaded_work_dir)
                if st["dirty"] or st["ahead"] > 0:
                    return str(self._loaded_work_dir)
            return str(self._loaded_work_dir)
        return source_url

    def refresh_catalog(self) -> None:
        entry = self._selected_source_entry()
        if entry is None:
            self._loaded_catalog = None
            self._loaded_source_url = None
            self._loaded_work_dir = None
            self._update_git_status_label(None, None)
            self._render_catalog_rows()
            return
        source_url = str(entry["url"])
        branch = entry.get("branch")
        self._set_panel_busy(True, f"Loading catalog: {source_url} ...")

        def _worker() -> None:
            try:
                work_dir: Optional[Path] = None
                if self.show_manage_actions and (
                    is_git_source(source_url) or not source_url.lower().startswith(("http://", "https://"))
                ):
                    work_mgr = self.catalog_manager.open_writable_catalog(
                        source_url, branch=branch, pull_if_clean=True
                    )
                    manifest = work_mgr.manifest
                    work_dir = work_mgr.catalog_dir
                else:
                    manifest = self.catalog_manager.fetch_remote_manifest(
                        source_url, branch=branch
                    )
                self._safe_after(
                    0,
                    lambda: (
                        self._set_panel_busy(False),
                        self._on_catalog_loaded(manifest, source_url, work_dir=work_dir),
                    ),
                )
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(
                    0,
                    lambda: (
                        self._set_panel_busy(False),
                        self._on_catalog_error(source_url, err_msg),
                    ),
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _on_catalog_loaded(
        self,
        manifest: CatalogManifest,
        source_url: str,
        *,
        work_dir: Optional[Path] = None,
    ) -> None:
        if self._destroyed:
            return
        self._loaded_catalog = manifest
        self._loaded_source_url = source_url
        self._loaded_work_dir = work_dir
        self._update_git_status_label(self._selected_source_entry(), work_dir)
        self._render_catalog_rows()
        self._emit_status(f"Loaded {len(manifest.apps)} app(s) from {source_url}")

    def _on_catalog_error(self, source_url: str, err_msg: str) -> None:
        if self._destroyed:
            return
        self._loaded_catalog = None
        self._loaded_source_url = source_url
        self._loaded_work_dir = None
        self._update_git_status_label(self._selected_source_entry(), None)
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
            if ve.is_git:
                src_disp = "git"
                ref_or_size = ve.git_ref or "HEAD"
                if ve.git_subdir:
                    ref_or_size = f"{ref_or_size} [{ve.git_subdir}]"
                hash_disp = (ve.git_commit_sha[:12] + "...") if ve.git_commit_sha else "-"
                note_disp = ve.changelog or (ve.git_url or "")
            else:
                src_disp = ".apkg"
                ref_or_size = str(ve.bundle_size_bytes or "-")
                hash_disp = (ve.bundle_sha256[:12] + "...") if ve.bundle_sha256 else "-"
                note_disp = ve.changelog or ""
            self.catalog_versions_tree.insert(
                "",
                tk.END,
                iid=ver_key,
                values=(
                    ve.version,
                    ve.channel,
                    src_disp,
                    ve.default_port or "-",
                    ref_or_size,
                    hash_disp,
                    note_disp,
                ),
            )
        children = self.catalog_versions_tree.get_children()
        if children:
            self.catalog_versions_tree.selection_set(children[0])

    def attach_catalog_source(self) -> None:
        parent_win = self.winfo_toplevel()
        url = simpledialog.askstring(
            "Attach Catalog",
            "Enter catalog URL (http://...), Git repo (optional #branch), or local folder path:",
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
        self._set_panel_busy(True, label)

        def _worker() -> None:
            try:
                result = fn()
                self._safe_after(0, lambda: self._finish_op(result, None, on_done))
            except Exception as exc:
                _LOG.exception("Catalog panel operation failed (%s)", label)
                err = str(exc)
                self._safe_after(0, lambda: self._finish_op(None, err, on_done))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_op(self, result: Any, error: Optional[str], on_done: Any) -> None:
        self._busy = False
        self._set_panel_busy(False)
        if error:
            self._emit_status(f"Error: {error}")
            messagebox.showerror("AuraSprout", error, parent=self.winfo_toplevel())
            return
        if self.on_apps_changed is not None:
            self.on_apps_changed()
        self._render_catalog_rows()
        on_done(result)

    def _prompt_git_app_dialog(self) -> Optional[Dict[str, Any]]:
        parent_win = self.winfo_toplevel()
        dlg = tk.Toplevel(parent_win)
        dlg.title("Add Git-Hosted App to Catalog")
        dlg.transient(parent_win)
        dlg.grab_set()
        dlg.resizable(False, False)

        result: Dict[str, Any] = {}
        body = ttk.Frame(dlg, padding=12)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            body,
            text="AuraSprout will inspect app.manifest.json in the repository automatically.",
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))

        ttk.Label(body, text="Git Repo URL:").grid(row=1, column=0, sticky=tk.W, pady=3)
        url_var = tk.StringVar(master=dlg)
        url_entry = ttk.Entry(body, textvariable=url_var, width=54)
        url_entry.grid(row=1, column=1, sticky=tk.EW, padx=(8, 0), pady=3)

        ttk.Label(body, text="Branch / Ref (optional):").grid(row=2, column=0, sticky=tk.W, pady=3)
        branch_var = tk.StringVar(master=dlg)
        ttk.Entry(body, textvariable=branch_var, width=54).grid(
            row=2, column=1, sticky=tk.EW, padx=(8, 0), pady=3
        )

        ttk.Label(body, text="Subdirectory (optional):").grid(row=3, column=0, sticky=tk.W, pady=3)
        subdir_var = tk.StringVar(master=dlg)
        ttk.Entry(body, textvariable=subdir_var, width=54).grid(
            row=3, column=1, sticky=tk.EW, padx=(8, 0), pady=3
        )

        ttk.Label(body, text="Channel:").grid(row=4, column=0, sticky=tk.W, pady=3)
        ch_var = tk.StringVar(master=dlg, value="stable")
        ttk.Combobox(
            body,
            textvariable=ch_var,
            state="readonly",
            values=RELEASE_CHANNELS,
            width=18,
        ).grid(row=4, column=1, sticky=tk.W, padx=(8, 0), pady=3)

        ttk.Label(body, text="Changelog / Notes:").grid(row=5, column=0, sticky=tk.W, pady=3)
        notes_var = tk.StringVar(master=dlg)
        ttk.Entry(body, textvariable=notes_var, width=54).grid(
            row=5, column=1, sticky=tk.EW, padx=(8, 0), pady=3
        )

        btn_row = ttk.Frame(body)
        btn_row.grid(row=6, column=0, columnspan=2, sticky=tk.E, pady=(10, 0))

        def _submit() -> None:
            git_url = url_var.get().strip()
            if not git_url:
                messagebox.showerror(
                    "Git Repository URL Required",
                    "Enter a Git repository URL or local Git repo path.",
                    parent=dlg,
                )
                return
            result["git_url"] = git_url
            result["branch"] = branch_var.get().strip() or None
            result["subdir"] = subdir_var.get().strip() or None
            result["channel"] = ch_var.get().strip() or "stable"
            result["changelog"] = notes_var.get().strip()
            dlg.destroy()

        ttk.Button(btn_row, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="Add to Catalog", command=_submit).pack(
            side=tk.RIGHT, padx=(0, 6)
        )
        body.columnconfigure(1, weight=1)
        url_entry.focus_set()
        dlg.bind("<Return>", lambda _e: _submit())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        parent_win.wait_window(dlg)
        return result or None

    def add_git_app_to_catalog(self) -> None:
        entry = self._selected_source_entry()
        if entry is None:
            messagebox.showinfo(
                "Add Git App", "Select a writable catalog first.", parent=self.winfo_toplevel()
            )
            return
        form = self._prompt_git_app_dialog()
        if not form:
            return
        source_url = str(entry["url"])

        def _work() -> tuple[CatalogManifest, Path, Any]:
            work_mgr = self._resolve_writable_manager(entry)
            ve = work_mgr.publish_git_app(
                form["git_url"],
                branch=form["branch"],
                subdir=form["subdir"],
                channel=form["channel"],
                changelog=form["changelog"],
            )
            return work_mgr.manifest, work_mgr.catalog_dir, ve

        def _done(res: tuple[CatalogManifest, Path, Any]) -> None:
            manifest, work_dir, ve = res
            self._on_catalog_loaded(manifest, source_url, work_dir=work_dir)
            suffix = " Click 'Commit & Push Git' to publish." if is_git_source(source_url) else ""
            self._emit_status(f"Added Git app v{ve.version} ({ve.git_url}).{suffix}")

        self._run_op(f"Inspecting {form['git_url']} ...", _work, _done)

    def remove_selected_catalog_app(self) -> None:
        entry = self._selected_source_entry()
        sel = self.catalog_tree.selection()
        if entry is None or not sel:
            messagebox.showinfo(
                "Remove App",
                "Select a catalog and an application to remove.",
                parent=self.winfo_toplevel(),
            )
            return
        app_id = str(sel[0])
        if not messagebox.askyesno(
            "Remove App",
            f"Remove '{app_id}' from catalog '{entry['label'] or entry['url']}'?",
            parent=self.winfo_toplevel(),
        ):
            return
        source_url = str(entry["url"])

        def _work() -> tuple[CatalogManifest, Path, bool]:
            work_mgr = self._resolve_writable_manager(entry)
            deleted = work_mgr.delete_app(app_id)
            return work_mgr.manifest, work_mgr.catalog_dir, deleted

        def _done(res: tuple[CatalogManifest, Path, bool]) -> None:
            manifest, work_dir, deleted = res
            self._on_catalog_loaded(manifest, source_url, work_dir=work_dir)
            self._emit_status(
                f"Removed {app_id} from catalog" if deleted else f"{app_id} not found in catalog"
            )

        self._run_op(f"Removing {app_id} ...", _work, _done)

    def _handle_git_push_action(self) -> None:
        if self.on_git_push_callback is not None:
            self.on_git_push_callback()
            return
        entry = self._selected_source_entry()
        if entry is None:
            messagebox.showinfo(
                "Commit & Push Git",
                "Select a Git catalog first.",
                parent=self.winfo_toplevel(),
            )
            return
        source_url = str(entry["url"])
        is_git = is_git_source(source_url) or (
            not source_url.lower().startswith(("http://", "https://"))
            and (Path(source_url).resolve() / ".git").is_dir()
        )
        if not is_git:
            messagebox.showinfo(
                "Commit & Push Git",
                "The selected catalog is not a Git repository.",
                parent=self.winfo_toplevel(),
            )
            return
        msg = simpledialog.askstring(
            "Commit & Push Git Catalog",
            "Commit message:",
            initialvalue="chore(catalog): update applications",
            parent=self.winfo_toplevel(),
        )
        if msg is None:
            return
        branch = entry.get("branch")
        remote_arg = source_url if is_git_source(source_url) else None

        def _work() -> tuple[CatalogManifest, Path, Dict[str, Any]]:
            work_mgr = self._resolve_writable_manager(entry)
            res = work_mgr.push_git(
                remote_url=remote_arg,
                branch=branch,
                commit_message=msg.strip() or None,
            )
            return work_mgr.manifest, work_mgr.catalog_dir, res

        def _done(res: tuple[CatalogManifest, Path, Dict[str, Any]]) -> None:
            manifest, work_dir, push_res = res
            self._on_catalog_loaded(manifest, source_url, work_dir=work_dir)
            sha = str(push_res.get("commitSha") or "")[:8]
            br = push_res.get("branch") or "HEAD"
            self._emit_status(
                f"Pushed catalog to {push_res.get('remoteUrl')} [{br}@{sha}] ({push_res.get('appCount', 0)} apps)"
            )

        self._run_op(f"Pushing catalog to {source_url} ...", _work, _done)

    def _handle_publish_action(self) -> None:
        if self.on_publish_callback is not None:
            self.on_publish_callback()
            return
        entry = self._selected_source_entry()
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
        source_url = str(entry["url"]) if entry is not None else str(self.catalog_manager.catalog_dir)

        def _work() -> tuple[CatalogManifest, Path, Any]:
            work_mgr = self._resolve_writable_manager(entry)
            ve = work_mgr.publish_package(target, channel="stable")
            return work_mgr.manifest, work_mgr.catalog_dir, ve

        def _done(res: tuple[CatalogManifest, Path, Any]) -> None:
            manifest, work_dir, ve = res
            self._on_catalog_loaded(manifest, source_url, work_dir=work_dir)
            self._emit_status(f"Published {target.name} v{ve.version}")

        self._run_op(f"Publishing {target.name} ...", _work, _done)

    def _run_self_update(
        self,
        *,
        source_url: str,
        display_source: str,
        version: Optional[str] = None,
        channel: str = "stable",
        editable: Optional[bool] = None,
    ) -> None:
        ver_label = f" to v{version}" if version else ""
        if not messagebox.askyesno(
            "Update AuraSprout",
            f"Update your standalone AuraSprout Hub{ver_label} from '{display_source}'?",
            parent=self.winfo_toplevel(),
        ):
            return
        self._run_op(
            f"Updating AuraSprout{ver_label} from {display_source} ...",
            lambda: self_update_from_catalog(
                source=source_url,
                version=version,
                channel=channel,
                editable=editable,
                paths=self.paths,
            ),
            lambda rep: (
                self._render_catalog_rows(),
                self._emit_status(
                    f"Updated AuraSprout {rep.get('previousVersion')} -> {rep.get('newVersion')} (restart AuraSprout to reload)"
                ),
                messagebox.showinfo(
                    "AuraSprout Updated",
                    f"Updated AuraSprout {rep.get('previousVersion')} -> {rep.get('newVersion')}.\n\n"
                    "Restart AuraSprout to load the updated version.",
                    parent=self.winfo_toplevel(),
                ),
            ),
        )

    def install_selected_catalog_app(self, choose_folder: bool = False) -> None:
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
        workspace_dir: Optional[Path] = None
        if choose_folder:
            chosen = filedialog.askdirectory(
                title=f"Select folder to clone/install {app_id} into",
                parent=self.winfo_toplevel(),
            )
            if not chosen:
                return
            workspace_dir = Path(chosen)
        ch = self.channel_var.get()
        channel = None if ch == "all" else ch
        source_arg = self._effective_install_source(entry)
        editable_choice = (
            bool(self.install_editable_var.get()) if hasattr(self, "install_editable_var") else True
        )
        if (
            app_id == "aurasprout"
            and workspace_dir is None
            and (self.paths.user_root / "standalone_install.json").is_file()
        ):
            self._run_self_update(
                source_url=source_arg,
                display_source=str(entry["url"]),
                channel=channel or "stable",
                editable=editable_choice,
            )
            return
        installer = self.installer
        self._run_op(
            f"Installing {app_id} from {entry['url']} ...",
            lambda: installer.install_from_catalog(
                source=source_arg,
                app_id=app_id,
                channel=channel,
                workspace_dir=workspace_dir,
                editable=editable_choice,
            ),
            lambda rec: (
                self._render_catalog_rows(),
                self._emit_status(f"Installed {rec.app_id} v{rec.version}"),
            ),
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
        source_arg = self._effective_install_source(entry)
        app_entry = self._loaded_catalog.apps.get(app_id) if self._loaded_catalog else None
        ver_entry = app_entry.versions.get(ver_key) if app_entry else None
        channel = ver_entry.channel if ver_entry else None
        version = ver_entry.version if ver_entry else ver_key
        editable_choice = (
            bool(self.install_editable_var.get()) if hasattr(self, "install_editable_var") else True
        )
        if app_id == "aurasprout" and (self.paths.user_root / "standalone_install.json").is_file():
            self._run_self_update(
                source_url=source_arg,
                display_source=str(entry["url"]),
                version=version,
                channel=channel or "stable",
                editable=editable_choice,
            )
            return
        installer = self.installer
        self._run_op(
            f"Installing {app_id} v{version} from {entry['url']} ...",
            lambda: installer.install_from_catalog(
                source=source_arg,
                app_id=app_id,
                version=version,
                channel=channel,
                editable=editable_choice,
            ),
            lambda rec: (
                self._render_catalog_rows(),
                self._emit_status(f"Installed {rec.app_id} v{rec.version}"),
            ),
        )
