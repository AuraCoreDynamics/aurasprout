"""TG4: manifest-only catalog discovery (never the .apkg), verified and cached."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from aurasprout.catalog.models import CatalogManifest
from aurasprout.installer.catalog_discovery import (
    DiscoveredManifest,
    ManifestFetchError,
    catalog_install_status,
    default_fetch,
    discover_catalog_manifests,
    manifests_for_resolver,
    resolve_manifest_location,
)
from aurasprout.installer.contract_resolver import resolve_contract_graph
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry


def _isolated_registry(tmp_path: Path) -> InstalledAppsRegistry:
    """Registry fully rooted in ``tmp_path`` (never the user's real AuraSprout home)."""
    reg = InstalledAppsRegistry(
        apps_dir=tmp_path / "_apps", registry_file=tmp_path / "installed_apps.json"
    )
    assert tmp_path in reg.registry_file.parents, "test registry escaped tmp_path"
    return reg


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest_bytes(app_id: str, version: str = "1.0.0", **extra: Any) -> bytes:
    doc: Dict[str, Any] = {"appId": app_id, "name": app_id, "version": version}
    doc.update(extra)
    return json.dumps(doc).encode("utf-8")


def _entry(app_id: str, version: str, data: Optional[bytes], uri: Optional[str] = None, sha: Optional[str] = None) -> dict:
    ver: Dict[str, Any] = {
        "version": version,
        "channel": "stable",
        "bundleFilename": f"{app_id}-{version}.apkg",
        "bundleUrl": f"https://cat.example/aurasprout/apps/{app_id}/{app_id}-{version}.apkg",
        "manifestUri": uri if uri is not None else f"channels/stable/{app_id}.manifest.json",
    }
    if sha is not None:
        ver["manifestSha256"] = sha
    elif data is not None:
        ver["manifestSha256"] = _sha(data)
    return {
        "name": app_id, "displayName": app_id, "latestVersion": version, "channel": "stable",
        "versions": {version: ver},
    }


def _catalog(base: str, apps: Dict[str, dict]) -> CatalogManifest:
    return CatalogManifest.from_dict({"catalogName": "t", "baseUrl": base, "apps": apps})


def _local_catalog(tmp_path: Path, specs: Dict[str, bytes]) -> CatalogManifest:
    root = tmp_path / "catalog"
    (root / "channels" / "stable").mkdir(parents=True)
    apps = {}
    for app_id, data in specs.items():
        (root / "channels" / "stable" / f"{app_id}.manifest.json").write_bytes(data)
        apps[app_id] = _entry(app_id, json.loads(data)["version"], data)
    return _catalog(str(root), apps)


def _no_net(location: str, max_bytes: int) -> bytes:  # pragma: no cover - must never run
    raise AssertionError(f"unexpected fetch of {location}")


# --- happy path ----------------------------------------------------------------- #
def test_discovers_verified_manifests_without_touching_bundles(tmp_path: Path) -> None:
    fetched: List[str] = []
    blobs = {"a": _manifest_bytes("a"), "b": _manifest_bytes("b", "2.0.0")}
    base = "https://cat.example/aurasprout"
    cat = _catalog(base, {k: _entry(k, json.loads(v)["version"], v) for k, v in blobs.items()})

    def fetch(location: str, max_bytes: int) -> bytes:
        fetched.append(location)
        return blobs[location.rsplit("/", 1)[1].split(".")[0]]

    out = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=fetch)
    assert [d.app_id for d in out] == ["a", "b"] and all(d.ok and d.verified for d in out)
    assert fetched == [f"{base}/channels/stable/a.manifest.json", f"{base}/channels/stable/b.manifest.json"]
    assert not any(u.endswith(".apkg") for u in fetched)


def test_local_catalog_directory(tmp_path: Path) -> None:
    cat = _local_catalog(tmp_path, {"a": _manifest_bytes("a", providesContracts=[{"id": "c", "version": "1.0.0"}])})
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache")
    assert d.ok and d.payload["providesContracts"][0]["id"] == "c"


