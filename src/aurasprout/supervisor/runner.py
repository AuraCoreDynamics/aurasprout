"""MAS Lifecycle Supervisor for AuraSprout.

Spawns local & volunteered MAS processes inside isolated OS process groups,
injecting Tier 2 IPC connection variables (`AURAGRID_LOCAL_URL`,
`AURAGRID_IPC_PORT`, `AURAGRID_IPC_TOKEN`, `AURAGRID_FENCING_TOKEN`), strictly
enforcing `LocalOnly` zero-shared-state guarantees and opt-in volunteering
defaults (`volunteerEnabled=False`), and emitting schema-valid `ops.*`
DevSecOps runtime telemetry into `SqliteEventStore`.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Callable, Deque, Dict, List, Optional, Tuple

from auraseed.mvenv.manager import MvenvManager

from aurasprout.catalog.models import AppManifest, MasDefinition, ObservabilityConfig
from aurasprout.contracts.paths import (
    SproutPaths,
    split_command_tokens,
    validate_identifier,
    validate_within_root,
)
from aurasprout.installer.autostart import resolve_entry_point_invocation, windowless_creationflags
from aurasprout.installer.contract_launch import compose_launch_env, should_compose_contracts
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.ipc.server import IpcBridgeServer
from aurasprout.secrets.store import SproutSecretStore
from aurasprout.storage.mutex import _is_pid_alive

_LOG = logging.getLogger(__name__)

_VALID_PERF_METRICS = ("latency_ms", "rss_mb", "cpu_pct", "error_rate")
_METRIC_ALIASES = {
    "startup_ms": "latency_ms",
    "endpoint_latency_ms": "latency_ms",
}

_TB_HEADER_RE = re.compile(r"^Traceback \(most recent call last\):\s*$")
_TB_CHAIN_MESSAGES = (
    "During handling of the above exception, another exception occurred:",
    "The above exception was the direct cause of the following exception:",
)
_TB_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line (\d+), in (.+)$')
_PY_COLON_LOG_RE = re.compile(r"^(ERROR|CRITICAL):([A-Za-z0-9_.-]+):(.*)$")
_DASH_LOG_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ][0-9:,.\-+Z]+\s+-\s+([A-Za-z0-9_.-]+)\s+-\s+(ERROR|CRITICAL)\s+-\s+(.+)$"
)
_BRACKET_LOG_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ][0-9:,.\-+Z]+\s+)?"
    r"(?:\[(ERROR|CRITICAL)\]|(ERROR|CRITICAL))"
    r"(?:\s+([A-Za-z0-9_.-]+)\s*[:\-]\s*|\s*:\s*|\s+)(.+)$"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compute_fingerprint(*parts: str) -> str:
    joined = "|".join(str(p) for p in parts)
    return f"sha256:{hashlib.sha256(joined.encode('utf-8')).hexdigest()}"


def _get_process_rss_mb(pid: Optional[int]) -> Optional[float]:
    """Return current resident set size in MiB when available, else None."""
    if not pid or pid <= 0:
        return None
    sys_name = platform.system().lower()
    if sys_name == "windows":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            proc_query = 0x1000 | 0x0400  # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
            handle = ctypes.windll.kernel32.OpenProcess(proc_query, False, int(pid))
            if not handle:
                return None
            try:
                counters = _PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(counters)
                ok = ctypes.windll.psapi.GetProcessMemoryInfo(
                    handle, ctypes.byref(counters), counters.cb
                )
                if not ok:
                    ok = ctypes.windll.kernel32.K32GetProcessMemoryInfo(
                        handle, ctypes.byref(counters), counters.cb
                    )
                if ok:
                    return round(counters.WorkingSetSize / (1024.0 * 1024.0), 2)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return None
        return None

    statm = Path(f"/proc/{int(pid)}/statm")
    if statm.is_file():
        try:
            parts = statm.read_text(encoding="utf-8").split()
            if len(parts) >= 2:
                pages = int(parts[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return round((pages * page_size) / (1024.0 * 1024.0), 2)
        except Exception:
            return None
    return None


def _run_windows_taskkill(pid: int, force: bool = True) -> bool:
    """Terminate an entire Windows process tree using taskkill /T."""
    cmd = ["taskkill", "/PID", str(int(pid)), "/T"]
    if force:
        cmd.append("/F")
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            shell=False,
            timeout=5.0,
            creationflags=windowless_creationflags(),
        )
        return res.returncode == 0
    except Exception:
        return False


def _terminate_pid_or_proc(
    proc: Optional[subprocess.Popen[bytes]],
    pid: Optional[int],
    *,
    force: bool = False,
    timeout: float = 5.0,
) -> None:
    """Gracefully stop or force-kill a process and its entire descendant tree."""
    target_pid = proc.pid if proc is not None else pid
    if not target_pid or target_pid <= 0:
        return

    sys_name = platform.system().lower()
    if sys_name == "windows":
        if force:
            _run_windows_taskkill(target_pid, force=True)
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            return

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            deadline = time.monotonic() + max(0.2, timeout)
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.poll() is None:
                _run_windows_taskkill(target_pid, force=True)
                if proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
            return

        # Re-attached external PID on Windows
        if _is_pid_alive(target_pid):
            _run_windows_taskkill(target_pid, force=True)
        return

    # POSIX: process was launched with start_new_session=True, so kill its process group.
    sig_first = signal.SIGKILL if force else signal.SIGTERM
    try:
        pgid = os.getpgid(target_pid)
        os.killpg(pgid, sig_first)
    except Exception:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill() if force else proc.terminate()
            except Exception:
                pass
        else:
            try:
                os.kill(target_pid, sig_first)
            except Exception:
                pass

    if force:
        if proc is not None:
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
        return

    deadline = time.monotonic() + max(0.2, timeout)
    while time.monotonic() < deadline:
        if proc is not None:
            if proc.poll() is not None:
                return
        elif _is_pid_alive(target_pid) is False:
            return
        time.sleep(0.05)

    try:
        pgid = os.getpgid(target_pid)
        os.killpg(pgid, signal.SIGKILL)
    except Exception:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
        else:
            try:
                os.kill(target_pid, signal.SIGKILL)
            except Exception:
                pass


class _LogStreamParser:
    """Stateful single-stream parser for Python tracebacks and structured ERROR/CRITICAL logs."""

    def __init__(
        self,
        stream_name: str,
        ring: Deque[str],
        provenance: Dict[str, Any],
        emit_callback: Callable[[Dict[str, Any]], None],
    ) -> None:
        self.stream_name = stream_name
        self.ring = ring
        self.provenance = provenance
        self.emit_callback = emit_callback

        self._in_traceback = False
        self._tb_lines: List[str] = []
        self._tb_frames: List[Dict[str, Any]] = []
        self._last_logger: Optional[str] = None
        self._last_level: Optional[str] = None

    def feed(self, line: str) -> None:
        if _TB_HEADER_RE.match(line):
            if not self._in_traceback:
                self._in_traceback = True
                self._tb_lines = [line]
                self._tb_frames = []
            else:
                self._tb_lines.append(line)
            return

        if self._in_traceback:
            m_frame = _TB_FRAME_RE.match(line)
            if m_frame:
                file_path = m_frame.group(1).strip() or "<unknown>"
                line_no = max(0, int(m_frame.group(2)))
                func_name = m_frame.group(3).strip() or "<unknown>"
                self._tb_frames.append(
                    {
                        "file": file_path,
                        "line": line_no,
                        "function": func_name,
                    }
                )
                self._tb_lines.append(line)
                return

            stripped = line.strip()
            if line[:1] in (" ", "\t") or stripped == "" or stripped in _TB_CHAIN_MESSAGES:
                self._tb_lines.append(line)
                return

            # Non-indented terminal exception line `<ExcType>: <msg>` or `<ExcType>`
            self._tb_lines.append(line)
            self._emit_current_traceback(terminal_line=stripped)
            return

        self._check_structured_error_line(line)

    def flush(self) -> None:
        if self._in_traceback and self._tb_lines:
            last_non_empty = next(
                (ln.strip() for ln in reversed(self._tb_lines) if ln.strip()),
                "UnhandledException",
            )
            self._emit_current_traceback(terminal_line=last_non_empty)

    def _emit_current_traceback(self, terminal_line: str) -> None:
        if ":" in terminal_line:
            exc_part, msg_part = terminal_line.split(":", 1)
            exc_type = exc_part.strip() or "Exception"
            msg = msg_part.strip() or exc_type
        else:
            exc_type = terminal_line.strip() or "Exception"
            msg = exc_type

        stack_trace = "\n".join(self._tb_lines)
        frames = list(self._tb_frames)
        logger_name = self._last_logger or self.stream_name
        level_name = self._last_level or "ERROR"

        self._in_traceback = False
        self._tb_lines = []
        self._tb_frames = []
        self._last_logger = None
        self._last_level = None

        top_frame_sig = (
            f"{Path(frames[-1]['file']).name}:{frames[-1]['function']}:{frames[-1]['line']}"
            if frames
            else logger_name
        )
        fp = _compute_fingerprint(
            self.provenance.get("appId", "unknown"),
            self.provenance.get("masId", "unknown"),
            "ops.logs.error",
            exc_type,
            top_frame_sig,
        )
        payload: Dict[str, Any] = {
            "topic": "ops.logs.error",
            "timestamp": _utc_now_iso(),
            "provenance": dict(self.provenance),
            "logger": logger_name,
            "level": level_name,
            "message": msg,
            "exceptionType": exc_type,
            "stackTrace": stack_trace,
            "frames": frames,
            "logTail": list(self.ring),
            "fingerprint": fp,
        }
        self.emit_callback(payload)

    def _check_structured_error_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return

        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                raw_lvl = str(
                    parsed.get("level") or parsed.get("levelname") or parsed.get("severity") or ""
                ).upper()
                if raw_lvl in ("ERROR", "CRITICAL", "FATAL"):
                    lvl = "CRITICAL" if raw_lvl in ("CRITICAL", "FATAL") else "ERROR"
                    logger_name = (
                        str(parsed.get("logger") or parsed.get("name") or self.stream_name).strip()
                        or self.stream_name
                    )
                    msg = (
                        str(parsed.get("message") or parsed.get("msg") or stripped).strip()
                        or stripped
                    )
                    exc_type = (
                        str(parsed["exceptionType"]).strip()
                        if parsed.get("exceptionType")
                        else None
                    )
                    stack_trace = str(parsed["stackTrace"]) if parsed.get("stackTrace") else None
                    self._last_logger = logger_name
                    self._last_level = lvl
                    self._emit_structured_error(
                        logger_name=logger_name,
                        level=lvl,
                        message=msg,
                        exc_type=exc_type,
                        stack_trace=stack_trace,
                    )
                return

        m_colon = _PY_COLON_LOG_RE.match(stripped)
        if m_colon:
            lvl = m_colon.group(1)
            logger_name = m_colon.group(2).strip() or self.stream_name
            msg = m_colon.group(3).strip() or stripped
            self._last_logger = logger_name
            self._last_level = lvl
            self._emit_structured_error(logger_name=logger_name, level=lvl, message=msg)
            return

        m_dash = _DASH_LOG_RE.match(stripped)
        if m_dash:
            logger_name = m_dash.group(1).strip() or self.stream_name
            lvl = m_dash.group(2)
            msg = m_dash.group(3).strip() or stripped
            self._last_logger = logger_name
            self._last_level = lvl
            self._emit_structured_error(logger_name=logger_name, level=lvl, message=msg)
            return

        m_bracket = _BRACKET_LOG_RE.match(stripped)
        if m_bracket:
            lvl = m_bracket.group(1) or m_bracket.group(2) or "ERROR"
            logger_name = (m_bracket.group(3) or "").strip() or self.stream_name
            msg = m_bracket.group(4).strip() or stripped
            self._last_logger = logger_name
            self._last_level = lvl
            self._emit_structured_error(logger_name=logger_name, level=lvl, message=msg)

    def _emit_structured_error(
        self,
        logger_name: str,
        level: str,
        message: str,
        exc_type: Optional[str] = None,
        stack_trace: Optional[str] = None,
    ) -> None:
        fp = _compute_fingerprint(
            self.provenance.get("appId", "unknown"),
            self.provenance.get("masId", "unknown"),
            "ops.logs.error",
            exc_type or level,
            logger_name,
            message,
        )
        payload: Dict[str, Any] = {
            "topic": "ops.logs.error",
            "timestamp": _utc_now_iso(),
            "provenance": dict(self.provenance),
            "logger": logger_name,
            "level": level,
            "message": message,
            "exceptionType": exc_type,
            "stackTrace": stack_trace,
            "frames": [],
            "logTail": list(self.ring),
            "fingerprint": fp,
        }
        self.emit_callback(payload)


@dataclass
class ManagedProcessState:
    mas_id: str
    app_id: str
    mode: str
    process: Optional[subprocess.Popen[bytes]] = None
    fencing_token: Optional[int] = None
    pid: Optional[int] = None
    state: str = "Stopped"
    restart_count: int = 0
    command: List[str] = field(default_factory=list)
    stdout_ring: Deque[str] = field(default_factory=lambda: collections.deque(maxlen=200))
    stderr_ring: Deque[str] = field(default_factory=lambda: collections.deque(maxlen=200))
    log_ring_lines: int = 200
    provenance: Dict[str, Any] = field(default_factory=dict)
    observability: Optional[ObservabilityConfig] = None
    started_monotonic: float = field(default_factory=time.monotonic)
    exit_code: Optional[int] = None
    instance_id: str = ""
    kind: str = "service"
    entry_point: Optional[str] = None
    port: Optional[int] = None
    started_at: str = field(default_factory=_utc_now_iso)
    stopped_at: Optional[str] = None
    cwd: Optional[str] = None
    extra_args: List[str] = field(default_factory=list)
    allow_local_override: bool = False
    persisted_only: bool = False
    _stopping: bool = False
    _mas_ipc_token: Optional[str] = field(default=None, repr=False)
    _exit_done: threading.Event = field(default_factory=threading.Event, repr=False)

    def __post_init__(self) -> None:
        if not self.instance_id:
            self.instance_id = f"{self.mas_id}-{uuid.uuid4().hex[:8]}"

    def to_persisted_dict(self) -> Dict[str, Any]:
        return {
            "processId": self.instance_id,
            "kind": self.kind,
            "appId": self.app_id,
            "masId": self.mas_id,
            "entryPoint": self.entry_point,
            "mode": self.mode,
            "pid": self.pid,
            "port": self.port,
            "fencingToken": self.fencing_token,
            "state": self.state,
            "exitCode": self.exit_code,
            "restartCount": self.restart_count,
            "command": list(self.command),
            "cwd": self.cwd,
            "extraArgs": list(self.extra_args),
            "allowLocalOverride": self.allow_local_override,
            "startedAt": self.started_at,
            "stoppedAt": self.stopped_at,
        }

    @classmethod
    def from_persisted_dict(cls, data: Dict[str, Any]) -> "ManagedProcessState":
        state_val = str(data.get("state") or "Stopped")
        evt = threading.Event()
        if state_val != "Running":
            evt.set()
        return cls(
            mas_id=str(data.get("masId") or "unknown"),
            app_id=str(data.get("appId") or "unknown"),
            mode=str(data.get("mode") or "LocalOnly"),
            process=None,
            fencing_token=data.get("fencingToken"),
            pid=data.get("pid"),
            state=state_val,
            restart_count=int(data.get("restartCount") or 0),
            command=[str(c) for c in (data.get("command") or [])],
            instance_id=str(data.get("processId") or ""),
            kind=str(data.get("kind") or "service"),
            entry_point=data.get("entryPoint"),
            port=data.get("port"),
            started_at=str(data.get("startedAt") or _utc_now_iso()),
            stopped_at=data.get("stoppedAt"),
            cwd=data.get("cwd"),
            extra_args=[str(a) for a in (data.get("extraArgs") or [])],
            allow_local_override=bool(data.get("allowLocalOverride", False)),
            exit_code=data.get("exitCode"),
            persisted_only=True,
            _exit_done=evt,
        )


class SproutSupervisor:
    """Supervises local and volunteered MAS services backed by an ``IpcBridgeServer``."""

    def __init__(
        self,
        paths: Optional[SproutPaths] = None,
        registry: Optional[InstalledAppsRegistry] = None,
        ipc_server: Optional[IpcBridgeServer] = None,
        mvenv_manager: Optional[MvenvManager] = None,
        runtime_log_level: str = "INFO",
        secret_store: Optional[SproutSecretStore] = None,
    ) -> None:
        self.paths = paths or SproutPaths()
        self.registry = registry or InstalledAppsRegistry(paths=self.paths)
        self._mvenv_manager = mvenv_manager
        self.runtime_log_level = self._normalize_log_level(runtime_log_level)
        self.secret_store = secret_store or (
            ipc_server.state.secret_store
            if ipc_server is not None
            else SproutSecretStore(paths=self.paths)
        )
        self._owns_ipc = ipc_server is None
        self.ipc_server = ipc_server or IpcBridgeServer(
            paths=self.paths,
            mode_resolver=self._resolve_mas_mode,
            secret_store=self.secret_store,
        )
        self._lock = threading.RLock()
        self._processes: Dict[str, ManagedProcessState] = {}
        self._instances: Dict[str, ManagedProcessState] = {}
        self._load_persisted_processes()

    def _load_persisted_processes(self) -> None:
        reg_file = self.paths.processes_registry_file
        if not reg_file.exists():
            return
        try:
            raw = json.loads(reg_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        entries = raw.get("processes") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return
        changed = False
        with self._lock:
            for item in entries:
                if not isinstance(item, dict):
                    continue
                st = ManagedProcessState.from_persisted_dict(item)
                if st.state == "Running":
                    alive = _is_pid_alive(st.pid) if st.pid else False
                    if alive is False:
                        st.state = "Stopped"
                        st.stopped_at = st.stopped_at or _utc_now_iso()
                        changed = True
                self._instances[st.instance_id] = st
                self._processes[st.mas_id] = st
        if changed:
            self._save_persisted_processes()

    def _save_persisted_processes(self) -> None:
        reg_file = self.paths.processes_registry_file
        with self._lock:
            ordered = list(self._instances.values())[-200:]
            payload = {"processes": [st.to_persisted_dict() for st in ordered]}
        try:
            reg_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = reg_file.with_name(f".{reg_file.name}.{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, reg_file)
        except OSError as exc:
            _LOG.debug("Could not persist process registry: %s", exc)

    def _refresh_state_unlocked(self, st: ManagedProcessState) -> bool:
        """Reconcile in-memory/persisted process state with OS liveness; returns True if changed."""
        if st.state != "Running":
            return False
        if st.process is not None:
            rc = st.process.poll()
            if rc is not None:
                st.exit_code = int(rc)
                st.state = "Stopped" if (st._stopping or rc == 0) else "Crashed"
                st.stopped_at = st.stopped_at or _utc_now_iso()
                return True
            return False
        if st.persisted_only:
            alive = _is_pid_alive(st.pid) if st.pid else False
            if alive is False:
                st.state = "Stopped"
                st.stopped_at = st.stopped_at or _utc_now_iso()
                return True
        return False

    def _get_mvenv_manager(self) -> MvenvManager:
        if self._mvenv_manager is None:
            self._mvenv_manager = MvenvManager()
        return self._mvenv_manager

    def _resolve_mas_mode(self, mas_id: str) -> str:
        with self._lock:
            st = self._processes.get(mas_id)
            if st is not None:
                return st.mode
        for app in self.registry.list_all():
            for svc in app.services:
                if svc.mas_id == mas_id:
                    return svc.mode
        return "CellSingleton"

    def ensure_bridge_started(self) -> IpcBridgeServer:
        self.ipc_server.start()
        return self.ipc_server

    def shutdown(self) -> None:
        with self._lock:
            states = [st for st in self._instances.values() if st.process is not None]
        for st in states:
            self.stop_process(st.instance_id)
            st._exit_done.wait(timeout=3.0)
        if self._owns_ipc:
            self.ipc_server.stop()

    @staticmethod
    def _resolve_app_manifest_and_src_root(app: InstalledAppRecord) -> Tuple[AppManifest, Path]:
        """Resolve `AppManifest` and `src_root` supporting both live attached workspaces and extracted versions."""
        install_root = Path(app.install_path).resolve()
        ptr = InstalledAppsRegistry.read_active_version_pointer(install_root)
        version_dir = (
            Path(ptr["versionDir"]).resolve()
            if ptr and ptr.get("versionDir")
            else (install_root / "versions" / app.version)
        )
        is_workspace = (app.attached_mode == "workspace") or bool(
            ptr and ptr.get("attachedMode") == "workspace"
        )

        if is_workspace or not (version_dir / "app.manifest.json").exists():
            active_link = install_root / "active"
            if active_link.exists() and (active_link / "app.manifest.json").exists():
                active_dir = active_link.resolve()
                return AppManifest.from_file(active_dir), active_dir

            raw_source = app.source_path or (ptr.get("sourcePath") if ptr else None)
            if raw_source:
                src_candidate = Path(raw_source).resolve()
                if src_candidate.exists() and (src_candidate / "app.manifest.json").exists():
                    return AppManifest.from_file(src_candidate), src_candidate

        manifest = AppManifest.from_file(version_dir)
        src_root = version_dir / "src" if (version_dir / "src").exists() else version_dir
        return manifest, src_root

    def _resolve_mvenv_digest(
        self,
        mvenv_name: Optional[str],
        mvenv_path: Optional[str] = None,
    ) -> str:
        candidates = [c for c in (mvenv_name, mvenv_path) if c and str(c).strip()]
        if not candidates:
            return "sha256:unknown"
        try:
            mgr = self._get_mvenv_manager()
        except Exception:
            return "sha256:unknown"

        for cand in candidates:
            try:
                prov = mgr.get_mvenv_provenance(str(cand))
                digest = str(prov.get("provenance_digest") or "").strip()
                if digest:
                    return digest
            except Exception:
                continue
        return "sha256:unknown"

    @staticmethod
    def _resolve_commit_sha(src_root: Optional[Path]) -> str:
        if src_root is None:
            return "unknown"
        resolved = Path(src_root).resolve()
        if not (resolved / ".git").exists():
            return "unknown"
        try:
            res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(resolved),
                capture_output=True,
                text=True,
                shell=False,
                timeout=5,
                creationflags=windowless_creationflags(),
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return "unknown"

    def _build_provenance(
        self,
        app_id: str,
        mas_id: str,
        version: str = "0.0.0",
        commit_sha: str = "unknown",
        mvenv_digest: str = "sha256:unknown",
    ) -> Dict[str, Any]:
        safe_app = validate_identifier(app_id, "appId")
        safe_mas = validate_identifier(mas_id, "masId")
        node_id = (self.ipc_server.state.node_id or "sprout-node").strip() or "sprout-node"
        return {
            "appId": safe_app,
            "masId": safe_mas,
            "version": (version or "0.0.0").strip() or "0.0.0",
            "commitSha": (commit_sha or "unknown").strip() or "unknown",
            "mvenvDigest": (mvenv_digest or "sha256:unknown").strip() or "sha256:unknown",
            "nodeId": node_id,
            "runtimeTier": "aurasprout",
        }

    def _publish_ops_event(self, topic: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        raw_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        payload_b64 = base64.b64encode(raw_bytes).decode("ascii")
        node_id = (self.ipc_server.state.node_id or "sprout-node").strip() or "sprout-node"
        return self.ipc_server.state.event_store.publish(
            topic,
            payload_b64,
            source_node_id=node_id,
            event_type=topic,
        )

    @staticmethod
    def _normalize_log_level(level: str) -> str:
        cleaned = (level or "INFO").strip().upper()
        if cleaned not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            return "INFO"
        return cleaned

    def set_runtime_log_level(self, level: str) -> str:
        self.runtime_log_level = self._normalize_log_level(level)
        return self.runtime_log_level

    def _stream_reader(
        self,
        state: ManagedProcessState,
        pipe: IO[bytes],
        ring: Deque[str],
        stream_name: str,
    ) -> None:
        parser = _LogStreamParser(
            stream_name=stream_name,
            ring=ring,
            provenance=state.provenance,
            emit_callback=lambda evt: self._safe_publish_ops_event("ops.logs.error", evt),
        )
        log_file_handle = None
        try:
            from aurasprout.logging_setup import resolve_app_log_file

            app_log_path = resolve_app_log_file(self.paths, state.app_id, state.mas_id)
            app_log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file_handle = app_log_path.open("a", encoding="utf-8", errors="replace")
        except Exception as exc:
            _LOG.debug(
                "Could not open runtime log file for %s/%s: %s", state.app_id, state.mas_id, exc
            )
        try:
            for raw_line in iter(pipe.readline, b""):
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                ring.append(text)
                if log_file_handle is not None:
                    try:
                        log_file_handle.write(
                            f"[{datetime.now(timezone.utc).isoformat()}] "
                            f"[pid={state.pid}] [{stream_name}] {text}\n"
                        )
                        log_file_handle.flush()
                    except Exception:
                        pass
                parser.feed(text)
            parser.flush()
        except Exception as exc:
            _LOG.debug("Stream reader (%s) error for %s: %s", stream_name, state.mas_id, exc)
        finally:
            if log_file_handle is not None:
                try:
                    log_file_handle.close()
                except Exception:
                    pass
            try:
                pipe.close()
            except Exception:
                pass

    def _safe_publish_ops_event(self, topic: str, payload: Dict[str, Any]) -> None:
        try:
            self._publish_ops_event(topic, payload)
        except Exception as exc:
            _LOG.debug("Failed to publish %s telemetry event: %s", topic, exc)

    def _exit_watcher(
        self,
        state: ManagedProcessState,
        stdout_thread: Optional[threading.Thread],
        stderr_thread: Optional[threading.Thread],
    ) -> None:
        proc = state.process
        if proc is None:
            state._exit_done.set()
            return
        try:
            rc = proc.wait()
            if stdout_thread is not None:
                stdout_thread.join(timeout=2.0)
            if stderr_thread is not None:
                stderr_thread.join(timeout=2.0)

            state.exit_code = int(rc)
            state.stopped_at = _utc_now_iso()
            if state._stopping or rc == 0:
                state.state = "Stopped"
                self._save_persisted_processes()
                return

            state.state = "Crashed"
            self._save_persisted_processes()
            uptime = round(max(0.0, time.monotonic() - state.started_monotonic), 6)
            sig_name: Optional[str] = None
            if rc < 0:
                sig_num = -rc
                try:
                    sig_name = signal.Signals(sig_num).name
                except ValueError:
                    sig_name = f"SIG{sig_num}"

            stderr_tail = list(state.stderr_ring)
            fp = _compute_fingerprint(
                state.app_id,
                state.mas_id,
                "ops.lifecycle.crash",
                f"exit={rc}",
                f"sig={sig_name or 'none'}",
            )
            crash_payload: Dict[str, Any] = {
                "topic": "ops.lifecycle.crash",
                "timestamp": _utc_now_iso(),
                "provenance": dict(state.provenance),
                "exitCode": int(rc),
                "signal": sig_name,
                "restartCount": int(state.restart_count),
                "uptimeSeconds": uptime,
                "stderrTail": stderr_tail,
                "fingerprint": fp,
            }
            self._safe_publish_ops_event("ops.lifecycle.crash", crash_payload)
        except Exception as exc:
            _LOG.debug("Exit watcher error for %s: %s", state.mas_id, exc)
        finally:
            state._exit_done.set()

    @staticmethod
    def _resolve_csharp_assembly(cwd: Path, app_root: Path, assembly_path: str) -> Path:
        cand = validate_within_root(cwd, assembly_path)
        if cand.exists():
            return cand
        rel_name = Path(assembly_path).name
        for search_sub in ("artifacts", "publish"):
            sub_dir = app_root / search_sub
            if sub_dir.is_dir():
                nested = validate_within_root(sub_dir, assembly_path)
                if nested.exists():
                    return nested
                for match in sorted(sub_dir.rglob(rel_name)):
                    if match.is_file():
                        return validate_within_root(app_root, str(match.relative_to(app_root)))
        if (app_root / "src").is_dir():
            for match in sorted((app_root / "src").rglob(rel_name)):
                if match.is_file() and "bin" in match.parts:
                    return validate_within_root(app_root, str(match.relative_to(app_root)))
        return cand

    @staticmethod
    def _resolve_mas_environment(svc: MasDefinition) -> Dict[str, str]:
        if svc.runtime == "Python" and svc.python_config is not None:
            return dict(svc.python_config.environment)
        if svc.runtime == "CSharp" and svc.csharp_config is not None:
            return dict(svc.csharp_config.environment)
        if svc.runtime == "PowerShell" and svc.powershell_config is not None:
            return dict(svc.powershell_config.environment)
        if svc.runtime in ("Container", "WrappedTask") and svc.container_config is not None:
            return dict(svc.container_config.environment)
        return {}

    def _build_mas_command(
        self,
        svc: MasDefinition,
        app_root: Path,
        python_exe: Path,
        port: Optional[int] = None,
    ) -> Tuple[List[str], Path]:
        cwd = app_root
        if svc.working_directory:
            cwd = validate_within_root(app_root, svc.working_directory)

        if svc.runtime == "Python" and svc.python_config is not None:
            py_cfg = svc.python_config
            if py_cfg.working_directory and not svc.working_directory:
                cwd = validate_within_root(app_root, py_cfg.working_directory)
            target_py = str(python_exe)
            if py_cfg.python_executable and py_cfg.python_executable not in ("python", "python3"):
                cand = Path(py_cfg.python_executable)
                if cand.exists():
                    target_py = str(cand.resolve())
            raw_args = py_cfg.arguments or ""
            if port is not None and "{port}" in raw_args:
                raw_args = raw_args.replace("{port}", str(int(port)))
            args = split_command_tokens(raw_args) if raw_args else []
            if py_cfg.service_class:
                allowed = ",".join(svc.all_allowed_secrets)
                return [
                    target_py,
                    "-m",
                    "aurasprout.supervisor.python_proxy_worker",
                    "--service-class",
                    py_cfg.service_class,
                    "--mas-id",
                    svc.mas_id,
                    "--allowed-secrets",
                    allowed,
                    *args,
                ], cwd
            if py_cfg.script_path:
                script = validate_within_root(cwd, py_cfg.script_path)
                return [target_py, str(script), *args], cwd
            return [target_py, *args], cwd

        if svc.runtime == "CSharp":
            cs_cfg = svc.csharp_config
            if cs_cfg is None:
                raise ValueError(f"MAS {svc.mas_id!r} uses CSharp runtime but has no csharpConfig")
            assembly = self._resolve_csharp_assembly(cwd, app_root, cs_cfg.assembly_path)
            if assembly.suffix.lower() == ".dll":
                dotnet_exe = shutil.which("dotnet")
                if not dotnet_exe:
                    raise RuntimeError(
                        f"dotnet executable not found on PATH for CSharp MAS {svc.mas_id!r}"
                    )
                return [dotnet_exe, str(assembly)], cwd
            return [str(assembly)], cwd

        if svc.runtime == "PowerShell":
            ps_cfg = svc.powershell_config
            if ps_cfg is None:
                raise ValueError(
                    f"MAS {svc.mas_id!r} uses PowerShell runtime but has no powerShellConfig"
                )
            if ps_cfg.working_directory and not svc.working_directory:
                cwd = validate_within_root(app_root, ps_cfg.working_directory)
            script = validate_within_root(cwd, ps_cfg.script_path)
            ps_exe = (
                shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
            )
            if not ps_exe:
                raise RuntimeError(
                    f"PowerShell executable not found on PATH for PowerShell MAS {svc.mas_id!r}"
                )
            raw_args = ps_cfg.arguments or ""
            if port is not None and "{port}" in raw_args:
                raw_args = raw_args.replace("{port}", str(int(port)))
            args = split_command_tokens(raw_args) if raw_args else []
            return [ps_exe, "-NoProfile", "-File", str(script), *args], cwd

        if svc.runtime in ("Container", "WrappedTask"):
            cont_cfg = svc.container_config
            if cont_cfg is None:
                raise ValueError(
                    f"MAS {svc.mas_id!r} uses {svc.runtime} runtime but has no containerConfig"
                )
            is_wrapped = svc.runtime == "WrappedTask"
            if is_wrapped and cont_cfg.extra_args:
                raise ValueError(
                    f"MAS {svc.mas_id!r}: extraArgs are strictly prohibited for WrappedTask sandboxed execution"
                )
            engine = (
                shutil.which("docker") or shutil.which("podman") or shutil.which("nerdctl")
            )
            if not engine:
                raise RuntimeError(
                    f"No container runtime (docker, podman, nerdctl) found on PATH for MAS {svc.mas_id!r}"
                )
            cmd: List[str] = [engine, "run", "--rm", "--init"]
            if cont_cfg.memory_limit_mb is not None:
                mem_mb = int(cont_cfg.memory_limit_mb)
                cmd.extend([f"--memory={mem_mb}m", f"--memory-swap={mem_mb}m"])
            if cont_cfg.cpu_shares is not None:
                cmd.append(f"--cpu-shares={int(cont_cfg.cpu_shares)}")
            cmd.extend(["--pids-limit=512", "--cap-drop=ALL", "--security-opt=no-new-privileges"])
            if is_wrapped:
                cmd.extend(["--read-only", "--network=none", "--label", "auragrid.ci=1"])
            if cont_cfg.container_name:
                cmd.extend(["--name", cont_cfg.container_name])
            if not is_wrapped:
                for host_port, cont_port in cont_cfg.ports.items():
                    cmd.extend(["-p", f"{host_port}:{cont_port}"])
            for host_vol, cont_vol in cont_cfg.volumes.items():
                cmd.extend(["-v", f"{host_vol}:{cont_vol}"])
            for env_k, env_v in cont_cfg.environment.items():
                cmd.extend(["-e", f"{env_k}={env_v}"])
            if cont_cfg.extra_args and not is_wrapped:
                cmd.extend(split_command_tokens(cont_cfg.extra_args))
            cmd.append(cont_cfg.image)
            if cont_cfg.command:
                if isinstance(cont_cfg.command, list):
                    cmd.extend(str(c) for c in cont_cfg.command)
                else:
                    cmd.extend(split_command_tokens(str(cont_cfg.command)))
            if cont_cfg.args:
                cmd.extend(str(a) for a in cont_cfg.args)
            return cmd, cwd

        raise ValueError(f"Unsupported runtime config for supervised service {svc.mas_id!r}")

    def start_installed_service(
        self,
        app_id: str,
        mas_id: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        allow_local_override: bool = False,
        port: Optional[int] = None,
        compose_contracts: Optional[bool] = None,
        run_def_name: Optional[str] = None,
    ) -> ManagedProcessState:
        app = self.registry.get(validate_identifier(app_id, "appId"))
        if app is None:
            raise KeyError(f"Application {app_id!r} not found")

        manifest, src_root = self._resolve_app_manifest_and_src_root(app)
        target_svc: Optional[MasDefinition] = None
        for svc in manifest.services:
            if mas_id is None or svc.mas_id == mas_id:
                target_svc = svc
                break
        if target_svc is None:
            raise KeyError(f"Service {mas_id or '<default>'} not found in app {app_id!r}")

        svc_state = next((s for s in app.services if s.mas_id == target_svc.mas_id), None)
        vol_enabled = bool(svc_state.volunteer_enabled) if svc_state else False
        effective_mode = target_svc.mode
        if allow_local_override and not vol_enabled and effective_mode != "LocalOnly":
            effective_mode = "LocalOnly"

        assigned_port = int(port) if port is not None else app.port
        python_exe = (
            Path(app.python_path).resolve() if app.python_path else Path(sys.executable).resolve()
        )
        cmd, cwd = self._build_mas_command(target_svc, src_root, python_exe, port=assigned_port)
        svc_env = self._resolve_mas_environment(target_svc)
        if extra_env:
            svc_env.update(extra_env)
        if (
            target_svc.runtime == "Python"
            and target_svc.python_config is not None
            and target_svc.python_config.service_class
        ):
            # Ensure aurasprout's own package root is importable inside isolated app mvenvs
            # and the app's src_root is importable for the declared serviceClass module.
            aurasprout_src = str(Path(__file__).resolve().parents[2])
            existing_pp = svc_env.get("PYTHONPATH") or os.environ.get("PYTHONPATH", "")
            pp_parts = [p for p in [str(src_root), aurasprout_src, existing_pp] if p]
            svc_env["PYTHONPATH"] = os.pathsep.join(pp_parts)
        svc_env.setdefault("AURASPROUT_APP_ID", app.app_id)
        svc_env.setdefault("AURASPROUT_INSTALL_DIR", str(Path(app.install_path).resolve()))
        if assigned_port is not None:
            svc_env.setdefault("AURASPROUT_PORT", str(assigned_port))
        if app.mvenv_path:
            mv_root = Path(app.mvenv_path).resolve()
            mv_bin = mv_root / ("Scripts" if platform.system().lower() == "windows" else "bin")
            svc_env.setdefault("VIRTUAL_ENV", str(mv_root))
            svc_env.setdefault("PATH", f"{mv_bin}{os.pathsep}{os.environ.get('PATH', '')}")

        do_compose, effective_run_def = should_compose_contracts(
            compose_contracts=compose_contracts,
            run_def_name=run_def_name,
            env=svc_env,
        )
        if do_compose:
            svc_env, _ = compose_launch_env(
                app.app_id,
                svc_env,
                paths=self.paths,
                run_def_name=effective_run_def,
            )

        provenance = self._build_provenance(
            app_id=app.app_id,
            mas_id=target_svc.mas_id,
            version=manifest.version or app.version,
            commit_sha=self._resolve_commit_sha(src_root),
            mvenv_digest=self._resolve_mvenv_digest(app.mvenv_name, app.mvenv_path),
        )

        return self.start_process(
            mas_id=target_svc.mas_id,
            app_id=app.app_id,
            mode=effective_mode,
            command=cmd,
            cwd=cwd,
            volunteer_enabled=(False if effective_mode == "LocalOnly" else vol_enabled),
            extra_env=svc_env,
            provenance=provenance,
            observability=manifest.observability,
            kind="service",
            port=assigned_port,
            allow_local_override=bool(allow_local_override and not vol_enabled),
            sandbox_no_ipc=(target_svc.runtime == "WrappedTask"),
            allowed_secrets=list(target_svc.all_allowed_secrets),
        )

    def start_process(
        self,
        mas_id: str,
        app_id: str,
        mode: str,
        command: List[str],
        cwd: Optional[Path] = None,
        volunteer_enabled: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
        provenance: Optional[Dict[str, Any]] = None,
        observability: Optional[ObservabilityConfig] = None,
        kind: str = "service",
        entry_point: Optional[str] = None,
        port: Optional[int] = None,
        extra_args: Optional[List[str]] = None,
        allow_local_override: bool = False,
        instance_id: Optional[str] = None,
        sandbox_no_ipc: bool = False,
        allowed_secrets: Optional[List[str]] = None,
    ) -> ManagedProcessState:
        safe_mas = validate_identifier(mas_id, "masId")
        safe_app = validate_identifier(app_id, "appId")
        effective_mode = mode
        if allow_local_override and not volunteer_enabled and mode in ("CellSingleton", "Distributed"):
            effective_mode = "LocalOnly"
        if effective_mode in ("CellSingleton", "Distributed") and not volunteer_enabled:
            raise PermissionError(
                f"Cannot start cell service {safe_mas!r} ({effective_mode}): volunteerEnabled is False (opt-in required)"
            )

        t_start = time.monotonic()
        self.ensure_bridge_started()

        fencing_token: Optional[int] = None
        if effective_mode != "LocalOnly" and volunteer_enabled:
            res = self.ipc_server.state.lease_manager.try_acquire_lease(
                mas_id=safe_mas,
                mode=effective_mode,
                volunteer_enabled=True,
                activity_summary=f"Starting {safe_mas} ({effective_mode})",
            )
            if effective_mode == "CellSingleton" and not res["acquired"]:
                raise RuntimeError(
                    f"CellSingleton lease for {safe_mas!r} is held by another node: {res.get('reason')}"
                )
            if res.get("lease"):
                fencing_token = int(res["lease"]["fencingToken"])
            self.ipc_server.state.presence_manager.heartbeat(
                self.ipc_server.state.node_id, registered_services=[safe_mas]
            )

        resolved_cwd = Path(cwd).resolve() if cwd else None
        if provenance is None:
            reg_app = self.registry.get(safe_app)
            provenance = self._build_provenance(
                app_id=safe_app,
                mas_id=safe_mas,
                version=reg_app.version if reg_app else "0.0.0",
                commit_sha=self._resolve_commit_sha(resolved_cwd),
                mvenv_digest=(
                    self._resolve_mvenv_digest(reg_app.mvenv_name, reg_app.mvenv_path)
                    if reg_app
                    else "sha256:unknown"
                ),
            )

        ring_lines = (
            max(10, min(10000, int(observability.log_ring_lines)))
            if observability is not None
            else 200
        )

        with self._lock:
            prev = self._processes.get(safe_mas)
            prior_restarts = (
                (prev.restart_count + (1 if prev.state == "Crashed" else 0))
                if prev is not None
                else 0
            )

        env = os.environ.copy()
        env.setdefault("PYTHONUNBUFFERED", "1")
        env["AURAGRID_MAS_ID"] = safe_mas
        env["AURAGRID_NODE_ID"] = self.ipc_server.state.node_id
        env["AURAGRID_MAS_MODE"] = effective_mode
        mas_ipc_token: Optional[str] = None
        if sandbox_no_ipc:
            for ipc_var in (
                "AURAGRID_LOCAL_URL",
                "AURAGRID_IPC_PORT",
                "AURAGRID_IPC_TOKEN",
                "AURAGRID_FENCING_TOKEN",
            ):
                env.pop(ipc_var, None)
        else:
            env["AURAGRID_LOCAL_URL"] = self.ipc_server.base_url
            env["AURAGRID_IPC_PORT"] = str(self.ipc_server.port)
            if allowed_secrets is not None:
                mas_ipc_token = self.ipc_server.state.register_mas_token(
                    safe_mas, allowed_secrets
                )
                env["AURAGRID_IPC_TOKEN"] = mas_ipc_token
            else:
                env["AURAGRID_IPC_TOKEN"] = self.ipc_server.ipc_token
            if fencing_token is not None:
                env["AURAGRID_FENCING_TOKEN"] = str(fencing_token)
            else:
                env.pop("AURAGRID_FENCING_TOKEN", None)
        if extra_env:
            env.update({str(k): str(v) for k, v in extra_env.items()})
        env.setdefault("AURASPROUT_LOG_LEVEL", self.runtime_log_level)
        env.setdefault("LOG_LEVEL", self.runtime_log_level)

        kwargs: Dict[str, Any] = {
            "cwd": str(resolved_cwd) if resolved_cwd else None,
            "env": env,
            "shell": False,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if platform.system().lower() == "windows":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        else:
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(command, **kwargs)
        spawned_monotonic = time.monotonic()
        proc_instance_id = instance_id or f"{safe_mas}-{uuid.uuid4().hex[:8]}"
        state = ManagedProcessState(
            mas_id=safe_mas,
            app_id=safe_app,
            mode=effective_mode,
            process=proc,
            fencing_token=fencing_token,
            pid=proc.pid,
            state="Running",
            restart_count=prior_restarts,
            command=list(command),
            stdout_ring=collections.deque(maxlen=ring_lines),
            stderr_ring=collections.deque(maxlen=ring_lines),
            log_ring_lines=ring_lines,
            provenance=dict(provenance),
            observability=observability,
            started_monotonic=spawned_monotonic,
            instance_id=proc_instance_id,
            kind=kind,
            entry_point=entry_point,
            port=port,
            started_at=_utc_now_iso(),
            cwd=str(resolved_cwd) if resolved_cwd else None,
            extra_args=list(extra_args or []),
            allow_local_override=bool(allow_local_override),
            _mas_ipc_token=mas_ipc_token,
        )
        with self._lock:
            self._processes[safe_mas] = state
            self._instances[state.instance_id] = state
        self._save_persisted_processes()

        stdout_thread: Optional[threading.Thread] = None
        stderr_thread: Optional[threading.Thread] = None
        if proc.stdout is not None:
            stdout_thread = threading.Thread(
                target=self._stream_reader,
                args=(state, proc.stdout, state.stdout_ring, "stdout"),
                name=f"sprout-stdout-{safe_mas}",
                daemon=True,
            )
            stdout_thread.start()
        if proc.stderr is not None:
            stderr_thread = threading.Thread(
                target=self._stream_reader,
                args=(state, proc.stderr, state.stderr_ring, "stderr"),
                name=f"sprout-stderr-{safe_mas}",
                daemon=True,
            )
            stderr_thread.start()

        watcher = threading.Thread(
            target=self._exit_watcher,
            args=(state, stdout_thread, stderr_thread),
            name=f"sprout-exit-{safe_mas}",
            daemon=True,
        )
        watcher.start()

        if (
            observability is not None
            and observability.slo is not None
            and observability.slo.max_startup_ms is not None
        ):
            startup_ms = (spawned_monotonic - t_start) * 1000.0
            self.record_perf_metric(
                mas_id=safe_mas,
                metric="latency_ms",
                observed_value=startup_ms,
                slo_threshold=observability.slo.max_startup_ms,
                operation="startup",
            )

        return state

    def record_perf_metric(
        self,
        mas_id: str,
        metric: str,
        observed_value: float,
        slo_threshold: float,
        operation: str,
    ) -> Optional[Dict[str, Any]]:
        """Record a runtime performance observation and emit `ops.perf.anomaly` if breaching `slo_threshold`."""
        safe_mas = validate_identifier(mas_id, "masId")
        norm_metric = _METRIC_ALIASES.get(metric, metric)
        if norm_metric not in _VALID_PERF_METRICS:
            raise ValueError(
                f"Unsupported perf metric {metric!r}; expected one of {_VALID_PERF_METRICS}"
            )

        obs = float(observed_value)
        thresh = float(slo_threshold)
        if obs <= thresh:
            return None

        prov: Optional[Dict[str, Any]] = None
        with self._lock:
            st = self._processes.get(safe_mas)
            if st is not None and st.provenance:
                prov = dict(st.provenance)

        if prov is None:
            matched_app: Optional[InstalledAppRecord] = None
            for cand_app in self.registry.list_all():
                if any(s.mas_id == safe_mas for s in cand_app.services):
                    matched_app = cand_app
                    break
            if matched_app is not None:
                prov = self._build_provenance(
                    app_id=matched_app.app_id,
                    mas_id=safe_mas,
                    version=matched_app.version,
                    commit_sha=self._resolve_commit_sha(
                        Path(matched_app.source_path) if matched_app.source_path else None
                    ),
                    mvenv_digest=self._resolve_mvenv_digest(
                        matched_app.mvenv_name, matched_app.mvenv_path
                    ),
                )
            else:
                prov = self._build_provenance(app_id="unknown", mas_id=safe_mas)

        op_clean = (
            str(operation).strip() if operation is not None and str(operation).strip() else None
        )
        fp = _compute_fingerprint(
            prov["appId"],
            safe_mas,
            "ops.perf.anomaly",
            norm_metric,
            op_clean or "default",
        )
        anomaly_payload: Dict[str, Any] = {
            "topic": "ops.perf.anomaly",
            "timestamp": _utc_now_iso(),
            "provenance": prov,
            "metric": norm_metric,
            "observedValue": max(0.0, obs),
            "sloThreshold": max(0.0, thresh),
            "operation": op_clean,
            "fingerprint": fp,
        }
        self._publish_ops_event("ops.perf.anomaly", anomaly_payload)
        return anomaly_payload

    def _stop_state(
        self,
        st: ManagedProcessState,
        *,
        timeout: float = 5.0,
        force: bool = False,
    ) -> bool:
        st._stopping = True
        _terminate_pid_or_proc(st.process, st.pid, force=force, timeout=timeout)
        st._exit_done.wait(timeout=2.0)
        if st._mas_ipc_token:
            self.ipc_server.state.revoke_mas_token(st._mas_ipc_token)
            st._mas_ipc_token = None

        if st.mode != "LocalOnly" and st.fencing_token is not None:
            self.ipc_server.state.lease_manager.release_lease(
                st.mas_id,
                st.fencing_token,
                node_id=self.ipc_server.state.node_id,
            )
            self.ipc_server.state.registry_manager.unregister_node_service(
                st.mas_id, self.ipc_server.state.node_id
            )

        if st.process is not None and st.process.poll() is not None:
            st.exit_code = int(st.process.returncode)
        st.state = "Stopped"
        st.stopped_at = st.stopped_at or _utc_now_iso()
        self._save_persisted_processes()
        return True

    def stop_service(self, mas_id: str, timeout: float = 5.0, force: bool = False) -> bool:
        safe_mas = validate_identifier(mas_id, "masId")
        with self._lock:
            st = self._processes.get(safe_mas)
        if st is None:
            return False
        return self._stop_state(st, timeout=timeout, force=force)

    def stop_process(
        self,
        process_id: str,
        *,
        force: bool = False,
        timeout: float = 3.0,
    ) -> Dict[str, Any]:
        with self._lock:
            st = self._instances.get(process_id) or self._processes.get(process_id)
        if st is None:
            raise KeyError(f"Process {process_id!r} not found")
        stopped = self._stop_state(st, timeout=timeout, force=force)
        return {
            "processId": st.instance_id,
            "masId": st.mas_id,
            "appId": st.app_id,
            "pid": st.pid,
            "stopped": stopped,
            "state": st.state,
            "exitCode": st.exit_code,
        }

    def restart_process(self, process_id: str) -> ManagedProcessState:
        with self._lock:
            st = self._instances.get(process_id) or self._processes.get(process_id)
        if st is None:
            raise KeyError(f"Process {process_id!r} not found")
        app_id = st.app_id
        kind = st.kind
        mas_id = st.mas_id
        entry_point = st.entry_point
        port = st.port
        extra_args = list(st.extra_args)
        allow_local = bool(st.allow_local_override)

        if st.state == "Running":
            self._stop_state(st, timeout=3.0, force=False)

        if kind == "entrypoint":
            return self.start_app_entrypoint(
                app_id=app_id,
                entrypoint_name=entry_point,
                port=port,
                extra_args=extra_args or None,
            )
        return self.start_installed_service(
            app_id=app_id,
            mas_id=mas_id,
            allow_local_override=allow_local,
            port=port,
        )

    def start_app_entrypoint(
        self,
        app_id: str,
        entrypoint_name: Optional[str] = None,
        port: Optional[int] = None,
        extra_args: Optional[List[str]] = None,
        compose_contracts: Optional[bool] = None,
        run_def_name: Optional[str] = None,
    ) -> Optional[ManagedProcessState]:
        app = self.registry.get(validate_identifier(app_id, "appId"))
        if app is None:
            raise KeyError(f"Application {app_id!r} not found")

        install_root = Path(app.install_path).resolve()
        manifest, src_root = self._resolve_app_manifest_and_src_root(app)
        assigned_port = int(port) if port is not None else int(app.port or 8000)

        python_exe = (
            Path(app.python_path).resolve() if app.python_path else Path(sys.executable).resolve()
        )
        app_data_dir = install_root / "app_data"
        launch_cwd = app_data_dir if app_data_dir.exists() else src_root

        chosen_name = entrypoint_name
        chosen_ctx = "Python"
        chosen_cmd = ""
        if manifest.gui_entry_points:
            if entrypoint_name:
                matches = [ep for ep in manifest.gui_entry_points if ep.name == entrypoint_name]
                if not matches:
                    raise KeyError(
                        f"GUI entry point {entrypoint_name!r} not found for {app.app_id!r}"
                    )
                chosen = matches[0]
            else:
                chosen = manifest.gui_entry_points[0]
            chosen_name = chosen.name
            chosen_ctx = chosen.context
            chosen_cmd = chosen.entry_command
        elif manifest.distribution.entrypoint_command:
            if entrypoint_name and entrypoint_name != "default":
                raise KeyError(
                    f"GUI entry point {entrypoint_name!r} not found for {app.app_id!r}"
                )
            chosen_name = "default"
            chosen_cmd = manifest.distribution.entrypoint_command
        else:
            for svc in manifest.services:
                if svc.mode == "LocalOnly":
                    return self.start_installed_service(
                        app.app_id, mas_id=svc.mas_id, port=assigned_port
                    )
            return None

        env_updates: Dict[str, str] = {
            "AURASPROUT_APP_ID": app.app_id,
            "AURASPROUT_INSTALL_DIR": str(install_root),
            "AURASPROUT_PORT": str(assigned_port),
        }
        if chosen_ctx == "Python":
            cmd, py_env = resolve_entry_point_invocation(
                python_exe=python_exe,
                entry_command=chosen_cmd,
                port=assigned_port,
                mvenv_root=Path(app.mvenv_path) if app.mvenv_path else None,
                extra_args=extra_args,
            )
            if len(cmd) >= 2 and cmd[1].lower().endswith(".py") and not Path(cmd[1]).is_absolute():
                if not (launch_cwd / cmd[1]).exists() and (src_root / cmd[1]).exists():
                    cmd[1] = str(validate_within_root(src_root, cmd[1]))
            env_updates.update(py_env)
        elif chosen_ctx == "PowerShell":
            rendered = chosen_cmd.replace("{port}", str(assigned_port))
            ps_exe = (
                shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
            )
            if not ps_exe:
                raise RuntimeError("PowerShell executable not found on PATH")
            cmd = [ps_exe, "-NoProfile", "-Command", rendered]
            if extra_args:
                cmd.extend(str(a) for a in extra_args)
        else:
            rendered = chosen_cmd.replace("{port}", str(assigned_port))
            cmd = split_command_tokens(rendered)
            if extra_args:
                cmd.extend(str(a) for a in extra_args)

        do_compose, effective_run_def = should_compose_contracts(
            compose_contracts=compose_contracts,
            run_def_name=run_def_name,
            env=env_updates,
        )
        if do_compose:
            env_updates, _ = compose_launch_env(
                app.app_id,
                env_updates,
                paths=self.paths,
                run_def_name=effective_run_def,
            )

        mas_gui_id = validate_identifier(f"{app.app_id}-gui-{chosen_name}", "masId")
        provenance = self._build_provenance(
            app_id=app.app_id,
            mas_id=mas_gui_id,
            version=manifest.version or app.version,
            commit_sha=self._resolve_commit_sha(src_root),
            mvenv_digest=self._resolve_mvenv_digest(app.mvenv_name, app.mvenv_path),
        )
        return self.start_process(
            mas_id=mas_gui_id,
            app_id=app.app_id,
            mode="LocalOnly",
            command=cmd,
            cwd=launch_cwd,
            extra_env=env_updates,
            volunteer_enabled=False,
            provenance=provenance,
            observability=manifest.observability,
            kind="entrypoint",
            entry_point=chosen_name,
            port=assigned_port,
            extra_args=list(extra_args or []),
        )

    def launch_app_entrypoint(
        self,
        app_id: str,
        entrypoint_name: Optional[str] = None,
        port: Optional[int] = None,
        extra_args: Optional[List[str]] = None,
    ) -> Optional[int]:
        st = self.start_app_entrypoint(
            app_id=app_id,
            entrypoint_name=entrypoint_name,
            port=port,
            extra_args=extra_args,
        )
        return st.pid if st is not None else None

    def _serialize_process(self, st: ManagedProcessState) -> Dict[str, Any]:
        uptime: Optional[float] = None
        if st.state == "Running":
            if not st.persisted_only:
                uptime = round(max(0.0, time.monotonic() - st.started_monotonic), 2)
            else:
                try:
                    dt = datetime.fromisoformat(st.started_at.replace("Z", "+00:00"))
                    uptime = round(max(0.0, (datetime.now(timezone.utc) - dt).total_seconds()), 2)
                except ValueError:
                    uptime = None
        rss_mb = _get_process_rss_mb(st.pid) if st.state == "Running" else None
        return {
            "processId": st.instance_id,
            "kind": st.kind,
            "appId": st.app_id,
            "masId": st.mas_id,
            "entryPoint": st.entry_point,
            "mode": st.mode,
            "pid": st.pid,
            "port": st.port,
            "fencingToken": st.fencing_token,
            "state": st.state,
            "exitCode": st.exit_code,
            "restartCount": st.restart_count,
            "startedAt": st.started_at,
            "stoppedAt": st.stopped_at,
            "uptimeSeconds": uptime,
            "rssMb": rss_mb,
            "command": " ".join(str(x) for x in st.command),
            "hasLivePipes": (st.process is not None and not st.persisted_only),
            "logLineCount": len(st.stdout_ring) + len(st.stderr_ring),
            "allowLocalOverride": st.allow_local_override,
        }

    def list_processes(
        self,
        app_id: Optional[str] = None,
        state: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        changed = False
        with self._lock:
            for st in self._instances.values():
                if self._refresh_state_unlocked(st):
                    changed = True
            items: List[Dict[str, Any]] = []
            for st in reversed(list(self._instances.values())):
                if app_id and st.app_id != app_id:
                    continue
                if state and st.state != state:
                    continue
                items.append(self._serialize_process(st))
        if changed:
            self._save_persisted_processes()
        return items

    def get_process(self, process_id: str) -> Optional[Dict[str, Any]]:
        changed = False
        with self._lock:
            st = self._instances.get(process_id) or self._processes.get(process_id)
            if st is None:
                return None
            changed = self._refresh_state_unlocked(st)
            data = self._serialize_process(st)
        if changed:
            self._save_persisted_processes()
        return data

    def get_process_state(self, process_id: str) -> Optional[ManagedProcessState]:
        with self._lock:
            return self._instances.get(process_id) or self._processes.get(process_id)

    def get_process_logs(self, process_id: str, tail: int = 200) -> Dict[str, Any]:
        limit = max(1, min(2000, int(tail)))
        changed = False
        with self._lock:
            st = self._instances.get(process_id) or self._processes.get(process_id)
            if st is None:
                raise KeyError(f"Process {process_id!r} not found")
            changed = self._refresh_state_unlocked(st)
            meta = self._serialize_process(st)
            stdout_lines = list(st.stdout_ring)[-limit:]
            stderr_lines = list(st.stderr_ring)[-limit:]
        if changed:
            self._save_persisted_processes()
        return {
            **meta,
            "stdout": stdout_lines,
            "stderr": stderr_lines,
        }

    def clear_exited_processes(self, app_id: Optional[str] = None) -> int:
        removed = 0
        with self._lock:
            for st in list(self._instances.values()):
                self._refresh_state_unlocked(st)
            keep: Dict[str, ManagedProcessState] = {}
            for pid_key, st in self._instances.items():
                should_drop = st.state != "Running" and (not app_id or st.app_id == app_id)
                if should_drop:
                    removed += 1
                    if self._processes.get(st.mas_id) is st:
                        self._processes.pop(st.mas_id, None)
                else:
                    keep[pid_key] = st
            self._instances = keep
        if removed:
            self._save_persisted_processes()
        return removed

    def get_service_live_state(self, app_id: str, mas_id: str) -> Optional[Dict[str, Any]]:
        changed = False
        with self._lock:
            st = None
            for cand in reversed(list(self._instances.values())):
                if cand.app_id == app_id and cand.mas_id == mas_id and cand.kind == "service":
                    st = cand
                    break
            if st is None:
                cand = self._processes.get(mas_id)
                if cand is not None and cand.app_id == app_id:
                    st = cand
            if st is None:
                return None
            changed = self._refresh_state_unlocked(st)
            data = self._serialize_process(st)
        if changed:
            self._save_persisted_processes()
        return data

    def list_statuses(self) -> List[Dict[str, Any]]:
        changed = False
        with self._lock:
            items: List[Dict[str, Any]] = []
            for st in self._processes.values():
                if self._refresh_state_unlocked(st):
                    changed = True
                items.append(
                    {
                        "masId": st.mas_id,
                        "appId": st.app_id,
                        "mode": st.mode,
                        "pid": st.pid,
                        "fencingToken": st.fencing_token,
                        "state": st.state,
                        "processId": st.instance_id,
                    }
                )
        if changed:
            self._save_persisted_processes()
        return items
