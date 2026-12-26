"""End-to-end smoke test: IpcBridgeServer + SproutSecretStore + BenchWarmerService + AuraRouterService."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from aurasprout.contracts.paths import SproutPaths
from aurasprout.ipc.server import IpcBridgeServer
from aurasprout.supervisor.python_proxy_worker import PythonProxyWorkerServer

_BENCHWARMER_SRC = Path(r"C:\projects\auracore\benchwarmer\src")
_AURAROUTER_SRC = Path(r"C:\projects\auracore\aurarouter\src")


@pytest.mark.skipif(
    not (_BENCHWARMER_SRC.is_dir() and _AURAROUTER_SRC.is_dir()),
    reason="Sibling benchwarmer/aurarouter source checkouts not present",
)
def test_e2e_benchwarmer_and_aurarouter_service_class_mesh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(_AURAROUTER_SRC))
    monkeypatch.syspath_prepend(str(_BENCHWARMER_SRC))
    # Ensure cloud provider discovery cannot rely on env vars
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("UNDECLARED_SECRET", raising=False)

    # Clear any stale module-level hooks from prior tests
    from aurarouter.benchmarks import set_host_benchwarmer_proxy
    from aurarouter.providers.base import set_host_secret_resolver

    set_host_secret_resolver(None)
    set_host_benchwarmer_proxy(None)

    root = tmp_path / "sprout"
    paths = SproutPaths(cell_root=root, user_root=root)

    try:
        with IpcBridgeServer(paths=paths, ipc_token="e2e-mesh-token") as bridge:
            nv_secret = "nvapi-e2e-secret-value-never-leak"
            bridge.state.secret_store.set("NVIDIA_API_KEY", nv_secret)
            bridge.state.secret_store.set("UNDECLARED_SECRET", "must-not-be-readable")

            assert bridge.state.secret_store.status()["keyPermissions"]["ownerOnly"] is True

            with PythonProxyWorkerServer(
                service_class="benchwarmer.service:BenchWarmerService",
                mas_id="benchwarmer-service",
                service_name="BenchWarmerService",
                ipc_base_url=bridge.base_url,
                ipc_token=bridge.ipc_token,
                node_id="e2e-node",
                allowed_secrets=[],
            ) as bw_worker:
                # BenchWarmer health check via authenticated RPC
                bw_health_resp = httpx.post(
                    f"{bw_worker.endpoint_url}/health",
                    headers={"X-AuraGrid-IPC-Token": bridge.ipc_token},
                    json={},
                    timeout=15.0,
                )
                assert bw_health_resp.status_code == 200
                bw_health = bw_health_resp.json()["result"]
                assert bw_health["status"] == "ok"
                assert bw_health["model_count"] > 0

                with PythonProxyWorkerServer(
                    service_class="aurarouter.service:AuraRouterService",
                    mas_id="aurarouter-node",
                    service_name="AuraRouterService",
                    ipc_base_url=bridge.base_url,
                    ipc_token=bridge.ipc_token,
                    node_id="e2e-node",
                    allowed_secrets=["NVIDIA_API_KEY", "GEMINI_API_KEY"],
                ) as ar_worker:
                    # AuraRouter resolves BenchWarmer via host_proxy
                    ar_health_resp = httpx.post(
                        f"{ar_worker.endpoint_url}/health",
                        headers={"X-AuraGrid-IPC-Token": bridge.ipc_token},
                        json={},
                        timeout=15.0,
                    )
                    assert ar_health_resp.status_code == 200
                    ar_health = ar_health_resp.json()["result"]
                    assert ar_health["status"] == "ok"
                    assert ar_health["benchwarmer_source"] == "host_proxy"
                    assert ar_health["host_injected"] is True

                    # Secret allowlist enforcement on real worker context
                    assert ar_worker.host.get_secret("NVIDIA_API_KEY") == nv_secret
                    assert ar_worker.host.get_secret("GEMINI_API_KEY") is None
                    with pytest.raises(PermissionError, match="optionalSecrets"):
                        ar_worker.host.get_secret("UNDECLARED_SECRET")

                    # Real recommend() call across proxy worker -> BenchWarmerService
                    rec_resp = httpx.post(
                        f"{ar_worker.endpoint_url}/recommend",
                        headers={"X-AuraGrid-IPC-Token": bridge.ipc_token},
                        json={"roles": ["coding", "reasoning"]},
                        timeout=30.0,
                    )
                    assert rec_resp.status_code == 200
                    rec: dict[str, Any] = rec_resp.json()["result"]
                    assert rec["benchwarmer_source"] == "host_proxy"
                    assert "coding" in rec["recommendations_by_role"]
                    assert "reasoning" in rec["recommendations_by_role"]
                    # NVIDIA_API_KEY resolved via host.get_secret (no env var!)
                    assert any(
                        m.get("env_key") == "NVIDIA_API_KEY"
                        for m in rec["available_models"]
                    )
                    # Plaintext secret must NEVER appear in recommend() response
                    assert nv_secret not in json.dumps(rec)

            # Both services deregistered cleanly on exit
            assert bridge.state.registry_manager.discover("BenchWarmerService") == []
            assert bridge.state.registry_manager.discover("AuraRouterService") == []
    finally:
        set_host_secret_resolver(None)
        set_host_benchwarmer_proxy(None)
        # Keep sys.path clean
        for p in (str(_AURAROUTER_SRC), str(_BENCHWARMER_SRC)):
            if p in sys.path:
                sys.path.remove(p)
        os.environ.pop("NVIDIA_API_KEY", None)
