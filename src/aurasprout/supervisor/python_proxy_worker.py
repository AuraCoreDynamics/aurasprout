"""Environment-owned Python MAS proxy worker (zero ``auragrid-py`` dependency).

Hosts a plain Python class declared via ``pythonConfig.serviceClass``
(``module.path:ClassName``) inside the app's ``mvenv``, exposes all public
(non-``_``) methods as ``POST /<method_name>`` JSON RPC endpoints over loopback,
registers the endpoint in ``/cell/registry/register``, injects a transport-blind
``HostRuntimeContext``, and deregisters cleanly on ``SIGTERM`` / ``SIGINT``.

Invocation::

    python -m aurasprout.supervisor.python_proxy_worker \\
        --service-class mypkg.service:MyService \\
        --mas-id my-service \\
        [--service-name MyService]
"""

from __future__ import annotations

import argparse
import hmac
import importlib
import inspect
import json
import logging
import os
import re
import signal
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

_LOG = logging.getLogger("aurasprout.python_proxy_worker")
_MAX_RPC_BODY_BYTES = 16 * 1024 * 1024
_LOOPBACK_HOST_RE = re.compile(
    r"^(?:\[::1\]|localhost|127\.0\.0\.1|::1)(?::\d{1,5})?$", re.IGNORECASE
)


def _is_loopback_host_header(host_header: Optional[str]) -> bool:
    if not host_header:
        return True
    raw = host_header.strip()
    return bool(raw and _LOOPBACK_HOST_RE.match(raw))