def test_app_ids_filter_and_missing_base(tmp_path: Path) -> None:
    cat = _local_catalog(tmp_path, {"a": _manifest_bytes("a"), "b": _manifest_bytes("b")})
    out = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", app_ids=["b"])
    assert [d.app_id for d in out] == ["b"]
    cat.base_url = None
    with pytest.raises(ValueError, match="base_url"):
        discover_catalog_manifests(cat, cache_dir=tmp_path / "cache")


# --- integrity ----------------------------------------------------------------- #
def test_sha_mismatch_is_rejected_and_never_cached(tmp_path: Path) -> None:
    data = _manifest_bytes("a")
    cat = _local_catalog(tmp_path, {"a": data})
    tampered = _manifest_bytes("a", providesContracts=[{"id": "evil", "version": "9.0.0"}])
    (tmp_path / "catalog" / "channels" / "stable" / "a.manifest.json").write_bytes(tampered)
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache")
    assert not d.ok and d.payload is None and "sha256 mismatch" in d.error
    assert not (tmp_path / "cache" / "manifests").exists()
    assert manifests_for_resolver([d]) == []


def test_missing_sha_is_refused_by_default_and_flagged_when_allowed(tmp_path: Path) -> None:
    data = _manifest_bytes("a")
    cat = _local_catalog(tmp_path, {"a": data})
    cat.apps["a"].versions["1.0.0"].manifest_sha256 = ""
    (strict,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache")
    assert not strict.ok and "no manifestSha256" in strict.error
    (loose,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", require_sha256=False)
    assert loose.ok and not loose.verified and "without a pinned sha256" in loose.warnings[0]
    assert not (tmp_path / "cache" / "manifests").exists()  # unpinned content is never cached


def test_invalid_sha_format_is_rejected(tmp_path: Path) -> None:
    cat = _local_catalog(tmp_path, {"a": _manifest_bytes("a")})
    cat.apps["a"].versions["1.0.0"].manifest_sha256 = "not-a-sha"
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache")
    assert not d.ok and "invalid manifestSha256" in d.error


def test_manifest_for_a_different_app_is_rejected(tmp_path: Path) -> None:
    other = _manifest_bytes("someone-else")
    cat = _local_catalog(tmp_path, {"a": _manifest_bytes("a")})
    (tmp_path / "catalog" / "channels" / "stable" / "a.manifest.json").write_bytes(other)
    cat.apps["a"].versions["1.0.0"].manifest_sha256 = _sha(other)
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache")
    assert not d.ok and "does not match catalog entry 'a'" in d.error


@pytest.mark.parametrize("blob", [b"{not json", b"[1, 2]", b"\xff\xfe\x00"])
def test_non_object_or_invalid_json_is_rejected(tmp_path: Path, blob: bytes) -> None:
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", blob)})
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=lambda loc, mb: blob)
    assert not d.ok and d.payload is None


def test_version_drift_between_entry_and_manifest_is_a_warning(tmp_path: Path) -> None:
    data = _manifest_bytes("a", "1.1.0")
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", data)})
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=lambda loc, mb: data)
    assert d.ok and "differs from catalog version" in d.warnings[0]


