"""Contract sync tests verifying Tier 3 Management Web UI matches `src/aurasprout/openapi.json`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout import __version__
from aurasprout.catalog.packager import SproutPackager
from aurasprout.contracts.paths import SproutPaths
from aurasprout.ui.server import ManagementServerState, SproutManagementServer


def _load_openapi_contract() -> dict:
    spec_path = Path(__file__).resolve().parent.parent / "src" / "aurasprout" / "openapi.json"
    if not spec_path.is_file():
        raise FileNotFoundError(f"OpenAPI contract not found at {spec_path}")
    return json.loads(spec_path.read_text(encoding="utf-8"))


def test_management_vectors_and_asset_sync() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    contract = _load_openapi_contract()
    assert contract["openapi"].startswith("3.1.")
    assert contract["info"]["version"] == __version__

    vectors_path = Path(__file__).resolve().parent / "fixtures" / "management_vectors.json"
    vectors = json.loads(vectors_path.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    for schema_name, payload in vectors.items():
        assert schema_name in schemas
        required = set(schemas[schema_name].get("required", []))
        assert required.issubset(payload.keys())

    for asset_name in ("aurasprout.ico", "aurasprout.png"):
        root_bytes = (repo_root / "assets" / asset_name).read_bytes()
        static_bytes = (
            repo_root / "src" / "aurasprout" / "ui" / "static" / asset_name
        ).read_bytes()
        assert root_bytes == static_bytes


def test_management_server_auth_csrf_origin_and_openapi_routes(tmp_path: Path) -> None:
    contract = _load_openapi_contract()
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-web-demo", base_python=sys.executable, sovereign=False)
    )

    state = ManagementServerState(paths=paths, mvenv_manager=mvenv_mgr)

    # Prepare a sample .apkg to publish & install through Management API
    app_dir = tmp_path / "web_demo_app"
    (app_dir / "web_demo").mkdir(parents=True)
    (app_dir / "web_demo" / "__init__.py").write_text("__version__ = '1.0.0'\n", encoding="utf-8")
    (app_dir / "pyproject.toml").write_text(
        "[build-system]\nrequires=['setuptools']\nbuild-backend='setuptools.build_meta'\n"
        "[project]\nname='web-demo'\nversion='1.0.0'\n",
        encoding="utf-8",
    )
    (app_dir / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "web-demo",
                "name": "Web Demo",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "web-demo-svc",
                        "mode": "CellSingleton",
                        "runtime": "Python",
                        "pythonConfig": {"arguments": '-c "import time; time.sleep(10)"'},
                    }
                ],
                "distribution": {"channels": ["stable"]},
            }
        ),
        encoding="utf-8",
    )
    apkg_path, _, _ = SproutPackager(app_dir).package(tmp_path / "dist")

    with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
        with httpx.Client(base_url=srv.base_url, timeout=60.0) as client:
            # Verify all OpenAPI static health endpoints + static UI
            for health_path in ("/api/health", "/api/v1/health"):
                assert health_path in contract["paths"]
                r = client.get(health_path)
                assert r.status_code == 200
                body = r.json()
                assert body["version"] == __version__
                assert set(
                    contract["components"]["schemas"]["ManagementHealthResponse"]["required"]
                ).issubset(body.keys())

            index_resp = client.get("/")
            assert index_resp.status_code == 200
            assert "Content-Security-Policy" in index_resp.headers
            assert "cdn." not in index_resp.text.lower()

            # Unauthenticated access rejected with 401
            assert client.get("/api/v1/apps").status_code == 401
            # Unknown public /catalog/* returns 404 (not 401)
            assert client.get("/catalog/does-not-exist.json").status_code == 404
            # Loopback Host header validation rejects spoofing suffixes
            assert (
                client.get("/api/v1/health", headers={"Host": "[::1].evil.example"}).status_code
                == 403
            )
            assert (
                client.get("/api/v1/health", headers={"Host": "localhost:8770/evil"}).status_code
                == 403
            )

            # Bad origin rejected with 403
            bad_origin = client.post(
                "/api/v1/auth/session",
                json={"token": srv.bootstrap_token},
                headers={"Origin": "https://evil.example"},
            )
            assert bad_origin.status_code == 403
            assert "Access-Control-Allow-Origin" not in bad_origin.headers

            # Invalid bootstrap token rejected with 401
            assert client.post("/api/v1/auth/session", json={"token": "wrong"}).status_code == 401

            # Valid session exchange sets HttpOnly SameSite=Strict cookie + returns csrfToken
            auth_resp = client.post("/api/v1/auth/session", json={"token": srv.bootstrap_token})
            assert auth_resp.status_code == 200
            set_cookie = auth_resp.headers.get("set-cookie", "")
            assert (
                "HttpOnly" in set_cookie
                and "SameSite=Strict" in set_cookie
                and "aurasprout_session=" in set_cookie
            )
            csrf = auth_resp.json()["csrfToken"]

            # Missing CSRF header blocked with 403
            assert client.get("/api/v1/apps").status_code == 403

            headers = {"X-CSRF-Token": csrf}

            # Publish via /api/v1/catalog/publish
            pub = client.post(
                "/api/v1/catalog/publish",
                json={"packagePath": str(apkg_path), "channel": "stable"},
                headers=headers,
            )
            assert pub.status_code == 200
            assert pub.json()["appId"] == "web-demo"

            # Add catalog source & query catalog
            src_post = client.post(
                "/api/v1/catalog/sources",
                json={
                    "url": str(state.catalog_manager.catalog_dir),
                    "label": "Local",
                    "isDefault": True,
                },
                headers=headers,
            )
            assert src_post.status_code == 200
            assert (
                len(client.get("/api/v1/catalog/sources", headers=headers).json()["sources"]) >= 1
            )
            assert (
                len(client.get("/api/v1/catalog?q=web-demo", headers=headers).json()["apps"]) == 1
            )

            # Install, inspect, toggle volunteer, list conflicts, list runtimes, uninstall
            inst = client.post("/api/v1/apps/install", json={"appId": "web-demo"}, headers=headers)
            assert inst.status_code == 200
            assert inst.json()["appId"] == "web-demo"

            apps_list = client.get("/api/v1/apps", headers=headers).json()["apps"]
            assert any(a["appId"] == "web-demo" for a in apps_list)
            detail_resp = client.get("/api/v1/apps/web-demo", headers=headers)
            assert detail_resp.status_code == 200
            detail_body = detail_resp.json()
            assert detail_body["appId"] == "web-demo"
            assert "guiEntryPoints" in detail_body and len(detail_body["guiEntryPoints"]) >= 1

            vol_list = client.get("/api/v1/volunteer", headers=headers).json()["services"]
            assert vol_list[0]["volunteerEnabled"] is False
            vol_on = client.post(
                "/api/v1/volunteer/web-demo-svc",
                json={"enabled": True},
                headers=headers,
            )
            assert vol_on.status_code == 200
            assert vol_on.json()["volunteerEnabled"] is True

            assert client.get("/api/v1/conflicts", headers=headers).json()["conflicts"] == []
            assert len(client.get("/api/v1/runtimes", headers=headers).json()["runtimes"]) >= 1

            dl_resp = client.get("/api/v1/catalog/apps/web-demo/download", headers=headers)
            assert dl_resp.status_code == 200 and len(dl_resp.content) > 0
            del_src = client.delete(
                "/api/v1/catalog/sources",
                params={"url": str(state.catalog_manager.catalog_dir)},
                headers=headers,
            )
            assert del_src.status_code == 200 and del_src.json()["removed"] is True

            uninst = client.delete("/api/v1/apps/web-demo", headers=headers)
            assert uninst.status_code == 200 and uninst.json()["uninstalled"] is True

    # Ensure attach_workspace + uninstall_app detaches junction safely without deleting source workspace files
    ws_dir = tmp_path / "ws_source_app"
    (ws_dir / "ws_demo").mkdir(parents=True)
    (ws_dir / "ws_demo" / "__init__.py").write_text("__version__ = '1.0.0'\n", encoding="utf-8")
    (ws_dir / "pyproject.toml").write_text(
        "[build-system]\nrequires=['setuptools']\nbuild-backend='setuptools.build_meta'\n"
        "[project]\nname='ws-demo'\nversion='1.0.0'\n",
        encoding="utf-8",
    )
    (ws_dir / "app.manifest.json").write_text(
        json.dumps(
            {"appId": "ws-demo", "name": "Workspace Demo", "version": "1.0.0", "services": []}
        ),
        encoding="utf-8",
    )
    state.installer.attach_workspace(ws_dir, create_shortcut=False)
    assert state.installer.uninstall_app("ws-demo") is True
    assert (ws_dir / "ws_demo" / "__init__.py").is_file()


def test_self_update_via_perform_install_and_list_install_jobs(tmp_path: Path, monkeypatch) -> None:
    import aurasprout.installer.self_install as self_install_mod

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths, mvenv_manager=MvenvManager(tmp_path / "mvenvs"))

    seen_calls = []

    def fake_self_update(**kwargs):
        seen_calls.append(kwargs)
        cb = kwargs.get("progress_cb")
        if callable(cb):
            cb({"type": "step", "stepId": "install", "status": "completed", "detail": "Upgraded"})
        return {
            "updated": True,
            "newVersion": "0.2.8",
            "install_dir": str(paths.user_root / "standalone"),
            "restartRecommended": True,
        }

    monkeypatch.setattr(self_install_mod, "self_update_from_catalog", fake_self_update)
    summary = state._perform_install(
        {"appId": "aurasprout", "source": "https://github.com/AuraCoreDynamics/aurasprout-catalog.git"}
    )
    assert len(seen_calls) == 1
    assert seen_calls[0]["source"] == "https://github.com/AuraCoreDynamics/aurasprout-catalog.git"
    assert summary["appId"] == "aurasprout"
    assert summary["version"] == "0.2.8"
    assert summary["restartRecommended"] is True

    # Verify /api/v1/apps/install-jobs lists all jobs and static UI has Operations & update badges
    with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
        with httpx.Client(base_url=srv.base_url, headers={"Origin": srv.base_url}, timeout=5.0) as client:
            auth = client.post("/api/v1/auth/session", json={"token": srv.bootstrap_token})
            assert auth.status_code == 200
            headers = {"X-CSRF-Token": auth.json()["csrfToken"]}
            with state._install_jobs_lock:
                state._install_jobs["job-a"] = {
                    "jobId": "job-a",
                    "status": "running",
                    "appId": "app-a",
                    "steps": [],
                    "startedAt": 100.0,
                }
                state._install_jobs["job-b"] = {
                    "jobId": "job-b",
                    "status": "succeeded",
                    "appId": "app-b",
                    "steps": [],
                    "startedAt": 200.0,
                }
            resp = client.get("/api/v1/apps/install-jobs", headers=headers)
            assert resp.status_code == 200
            jobs = resp.json()["jobs"]
            assert [j["jobId"] for j in jobs] == ["job-b", "job-a"]
            assert resp.json()["restartRequired"] is True
            assert resp.json()["restartVersion"] == "0.2.8"

            restart_resp = client.post(
                "/api/v1/self/restart", json={"dryRun": True}, headers=headers
            )
            assert restart_resp.status_code == 202
            assert restart_resp.json()["restarting"] is True

    static_dir = Path(__file__).resolve().parent.parent / "src" / "aurasprout" / "ui" / "static"
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    assert "page-operations" in index_html
    assert "operations-list" in index_html
    assert "operation-details" in index_html
    assert "restart-banner" in index_html
    assert "btn-restart-now" in index_html
    assert "getAvailableUpdate" in app_js
    assert "loadOperations" in app_js
    assert "showRestartBanner" in app_js


def _validate_schema_value(value, schema: dict, schemas: dict, path: str = "$") -> None:
    if "$ref" in schema:
        ref_name = schema["$ref"].split("/")[-1]
        _validate_schema_value(value, schemas[ref_name], schemas, path)
        return
    if "anyOf" in schema:
        errors = []
        for branch in schema["anyOf"]:
            try:
                _validate_schema_value(value, branch, schemas, path)
                return
            except AssertionError as exc:
                errors.append(str(exc))
        raise AssertionError(f"{path}: value {value!r} matched no anyOf branch: {errors}")

    if "const" in schema:
        assert value == schema["const"], f"{path}: expected const {schema['const']!r}, got {value!r}"

    expected_type = schema.get("type")
    if expected_type is not None:
        allowed = expected_type if isinstance(expected_type, list) else [expected_type]
        matched = False
        for t in allowed:
            if t == "null" and value is None:
                matched = True
            elif t == "boolean" and isinstance(value, bool):
                matched = True
            elif t == "integer" and isinstance(value, int) and not isinstance(value, bool):
                matched = True
            elif t == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                matched = True
            elif t == "string" and isinstance(value, str):
                matched = True
            elif t == "array" and isinstance(value, list):
                matched = True
            elif t == "object" and isinstance(value, dict):
                matched = True
        assert matched, f"{path}: expected type {allowed}, got {type(value).__name__} ({value!r})"

    if isinstance(value, dict):
        for req_key in schema.get("required", []):
            assert req_key in value, f"{path}: missing required key {req_key!r}"
        props = schema.get("properties", {})
        for k, prop_schema in props.items():
            if k in value:
                _validate_schema_value(value[k], prop_schema, schemas, f"{path}.{k}")
        addl = schema.get("additionalProperties")
        if isinstance(addl, dict):
            for k, v in value.items():
                if k not in props:
                    _validate_schema_value(v, addl, schemas, f"{path}.{k}")
    elif isinstance(value, list) and "items" in schema:
        for idx, item in enumerate(value):
            _validate_schema_value(item, schema["items"], schemas, f"{path}[{idx}]")


def test_doctor_gc_rollback_openapi_and_ui_parity(tmp_path: Path, monkeypatch) -> None:
    import aurasprout.installer.doctor as doctor_mod
    from aurasprout.installer.pip_audit import PipAuditReport

    contract = _load_openapi_contract()
    paths = contract["paths"]
    schemas = contract["components"]["schemas"]

    assert "/api/v1/runtimes/doctor" in paths and "get" in paths["/api/v1/runtimes/doctor"]
    assert "/api/v1/runtimes/mvenvs/gc" in paths and "post" in paths["/api/v1/runtimes/mvenvs/gc"]
    assert (
        "/api/v1/runtimes/mvenvs/{name}/rollback" in paths
        and "post" in paths["/api/v1/runtimes/mvenvs/{name}/rollback"]
    )

    for schema_name in (
        "DoctorReport",
        "DoctorRuntime",
        "DoctorProfileSummary",
        "PipAuditReport",
        "MvenvGcRequest",
        "MvenvGcResponse",
        "MvenvRollbackRequest",
        "MvenvRollbackResponse",
    ):
        assert schema_name in schemas

    # editable_deps_hash_ok MUST be explicitly nullable in OpenAPI 3.1
    editable_schema = schemas["DoctorRuntime"]["properties"]["editable_deps_hash_ok"]
    assert set(editable_schema["type"]) == {"boolean", "null"}

    # Validate DoctorReport for True, False, and None editable_deps_hash_ok values
    for flag in (True, False, None):
        sample = {
            "schema_version": 1,
            "runtime": {
                "backend_kind": "uv",
                "backend_path": "C:/tools/uv.exe",
                "backend_version": "0.6.0",
                "uv_cache_dir": "C:/cache/uv",
                "cache_same_volume": True,
                "active_index_source": "local_wheelhouse",
                "active_index_url": None,
                "editable_deps_hash_ok": flag,
                "warnings": [],
            },
            "profiles": [
                {
                    "profile_name": "auracore",
                    "active_generation_id": "gen-001",
                    "retired_count": 1,
                    "tombstoned_count": 0,
                    "gc_deferred_count": 0,
                    "relink_drift": 0,
                    "hash_enforced": True,
                    "lock_mode": "uv-hashed",
                }
            ],
            "pip_audit": PipAuditReport(catalog_apps=["demo"], scanned_venvs=["C:/v"]).to_dict(),
        }
        _validate_schema_value(sample, schemas["DoctorReport"], schemas)

    # Static UI checks: zero external CDNs + Contract 4.3 identifiers present
    static_dir = Path(__file__).resolve().parent.parent / "src" / "aurasprout" / "ui" / "static"
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")

    assert "cdn." not in index_html.lower()
    assert "cdn." not in app_js.lower()
    assert "https://" not in index_html.lower()
    for html_id in ("doctor-card", "doctor-panel", "btn-doctor-refresh", "btn-doctor-gc"):
        assert html_id in index_html
    for token in (
        "/api/v1/runtimes/doctor",
        "/api/v1/runtimes/mvenvs/gc",
        "/rollback",
        "backend_kind",
        "cache_same_volume",
        "active_index_source",
        "editable_deps_hash_ok",
        "relink_drift",
        "catalogApps",
        "scannedVenvs",
        "N/A (wheel/standalone)",
    ):
        assert token in app_js

    # Live HTTP parity against OpenAPI schema
    monkeypatch.setattr(doctor_mod, "check_editable_deps_drift", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        doctor_mod,
        "audit_shadow_installs",
        lambda **_kw: PipAuditReport(catalog_apps=["demo-app"], scanned_venvs=[]),
    )

    sprout_paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    state = ManagementServerState(paths=sprout_paths, mvenv_manager=mvenv_mgr)

    with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
        with httpx.Client(base_url=srv.base_url, timeout=30.0) as client:
            auth = client.post("/api/v1/auth/session", json={"token": srv.bootstrap_token})
            assert auth.status_code == 200
            headers = {"X-CSRF-Token": auth.json()["csrfToken"]}

            doc_resp = client.get("/api/v1/runtimes/doctor?offline=true", headers=headers)
            assert doc_resp.status_code == 200
            doc_body = doc_resp.json()
            assert doc_body["runtime"]["editable_deps_hash_ok"] is None
            _validate_schema_value(doc_body, schemas["DoctorReport"], schemas)

            gc_resp = client.post("/api/v1/runtimes/mvenvs/gc", json={}, headers=headers)
            assert gc_resp.status_code == 200
            _validate_schema_value(gc_resp.json(), schemas["MvenvGcResponse"], schemas)

            rb_missing = client.post(
                "/api/v1/runtimes/mvenvs/nonexistent/rollback", json={}, headers=headers
            )
            assert rb_missing.status_code == 404