def _ipc_base_url_from_env() -> str:
    explicit = os.environ.get("AURAGRID_LOCAL_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    port = os.environ.get("AURAGRID_IPC_PORT", "").strip()
    if port:
        return f"http://127.0.0.1:{int(port)}"
    raise RuntimeError("Missing AURAGRID_IPC_PORT / AURAGRID_LOCAL_URL in environment")


def _http_json(
    method: str,
    url: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
) -> Tuple[int, Any]:
    req_headers: Dict[str, str] = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = int(resp.getcode() or 200)
            if not raw:
                return status, None
            return status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read()
        parsed: Any = None
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception:
                parsed = body.decode("utf-8", errors="replace")
        return int(exc.code), parsed


class RemoteServiceProxy:
    """Dynamic proxy that discovers a service via IPC registry and invokes methods over HTTP."""

    def __init__(self, host: "HostRuntimeContext", service_name: str, timeout: float = 30.0) -> None:
        self._host = host
        self._service_name = service_name
        self._timeout = timeout

    def _resolve_endpoint_url(self) -> str:
        encoded = urllib.parse.quote(self._service_name, safe="")
        status, data = self._host._ipc_request("GET", f"/cell/registry/discover?serviceName={encoded}")
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError(
                f"Failed to discover service '{self._service_name}' (HTTP {status})"
            )
        endpoints = data.get("endpoints") or []
        if not endpoints:
            raise LookupError(f"Service '{self._service_name}' is not registered in cell registry")
        endpoint_url = str(endpoints[0].get("endpointUrl") or "").rstrip("/")
        if not endpoint_url:
            raise RuntimeError(f"Discovered endpoint for '{self._service_name}' has no endpointUrl")
        return endpoint_url

    def _invoke(self, method_name: str, args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> Any:
        base_url = self._resolve_endpoint_url()
        url = f"{base_url}/{urllib.parse.quote(method_name, safe='')}"
        if args and kwargs:
            body: Dict[str, Any] = {"args": list(args), "kwargs": kwargs}
        elif args:
            body = {"args": list(args)}
        else:
            body = dict(kwargs)
        status, result = _http_json(
            "POST",
            url,
            payload=body,
            headers={"X-AuraGrid-IPC-Token": self._host._ipc_token},
            timeout=self._timeout,
        )
        if status >= 400:
            raise RuntimeError(
                f"RPC call {self._service_name}.{method_name} failed (HTTP {status}): {result}"
            )
        if isinstance(result, dict) and "result" in result and len(result) == 1:
            return result["result"]
        return result

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_"):
            raise AttributeError(name)

        def _caller(*args: Any, **kwargs: Any) -> Any:
            return self._invoke(name, args, kwargs)

        return _caller


class HostRuntimeContext:
    """Lightweight transport-blind host context injected into Python MAS classes."""

    def __init__(
        self,
        ipc_base_url: str,
        ipc_token: str,
        mas_id: str,
        node_id: str = "local",
        timeout: float = 30.0,
        allowed_secrets: Optional[Iterable[str]] = None,
    ) -> None:
        self.ipc_base_url = ipc_base_url.rstrip("/")
        self._ipc_token = ipc_token
        self.mas_id = mas_id
        self.node_id = node_id
        self._timeout = timeout
        self._allowed_secrets: Optional[frozenset[str]] = (
            frozenset(s.strip() for s in allowed_secrets if s and s.strip())
            if allowed_secrets is not None
            else None
        )

    def _ipc_request(
        self,
        method: str,
        path: str,
        *,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Any]:
        headers = {"X-AuraGrid-IPC-Token": self._ipc_token}
        return _http_json(
            method,
            f"{self.ipc_base_url}{path}",
            payload=payload,
            headers=headers,
            timeout=self._timeout,
        )

    def get_service(self, service_name: str) -> RemoteServiceProxy:
        """Return a dynamic RPC proxy for ``service_name`` discovered via the IPC registry."""
        return RemoteServiceProxy(self, service_name, timeout=self._timeout)

    def get_secret(self, name: str) -> Optional[str]:
        """Fetch a secret value by logical name from ``/cell/secrets/{name}``."""
        if self._allowed_secrets is not None and name not in self._allowed_secrets:
            raise PermissionError(
                f"MAS '{self.mas_id}' is not authorized to read secret '{name}' "
                "(declare it in services[].requiredSecrets or services[].optionalSecrets)"
            )
        encoded = urllib.parse.quote(name, safe="")
        status, data = self._ipc_request("GET", f"/cell/secrets/{encoded}")
        if status == 404:
            return None
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError(f"Failed to fetch secret '{name}' (HTTP {status})")
        val = data.get("value")
        return str(val) if val is not None else None


def load_service_class(spec: str) -> type:
    """Import and return the class referenced by ``'module.path:ClassName'``."""
    if ":" not in spec:
        raise ValueError(f"Invalid --service-class {spec!r}; expected 'module.path:ClassName'")
    module_name, class_name = spec.split(":", 1)
    module_name = module_name.strip()
    class_name = class_name.strip()
    if not module_name or not class_name:
        raise ValueError(f"Invalid --service-class {spec!r}; expected 'module.path:ClassName'")
    mod = importlib.import_module(module_name)
    cls = getattr(mod, class_name, None)
    if cls is None or not inspect.isclass(cls):
        raise TypeError(f"{spec!r} did not resolve to a class")
    return cls


def instantiate_service(cls: type, host: HostRuntimeContext) -> Any:
    """Instantiate ``cls``, injecting ``host`` if accepted or calling ``configure_host``."""
    sig = inspect.signature(cls.__init__)
    params = sig.parameters
    kwargs: Dict[str, Any] = {}
    if "host" in params:
        kwargs["host"] = host
    elif "runtime_context" in params:
        kwargs["runtime_context"] = host
    instance = cls(**kwargs)
    if "host" not in kwargs and hasattr(instance, "configure_host"):
        cfg_fn = getattr(instance, "configure_host")
        if callable(cfg_fn):
            cfg_fn(host)
    return instance


def collect_public_methods(instance: Any) -> Dict[str, Callable[..., Any]]:
    """Collect all public (non-``_``) callable methods exposed on ``instance``."""
    methods: Dict[str, Callable[..., Any]] = {}
    for name in dir(instance):
        if name.startswith("_") or name == "configure_host":
            continue
        attr = getattr(instance, name, None)
        if callable(attr):
            methods[name] = attr
    return methods


def _make_dispatch_handler(
    service_name: str,
    methods: Dict[str, Callable[..., Any]],
    ipc_token: str,
) -> type[BaseHTTPRequestHandler]:
    class _DispatchHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            _LOG.debug("ProxyWorker[%s]: " + format, service_name, *args)

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if status >= 400:
                # Drain small unread request bodies before closing so Windows TCP
                # does not abort the 401/403 response with WinError 10053.
                if status != 413 and not getattr(self, "_body_consumed", False):
                    try:
                        rem = int(self.headers.get("Content-Length") or "0")
                        if 0 < rem <= 65536:
                            self.rfile.read(rem)
                            self._body_consumed = True
                    except (ValueError, OSError):
                        pass
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def _check_security(self, *, require_token: bool) -> bool:
            if not _is_loopback_host_header(self.headers.get("Host")):
                self._send_json(
                    403,
                    {"error": "ForbiddenHost", "message": "Only loopback Host is permitted"},
                )
                return False
            if self.headers.get("Origin") is not None:
                self._send_json(
                    403,
                    {
                        "error": "BrowserOriginRejected",
                        "message": "ProxyWorker rejects browser Origin headers",
                    },
                )
                return False
            if require_token:
                presented = (
                    self.headers.get("X-AuraGrid-IPC-Token")
                    or self.headers.get("X-AuraGrid-Ipc-Token")
                    or ""
                )
                if not ipc_token or not hmac.compare_digest(presented, ipc_token):
                    self._send_json(
                        401,
                        {
                            "error": "Unauthorized",
                            "message": "Missing or invalid X-AuraGrid-IPC-Token",
                        },
                    )
                    return False
            return True

        def do_OPTIONS(self) -> None:
            self._send_json(403, {"error": "Forbidden", "message": "CORS not permitted"})

        def do_GET(self) -> None:
            if not self._check_security(require_token=False):
                return
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/health", "/ready"):
                self._send_json(
                    200,
                    {
                        "status": "Healthy",
                        "serviceName": service_name,
                        "methods": sorted(methods.keys()),
                    },
                )
                return
            self._send_json(404, {"error": "NotFound", "path": path})

        def do_POST(self) -> None:
            if not self._check_security(require_token=True):
                return
            path = urllib.parse.urlsplit(self.path).path.strip("/")
            fn = methods.get(path)
            if fn is None:
                self._send_json(404, {"error": "MethodNotFound", "method": path})
                return

            raw_len_hdr = self.headers.get("Content-Length")
            if raw_len_hdr is None or raw_len_hdr.strip() == "":
                raw_len = 0
            else:
                try:
                    raw_len = int(raw_len_hdr.strip())
                except ValueError:
                    self._send_json(
                        400,
                        {"error": "BadRequest", "message": "Invalid Content-Length header"},
                    )
                    return
                if raw_len < 0:
                    self._send_json(
                        400,
                        {"error": "BadRequest", "message": "Content-Length must be non-negative"},
                    )
                    return
                if raw_len > _MAX_RPC_BODY_BYTES:
                    self._send_json(
                        413,
                        {
                            "error": "PayloadTooLarge",
                            "message": f"RPC payload exceeds {_MAX_RPC_BODY_BYTES} bytes",
                        },
                    )
                    return

            raw_body = self.rfile.read(raw_len) if raw_len > 0 else b""
            self._body_consumed = True
            call_args: List[Any] = []
            call_kwargs: Dict[str, Any] = {}
            if raw_body:
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    self._send_json(400, {"error": "InvalidJson", "message": str(exc)})
                    return
                if isinstance(parsed, dict):
                    if set(parsed.keys()).issubset({"args", "kwargs"}) and (
                        "args" in parsed or "kwargs" in parsed
                    ):
                        raw_args = parsed.get("args") or []
                        raw_kwargs = parsed.get("kwargs") or {}
                        if not isinstance(raw_args, list) or not isinstance(raw_kwargs, dict):
                            self._send_json(
                                400,
                                {"error": "BadRequest", "message": "'args' must be list, 'kwargs' must be dict"},
                            )
                            return
                        call_args = raw_args
                        call_kwargs = raw_kwargs
                    else:
                        call_kwargs = parsed
                elif isinstance(parsed, list):
                    call_args = parsed
                else:
                    self._send_json(400, {"error": "BadRequest", "message": "Expected JSON object or array"})
                    return

            try:
                result = fn(*call_args, **call_kwargs)
                self._send_json(200, {"result": result})
            except Exception as exc:
                self._send_json(
                    500,
                    {"error": type(exc).__name__, "message": str(exc)},
                )

    return _DispatchHandler


class PythonProxyWorkerServer:
    """In-process / subprocess host server for a plain Python MAS class."""

    def __init__(
        self,
        service_class: str,
        mas_id: str,
        service_name: Optional[str] = None,
        ipc_base_url: Optional[str] = None,
        ipc_token: Optional[str] = None,
        node_id: Optional[str] = None,
        port: int = 0,
        allowed_secrets: Optional[Iterable[str]] = None,
    ) -> None:
        self.service_class_spec = service_class
        self.mas_id = mas_id
        self.service_name = service_name or mas_id
        self.node_id = node_id or os.environ.get("AURAGRID_NODE_ID") or "local"
        resolved_url = ipc_base_url or _ipc_base_url_from_env()
        resolved_token = (
            ipc_token if ipc_token is not None else os.environ.get("AURAGRID_IPC_TOKEN", "")
        )

        self.host = HostRuntimeContext(
            ipc_base_url=resolved_url,
            ipc_token=resolved_token,
            mas_id=self.mas_id,
            node_id=self.node_id,
            allowed_secrets=allowed_secrets,
        )
        cls = load_service_class(service_class)
        self.instance = instantiate_service(cls, self.host)
        self.methods = collect_public_methods(self.instance)

        handler_cls = _make_dispatch_handler(self.service_name, self.methods, resolved_token)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), handler_cls)
        self._httpd.daemon_threads = True
        self._thread: Optional[threading.Thread] = None
        self._registered = False

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def endpoint_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _register(self) -> None:
        payload = {
            "serviceId": f"{self.service_name}-{self.node_id}",
            "serviceName": self.service_name,
            "nodeId": self.node_id,
            "endpointUrl": self.endpoint_url,
            "capabilities": sorted(self.methods.keys()),
            "metadata": {
                "masId": self.mas_id,
                "serviceClass": self.service_class_spec,
            },
        }
        status, data = self.host._ipc_request("POST", "/cell/registry/register", payload=payload)
        if status >= 400:
            raise RuntimeError(
                f"Failed to register service '{self.service_name}' (HTTP {status}): {data}"
            )
        self._registered = True

    def _unregister(self) -> None:
        if not self._registered:
            return
        try:
            self.host._ipc_request(
                "POST",
                "/cell/registry/unregister",
                payload={"serviceName": self.service_name, "nodeId": self.node_id},
            )
        except Exception as exc:
            _LOG.debug("Failed to unregister service '%s': %s", self.service_name, exc)
        finally:
            self._registered = False

    def start(self) -> "PythonProxyWorkerServer":
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                name=f"python-proxy-worker-{self.mas_id}",
                daemon=True,
            )
            self._thread.start()
        self._register()
        return self

    def stop(self) -> None:
        self._unregister()
        if self._thread is not None and self._thread.is_alive():
            self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def __enter__(self) -> "PythonProxyWorkerServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        del exc_type, exc_val, exc_tb
        self.stop()


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m aurasprout.supervisor.python_proxy_worker",
        description="Host a declarative Python MAS serviceClass over the AuraGrid/AuraSprout IPC bridge.",
    )
    parser.add_argument(
        "--service-class",
        required=True,
        help="Python class entrypoint in 'module.path:ClassName' format",
    )
    parser.add_argument("--mas-id", required=True, help="MAS identifier")
    parser.add_argument(
        "--service-name",
        default=None,
        help="Optional registry service name (defaults to --mas-id)",
    )
    parser.add_argument("--port", type=int, default=0, help="Loopback dispatch port (0 = ephemeral)")
    parser.add_argument(
        "--allowed-secrets",
        default=None,
        help="Comma-separated allowlist of logical secret names from services[].requiredSecrets or services[].optionalSecrets",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    stop_event = threading.Event()

    def _on_signal(signum: int, frame: object) -> None:
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    allowed_secrets: Optional[List[str]] = None
    if args.allowed_secrets is not None:
        allowed_secrets = [s.strip() for s in args.allowed_secrets.split(",") if s.strip()]

    worker = PythonProxyWorkerServer(
        service_class=args.service_class,
        mas_id=args.mas_id,
        service_name=args.service_name,
        port=args.port,
        allowed_secrets=allowed_secrets,
    )
    worker.start()
    print(
        json.dumps(
            {
                "masId": worker.mas_id,
                "serviceName": worker.service_name,
                "endpointUrl": worker.endpoint_url,
                "methods": sorted(worker.methods.keys()),
            }
        ),
        flush=True,
    )
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=0.25)
    finally:
        worker.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
