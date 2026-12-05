"""Tests for unified process monitoring, tree-kill, log capture, and manual MAS launching."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.storage.mutex import _is_pid_alive
from aurasprout.supervisor.runner import SproutSupervisor
from aurasprout.ui.server import ManagementServerState, SproutManagementServer


def _make_workspace_app(tmp_path: Path, app_id: str = "proc-demo") -> tuple[SproutPaths, MvenvManager, Path]:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name=f"sprout-{app_id}", base_python=sys.executable, sovereign=False)
    )

    ws_dir = tmp_path / f"{app_id}_ws"
    ws_dir.mkdir(parents=True)
    (ws_dir / "ep_worker.py").write_text(
        "import os, subprocess, sys, time\n"
        "print('EP_STDOUT_READY', os.environ.get('AURASPROUT_PORT'), ' '.join(sys.argv[1:]), flush=True)\n"
        "print('EP_STDERR_READY', file=sys.stderr, flush=True)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "child_marker = os.environ.get('TEST_CHILD_PID_FILE')\n"
        "if child_marker:\n"
        "    open(child_marker, 'w', encoding='utf-8').write(str(child.pid))\n"
        "try:\n"
        "    time.sleep(30)\n"
        "finally:\n"
        "    if child.poll() is None:\n"
        "        child.terminate()\n",
        encoding="utf-8",
    )
    (ws_dir / "mas_worker.py").write_text(
        "import os, sys, time\n"
        "print('MAS_STARTED', os.environ.get('AURAGRID_MAS_ID'), os.environ.get('AURAGRID_MAS_MODE'), flush=True)\n"
        "print('MAS_ERR_PING', file=sys.stderr, flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    manifest = {
        "appId": app_id,
        "name": "Process Demo App",
        "version": "1.0.0",
        "guiEntryPoints": [
            {
                "name": "workbench",
                "context": "Python",
                "entryCommand": "ep_worker.py --port {port}",
                "description": "Demo GUI workbench",
            }
        ],
        "services": [
            {
                "masId": f"{app_id}-local-svc",
                "displayName": "Local Worker",
                "mode": "LocalOnly",
                "runtime": "Python",
                "pythonConfig": {"scriptPath": "mas_worker.py"},
            },
            {
                "masId": f"{app_id}-cell-svc",
                "displayName": "Cell Worker",
                "mode": "CellSingleton",
                "runtime": "Python",
                "pythonConfig": {"scriptPath": "mas_worker.py"},
            },
        ],
        "distribution": {
            "channels": ["stable"],
            "defaultPort": 9100,
            "createLaunchers": False,
            "createDesktopShortcut": False,
        },
    }
    (ws_dir / "app.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    installer = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    installer.attach_workspace(ws_dir, mvenv_name=f"sprout-{app_id}", create_shortcut=False)
    return paths, mvenv_mgr, ws_dir


def _wait_until(predicate, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_supervisor_process_persistence_tree_kill_and_local_mas_override(
    tmp_path: Path, monkeypatch
) -> None:
    paths, mvenv_mgr, _ = _make_workspace_app(tmp_path, app_id="sup-demo")
    child_pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("TEST_CHILD_PID_FILE", str(child_pid_file))

    sup = SproutSupervisor(paths=paths, mvenv_manager=mvenv_mgr)
    sup2 = None
    try:
        ep_state = sup.start_app_entrypoint(
            "sup-demo",
            entrypoint_name="workbench",
            port=9210,
            extra_args=["--tag", "smoke"],
        )
        assert ep_state is not None
        assert ep_state.kind == "entrypoint"
        assert ep_state.port == 9210
        assert paths.processes_registry_file.is_file()

        assert _wait_until(
            lambda: any(
                "EP_STDOUT_READY 9210" in ln
                for ln in sup.get_process_logs(ep_state.instance_id)["stdout"]
            )
        )
        assert _wait_until(lambda: child_pid_file.exists())
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

        logs = sup.get_process_logs(ep_state.instance_id)
        assert any("--tag smoke" in ln for ln in logs["stdout"])
        assert any("EP_STDERR_READY" in ln for ln in logs["stderr"])

        # A second supervisor instance reconciles persisted running PID from processes.json
        sup2 = SproutSupervisor(paths=paths, mvenv_manager=mvenv_mgr, ipc_server=sup.ipc_server)
        persisted = sup2.list_processes(app_id="sup-demo")
        assert any(
            p["processId"] == ep_state.instance_id and p["state"] == "Running"
            for p in persisted
        )

        # Force-kill tree terminates both parent and spawned child process
        stop_res = sup.stop_process(ep_state.instance_id, force=True)
        assert stop_res["stopped"] is True
        assert stop_res["state"] == "Stopped"
        assert _wait_until(lambda: _is_pid_alive(child_pid) is False, timeout=5.0)

        # CellSingleton service rejects launch without volunteer unless allow_local_override=True
        with pytest.raises(PermissionError, match="volunteerEnabled is False"):
            sup.start_installed_service("sup-demo", mas_id="sup-demo-cell-svc")

        svc_state = sup.start_installed_service(
            "sup-demo",
            mas_id="sup-demo-cell-svc",
            allow_local_override=True,
        )
        assert svc_state.mode == "LocalOnly"
        assert svc_state.allow_local_override is True
        assert _wait_until(
            lambda: any(
                "MAS_STARTED sup-demo-cell-svc LocalOnly" in ln
                for ln in sup.get_process_logs(svc_state.instance_id)["stdout"]
            )
        )
        # Local override writes zero .sprout/leases/ or .sprout/nodes/ files
        assert not paths.leases_dir.exists() or not any(paths.leases_dir.iterdir())
        assert not paths.nodes_dir.exists() or not any(paths.nodes_dir.iterdir())

        restarted = sup.restart_process(svc_state.instance_id)
        assert restarted.instance_id != svc_state.instance_id
        assert restarted.state == "Running"
        sup.stop_process(restarted.instance_id, force=True)

        cleared = sup.clear_exited_processes()
        assert cleared >= 2
        assert sup.list_processes() == []
    finally:
        sup.shutdown()


def test_management_server_process_and_mas_service_endpoints(tmp_path: Path) -> None:
    paths, mvenv_mgr, _ = _make_workspace_app(tmp_path, app_id="api-demo")
    state = ManagementServerState(paths=paths, mvenv_manager=mvenv_mgr)
    contract = json.loads(
        (Path(__file__).resolve().parents[1] / "src" / "aurasprout" / "openapi.json").read_text(
            encoding="utf-8"
        )
    )
    for expected_path in (
        "/api/v1/processes",
        "/api/v1/processes/clear",
        "/api/v1/processes/{processId}/logs",
        "/api/v1/processes/{processId}/stop",
        "/api/v1/processes/{processId}/restart",
        "/api/v1/apps/{appId}/services/{masId}/start",
        "/api/v1/apps/{appId}/services/{masId}/stop",
        "/api/v1/apps/{appId}/services/{masId}/restart",
    ):
        assert expected_path in contract["paths"]

    try:
        with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
            with httpx.Client(base_url=srv.base_url, timeout=15.0) as client:
                auth_resp = client.post("/api/v1/auth/session", json={"token": srv.bootstrap_token})
                assert auth_resp.status_code == 200
                headers = {"X-CSRF-Token": auth_resp.json()["csrfToken"]}

                # Launch GUI entrypoint with custom port and extraArgs
                launch = client.post(
                    "/api/v1/apps/api-demo/launch",
                    json={"entrypointName": "workbench", "port": 9333, "extraArgs": "--mode dev"},
                    headers=headers,
                )
                assert launch.status_code == 200
                launch_body = launch.json()
                assert launch_body["launched"] is True
                ep_proc_id = launch_body["processId"]
                assert ep_proc_id

                procs = client.get("/api/v1/processes", headers=headers).json()["processes"]
                assert any(p["processId"] == ep_proc_id and p["port"] == 9333 for p in procs)

                assert _wait_until(
                    lambda: any(
                        "EP_STDOUT_READY 9333" in ln
                        for ln in client.get(
                            f"/api/v1/processes/{ep_proc_id}/logs", headers=headers
                        ).json()["stdout"]
                    )
                )

                stop_ep = client.post(
                    f"/api/v1/processes/{ep_proc_id}/stop",
                    json={"force": True},
                    headers=headers,
                )
                assert stop_ep.status_code == 200
                assert stop_ep.json()["stopped"] is True

                # CellSingleton MAS service refuses start without override (409), succeeds with override
                blocked = client.post(
                    "/api/v1/apps/api-demo/services/api-demo-cell-svc/start",
                    json={"allowLocalOverride": False},
                    headers=headers,
                )
                assert blocked.status_code == 409

                started = client.post(
                    "/api/v1/apps/api-demo/services/api-demo-cell-svc/start",
                    json={"allowLocalOverride": True},
                    headers=headers,
                )
                assert started.status_code == 200
                svc_proc = started.json()["process"]
                assert svc_proc["masId"] == "api-demo-cell-svc"
                assert svc_proc["state"] == "Running"

                # App details reflects live running service status
                details = client.get("/api/v1/apps/api-demo", headers=headers).json()
                cell_svc = next(
                    s for s in details["services"] if s["masId"] == "api-demo-cell-svc"
                )
                assert cell_svc["running"] is True
                assert cell_svc["liveState"] == "Running"
                assert cell_svc["pid"] == svc_proc["pid"]

                restarted = client.post(
                    "/api/v1/apps/api-demo/services/api-demo-cell-svc/restart",
                    json={"allowLocalOverride": True},
                    headers=headers,
                )
                assert restarted.status_code == 200
                new_proc_id = restarted.json()["process"]["processId"]
                assert new_proc_id != svc_proc["processId"]

                stopped_svc = client.post(
                    "/api/v1/apps/api-demo/services/api-demo-cell-svc/stop",
                    json={"force": True},
                    headers=headers,
                )
                assert stopped_svc.status_code == 200
                assert stopped_svc.json()["stopped"] is True

                cleared = client.post("/api/v1/processes/clear", json={}, headers=headers)
                assert cleared.status_code == 200
                assert cleared.json()["cleared"] >= 2
    finally:
        state.supervisor.shutdown()


def test_desktop_hub_manual_mas_launch_logs_and_shared_supervisor(tmp_path: Path) -> None:
    try:
        import tkinter as tk
    except (ImportError, ModuleNotFoundError) as exc:
        pytest.skip(f"Tkinter unavailable: {exc}")
        return

    from aurasprout.ui.desktop import SproutDesktopHub

    paths, mvenv_mgr, _ = _make_workspace_app(tmp_path, app_id="desk-demo")
    installer = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No Tk display available: {exc}")
        return

    hub = None
    try:
        hub = SproutDesktopHub(
            root=root, paths=paths, mvenv_manager=mvenv_mgr, installer_engine=installer
        )
        assert "desk-demo" in hub.apps_tree.get_children()
        hub.apps_tree.selection_set("desk-demo")
        hub._on_app_selected()

        assert "desk-demo-local-svc" in hub.services_tree.get_children()
        assert "desk-demo-cell-svc" in hub.services_tree.get_children()
        # Default Desktop Hub MAS launch works directly off-grid even for CellSingleton services
        hub.services_tree.selection_set("desk-demo-cell-svc")
        hub.start_selected_service()

        procs = hub.supervisor.list_processes(app_id="desk-demo")
        assert len(procs) == 1
        proc_id = procs[0]["processId"]
        assert proc_id in hub.processes_tree.get_children()

        assert _wait_until(
            lambda: any(
                "MAS_STARTED desk-demo-cell-svc LocalOnly" in ln
                for ln in hub.supervisor.get_process_logs(proc_id)["stdout"]
            )
        )
        hub.processes_tree.selection_set(proc_id)
        hub.view_selected_process_logs()
        assert "MAS_STARTED" in hub.log_text.get("1.0", tk.END)

        hub.stop_selected_process(force=True)
        assert hub.supervisor.get_process(proc_id)["state"] == "Stopped"
        hub.clear_exited_processes()
        assert hub.supervisor.list_processes() == []

        # Shared supervisor check via ManagementServerState directly (no browser pop)
        from aurasprout.ui.server import ManagementServerState

        web_state = ManagementServerState(
            paths=hub.paths,
            mvenv_manager=hub.mvenv_manager,
            registry=hub.registry,
            installer=hub.installer,
            supervisor=hub.supervisor,
        )
        assert web_state.supervisor is hub.supervisor
    finally:
        if hub is not None:
            hub.supervisor.shutdown()
            hub.close()
        else:
            root.destroy()
