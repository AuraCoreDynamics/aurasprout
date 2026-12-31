"""Tkinter Host Console for Demo Git Catalog management and Windows Sandbox launching."""

from __future__ import annotations

import logging
import os
import platform
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    HAS_TK = True
except ImportError:
    HAS_TK = False
    tk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]

from aurasprout.contracts.paths import SproutPaths
from aurasprout.demo.sandbox.catalog_host import DemoCatalogHost
from aurasprout.demo.sandbox.wsb import SandboxLaunchSpec, SandboxSpawner
from aurasprout.demo.sandbox.catalog_panel import CatalogManagerPanel

_FrameBase = ttk.Frame if HAS_TK and ttk is not None else object
_LOG = logging.getLogger(__name__)


def _open_folder(folder: Path) -> None:
    target = str(Path(folder).resolve())
    sys_name = platform.system().lower()
    if sys_name == "windows" and hasattr(os, "startfile"):
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys_name == "darwin":
        subprocess.Popen(["open", target], shell=False)
    else:
        subprocess.Popen(["xdg-open", target], shell=False)


class DemoSandboxConsole(_FrameBase):
    """Host-side GUI reusing `CatalogManagerPanel` to manage a Git demo catalog and spawn Sandboxes."""

    def __init__(
        self,
        master: Any = None,
        *,
        host: Optional[DemoCatalogHost] = None,
        spawner: Optional[SandboxSpawner] = None,
        paths: Optional[SproutPaths] = None,
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        if not HAS_TK:
            raise RuntimeError("Tkinter is not available in the current Python environment.")
        super().__init__(master, padding=10)
        self.paths = paths or SproutPaths()
        self.host = host or DemoCatalogHost(paths=self.paths)
        self.spawner = spawner or SandboxSpawner(self.host)
        self.status_callback = status_callback
        self._busy = False
        self._destroyed = False

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh_all()

    def _on_destroy(self, event: Any) -> None:
        if getattr(event, "widget", None) is self:
            self._destroyed = True
            self.status_callback = None

    def _set_status(self, text: str) -> None:
        if hasattr(self, "status_var") and self.status_var is not None:
            self.status_var.set(text)
        if self.status_callback is not None:
            self.status_callback(text)

    def _safe_after(self, delay: int, fn: Callable[[], None]) -> None:
        try:
            if not self._destroyed and self.winfo_exists():
                self.after(delay, fn)
        except Exception as exc:
            _LOG.debug("Skipping DemoSandboxConsole callback after disposal: %s", exc)

    def _run_async(self, label: str, fn: Any, on_done: Any) -> None:
        if self._busy:
            messagebox.showinfo(
                "Busy", "Another operation is already running.", parent=self.winfo_toplevel()
            )
            return
        self._busy = True
        self._set_status(label)

        def _worker() -> None:
            try:
                result = fn()
                self._safe_after(0, lambda: self._finish_async(result, None, on_done))
            except Exception as exc:
                err = str(exc)
                self._safe_after(0, lambda: self._finish_async(None, err, on_done))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_async(self, result: Any, error: Optional[str], on_done: Any) -> None:
        self._busy = False
        if error:
            self._set_status(f"Error: {error}")
            messagebox.showerror("AuraSprout Demo Sandbox", error, parent=self.winfo_toplevel())
            return
        self.refresh_all()
        if on_done is not None:
            on_done(result)

    def _build_ui(self) -> None:
        hdr = ttk.LabelFrame(self, text="Host Demo Git Catalog Remote", padding=8)
        hdr.pack(fill=tk.X, pady=(0, 8))

        self.summary_var = tk.StringVar(master=self, value="Loading demo catalog state...")
        ttk.Label(hdr, textvariable=self.summary_var, justify=tk.LEFT).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        btn_box = ttk.Frame(hdr)
        btn_box.pack(side=tk.RIGHT)
        ttk.Button(btn_box, text="Init Demo Git Catalog", command=self.init_demo_catalog).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_box, text="Pull", command=self.pull_demo_catalog).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_box, text="Commit & Push", command=self.push_demo_catalog).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(
            btn_box,
            text="Open Demo Root",
            command=lambda: _open_folder(self.host.demo_root),
        ).pack(side=tk.LEFT)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self._build_apps_tab()
        self._build_catalog_tab()
        self._build_sandbox_tab()

        self.status_var = tk.StringVar(master=self, value="Ready")
        ttk.Label(self, textvariable=self.status_var, anchor=tk.W, padding=(2, 6, 2, 0)).pack(
            fill=tk.X
        )

    def _build_apps_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="1. Demo Apps & Distributions")

        bar = ttk.Frame(tab)
        bar.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(bar, text="Register App Dir...", command=self.register_app_dialog).pack(
            side=tk.LEFT
        )
        ttk.Button(
            bar, text="Discover Workspace Apps", command=self.discover_and_register_apps
        ).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(bar, text="Unregister", command=self.unregister_selected_app).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(
            bar, text="Build & Publish All -> Push", command=self.build_and_publish_all
        ).pack(side=tk.RIGHT)
        ttk.Button(
            bar,
            text="Build + Move to Catalog & Push",
            command=self.publish_selected_app,
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(bar, text="Build .apkg", command=self.build_selected_app).pack(
            side=tk.RIGHT, padx=(0, 6)
        )

        cols = ("appId", "version", "staged", "published", "sourceDir")
        self.apps_tree = ttk.Treeview(tab, columns=cols, show="headings", selectmode="browse")
        for col, title, width in (
            ("appId", "App ID", 140),
            ("version", "Source Version", 110),
            ("staged", "Staged .apkg", 150),
            ("published", "In Demo Catalog", 160),
            ("sourceDir", "Source Directory", 420),
        ):
            self.apps_tree.heading(col, text=title)
            self.apps_tree.column(col, width=width)
        self.apps_tree.pack(fill=tk.BOTH, expand=True)

    def _build_catalog_tab(self) -> None:
        self.catalog_panel = CatalogManagerPanel(
            self.notebook,
            paths=self.paths,
            catalog_manager=self.host.catalog_manager,
            sources_registry=self.host.sources_registry,
            installer=None,
            status_callback=self._set_status,
            on_publish_callback=self.publish_selected_or_prompt,
            on_git_push_callback=self.push_demo_catalog,
            show_install_actions=False,
            show_manage_actions=True,
        )
        self.notebook.add(self.catalog_panel, text="2. Demo Catalog Manager")

    def _build_sandbox_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="3. Windows Sandbox Spawner")

        opts = ttk.LabelFrame(tab, text="Spawn New Clean-Room Sandbox Instance", padding=8)
        opts.pack(fill=tk.X, pady=(0, 8))

        row1 = ttk.Frame(opts)
        row1.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row1, text="Mode:").pack(side=tk.LEFT)
        self.sbx_mode_var = tk.StringVar(master=self, value="interactive")
        ttk.Combobox(
            row1,
            textvariable=self.sbx_mode_var,
            state="readonly",
            values=("interactive", "noninteractive"),
            width=15,
        ).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(row1, text="UI:").pack(side=tk.LEFT)
        self.sbx_ui_var = tk.StringVar(master=self, value="desktop")
        ttk.Combobox(
            row1,
            textvariable=self.sbx_ui_var,
            state="readonly",
            values=("desktop", "web", "none"),
            width=10,
        ).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(row1, text="Memory (MB):").pack(side=tk.LEFT)
        self.sbx_mem_var = tk.StringVar(master=self, value="4096")
        ttk.Entry(row1, textvariable=self.sbx_mem_var, width=8).pack(side=tk.LEFT, padx=(4, 12))

        self.sbx_net_var = tk.BooleanVar(master=self, value=True)
        ttk.Checkbutton(row1, text="Networking", variable=self.sbx_net_var).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        self.sbx_dry_var = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(row1, text="Prepare .wsb Only (Dry Run)", variable=self.sbx_dry_var).pack(
            side=tk.LEFT
        )

        row2 = ttk.Frame(opts)
        row2.pack(fill=tk.X)
        ttk.Label(row2, text="Preinstall App IDs (optional, comma-sep):").pack(side=tk.LEFT)
        self.sbx_preinstall_var = tk.StringVar(master=self, value="")
        ttk.Entry(row2, textvariable=self.sbx_preinstall_var, width=28).pack(
            side=tk.LEFT, padx=(4, 12)
        )
        ttk.Label(row2, text="Non-interactive Cmd:").pack(side=tk.LEFT)
        self.sbx_cmd_var = tk.StringVar(master=self, value="")
        ttk.Entry(row2, textvariable=self.sbx_cmd_var, width=30).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 8)
        )
        ttk.Button(row2, text="Spawn Sandbox", command=self.spawn_sandbox_instance).pack(
            side=tk.RIGHT
        )

        hist_hdr = ttk.Frame(tab)
        hist_hdr.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(hist_hdr, text="Spawned Sandbox Instances:", font=("Segoe UI", 9, "bold")).pack(
            side=tk.LEFT
        )
        ttk.Button(hist_hdr, text="Refresh Instances", command=self.refresh_instances).pack(
            side=tk.RIGHT
        )
        ttk.Button(
            hist_hdr,
            text="Open Selected Output",
            command=self.open_selected_instance_output,
        ).pack(side=tk.RIGHT, padx=(0, 6))

        inst_cols = ("instanceId", "state", "mode", "ui", "pid", "wsbPath")
        self.instances_tree = ttk.Treeview(
            tab, columns=inst_cols, show="headings", selectmode="browse"
        )
        for col, title, width in (
            ("instanceId", "Instance ID", 170),
            ("state", "State", 90),
            ("mode", "Mode", 110),
            ("ui", "UI", 80),
            ("pid", "PID", 75),
            ("wsbPath", "WSB Config Path", 460),
        ):
            self.instances_tree.heading(col, text=title)
            self.instances_tree.column(col, width=width)
        self.instances_tree.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Refresh & Actions
    # ------------------------------------------------------------------
    def refresh_all(self) -> None:
        st = self.host.status()
        sha_short = st["headSha"][:8] if st.get("headSha") else "uninit"
        state_lbl = "Initialized" if st["initialized"] else "Not Initialized"
        dirty_lbl = " (uncommitted changes)" if st.get("dirty") else ""
        self.summary_var.set(
            f"State: {state_lbl} [{st['branch']}@{sha_short}]{dirty_lbl}   |   "
            f"Apps in Catalog: {st['appCount']}\n"
            f"Git Remote (mapped ReadOnly into Sandbox): {st['remoteRepo']}\n"
            f"Working Catalog: {st['workCatalog']}"
        )
        self.refresh_registered_apps()
        self.catalog_panel.refresh_sources()
        self.catalog_panel.refresh_catalog()
        self.refresh_instances()

    def refresh_registered_apps(self) -> None:
        self.apps_tree.delete(*self.apps_tree.get_children())
        for item in self.host.list_registered_apps():
            staged = ", ".join(Path(p).name for p in item.get("stagedApkgs") or []) or "-"
            pub = ", ".join(item.get("publishedVersions") or []) or "-"
            self.apps_tree.insert(
                "",
                tk.END,
                iid=item["appId"],
                values=(item["appId"], item["version"], staged, pub, item["sourceDir"]),
            )

    def refresh_instances(self) -> None:
        self.instances_tree.delete(*self.instances_tree.get_children())
        for inst in self.spawner.list_instances():
            self.instances_tree.insert(
                "",
                tk.END,
                iid=inst["instance_id"],
                values=(
                    inst["instance_id"],
                    inst.get("state", "-"),
                    inst.get("mode", "-"),
                    inst.get("ui_mode", "-"),
                    inst.get("pid") if inst.get("pid") is not None else "-",
                    inst.get("wsb_path", "-"),
                ),
            )

    def _selected_registered_app_id(self) -> Optional[str]:
        sel = self.apps_tree.selection()
        return str(sel[0]) if sel else None

    def init_demo_catalog(self) -> None:
        self._run_async(
            "Initializing demo Git catalog & bare remote...",
            lambda: self.host.init_catalog(),
            lambda res: self._set_status(
                f"Demo Git catalog ready [{res.get('branch')}@{str(res.get('commitSha', ''))[:8]}]"
            ),
        )

    def pull_demo_catalog(self) -> None:
        self._run_async(
            "Pulling demo Git catalog...",
            lambda: self.host.pull_catalog(),
            lambda res: self._set_status(f"Pulled demo catalog ({res.get('appCount', 0)} apps)"),
        )

    def push_demo_catalog(self) -> None:
        self._run_async(
            "Committing & pushing demo catalog to Git remote...",
            lambda: self.host.push_catalog(),
            lambda res: self._set_status(
                f"Pushed demo catalog to {res.get('remoteUrl')} [{str(res.get('commitSha', ''))[:8]}]"
            ),
        )

    def register_app_dialog(self) -> None:
        chosen = filedialog.askdirectory(
            title="Select application directory containing app.manifest.json",
            parent=self.winfo_toplevel(),
        )
        if not chosen:
            return
        entry = self.host.register_app(Path(chosen))
        self.refresh_registered_apps()
        self._set_status(f"Registered {entry['appId']} v{entry['version']}")

    def discover_and_register_apps(self) -> None:
        found = self.host.discover_workspace_apps()
        if not found:
            messagebox.showinfo(
                "Discover Apps",
                "No workspace apps containing app.manifest.json were found.",
                parent=self.winfo_toplevel(),
            )
            return
        for item in found:
            self.host.register_app(Path(item["sourceDir"]))
        self.refresh_registered_apps()
        self._set_status(f"Discovered and registered {len(found)} workspace app(s)")

    def unregister_selected_app(self) -> None:
        app_id = self._selected_registered_app_id()
        if not app_id:
            return
        self.host.unregister_app(app_id)
        self.refresh_registered_apps()
        self._set_status(f"Unregistered {app_id}")

    def build_selected_app(self) -> None:
        app_id = self._selected_registered_app_id()
        if not app_id:
            messagebox.showinfo(
                "Build .apkg", "Select a registered app first.", parent=self.winfo_toplevel()
            )
            return
        self._run_async(
            f"Building .apkg distribution for {app_id}...",
            lambda: self.host.build_distribution(app_id),
            lambda res: self._set_status(f"Built {Path(res['apkgPath']).name}"),
        )

    def publish_selected_app(self) -> None:
        app_id = self._selected_registered_app_id()
        if not app_id:
            messagebox.showinfo(
                "Publish App", "Select a registered app first.", parent=self.winfo_toplevel()
            )
            return
        self._run_async(
            f"Building, moving, and pushing {app_id} to demo Git catalog...",
            lambda: self.host.publish_distribution(app_id, move_staged=True, push=True),
            lambda res: self._set_status(
                f"Published {app_id} v{res['versionEntry']['version']} and pushed to Git remote"
            ),
        )

    def publish_selected_or_prompt(self) -> None:
        app_id = self._selected_registered_app_id()
        if app_id:
            self.publish_selected_app()
            return
        apkg = filedialog.askopenfilename(
            title="Select .apkg package to publish (Cancel to choose app directory)",
            filetypes=[("AuraSprout Packages", "*.apkg"), ("All Files", "*.*")],
            parent=self.winfo_toplevel(),
        )
        target_str = apkg or filedialog.askdirectory(
            title="Select application directory containing app.manifest.json",
            parent=self.winfo_toplevel(),
        )
        if not target_str:
            return
        self._run_async(
            f"Publishing {Path(target_str).name} to demo Git catalog...",
            lambda: self.host.publish_distribution(Path(target_str), move_staged=True, push=True),
            lambda res: self._set_status(
                f"Published v{res['versionEntry']['version']} to demo Git catalog"
            ),
        )

    def build_and_publish_all(self) -> None:
        self._run_async(
            "Building and publishing all registered apps to demo Git catalog...",
            lambda: self.host.build_and_publish_all(move_staged=True, push=True),
            lambda res: self._set_status(
                f"Published {res.get('publishedCount', 0)} app(s) and pushed to Git remote"
            ),
        )

    def spawn_sandbox_instance(self) -> None:
        mode = self.sbx_mode_var.get()
        ui_mode = self.sbx_ui_var.get()
        try:
            mem_mb = int(self.sbx_mem_var.get().strip() or "4096")
        except ValueError:
            messagebox.showerror(
                "Invalid Memory",
                f"Memory (MB) must be an integer, got {self.sbx_mem_var.get()!r}",
                parent=self.winfo_toplevel(),
            )
            return
        pre_apps = [x.strip() for x in self.sbx_preinstall_var.get().split(",") if x.strip()]
        custom_cmd = self.sbx_cmd_var.get().strip() or None
        spec = SandboxLaunchSpec(
            instance_id=SandboxSpawner._new_instance_id(),
            mode="noninteractive" if mode == "noninteractive" else "interactive",
            ui_mode=ui_mode if ui_mode in ("desktop", "web", "none") else "desktop",
            networking=bool(self.sbx_net_var.get()),
            memory_mb=mem_mb,
            branch=self.host.branch,
            preinstall_apps=pre_apps,
            noninteractive_command=custom_cmd,
        )
        dry_run = bool(self.sbx_dry_var.get())
        self._run_async(
            f"Spawning sandbox instance {spec.instance_id}...",
            lambda: self.spawner.spawn(spec, dry_run=dry_run),
            lambda rec: self._set_status(
                f"Instance {rec.instance_id} {'prepared (dry-run)' if rec.dry_run else f'launched (PID {rec.pid})'}"
            ),
        )

    def open_selected_instance_output(self) -> None:
        sel = self.instances_tree.selection()
        if not sel:
            return
        inst_id = str(sel[0])
        out_dir = self.host.instances_dir / inst_id / "output"
        if out_dir.is_dir():
            _open_folder(out_dir)


def launch_demo_sandbox_gui(
    *,
    demo_root: Optional[Path] = None,
    paths: Optional[SproutPaths] = None,
) -> int:
    """Launch standalone Tkinter window hosting `DemoSandboxConsole`."""
    if not HAS_TK:
        print(
            "[AuraSprout Demo Sandbox GUI] Tkinter is not available in this Python environment.",
            file=sys.stderr,
        )
        return 1
    root = tk.Tk()
    root.title("AuraSprout - Demo Git Catalog & Windows Sandbox Console")
    root.geometry("1160x780")
    root.minsize(900, 620)
    try:
        ico_path = Path(__file__).resolve().parents[2] / "ui" / "static" / "aurasprout.ico"
        if ico_path.exists():
            root.iconbitmap(str(ico_path))
    except Exception as exc:
        _LOG.debug("Window iconbitmap skipped: %s", exc)

    resolved_paths = paths or SproutPaths()
    host = DemoCatalogHost(demo_root=demo_root, paths=resolved_paths)
    console = DemoSandboxConsole(root, host=host, paths=resolved_paths)
    console.pack(fill=tk.BOTH, expand=True)
    root.mainloop()
    return 0