# --- location safety ------------------------------------------------------------ #
@pytest.mark.parametrize(
    "uri",
    ["../../secret.json", "channels/../../secret.json", "C:\\Windows\\win.ini", "/etc/passwd",
     "ftp://host/x.json", "https://evil.example/x.json"],
)
def test_local_catalog_uri_cannot_escape_base(tmp_path: Path, uri: str) -> None:
    (tmp_path / "secret.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ManifestFetchError):
        resolve_manifest_location(str(tmp_path / "catalog"), uri)


@pytest.mark.parametrize(
    "uri",
    ["https://evil.example/x.json", "http://cat.example/aurasprout/x.json", "../other/x.json",
     "channels/../../other/x.json", "ftp://cat.example/x.json", "//evil.example/x.json"],
)
def test_http_catalog_uri_cannot_leave_origin_or_base(uri: str) -> None:
    with pytest.raises(ManifestFetchError):
        resolve_manifest_location("https://cat.example/aurasprout", uri)


def test_unsafe_entry_never_reaches_the_fetcher(tmp_path: Path) -> None:
    cat = _catalog("https://cat.example/aurasprout", {
        "a": _entry("a", "1.0.0", None, uri="https://evil.example/m.json", sha="0" * 64),
        "b": _entry("b", "1.0.0", None, uri="../../etc/m.json", sha="0" * 64),
    })
    out = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=_no_net)
    assert all(not d.ok for d in out)


def test_valid_relative_http_uri_resolves_inside_base() -> None:
    assert (
        resolve_manifest_location("https://cat.example/aurasprout", "channels/stable/a.manifest.json")
        == "https://cat.example/aurasprout/channels/stable/a.manifest.json"
    )


def test_oversized_manifest_is_rejected(tmp_path: Path) -> None:
    data = _manifest_bytes("a", padding="x" * 5000)
    cat = _local_catalog(tmp_path, {"a": data})
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", max_bytes=1024)
    assert not d.ok and "exceeds 1024 bytes" in d.error
    with pytest.raises(ManifestFetchError):
        default_fetch(str(tmp_path / "catalog" / "channels" / "stable" / "a.manifest.json"), 1024)


def test_custom_fetcher_that_ignores_the_cap_is_still_bounded(tmp_path: Path) -> None:
    big = _manifest_bytes("a", padding="x" * 5000)
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", big)})
    (d,) = discover_catalog_manifests(
        cat, cache_dir=tmp_path / "cache", fetch=lambda loc, mb: big, max_bytes=1024
    )
    assert not d.ok and "exceeds 1024 bytes" in d.error
    assert not (tmp_path / "cache" / "manifests").exists()


# --- cache ------------------------------------------------------------------------ #
def test_cache_hit_does_not_rewrite_the_cache_file(tmp_path: Path) -> None:
    data = _manifest_bytes("a")
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", data)})
    cache = tmp_path / "cache"
    discover_catalog_manifests(cat, cache_dir=cache, fetch=lambda loc, mb: data)
    cached = cache / "manifests" / f"{_sha(data)}.json"
    before = cached.stat().st_mtime_ns
    discover_catalog_manifests(cat, cache_dir=cache, fetch=_no_net)
    assert cached.stat().st_mtime_ns == before


def test_cache_serves_second_run_without_network_and_offline_works(tmp_path: Path) -> None:
    data = _manifest_bytes("a")
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", data)})
    cache = tmp_path / "cache"
    (first,) = discover_catalog_manifests(cat, cache_dir=cache, fetch=lambda loc, mb: data)
    assert first.ok and not first.from_cache
    (second,) = discover_catalog_manifests(cat, cache_dir=cache, fetch=_no_net)
    assert second.ok and second.from_cache and second.verified
    (offline,) = discover_catalog_manifests(cat, cache_dir=cache, fetch=_no_net, offline=True)
    assert offline.ok and offline.from_cache


def test_offline_with_cold_cache_reports_error_instead_of_guessing(tmp_path: Path) -> None:
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", _manifest_bytes("a"))})
    (d,) = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=_no_net, offline=True)
    assert not d.ok and "offline" in d.error


