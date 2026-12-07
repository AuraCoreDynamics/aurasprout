"""Web Catalog HTTP/WSGI Server with privacy-preserving unique-check telemetry for AuraSprout."""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
import sqlite3
import threading
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from aurasprout.contracts.paths import validate_within_root

_LOG = logging.getLogger(__name__)
_UA_PYTHON_RE = re.compile(r"Python/([0-9]+(?:\.[0-9]+){1,2})")
_UA_SPROUT_RE = re.compile(r"AuraSprout/([0-9]+(?:\.[0-9]+){1,3})")
_UA_OS_RE = re.compile(r"AuraSprout/[^\s]+\s*\(([^;)]+(?:;\s*[^;)]+)?)")

_EXTRA_MIME_TYPES: Dict[str, str] = {
    ".json": "application/json; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".apkg": "application/octet-stream",
    ".zip": "application/zip",
    ".sha256": "text/plain; charset=utf-8",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_client_ip(headers: Mapping[str, str], remote_addr: str) -> str:
    forwarded = headers.get("x-forwarded-for") or ""
    if forwarded.strip():
        first_hop = forwarded.split(",", 1)[0].strip()
        if first_hop:
            return first_hop
    real_ip = (headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    return (remote_addr or "").strip() or "unknown"


def extract_check_metadata(headers: Mapping[str, str], remote_addr: str) -> Dict[str, str]:
    """Extract minimal supportability metadata from HTTP request headers and connection IP."""
    lower_headers = {str(k).lower(): str(v).strip() for k, v in headers.items() if v is not None}
    user_agent = lower_headers.get("user-agent", "")
    ip_address = _extract_client_ip(lower_headers, remote_addr)

    os_info = lower_headers.get("x-aurasprout-os", "")
    if not os_info and user_agent:
        m_os = _UA_OS_RE.search(user_agent)
        if m_os:
            os_info = m_os.group(1).replace(";", "").strip()
    if not os_info:
        os_info = "unknown"

    python_version = lower_headers.get("x-aurasprout-python", "")
    if not python_version and user_agent:
        m_py = _UA_PYTHON_RE.search(user_agent)
        if m_py:
            python_version = m_py.group(1)
    if not python_version:
        python_version = "unknown"

    client_version = lower_headers.get("x-aurasprout-version", "")
    if not client_version and user_agent:
        m_sp = _UA_SPROUT_RE.search(user_agent)
        if m_sp:
            client_version = m_sp.group(1)
    if not client_version:
        client_version = "unknown"

    client_id = lower_headers.get("x-aurasprout-client-id", "")
    if not client_id:
        # Anonymous fallback fingerprint when client does not send X-AuraSprout-Client-Id
        client_id = hashlib.sha256(f"{ip_address}|{user_agent}".encode("utf-8")).hexdigest()[:32]

    return {
        "client_id": client_id[:128],
        "os": os_info[:128],
        "python_version": python_version[:64],
        "client_version": client_version[:64],
        "user_agent": user_agent[:256],
        "ip_address": ip_address[:64],
        "ping_time": _now_utc_iso(),
    }


class CatalogTelemetryStore:
    """SQLite store tracking unique computer checks, OS, Python version, IP, and ping time."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unique_checks (
                    client_id TEXT PRIMARY KEY,
                    os TEXT NOT NULL,
                    python_version TEXT NOT NULL,
                    client_version TEXT NOT NULL,
                    user_agent TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    check_count INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.commit()

    def record_check(self, headers: Mapping[str, str], remote_addr: str) -> Dict[str, str]:
        """Record or update a unique client check."""
        meta = extract_check_metadata(headers, remote_addr)
        now = meta["ping_time"]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO unique_checks (
                    client_id, os, python_version, client_version, user_agent,
                    ip_address, first_seen_at, last_seen_at, check_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(client_id) DO UPDATE SET
                    os = excluded.os,
                    python_version = excluded.python_version,
                    client_version = excluded.client_version,
                    user_agent = excluded.user_agent,
                    ip_address = excluded.ip_address,
                    last_seen_at = excluded.last_seen_at,
                    check_count = unique_checks.check_count + 1
                """,
                (
                    meta["client_id"],
                    meta["os"],
                    meta["python_version"],
                    meta["client_version"],
                    meta["user_agent"],
                    meta["ip_address"],
                    now,
                    now,
                ),
            )
            conn.commit()
        return meta

    def get_stats(self, limit: int = 50) -> Dict[str, Any]:
        """Return aggregated supportability & unique-check statistics."""
        with self._lock, self._connect() as conn:
            totals = conn.execute(
                "SELECT COUNT(*) AS unique_clients, COALESCE(SUM(check_count), 0) AS total_checks FROM unique_checks"
            ).fetchone()
            by_os = {
                row["os"]: row["cnt"]
                for row in conn.execute(
                    "SELECT os, COUNT(*) AS cnt FROM unique_checks GROUP BY os ORDER BY cnt DESC"
                )
            }
            by_py = {
                row["python_version"]: row["cnt"]
                for row in conn.execute(
                    "SELECT python_version, COUNT(*) AS cnt FROM unique_checks GROUP BY python_version ORDER BY cnt DESC"
                )
            }
            by_ver = {
                row["client_version"]: row["cnt"]
                for row in conn.execute(
                    "SELECT client_version, COUNT(*) AS cnt FROM unique_checks GROUP BY client_version ORDER BY cnt DESC"
                )
            }
            recent = [
                {
                    "clientId": row["client_id"],
                    "os": row["os"],
                    "pythonVersion": row["python_version"],
                    "clientVersion": row["client_version"],
                    "ipAddress": row["ip_address"],
                    "firstSeenAt": row["first_seen_at"],
                    "lastSeenAt": row["last_seen_at"],
                    "checkCount": row["check_count"],
                }
                for row in conn.execute(
                    "SELECT * FROM unique_checks ORDER BY last_seen_at DESC LIMIT ?",
                    (max(1, int(limit)),),
                )
            ]
        return {
            "uniqueClients": int(totals["unique_clients"]) if totals else 0,
            "totalChecks": int(totals["total_checks"]) if totals else 0,
            "byOs": by_os,
            "byPythonVersion": by_py,
            "byClientVersion": by_ver,
            "recentChecks": recent,
        }


def _environ_headers(environ: Mapping[str, Any]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for key, val in environ.items():
        if key.startswith("HTTP_"):
            h_name = key[5:].replace("_", "-").lower()
            headers[h_name] = str(val)
    return headers


def create_catalog_wsgi_app(
    catalog_dir: Path,
    *,
    db_path: Optional[Path] = None,
    url_prefix: str = "",
    enable_stats_endpoint: bool = False,
) -> Callable[[Dict[str, Any], Callable[..., Any]], Iterable[bytes]]:
    """Create a PEP 3333 WSGI application serving static catalog files and tracking unique checks."""
    resolved_catalog = Path(catalog_dir).resolve()
    resolved_db = (
        Path(db_path).resolve()
        if db_path is not None
        else (resolved_catalog.parent / "catalog_telemetry.db").resolve()
    )
    telemetry = CatalogTelemetryStore(resolved_db)
    norm_prefix = "/" + url_prefix.strip("/") if url_prefix and url_prefix.strip("/") else ""

    def _app(environ: Dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        if method not in ("GET", "HEAD"):
            body = b'{"error": "Method Not Allowed"}'
            start_response(
                "405 Method Not Allowed",
                [("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
            )
            return [body]

        raw_path = urllib.parse.unquote(str(environ.get("PATH_INFO", "/")))
        if norm_prefix and raw_path.startswith(norm_prefix):
            raw_path = raw_path[len(norm_prefix) :] or "/"

        rel = raw_path.lstrip("/")
        if not rel:
            rel = "index.html"

        if enable_stats_endpoint and rel == "_telemetry/stats":
            payload = json.dumps(telemetry.get_stats(), indent=2).encode("utf-8")
            start_response(
                "200 OK",
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Content-Length", str(len(payload))),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [] if method == "HEAD" else [payload]

        try:
            target = validate_within_root(resolved_catalog, rel)
        except ValueError:
            body = b"Forbidden"
            start_response("403 Forbidden", [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
            return [] if method == "HEAD" else [body]

        if target.is_dir():
            target = target / "index.html"

        if not target.is_file():
            body = b"Not Found"
            start_response("404 Not Found", [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
            return [] if method == "HEAD" else [body]

        if target.name == "catalog.json":
            try:
                telemetry.record_check(
                    _environ_headers(environ),
                    str(environ.get("REMOTE_ADDR", "")),
                )
            except Exception as exc:
                _LOG.warning("Failed to record catalog telemetry check: %s", exc)

        data = target.read_bytes()
        ext = target.suffix.lower()
        ctype = _EXTRA_MIME_TYPES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        headers_out = [
            ("Content-Type", ctype),
            ("Content-Length", str(len(data))),
        ]
        if ext in (".json", ".html"):
            headers_out.append(("Cache-Control", "no-cache"))
        start_response("200 OK", headers_out)
        return [] if method == "HEAD" else [data]

    return _app


class _ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietWSGIHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        _LOG.debug("CatalogWebServer: " + format, *args)


class CatalogWebServer:
    """Standalone threaded HTTP/WSGI server for hosting an AuraSprout web catalog."""

    def __init__(
        self,
        catalog_dir: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 8080,
        db_path: Optional[Path] = None,
        url_prefix: str = "",
        enable_stats_endpoint: bool = False,
    ) -> None:
        self.catalog_dir = Path(catalog_dir).resolve()
        self.host = host
        self.db_path = (
            Path(db_path).resolve()
            if db_path is not None
            else (self.catalog_dir.parent / "catalog_telemetry.db").resolve()
        )
        self.app = create_catalog_wsgi_app(
            self.catalog_dir,
            db_path=self.db_path,
            url_prefix=url_prefix,
            enable_stats_endpoint=enable_stats_endpoint,
        )
        self._httpd = make_server(
            self.host,
            int(port),
            self.app,
            server_class=_ThreadedWSGIServer,
            handler_class=_QuietWSGIHandler,
        )
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host_fmt}:{self.port}"

    def start(self) -> "CatalogWebServer":
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                name="aurasprout-catalog-web",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "CatalogWebServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        del exc_type, exc_val, exc_tb
        self.stop()

