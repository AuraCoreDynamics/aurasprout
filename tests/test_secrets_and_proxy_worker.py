"""Tests for SproutSecretStore, /cell/secrets IPC, secret CLI, and python_proxy_worker."""

from __future__ import annotations

import io
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from aurasprout.cli import main as cli_main
from aurasprout.contracts.paths import SproutPaths
from aurasprout.ipc.server import IpcBridgeServer
from aurasprout.secrets.store import SecretVaultError, SproutSecretStore, _validate_secret_name
from aurasprout.supervisor.python_proxy_worker import HostRuntimeContext, PythonProxyWorkerServer


def _make_paths(tmp_path: Path) -> SproutPaths:
    root = tmp_path / "sprout"
    return SproutPaths(cell_root=root, user_root=root)


def _multiprocess_set_secret(args: tuple[str, str, str]) -> str:
    root_str, name, value = args
    root = Path(root_str)
    paths = SproutPaths(cell_root=root, user_root=root)
    store = SproutSecretStore(paths=paths)
    store.set(name, value)
    return name


def test_secret_store_roundtrip_and_zero_plaintext(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    store = SproutSecretStore(paths=paths)

    secret_value = "super-sensitive-token-xyz-987654"
    meta1 = store.set("api.token", secret_value)
    assert meta1["name"] == "api.token"
    assert meta1["version"] == 1
    assert "value" not in meta1

    # Vault file on disk must never contain plaintext secret value
    vault_raw = store.vault_path.read_text(encoding="utf-8")
    assert secret_value not in vault_raw
    vault_json = json.loads(vault_raw)
    assert vault_json["version"] == 1
    assert vault_json["alg"] == "AES-256-GCM"
    assert "salt" in vault_json

    # list_metadata never returns values
    listed = store.list_metadata()
    assert len(listed) == 1
    assert listed[0]["name"] == "api.token"
    assert "value" not in listed[0]

    # get decrypts properly
    rec = store.get("api.token")
    assert rec is not None
    assert rec["value"] == secret_value
    assert rec["version"] == 1

    # updating increments version and keeps plaintext out of returned metadata
    meta2 = store.set("api.token", "rotated-value-123")
    assert meta2["version"] == 2
    assert "value" not in meta2
    assert store.get("api.token")["value"] == "rotated-value-123"  # type: ignore[index]

    # status reports metadata without leaking names/values
    st = store.status()
    assert st["initialized"] is True
    assert st["algorithm"] == "AES-256-GCM"
    assert st["secretCount"] == 1
    assert secret_value not in json.dumps(st)

    # delete removes entry cleanly
    assert store.delete("api.token") is True
    assert store.delete("api.token") is False
    assert store.get("api.token") is None


def test_secret_store_owner_only_permissions_on_os(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    store = SproutSecretStore(paths=paths)
    store.set("perm.check", "value-123")
    status = store.status()
    assert status["keyPermissions"]["exists"] is True
    assert status["keyPermissions"]["ownerOnly"] is True


def test_secret_name_validation_strict() -> None:
    for valid in ("api.token", "my-secret_1", "service.key-2026", "A" * 128):
        assert _validate_secret_name(valid) == valid

    for invalid in (
        "",
        " ",
        ".",
        "..",
        "../escape",
        "a/b",
        "a\\b",
        "has space",
        "lead space",
        "trail ",
        "a..b",
        "A" * 129,
    ):
        with pytest.raises(ValueError):
            _validate_secret_name(invalid)


def test_secret_store_install_root_binding_failure(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    store = SproutSecretStore(paths=paths)
    store.set("db.pass", "s3cr3t-value")

    moved_store = SproutSecretStore(paths=paths, install_root=tmp_path / "other-install-root")
    with pytest.raises(SecretVaultError):
        moved_store.get("db.pass")


def test_secret_store_aad_tamper_rejection(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    store = SproutSecretStore(paths=paths)
    store.set("alpha", "alpha-secret")
    store.set("beta", "beta-secret")

    # Swap ciphertext/nonce between alpha and beta to verify AAD binding
    vault = json.loads(store.vault_path.read_text(encoding="utf-8"))
    vault["secrets"]["alpha"]["ct"] = vault["secrets"]["beta"]["ct"]
    vault["secrets"]["alpha"]["nonce"] = vault["secrets"]["beta"]["nonce"]
    store.vault_path.write_text(json.dumps(vault, indent=2), encoding="utf-8")

    with pytest.raises(SecretVaultError):
        store.get("alpha")
    # Untampered beta still decrypts cleanly
    assert store.get("beta")["value"] == "beta-secret"  # type: ignore[index]


def test_secret_store_concurrent_multiprocess_writes(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    root_str = str(paths.user_root)
    items = [(root_str, f"mp.secret.{i}", f"value-{i}") for i in range(12)]

    with ProcessPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(_multiprocess_set_secret, items))

    assert len(results) == 12
    store = SproutSecretStore(paths=paths)
    meta = store.list_metadata()
    assert len(meta) == 12
    for i in range(12):
        rec = store.get(f"mp.secret.{i}")
        assert rec is not None
        assert rec["value"] == f"value-{i}"


def test_ipc_secrets_endpoints(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    with IpcBridgeServer(paths=paths, ipc_token="test-ipc-token") as srv:
        headers = {"X-AuraGrid-IPC-Token": "test-ipc-token"}

        # Auth enforcement
        r_unauth = httpx.get(f"{srv.base_url}/cell/secrets")
        assert r_unauth.status_code == 401

        # Empty list
        r_empty = httpx.get(f"{srv.base_url}/cell/secrets", headers=headers)
        assert r_empty.status_code == 200
        assert r_empty.json() == []

        # Missing secret -> 404
        r_miss = httpx.get(f"{srv.base_url}/cell/secrets/missing.key", headers=headers)
        assert r_miss.status_code == 404

        # PUT create -> 201, never echoes value
        r_create = httpx.put(
            f"{srv.base_url}/cell/secrets/service.token",
            headers=headers,
            json={"value": "plaintext-abc-123"},
        )
        assert r_create.status_code == 201
        created = r_create.json()
        assert created["name"] == "service.token"
        assert created["version"] == 1
        assert "value" not in created
        assert "plaintext-abc-123" not in r_create.text

        # PUT update -> 200, never echoes value
        r_upd = httpx.put(
            f"{srv.base_url}/cell/secrets/service.token",
            headers=headers,
            json={"value": "plaintext-def-456"},
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["version"] == 2
        assert "value" not in r_upd.json()

        # GET list -> metadata only
        r_list = httpx.get(f"{srv.base_url}/cell/secrets", headers=headers)
        assert r_list.status_code == 200
        assert len(r_list.json()) == 1
        assert "value" not in r_list.json()[0]
        assert "plaintext-def-456" not in r_list.text

        # GET single -> returns value + metadata
        r_get = httpx.get(f"{srv.base_url}/cell/secrets/service.token", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["value"] == "plaintext-def-456"
        assert r_get.json()["version"] == 2

        # DELETE -> 200, then 404
        r_del = httpx.delete(f"{srv.base_url}/cell/secrets/service.token", headers=headers)
        assert r_del.status_code == 200
        assert r_del.json()["removed"] is True

        r_del2 = httpx.delete(f"{srv.base_url}/cell/secrets/service.token", headers=headers)
        assert r_del2.status_code == 404


def test_ipc_secrets_per_mas_token_acl(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    with IpcBridgeServer(paths=paths, ipc_token="admin-token") as srv:
        srv.state.secret_store.set("NVIDIA_API_KEY", "nv-secret")
        srv.state.secret_store.set("OTHER_SECRET", "other-secret")

        mas_tok = srv.state.register_mas_token("aurarouter-node", ["NVIDIA_API_KEY"])
        mas_headers = {"X-AuraGrid-IPC-Token": mas_tok}

        # List is filtered strictly to allowed secrets
        r_list = httpx.get(f"{srv.base_url}/cell/secrets", headers=mas_headers)
        assert r_list.status_code == 200
        names = [item["name"] for item in r_list.json()]
        assert names == ["NVIDIA_API_KEY"]

        # Allowed GET succeeds
        r_ok = httpx.get(f"{srv.base_url}/cell/secrets/NVIDIA_API_KEY", headers=mas_headers)
        assert r_ok.status_code == 200
        assert r_ok.json()["value"] == "nv-secret"

        # Undeclared GET -> 403
        r_deny = httpx.get(f"{srv.base_url}/cell/secrets/OTHER_SECRET", headers=mas_headers)
        assert r_deny.status_code == 403

        # Per-MAS token is read-only -> PUT/DELETE return 403
        assert (
            httpx.put(
                f"{srv.base_url}/cell/secrets/NVIDIA_API_KEY",
                headers=mas_headers,
                json={"value": "tampered"},
            ).status_code
            == 403
        )
        assert (
            httpx.delete(
                f"{srv.base_url}/cell/secrets/NVIDIA_API_KEY",
                headers=mas_headers,
            ).status_code
            == 403
        )

        # Revoked token -> 401
        srv.state.revoke_mas_token(mas_tok)
        assert (
            httpx.get(
                f"{srv.base_url}/cell/secrets/NVIDIA_API_KEY",
                headers=mas_headers,
            ).status_code
            == 401
        )


def test_cli_secret_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = str(tmp_path / "sprout")
    base = ["--cell-root", root, "--user-root", root, "secret"]

    monkeypatch.setattr(sys, "stdin", io.StringIO("piped-secret-val\n"))
    rc = cli_main([*base, "set", "cli.token", "--stdin", "--json"])
    assert rc == 0
    out_set = json.loads(capsys.readouterr().out)
    assert out_set["name"] == "cli.token"
    assert out_set["version"] == 1
    assert "value" not in out_set

    rc = cli_main([*base, "list", "--json"])
    assert rc == 0
    out_list = json.loads(capsys.readouterr().out)
    assert len(out_list) == 1
    assert out_list[0]["name"] == "cli.token"
    assert "value" not in out_list[0]

    rc = cli_main([*base, "status", "--json"])
    assert rc == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["initialized"] is True
    assert out_status["secretCount"] == 1
    assert out_status["algorithm"] == "AES-256-GCM"
    assert out_status["keyPermissions"]["ownerOnly"] is True

    rc = cli_main([*base, "delete", "cli.token", "--json"])
    assert rc == 0
    out_del = json.loads(capsys.readouterr().out)
    assert out_del["removed"] is True


def test_python_proxy_worker_security_and_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_file = tmp_path / "sample_plain_mas.py"
    mod_file.write_text(
        '''
class RankerService:
    def rank(self, items, boost=1):
        return [f"{x}:{boost}" for x in items]

    def _private(self):
        return "hidden"


class ConsumerService:
    def __init__(self, host):
        self._host = host

    def run_pipeline(self, items):
        ranker = self._host.get_service("RankerService")
        token = self._host.get_secret("ranker.api-key")
        ranked = ranker.rank(items=items, boost=2)
        return {"ranked": ranked, "hasToken": token == "secret-ranker-token"}
''',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    paths = _make_paths(tmp_path)
    with IpcBridgeServer(paths=paths, ipc_token="proxy-test-token") as bridge:
        bridge.state.secret_store.set("ranker.api-key", "secret-ranker-token")
        bridge.state.secret_store.set("forbidden.key", "must-not-read")

        # Direct HostRuntimeContext allowlist fail-closed checks
        ctx_empty = HostRuntimeContext(
            ipc_base_url=bridge.base_url,
            ipc_token=bridge.ipc_token,
            mas_id="empty-mas",
            allowed_secrets=[],
        )
        with pytest.raises(PermissionError):
            ctx_empty.get_secret("ranker.api-key")

        ctx_scoped = HostRuntimeContext(
            ipc_base_url=bridge.base_url,
            ipc_token=bridge.ipc_token,
            mas_id="scoped-mas",
            allowed_secrets=["ranker.api-key"],
        )
        assert ctx_scoped.get_secret("ranker.api-key") == "secret-ranker-token"
        with pytest.raises(PermissionError):
            ctx_scoped.get_secret("forbidden.key")

        with PythonProxyWorkerServer(
            service_class="sample_plain_mas:RankerService",
            mas_id="ranker-mas",
            service_name="RankerService",
            ipc_base_url=bridge.base_url,
            ipc_token=bridge.ipc_token,
            node_id="node-local",
            allowed_secrets=[],
        ) as ranker_worker:
            assert "rank" in ranker_worker.methods
            assert "_private" not in ranker_worker.methods

            # Health/ready stay unauthenticated
            assert httpx.get(f"{ranker_worker.endpoint_url}/health").status_code == 200
            assert httpx.get(f"{ranker_worker.endpoint_url}/ready").status_code == 200

            # Missing token -> 401
            r_no_tok = httpx.post(
                f"{ranker_worker.endpoint_url}/rank",
                json={"items": ["a"]},
                timeout=10.0,
            )
            assert r_no_tok.status_code == 401

            # Wrong token -> 401
            r_bad_tok = httpx.post(
                f"{ranker_worker.endpoint_url}/rank",
                headers={"X-AuraGrid-IPC-Token": "wrong-token"},
                json={"items": ["a"]},
                timeout=10.0,
            )
            assert r_bad_tok.status_code == 401

            # Browser Origin header -> 403
            r_origin = httpx.post(
                f"{ranker_worker.endpoint_url}/rank",
                headers={
                    "X-AuraGrid-IPC-Token": bridge.ipc_token,
                    "Origin": "https://evil.example",
                },
                json={"items": ["a"]},
                timeout=10.0,
            )
            assert r_origin.status_code == 403

            # Non-loopback Host header -> 403
            r_host = httpx.post(
                f"{ranker_worker.endpoint_url}/rank",
                headers={
                    "X-AuraGrid-IPC-Token": bridge.ipc_token,
                    "Host": "evil.example:8080",
                },
                json={"items": ["a"]},
                timeout=10.0,
            )
            assert r_host.status_code == 403

            with PythonProxyWorkerServer(
                service_class="sample_plain_mas:ConsumerService",
                mas_id="consumer-mas",
                service_name="ConsumerService",
                ipc_base_url=bridge.base_url,
                ipc_token=bridge.ipc_token,
                node_id="node-local",
                allowed_secrets=["ranker.api-key"],
            ) as consumer_worker:
                resp = httpx.post(
                    f"{consumer_worker.endpoint_url}/run_pipeline",
                    headers={"X-AuraGrid-IPC-Token": bridge.ipc_token},
                    json={"items": ["a", "b"]},
                    timeout=10.0,
                )
                assert resp.status_code == 200
                data: Any = resp.json()
                assert data["result"] == {"ranked": ["a:2", "b:2"], "hasToken": True}

        # Clean deregistration on exit
        assert bridge.state.registry_manager.discover("RankerService") == []
        assert bridge.state.registry_manager.discover("ConsumerService") == []


def test_optional_secrets_manifest_acl_and_proxy_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aurasprout.catalog.models import MasDefinition
    from aurasprout.supervisor.runner import SproutSupervisor

    raw_svc = {
        "masId": "opt-svc",
        "mode": "LocalOnly",
        "runtime": "Python",
        "requiredSecrets": [],
        "optionalSecrets": ["OPTIONAL_KEY", "OPTIONAL_SET_KEY", "OPTIONAL_KEY"],
        "pythonConfig": {
            "serviceClass": "sample_opt_mas:OptionalSecretService",
        },
    }
    svc = MasDefinition.from_dict(raw_svc)
    assert svc.required_secrets == []
    assert svc.optional_secrets == ["OPTIONAL_KEY", "OPTIONAL_SET_KEY", "OPTIONAL_KEY"]
    assert svc.all_allowed_secrets == ["OPTIONAL_KEY", "OPTIONAL_SET_KEY"]
    dumped = svc.to_dict()
    assert "requiredSecrets" not in dumped
    assert dumped["optionalSecrets"] == ["OPTIONAL_KEY", "OPTIONAL_SET_KEY", "OPTIONAL_KEY"]

    # Deduplicated union preserves required-first ordering
    mixed = MasDefinition.from_dict(
        {
            "masId": "mixed-svc",
            "requiredSecrets": ["REQ_A", "SHARED"],
            "optionalSecrets": ["SHARED", "OPT_B"],
        }
    )
    assert mixed.all_allowed_secrets == ["REQ_A", "SHARED", "OPT_B"]

    # runner._build_mas_command passes required U optional in --allowed-secrets
    paths = _make_paths(tmp_path)
    sup = SproutSupervisor(paths=paths)
    cmd, _cwd = sup._build_mas_command(svc, tmp_path, Path(sys.executable))
    idx = cmd.index("--allowed-secrets")
    assert cmd[idx + 1] == "OPTIONAL_KEY,OPTIONAL_SET_KEY"

    # Worker module
    mod_file = tmp_path / "sample_opt_mas.py"
    mod_file.write_text(
        '''
class OptionalSecretService:
    def __init__(self, host):
        self._host = host

    def read_secret(self, name):
        return self._host.get_secret(name)
''',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    with IpcBridgeServer(paths=paths, ipc_token="opt-admin-token") as bridge:
        bridge.state.secret_store.set("OPTIONAL_SET_KEY", "opt-stored-value")
        bridge.state.secret_store.set("UNDECLARED_KEY", "secret-never-allowed")

        mas_tok = bridge.state.register_mas_token("opt-svc", svc.all_allowed_secrets)
        mas_headers = {"X-AuraGrid-IPC-Token": mas_tok}

        # Allowed optional secret when unset -> 404 (not 403)
        r_unset = httpx.get(
            f"{bridge.base_url}/cell/secrets/OPTIONAL_KEY", headers=mas_headers
        )
        assert r_unset.status_code == 404

        # Allowed optional secret when set -> 200
        r_set = httpx.get(
            f"{bridge.base_url}/cell/secrets/OPTIONAL_SET_KEY", headers=mas_headers
        )
        assert r_set.status_code == 200
        assert r_set.json()["value"] == "opt-stored-value"

        # Undeclared secret -> 403 with updated message referencing optionalSecrets
        r_deny = httpx.get(
            f"{bridge.base_url}/cell/secrets/UNDECLARED_KEY", headers=mas_headers
        )
        assert r_deny.status_code == 403
        assert "optionalSecrets" in r_deny.json()["message"]

        # Proxy worker boots cleanly with requiredSecrets=[] and unpopulated optionalSecrets
        with PythonProxyWorkerServer(
            service_class="sample_opt_mas:OptionalSecretService",
            mas_id="opt-svc",
            service_name="OptionalSecretService",
            ipc_base_url=bridge.base_url,
            ipc_token=mas_tok,
            node_id="node-local",
            allowed_secrets=svc.all_allowed_secrets,
        ) as worker:
            # Unset optional secret -> None cleanly
            assert worker.host.get_secret("OPTIONAL_KEY") is None
            # Set optional secret -> stored value
            assert worker.host.get_secret("OPTIONAL_SET_KEY") == "opt-stored-value"
            # Undeclared secret -> PermissionError referencing optionalSecrets
            with pytest.raises(PermissionError, match="optionalSecrets"):
                worker.host.get_secret("UNDECLARED_KEY")

            # Also verify over RPC dispatch
            resp_none = httpx.post(
                f"{worker.endpoint_url}/read_secret",
                headers={"X-AuraGrid-IPC-Token": mas_tok},
                json={"name": "OPTIONAL_KEY"},
                timeout=10.0,
            )
            assert resp_none.status_code == 200
            assert resp_none.json()["result"] is None

            resp_val = httpx.post(
                f"{worker.endpoint_url}/read_secret",
                headers={"X-AuraGrid-IPC-Token": mas_tok},
                json={"name": "OPTIONAL_SET_KEY"},
                timeout=10.0,
            )
            assert resp_val.status_code == 200
            assert resp_val.json()["result"] == "opt-stored-value"