def test_corrupt_cache_entry_is_ignored_and_refetched(tmp_path: Path) -> None:
    data = _manifest_bytes("a")
    cat = _catalog("https://cat.example/c", {"a": _entry("a", "1.0.0", data)})
    cache = tmp_path / "cache"
    discover_catalog_manifests(cat, cache_dir=cache, fetch=lambda loc, mb: data)
    cached = cache / "manifests" / f"{_sha(data)}.json"
    cached.write_bytes(_manifest_bytes("a", providesContracts=[{"id": "evil", "version": "1.0.0"}]))
    (offline,) = discover_catalog_manifests(cat, cache_dir=cache, fetch=_no_net, offline=True)
    assert not offline.ok  # tampered cache is never trusted
    (online,) = discover_catalog_manifests(cat, cache_dir=cache, fetch=lambda loc, mb: data)
    assert online.ok and not online.from_cache and cached.read_bytes() == data  # healed


# --- isolation and integration ------------------------------------------------------ #
def test_one_failing_app_does_not_abort_the_rest(tmp_path: Path) -> None:
    good = _manifest_bytes("good")
    cat = _catalog("https://cat.example/c", {
        "bad": _entry("bad", "1.0.0", b"x", sha="0" * 64),
        "good": _entry("good", "1.0.0", good),
    })

    def fetch(location: str, max_bytes: int) -> bytes:
        if "bad" in location:
            raise OSError("connection refused")
        return good

    by_id = {d.app_id: d for d in discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=fetch)}
    assert by_id["good"].ok and not by_id["bad"].ok and "connection refused" in by_id["bad"].error


def test_catalog_only_provider_flows_into_contract_graph(tmp_path: Path) -> None:
    reg = _isolated_registry(tmp_path)
    app = tmp_path / "root"
    (app / "src").mkdir(parents=True)
    (app / "app.manifest.json").write_text(json.dumps({
        "appId": "root", "name": "root", "version": "1.0.0",
        "dependencies": [{"contractId": "c.remote", "version": "1.0"}],
    }), encoding="utf-8")
    reg.register(InstalledAppRecord(app_id="root", name="root", version="1.0.0",
                                    install_path=str(app), mvenv_name="m", source_path=str(app)))
    remote = _manifest_bytes("remote", "2.0.0", providesContracts=[{"id": "c.remote", "version": "1.0.0"}])
    cat = _catalog("https://cat.example/c", {"remote": _entry("remote", "2.0.0", remote)})
    found = discover_catalog_manifests(cat, cache_dir=tmp_path / "cache", fetch=lambda loc, mb: remote)

    comp = resolve_contract_graph("root", reg, catalog_manifests=manifests_for_resolver(found))
    node = next(n for n in comp.nodes if n.app_id == "remote")
    assert comp.ok and node.status == "available"
    assert [c.kind for c in comp.conflicts] == ["not-installed"]
    assert all("remote" not in p for p in comp.pythonpath_entries)  # never composed until installed


def test_install_status_states(tmp_path: Path) -> None:
    reg = _isolated_registry(tmp_path)
    for app_id, ver in (("same", "1.0.0"), ("old", "1.0.0"), ("new", "3.0.0")):
        d = tmp_path / app_id
        d.mkdir()
        reg.register(InstalledAppRecord(app_id=app_id, name=app_id, version=ver,
                                        install_path=str(d), mvenv_name="m", source_path=str(d)))
    found = [
        DiscoveredManifest("same", "1.0.0", "stable", "u", payload={}),
        DiscoveredManifest("old", "2.0.0", "stable", "u", payload={}),
        DiscoveredManifest("new", "2.0.0", "stable", "u", payload={}),
        DiscoveredManifest("fresh", "1.0.0", "stable", "u", payload={}),
        DiscoveredManifest("broken", "1.0.0", "stable", "u", error="boom"),
    ]
    states = {s.app_id: (s.state, s.installed_version) for s in catalog_install_status(reg, found)}
    assert states == {
        "same": ("installed", "1.0.0"), "old": ("update-available", "1.0.0"),
        "new": ("installed-newer", "3.0.0"), "fresh": ("available", None),
    }  # failed discoveries are excluded, not reported as available
