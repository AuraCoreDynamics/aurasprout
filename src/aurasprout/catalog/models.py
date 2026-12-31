"""Canonical Application Manifest & Unified Catalog Models for AuraSprout.

Implements `auragrid-api/schemas/app.manifest.schema.json` and
`auragrid-api/schemas/catalog.schema.json`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from aurasprout.contracts.paths import validate_identifier

RELEASE_CHANNELS = ("stable", "preview", "canary", "nightly")
MAS_MODES = ("LocalOnly", "CellSingleton", "Distributed")
EXECUTION_RUNTIMES = ("Python", "Container", "CSharp", "PowerShell", "Wasm", "WrappedTask")
TRIAGE_POLICIES = ("SUPERVISED", "BOUNDED_AUTONOMOUS")


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _drop_none(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _drop_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_drop_none(v) for v in obj]
    return obj


@dataclass
class ExecutableDefinition:
    context: str = "Python"
    entry_command: str = ""
    arguments: Optional[str] = None
    working_directory: Optional[str] = None
    timeout_seconds: Optional[int] = None
    managed_venv: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExecutableDefinition":
        ctx = str(data.get("context", "Python"))
        if ctx not in EXECUTION_RUNTIMES:
            raise ValueError(f"Unsupported execution runtime: {ctx!r}")
        cmd = str(
            data.get("entryCommand") or data.get("entry_command") or data.get("path") or ""
        ).strip()
        if not cmd:
            raise ValueError("ExecutableDefinition requires non-empty entryCommand")
        return cls(
            context=ctx,
            entry_command=cmd,
            arguments=data.get("arguments"),
            working_directory=data.get("workingDirectory") or data.get("working_directory"),
            timeout_seconds=data.get("timeoutSeconds") or data.get("timeout_seconds"),
            managed_venv=data.get("managedVenv") or data.get("managed_venv"),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "context": self.context,
            "entryCommand": self.entry_command,
        }
        if self.arguments is not None:
            payload["arguments"] = self.arguments
        if self.working_directory is not None:
            payload["workingDirectory"] = self.working_directory
        if self.timeout_seconds is not None:
            payload["timeoutSeconds"] = int(self.timeout_seconds)
        if self.managed_venv is not None:
            payload["managedVenv"] = self.managed_venv
        return payload


@dataclass
class GuiEntryPoint:
    name: str
    context: str = "Python"
    entry_command: str = ""
    description: Optional[str] = None
    icon_path: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GuiEntryPoint":
        ctx = str(data.get("context", "Python"))
        if ctx not in EXECUTION_RUNTIMES:
            raise ValueError(f"Unsupported GUI execution runtime: {ctx!r}")
        return cls(
            name=str(data.get("name", "default")),
            context=ctx,
            entry_command=str(data.get("entryCommand") or data.get("entry_command") or ""),
            description=data.get("description"),
            icon_path=data.get("iconPath") or data.get("icon_path"),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.name,
            "context": self.context,
            "entryCommand": self.entry_command,
        }
        if self.description is not None:
            payload["description"] = self.description
        if self.icon_path is not None:
            payload["iconPath"] = self.icon_path
        return payload


@dataclass
class CliEntryPoint:
    name: str
    context: str = "Python"
    entry_command: str = ""
    description: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CliEntryPoint":
        ctx = str(data.get("context", "Python"))
        if ctx not in EXECUTION_RUNTIMES:
            raise ValueError(f"Unsupported CLI execution runtime: {ctx!r}")
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValueError("CLI entrypoint requires a non-empty 'name'")
        entry_cmd = str(data.get("entryCommand") or data.get("entry_command") or "").strip()
        if not entry_cmd:
            raise ValueError(f"CLI entrypoint {name!r} requires a non-empty 'entryCommand'")
        return cls(
            name=name,
            context=ctx,
            entry_command=entry_cmd,
            description=data.get("description"),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.name,
            "context": self.context,
            "entryCommand": self.entry_command,
        }
        if self.description is not None:
            payload["description"] = self.description
        return payload


@dataclass
class PythonMasConfig:
    script_path: Optional[str] = None
    service_class: Optional[str] = None
    working_directory: Optional[str] = None
    arguments: Optional[str] = None
    python_executable: str = "python"
    environment: Dict[str, str] = field(default_factory=dict)
    managed_venv: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PythonMasConfig":
        raw_env = data.get("environment") or {}
        return cls(
            script_path=data.get("scriptPath") or data.get("script_path"),
            service_class=data.get("serviceClass") or data.get("service_class"),
            working_directory=data.get("workingDirectory") or data.get("working_directory"),
            arguments=data.get("arguments"),
            python_executable=str(
                data.get("pythonExecutable") or data.get("python_executable") or "python"
            ),
            environment={str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, dict)
            else {},
            managed_venv=(
                data.get("managedVenv")
                or data.get("managed_venv")
                or data.get("managedVenvName")
                or data.get("managed_venv_name")
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"pythonExecutable": self.python_executable}
        if self.script_path is not None:
            payload["scriptPath"] = self.script_path
        if self.service_class is not None:
            payload["serviceClass"] = self.service_class
        if self.working_directory is not None:
            payload["workingDirectory"] = self.working_directory
        if self.arguments is not None:
            payload["arguments"] = self.arguments
        if self.environment:
            payload["environment"] = dict(self.environment)
        if self.managed_venv is not None:
            payload["managedVenv"] = self.managed_venv
        return payload


@dataclass
class CSharpMasConfig:
    """C# MAS execution configuration (`app.manifest.schema.json#/definitions/csharpMasConfig`)."""

    assembly_path: str
    type_name: Optional[str] = None
    environment: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CSharpMasConfig":
        assembly = str(data.get("assemblyPath") or data.get("assembly_path") or "").strip()
        if not assembly:
            raise ValueError("CSharpMasConfig requires non-empty assemblyPath")
        raw_type = data.get("typeName") or data.get("type_name")
        type_name = str(raw_type).strip() if raw_type is not None and str(raw_type).strip() else None
        raw_env = data.get("environment") or {}
        return cls(
            assembly_path=assembly,
            type_name=type_name,
            environment={str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, dict)
            else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"assemblyPath": self.assembly_path}
        if self.type_name is not None:
            payload["typeName"] = self.type_name
        if self.environment:
            payload["environment"] = dict(self.environment)
        return payload


@dataclass
class ContainerMasConfig:
    """Container / WrappedTask MAS execution configuration (`app.manifest.schema.json#/definitions/containerMasConfig`)."""

    image: str
    container_name: Optional[str] = None
    command: Optional[Union[str, List[str]]] = None
    args: List[str] = field(default_factory=list)
    extra_args: Optional[str] = None
    ports: Dict[str, str] = field(default_factory=dict)
    volumes: Dict[str, str] = field(default_factory=dict)
    environment: Dict[str, str] = field(default_factory=dict)
    memory_limit_mb: Optional[int] = None
    cpu_shares: Optional[int] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ContainerMasConfig":
        image = str(data.get("image") or "").strip()
        if not image:
            raise ValueError("ContainerMasConfig requires non-empty image")
        raw_cmd = data.get("command")
        cmd: Optional[Union[str, List[str]]] = None
        if isinstance(raw_cmd, list):
            cmd = [str(c) for c in raw_cmd]
        elif raw_cmd is not None:
            cmd = str(raw_cmd)
        raw_mem = data.get("memoryLimitMb") if data.get("memoryLimitMb") is not None else data.get("memory_limit_mb")
        raw_cpu = data.get("cpuShares") if data.get("cpuShares") is not None else data.get("cpu_shares")
        return cls(
            image=image,
            container_name=data.get("containerName") or data.get("container_name"),
            command=cmd,
            args=[str(a) for a in (data.get("args") or [])],
            extra_args=data.get("extraArgs") or data.get("extra_args"),
            ports={str(k): str(v) for k, v in (data.get("ports") or {}).items()},
            volumes={str(k): str(v) for k, v in (data.get("volumes") or {}).items()},
            environment={str(k): str(v) for k, v in (data.get("environment") or {}).items()},
            memory_limit_mb=int(raw_mem) if raw_mem is not None else None,
            cpu_shares=int(raw_cpu) if raw_cpu is not None else None,
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"image": self.image}
        if self.container_name is not None:
            payload["containerName"] = self.container_name
        if self.command is not None:
            payload["command"] = list(self.command) if isinstance(self.command, list) else self.command
        if self.args:
            payload["args"] = list(self.args)
        if self.extra_args is not None:
            payload["extraArgs"] = self.extra_args
        if self.ports:
            payload["ports"] = dict(self.ports)
        if self.volumes:
            payload["volumes"] = dict(self.volumes)
        if self.environment:
            payload["environment"] = dict(self.environment)
        if self.memory_limit_mb is not None:
            payload["memoryLimitMb"] = int(self.memory_limit_mb)
        if self.cpu_shares is not None:
            payload["cpuShares"] = int(self.cpu_shares)
        return payload


@dataclass
class PowerShellMasConfig:
    """PowerShell MAS execution configuration (`app.manifest.schema.json#/definitions/powerShellMasConfig`)."""

    script_path: str
    working_directory: Optional[str] = None
    arguments: Optional[str] = None
    environment: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PowerShellMasConfig":
        script = str(data.get("scriptPath") or data.get("script_path") or "").strip()
        if not script:
            raise ValueError("PowerShellMasConfig requires non-empty scriptPath")
        raw_env = data.get("environment") or {}
        return cls(
            script_path=script,
            working_directory=data.get("workingDirectory") or data.get("working_directory"),
            arguments=data.get("arguments"),
            environment={str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, dict)
            else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"scriptPath": self.script_path}
        if self.working_directory is not None:
            payload["workingDirectory"] = self.working_directory
        if self.arguments is not None:
            payload["arguments"] = self.arguments
        if self.environment:
            payload["environment"] = dict(self.environment)
        return payload


@dataclass
class MasDefinition:
    mas_id: str
    mode: str = "LocalOnly"
    runtime: str = "Python"
    display_name: Optional[str] = None
    restart_policy: str = "OnFailure"
    max_restart_attempts: int = 3
    working_directory: Optional[str] = None
    manifest_directory: Optional[str] = None
    preferred_instruction_sets: List[str] = field(default_factory=list)
    metadata_requirements: Dict[str, str] = field(default_factory=dict)
    required_secrets: List[str] = field(default_factory=list)
    optional_secrets: List[str] = field(default_factory=list)
    appraisal_threshold: Optional[float] = None
    remoting: Optional[Dict[str, Any]] = None
    python_config: Optional[PythonMasConfig] = None
    csharp_config: Optional[CSharpMasConfig] = None
    container_config: Optional[ContainerMasConfig] = None
    powershell_config: Optional[PowerShellMasConfig] = None
    csharp_config_key: str = "csharpConfig"
    extra_configs: Dict[str, Any] = field(default_factory=dict)

    @property
    def all_allowed_secrets(self) -> List[str]:
        return list(dict.fromkeys([*(self.required_secrets or []), *(self.optional_secrets or [])]))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MasDefinition":
        mas_id = validate_identifier(str(data.get("masId") or data.get("mas_id") or ""), "masId")
        mode = str(data.get("mode", "LocalOnly"))
        if mode not in MAS_MODES:
            raise ValueError(f"Invalid MasMode {mode!r}; expected one of {MAS_MODES}")
        runtime = str(data.get("runtime", "Python"))
        if runtime not in EXECUTION_RUNTIMES:
            raise ValueError(f"Invalid ExecutionRuntime {runtime!r}")
        py_raw = data.get("pythonConfig") or data.get("python_config")
        py_cfg = PythonMasConfig.from_dict(py_raw) if isinstance(py_raw, dict) else None

        csharp_key = "cSharpConfig" if isinstance(data.get("cSharpConfig"), dict) else "csharpConfig"
        cs_raw = data.get("csharpConfig") or data.get("cSharpConfig") or data.get("csharp_config")
        cs_cfg = CSharpMasConfig.from_dict(cs_raw) if isinstance(cs_raw, dict) else None

        cont_raw = data.get("containerConfig") or data.get("container_config")
        cont_cfg = ContainerMasConfig.from_dict(cont_raw) if isinstance(cont_raw, dict) else None

        ps_raw = data.get("powerShellConfig") or data.get("powershell_config")
        ps_cfg = PowerShellMasConfig.from_dict(ps_raw) if isinstance(ps_raw, dict) else None

        return cls(
            mas_id=mas_id,
            mode=mode,
            runtime=runtime,
            display_name=data.get("displayName") or data.get("display_name"),
            restart_policy=str(data.get("restartPolicy") or "OnFailure"),
            max_restart_attempts=int(data.get("maxRestartAttempts", 3)),
            working_directory=data.get("workingDirectory"),
            manifest_directory=data.get("manifestDirectory"),
            preferred_instruction_sets=list(data.get("preferredInstructionSets") or []),
            metadata_requirements={
                str(k): str(v) for k, v in (data.get("metadataRequirements") or {}).items()
            },
            required_secrets=[
                str(s) for s in (data.get("requiredSecrets") or data.get("required_secrets") or [])
            ],
            optional_secrets=[
                str(s) for s in (data.get("optionalSecrets") or data.get("optional_secrets") or [])
            ],
            appraisal_threshold=data.get("appraisalThreshold"),
            remoting=data.get("remoting"),
            python_config=py_cfg,
            csharp_config=cs_cfg,
            container_config=cont_cfg,
            powershell_config=ps_cfg,
            csharp_config_key=csharp_key,
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "masId": self.mas_id,
            "mode": self.mode,
            "runtime": self.runtime,
            "restartPolicy": self.restart_policy,
            "maxRestartAttempts": self.max_restart_attempts,
        }
        if self.display_name is not None:
            payload["displayName"] = self.display_name
        if self.working_directory is not None:
            payload["workingDirectory"] = self.working_directory
        if self.manifest_directory is not None:
            payload["manifestDirectory"] = self.manifest_directory
        if self.preferred_instruction_sets:
            payload["preferredInstructionSets"] = list(self.preferred_instruction_sets)
        if self.metadata_requirements:
            payload["metadataRequirements"] = dict(self.metadata_requirements)
        if self.required_secrets:
            payload["requiredSecrets"] = list(self.required_secrets)
        if self.optional_secrets:
            payload["optionalSecrets"] = list(self.optional_secrets)
        if self.appraisal_threshold is not None:
            payload["appraisalThreshold"] = float(self.appraisal_threshold)
        if self.remoting is not None:
            payload["remoting"] = dict(self.remoting)
        if self.python_config is not None:
            payload["pythonConfig"] = self.python_config.to_dict()
        if self.csharp_config is not None:
            payload[self.csharp_config_key] = self.csharp_config.to_dict()
        if self.container_config is not None:
            payload["containerConfig"] = self.container_config.to_dict()
        if self.powershell_config is not None:
            payload["powerShellConfig"] = self.powershell_config.to_dict()
        payload.update(self.extra_configs)
        return payload


@dataclass
class DistributionConfig:
    channels: List[str] = field(default_factory=lambda: ["stable"])
    wheelhouse_path: Optional[str] = None
    subprojects: List[str] = field(default_factory=list)
    pip_install_args: List[str] = field(default_factory=list)
    post_install_commands: List[str] = field(default_factory=list)
    artifacts: List[str] = field(default_factory=list)
    skills: List[str] = field(default_factory=list)
    hooks: Dict[str, str] = field(default_factory=dict)
    entrypoint_command: str = ""
    default_port: Optional[int] = None
    default_dest: Optional[str] = None
    create_desktop_shortcut: bool = True
    create_launchers: bool = True
    tags: List[str] = field(default_factory=list)
    artifact_targets: List[str] = field(default_factory=list)
    managed_venv_name: Optional[str] = None
    compatible_mvenvs: List[str] = field(default_factory=list)
    mvenv_version: Optional[str] = None
    smoke_imports: List[str] = field(default_factory=list)
    custom: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DistributionConfig":
        channels = [c for c in (data.get("channels") or ["stable"]) if c in RELEASE_CHANNELS]
        if not channels:
            channels = ["stable"]
        return cls(
            channels=channels,
            wheelhouse_path=data.get("wheelhousePath") or data.get("wheelhouse_path"),
            subprojects=list(data.get("subprojects") or []),
            pip_install_args=list(data.get("pipInstallArgs") or data.get("pip_install_args") or []),
            post_install_commands=list(
                data.get("postInstallCommands") or data.get("post_install_commands") or []
            ),
            artifacts=list(data.get("artifacts") or []),
            skills=list(data.get("skills") or []),
            hooks={str(k): str(v) for k, v in (data.get("hooks") or {}).items()},
            entrypoint_command=str(
                data.get("entrypointCommand") or data.get("entrypoint_command") or ""
            ),
            default_port=data.get("defaultPort")
            if data.get("defaultPort") is not None
            else data.get("default_port"),
            default_dest=data.get("defaultDest") or data.get("default_dest"),
            create_desktop_shortcut=bool(
                data.get("createDesktopShortcut", data.get("create_desktop_shortcut", True))
            ),
            create_launchers=bool(data.get("createLaunchers", data.get("create_launchers", True))),
            tags=list(data.get("tags") or []),
            artifact_targets=list(
                data.get("artifactTargets") or data.get("artifact_targets") or []
            ),
            managed_venv_name=(
                data.get("managedVenvName")
                or data.get("managed_venv_name")
                or data.get("managedVenv")
            ),
            compatible_mvenvs=[
                str(m).strip()
                for m in (data.get("compatibleMvenvs") or data.get("compatible_mvenvs") or [])
                if str(m).strip()
            ],
            mvenv_version=(
                str(data.get("mvenvVersion") or data.get("mvenv_version")).strip()
                if (data.get("mvenvVersion") or data.get("mvenv_version"))
                else None
            ),
            smoke_imports=[
                str(m).strip()
                for m in (
                    (
                        data.get("smokeImports")
                        if data.get("smokeImports") is not None
                        else data.get("smoke_imports")
                    )
                    or []
                )
                if str(m).strip()
            ],
            custom=dict(data.get("custom") or {}) if isinstance(data.get("custom"), dict) else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "channels": list(self.channels),
            "createDesktopShortcut": self.create_desktop_shortcut,
            "createLaunchers": self.create_launchers,
        }
        if self.wheelhouse_path is not None:
            payload["wheelhousePath"] = self.wheelhouse_path
        if self.subprojects:
            payload["subprojects"] = list(self.subprojects)
        if self.pip_install_args:
            payload["pipInstallArgs"] = list(self.pip_install_args)
        if self.post_install_commands:
            payload["postInstallCommands"] = list(self.post_install_commands)
        if self.artifacts:
            payload["artifacts"] = list(self.artifacts)
        if self.skills:
            payload["skills"] = list(self.skills)
        if self.hooks:
            payload["hooks"] = dict(self.hooks)
        if self.entrypoint_command:
            payload["entrypointCommand"] = self.entrypoint_command
        if self.default_port is not None:
            payload["defaultPort"] = int(self.default_port)
        if self.default_dest is not None:
            payload["defaultDest"] = self.default_dest
        if self.tags:
            payload["tags"] = list(self.tags)
        if self.artifact_targets:
            payload["artifactTargets"] = list(self.artifact_targets)
        if self.managed_venv_name is not None:
            payload["managedVenvName"] = self.managed_venv_name
        if self.compatible_mvenvs:
            payload["compatibleMvenvs"] = list(self.compatible_mvenvs)
        if self.mvenv_version is not None:
            payload["mvenvVersion"] = self.mvenv_version
        if self.smoke_imports:
            payload["smokeImports"] = list(self.smoke_imports)
        if self.custom:
            payload["custom"] = dict(self.custom)
        return payload


@dataclass
class SloConfig:
    """Service-level objective thresholds (`app.manifest.schema.json#/definitions/sloConfig`)."""

    max_startup_ms: Optional[float] = None
    max_endpoint_latency_ms: Optional[float] = None
    max_rss_mb: Optional[float] = None
    max_restart_count: Optional[int] = None

    def __post_init__(self) -> None:
        if self.max_startup_ms is not None:
            self.max_startup_ms = float(self.max_startup_ms)
            if self.max_startup_ms <= 0:
                raise ValueError("maxStartupMs must be > 0")
        if self.max_endpoint_latency_ms is not None:
            self.max_endpoint_latency_ms = float(self.max_endpoint_latency_ms)
            if self.max_endpoint_latency_ms <= 0:
                raise ValueError("maxEndpointLatencyMs must be > 0")
        if self.max_rss_mb is not None:
            self.max_rss_mb = float(self.max_rss_mb)
            if self.max_rss_mb <= 0:
                raise ValueError("maxRssMb must be > 0")
        if self.max_restart_count is not None:
            self.max_restart_count = int(self.max_restart_count)
            if self.max_restart_count < 0:
                raise ValueError("maxRestartCount must be >= 0")

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SloConfig":
        raw_startup = (
            data.get("maxStartupMs")
            if data.get("maxStartupMs") is not None
            else data.get("max_startup_ms")
        )
        raw_latency = (
            data.get("maxEndpointLatencyMs")
            if data.get("maxEndpointLatencyMs") is not None
            else data.get("max_endpoint_latency_ms")
        )
        raw_rss = (
            data.get("maxRssMb") if data.get("maxRssMb") is not None else data.get("max_rss_mb")
        )
        raw_restarts = (
            data.get("maxRestartCount")
            if data.get("maxRestartCount") is not None
            else data.get("max_restart_count")
        )
        return cls(
            max_startup_ms=float(raw_startup) if raw_startup is not None else None,
            max_endpoint_latency_ms=float(raw_latency) if raw_latency is not None else None,
            max_rss_mb=float(raw_rss) if raw_rss is not None else None,
            max_restart_count=int(raw_restarts) if raw_restarts is not None else None,
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if self.max_startup_ms is not None:
            payload["maxStartupMs"] = float(self.max_startup_ms)
        if self.max_endpoint_latency_ms is not None:
            payload["maxEndpointLatencyMs"] = float(self.max_endpoint_latency_ms)
        if self.max_rss_mb is not None:
            payload["maxRssMb"] = float(self.max_rss_mb)
        if self.max_restart_count is not None:
            payload["maxRestartCount"] = int(self.max_restart_count)
        return payload


@dataclass
class ObservabilityConfig:
    """DevSecOps runtime telemetry & SLO policy (`app.manifest.schema.json#/definitions/observabilityConfig`)."""

    slo: Optional[SloConfig] = None
    triage_policy: str = "SUPERVISED"
    log_ring_lines: int = 200

    def __post_init__(self) -> None:
        if self.triage_policy not in TRIAGE_POLICIES:
            raise ValueError(
                f"Invalid triagePolicy {self.triage_policy!r}; expected one of {TRIAGE_POLICIES}"
            )
        self.log_ring_lines = max(10, min(10000, int(self.log_ring_lines)))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ObservabilityConfig":
        slo_raw = data.get("slo")
        slo = SloConfig.from_dict(slo_raw) if isinstance(slo_raw, dict) else None
        policy = str(data.get("triagePolicy") or data.get("triage_policy") or "SUPERVISED")
        raw_ring = (
            data.get("logRingLines")
            if data.get("logRingLines") is not None
            else data.get("log_ring_lines", 200)
        )
        return cls(
            slo=slo,
            triage_policy=policy,
            log_ring_lines=max(10, min(10000, int(raw_ring))),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "triagePolicy": self.triage_policy,
            "logRingLines": int(self.log_ring_lines),
        }
        if self.slo is not None:
            payload["slo"] = self.slo.to_dict()
        return payload


@dataclass
class AppManifest:
    """Canonical AuraGrid & AuraSprout application manifest (`app.manifest.json`)."""

    app_id: str
    name: str
    version: str = "1.0.0"
    description: str = ""
    services: List[MasDefinition] = field(default_factory=list)
    gui_entry_points: List[GuiEntryPoint] = field(default_factory=list)
    cli_entry_points: List[CliEntryPoint] = field(default_factory=list)
    installer: Optional[ExecutableDefinition] = None
    startup: Optional[ExecutableDefinition] = None
    shutdown: Optional[ExecutableDefinition] = None
    uninstall: Optional[ExecutableDefinition] = None
    provides_contracts: List[Dict[str, str]] = field(default_factory=list)
    dependencies: List[Dict[str, Any]] = field(default_factory=list)
    exclusions: List[str] = field(default_factory=list)
    distribution: DistributionConfig = field(default_factory=DistributionConfig)
    smoke_imports: List[str] = field(default_factory=list)
    observability: Optional[ObservabilityConfig] = None
    website_url: Optional[str] = None
    repository_url: Optional[str] = None
    schema_uri: Optional[str] = None
    custom: Dict[str, Any] = field(default_factory=dict)
    manifest_dir: Optional[Path] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppManifest":
        app_id = validate_identifier(str(data.get("appId", "")), "appId")
        display_name = str(data.get("name") or app_id)
        services_raw = data.get("services")
        if isinstance(services_raw, list):
            services = [MasDefinition.from_dict(s) for s in services_raw]
        elif isinstance(services_raw, dict):
            # Normalize legacy/alternate dictionary format {"poller": {...}}
            services = []
            for mas_id, s_data in services_raw.items():
                if isinstance(s_data, dict):
                    services.append(MasDefinition.from_dict({"masId": mas_id, **s_data}))
        elif services_raw is None:
            services = []
        else:
            raise ValueError("app.manifest.json requires 'services' array or map")
        gui_eps = [GuiEntryPoint.from_dict(g) for g in (data.get("guiEntryPoints") or [])]
        cli_eps = [CliEntryPoint.from_dict(c) for c in (data.get("cliEntryPoints") or [])]
        dist_raw = data.get("distribution")
        dist = (
            DistributionConfig.from_dict(dist_raw)
            if isinstance(dist_raw, dict)
            else DistributionConfig()
        )
        obs_raw = data.get("observability")
        obs = ObservabilityConfig.from_dict(obs_raw) if isinstance(obs_raw, dict) else None
        return cls(
            app_id=app_id,
            name=display_name,
            version=str(data.get("version") or "1.0.0"),
            description=str(data.get("description") or ""),
            services=services,
            gui_entry_points=gui_eps,
            cli_entry_points=cli_eps,
            installer=ExecutableDefinition.from_dict(data["installer"])
            if isinstance(data.get("installer"), dict)
            else None,
            startup=ExecutableDefinition.from_dict(data["startup"])
            if isinstance(data.get("startup"), dict)
            else None,
            shutdown=ExecutableDefinition.from_dict(data["shutdown"])
            if isinstance(data.get("shutdown"), dict)
            else None,
            uninstall=ExecutableDefinition.from_dict(data["uninstall"])
            if isinstance(data.get("uninstall"), dict)
            else None,
            provides_contracts=list(data.get("providesContracts") or []),
            dependencies=list(data.get("dependencies") or []),
            exclusions=[
                str(x).strip() for x in (data.get("exclusions") or []) if str(x).strip()
            ],
            distribution=dist,
            smoke_imports=[
                str(m).strip()
                for m in (
                    (
                        data.get("smokeImports")
                        if data.get("smokeImports") is not None
                        else data.get("smoke_imports")
                    )
                    or []
                )
                if str(m).strip()
            ],
            observability=obs,
            website_url=data.get("websiteUrl") or data.get("website_url"),
            repository_url=data.get("repositoryUrl") or data.get("repository_url"),
            schema_uri=data.get("$schema"),
            custom=dict(data.get("custom") or {}) if isinstance(data.get("custom"), dict) else {},
        )

    @classmethod
    def from_file(cls, path: Path) -> "AppManifest":
        target = Path(path).resolve()
        if target.is_dir():
            cand_path = target / "app.manifest.json"
            if not cand_path.exists():
                raise FileNotFoundError(f"No app.manifest.json found in {target}")
            target = cand_path

        data = json.loads(target.read_text(encoding="utf-8"))
        manifest = cls.from_dict(data)
        manifest.manifest_dir = target.parent
        return manifest

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "appId": self.app_id,
            "name": self.name,
            "version": self.version,
            "services": [s.to_dict() for s in self.services],
        }
        if self.schema_uri:
            payload["$schema"] = self.schema_uri
        if self.description:
            payload["description"] = self.description
        if self.website_url is not None:
            payload["websiteUrl"] = self.website_url
        if self.repository_url is not None:
            payload["repositoryUrl"] = self.repository_url
        if self.installer is not None:
            payload["installer"] = self.installer.to_dict()
        if self.startup is not None:
            payload["startup"] = self.startup.to_dict()
        if self.shutdown is not None:
            payload["shutdown"] = self.shutdown.to_dict()
        if self.uninstall is not None:
            payload["uninstall"] = self.uninstall.to_dict()
        if self.gui_entry_points:
            payload["guiEntryPoints"] = [g.to_dict() for g in self.gui_entry_points]
        if self.cli_entry_points:
            payload["cliEntryPoints"] = [c.to_dict() for c in self.cli_entry_points]
        if self.provides_contracts:
            payload["providesContracts"] = list(self.provides_contracts)
        if self.dependencies:
            payload["dependencies"] = list(self.dependencies)
        if self.exclusions:
            payload["exclusions"] = list(self.exclusions)
        payload["distribution"] = self.distribution.to_dict()
        if self.smoke_imports:
            payload["smokeImports"] = list(self.smoke_imports)
        if self.observability is not None:
            payload["observability"] = self.observability.to_dict()
        if self.custom:
            payload["custom"] = dict(self.custom)
        return payload

    def to_file(self, path: Path) -> None:
        target = Path(path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


SOURCE_TYPES = ("apkg", "git")


@dataclass
class SnapshotProvenance:
    """Build/source provenance recorded for a snapshot or DDIL-materialized .apkg."""

    source_type: str = "apkg"
    git_url: Optional[str] = None
    git_ref: Optional[str] = None
    git_branch: Optional[str] = None
    git_commit_sha: Optional[str] = None
    git_subdir: Optional[str] = None
    materialized_at: Optional[str] = None
    expedited: bool = False
    expedited_reason: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SnapshotProvenance":
        src_type = str(data.get("sourceType") or data.get("source_type") or "apkg").lower()
        if src_type not in SOURCE_TYPES:
            src_type = "apkg"
        return cls(
            source_type=src_type,
            git_url=data.get("gitUrl") or data.get("git_url"),
            git_ref=data.get("gitRef") or data.get("git_ref"),
            git_branch=data.get("gitBranch") or data.get("git_branch"),
            git_commit_sha=data.get("gitCommitSha") or data.get("git_commit_sha"),
            git_subdir=data.get("gitSubdir") or data.get("git_subdir"),
            materialized_at=data.get("materializedAt") or data.get("materialized_at"),
            expedited=bool(data.get("expedited", False)),
            expedited_reason=data.get("expeditedReason") or data.get("expedited_reason"),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"sourceType": self.source_type}
        if self.git_url is not None:
            payload["gitUrl"] = self.git_url
        if self.git_ref is not None:
            payload["gitRef"] = self.git_ref
        if self.git_branch is not None:
            payload["gitBranch"] = self.git_branch
        if self.git_commit_sha is not None:
            payload["gitCommitSha"] = self.git_commit_sha
        if self.git_subdir is not None:
            payload["gitSubdir"] = self.git_subdir
        if self.materialized_at is not None:
            payload["materializedAt"] = self.materialized_at
        if self.expedited:
            payload["expedited"] = True
        if self.expedited_reason is not None:
            payload["expeditedReason"] = self.expedited_reason
        return payload


@dataclass
class DistributionArtifact:
    """Typed distribution artifact (e.g. apkg, zip, exe, msi) for a catalog release."""

    kind: str
    filename: str
    sha256: str
    size_bytes: int
    url: str = ""
    platform: Optional[str] = None
    arch: Optional[str] = None
    label: Optional[str] = None
    primary: bool = False

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DistributionArtifact":
        return cls(
            kind=str(data.get("kind") or "apkg"),
            filename=str(data.get("filename") or ""),
            sha256=str(data.get("sha256") or ""),
            size_bytes=int(
                data.get("sizeBytes")
                if data.get("sizeBytes") is not None
                else data.get("size_bytes", 0)
            ),
            url=str(data.get("url") or ""),
            platform=data.get("platform"),
            arch=data.get("arch"),
            label=data.get("label"),
            primary=bool(data.get("primary", False)),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "kind": self.kind,
            "filename": self.filename,
            "sha256": self.sha256,
            "sizeBytes": int(self.size_bytes),
            "primary": self.primary,
        }
        if self.url:
            payload["url"] = self.url
        if self.platform:
            payload["platform"] = self.platform
        if self.arch:
            payload["arch"] = self.arch
        if self.label:
            payload["label"] = self.label
        return payload


@dataclass
class AppVersionEntry:
    """Catalog version entry matching `catalog.schema.json#/definitions/appVersionEntry`."""

    version: str
    bundle_filename: str = ""
    bundle_sha256: str = ""
    bundle_size_bytes: int = 0
    channel: str = "stable"
    release_date: str = field(default_factory=now_utc_iso)
    source_type: str = "apkg"
    release_id: Optional[str] = None
    source_fingerprint: Optional[str] = None
    git_url: Optional[str] = None
    git_ref: Optional[str] = None
    git_branch: Optional[str] = None
    git_commit_sha: Optional[str] = None
    git_subdir: Optional[str] = None
    provenance: Optional[SnapshotProvenance] = None
    bundle_url: str = ""
    manifest_sha256: str = ""
    manifest_uri: str = ""
    entrypoint_command: str = ""
    default_port: Optional[int] = None
    wheelhouse_path: Optional[str] = None
    delta_from_version: Optional[str] = None
    subprojects: List[str] = field(default_factory=list)
    artifacts: List[str] = field(default_factory=list)
    distribution_artifacts: List[DistributionArtifact] = field(default_factory=list)
    changelog: str = ""
    metadata: Dict[str, str] = field(default_factory=dict)
    custom: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_git(self) -> bool:
        return self.source_type == "git" or bool(self.git_url)

    @property
    def effective_release_id(self) -> str:
        return self.release_id or self.version

    @property
    def computed_fingerprint(self) -> str:
        if self.source_fingerprint:
            return self.source_fingerprint
        if self.is_git and self.git_commit_sha:
            return f"git:{self.git_commit_sha.lower()}"
        if self.bundle_sha256:
            return f"sha256:{self.bundle_sha256.lower()}"
        return ""

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppVersionEntry":
        ch = str(data.get("channel") or "stable")
        if ch not in RELEASE_CHANNELS:
            ch = "stable"
        git_url = data.get("gitUrl") or data.get("git_url")
        raw_src_type = str(
            data.get("sourceType") or data.get("source_type") or ("git" if git_url else "apkg")
        ).lower()
        source_type = raw_src_type if raw_src_type in SOURCE_TYPES else ("git" if git_url else "apkg")
        raw_rel_id = data.get("releaseId") or data.get("release_id")
        raw_fp = data.get("sourceFingerprint") or data.get("source_fingerprint")
        raw_prov = data.get("provenance")
        prov = SnapshotProvenance.from_dict(raw_prov) if isinstance(raw_prov, dict) else None
        return cls(
            version=str(data.get("version", "1.0.0")),
            release_id=str(raw_rel_id).strip() if raw_rel_id else None,
            source_fingerprint=str(raw_fp).strip() if raw_fp else None,
            channel=ch,
            release_date=str(data.get("releaseDate") or data.get("release_date") or now_utc_iso()),
            source_type=source_type,
            git_url=str(git_url).strip() if git_url else None,
            git_ref=(
                str(data.get("gitRef") or data.get("git_ref")).strip()
                if (data.get("gitRef") or data.get("git_ref"))
                else None
            ),
            git_branch=(
                str(data.get("gitBranch") or data.get("git_branch")).strip()
                if (data.get("gitBranch") or data.get("git_branch"))
                else None
            ),
            git_commit_sha=(
                str(data.get("gitCommitSha") or data.get("git_commit_sha")).strip()
                if (data.get("gitCommitSha") or data.get("git_commit_sha"))
                else None
            ),
            git_subdir=(
                str(data.get("gitSubdir") or data.get("git_subdir")).strip()
                if (data.get("gitSubdir") or data.get("git_subdir"))
                else None
            ),
            provenance=prov,
            bundle_filename=str(data.get("bundleFilename") or data.get("bundle_filename") or ""),
            bundle_url=str(data.get("bundleUrl") or data.get("bundle_url") or ""),
            bundle_sha256=str(data.get("bundleSha256") or data.get("bundle_sha256") or ""),
            bundle_size_bytes=int(
                data.get("bundleSizeBytes")
                if data.get("bundleSizeBytes") is not None
                else data.get("bundle_size_bytes", 0)
            ),
            manifest_sha256=str(data.get("manifestSha256") or data.get("manifest_sha256") or ""),
            manifest_uri=str(data.get("manifestUri") or data.get("manifest_uri") or ""),
            entrypoint_command=str(
                data.get("entrypointCommand") or data.get("entrypoint_command") or ""
            ),
            default_port=data.get("defaultPort")
            if data.get("defaultPort") is not None
            else data.get("default_port"),
            wheelhouse_path=data.get("wheelhousePath") or data.get("wheelhouse_path"),
            delta_from_version=data.get("deltaFromVersion") or data.get("delta_from_version"),
            subprojects=list(data.get("subprojects") or []),
            artifacts=list(data.get("artifacts") or []),
            distribution_artifacts=[
                DistributionArtifact.from_dict(d)
                for d in (data.get("distributionArtifacts") or data.get("distribution_artifacts") or [])
                if isinstance(d, dict)
            ],
            changelog=str(data.get("changelog") or ""),
            metadata={str(k): str(v) for k, v in (data.get("metadata") or {}).items()},
            custom=dict(data.get("custom") or {}) if isinstance(data.get("custom"), dict) else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "version": self.version,
            "channel": self.channel,
            "releaseDate": self.release_date,
        }
        if self.release_id is not None:
            payload["releaseId"] = self.release_id
        fp = self.computed_fingerprint
        if fp:
            payload["sourceFingerprint"] = fp
        if self.is_git:
            payload["sourceType"] = "git"
            if self.git_url:
                payload["gitUrl"] = self.git_url
            if self.git_ref is not None:
                payload["gitRef"] = self.git_ref
            if self.git_branch is not None:
                payload["gitBranch"] = self.git_branch
            if self.git_commit_sha is not None:
                payload["gitCommitSha"] = self.git_commit_sha
            if self.git_subdir is not None:
                payload["gitSubdir"] = self.git_subdir
        else:
            payload["bundleFilename"] = self.bundle_filename
            payload["bundleSha256"] = self.bundle_sha256
            payload["bundleSizeBytes"] = int(self.bundle_size_bytes)
            if self.git_branch is not None:
                payload["gitBranch"] = self.git_branch
        if self.provenance is not None:
            payload["provenance"] = self.provenance.to_dict()
        if self.bundle_url:
            payload["bundleUrl"] = self.bundle_url
        if self.manifest_sha256:
            payload["manifestSha256"] = self.manifest_sha256
        if self.manifest_uri:
            payload["manifestUri"] = self.manifest_uri
        if self.entrypoint_command:
            payload["entrypointCommand"] = self.entrypoint_command
        if self.default_port is not None:
            payload["defaultPort"] = int(self.default_port)
        if self.wheelhouse_path is not None:
            payload["wheelhousePath"] = self.wheelhouse_path
        if self.delta_from_version is not None:
            payload["deltaFromVersion"] = self.delta_from_version
        if self.subprojects:
            payload["subprojects"] = list(self.subprojects)
        if self.artifacts:
            payload["artifacts"] = list(self.artifacts)
        if self.distribution_artifacts:
            payload["distributionArtifacts"] = [d.to_dict() for d in self.distribution_artifacts]
        if self.changelog:
            payload["changelog"] = self.changelog
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        if self.custom:
            payload["custom"] = dict(self.custom)
        return payload


@dataclass
class CatalogAppEntry:
    """Catalog application entry matching `catalog.schema.json#/definitions/catalogAppEntry`."""

    app_id: str
    name: str
    display_name: str
    description: str = ""
    latest_version: str = "1.0.0"
    channel: str = "stable"
    manifest_uri: Optional[str] = None
    is_default: bool = False
    tags: List[str] = field(default_factory=list)
    website_url: Optional[str] = None
    repository_url: Optional[str] = None
    versions: Dict[str, AppVersionEntry] = field(default_factory=dict)
    tracks: Dict[str, str] = field(default_factory=dict)
    created_at: str = field(default_factory=now_utc_iso)
    updated_at: str = field(default_factory=now_utc_iso)
    metadata: Dict[str, str] = field(default_factory=dict)
    custom: Dict[str, Any] = field(default_factory=dict)

    def get_version(
        self,
        ver: Optional[str] = None,
        channel: Optional[str] = None,
        track: Optional[str] = None,
    ) -> Optional[AppVersionEntry]:
        if not self.versions:
            return None
        if track and track in self.tracks:
            tracked_key = self.tracks[track]
            if tracked_key in self.versions:
                return self.versions[tracked_key]
        if ver and ver != "latest":
            if ver in self.versions:
                return self.versions[ver]
            matching_ver = [v for v in self.versions.values() if v.version == ver]
            if channel:
                ch_match = [v for v in matching_ver if v.channel == channel]
                if ch_match:
                    matching_ver = ch_match
            if matching_ver:
                matching_ver.sort(key=lambda v: v.release_date, reverse=True)
                return matching_ver[0]
            return None
        if channel:
            if channel in self.tracks and self.tracks[channel] in self.versions:
                return self.versions[self.tracks[channel]]
            matching = [v for v in self.versions.values() if v.channel == channel]
            if matching:
                matching.sort(key=lambda v: v.release_date, reverse=True)
                return matching[0]
        return self.versions.get(self.latest_version)

    def add_version(
        self,
        version_entry: AppVersionEntry,
        is_latest: bool = True,
        track: Optional[str] = None,
    ) -> None:
        release_key = version_entry.effective_release_id
        self.versions[release_key] = version_entry
        self.tracks[version_entry.channel] = release_key
        if track:
            self.tracks[track] = release_key
        self.updated_at = now_utc_iso()
        if is_latest or not self.latest_version:
            self.latest_version = release_key
            self.channel = version_entry.channel

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CatalogAppEntry":
        app_id = str(data.get("appId") or data.get("name") or "app")
        name = str(data.get("name") or app_id)
        display_name = str(data.get("displayName") or data.get("display_name") or name)
        versions_raw = data.get("versions") or {}
        versions = {str(k): AppVersionEntry.from_dict(v) for k, v in versions_raw.items()}
        tracks_raw = data.get("tracks") or {}
        tracks = (
            {str(k): str(v) for k, v in tracks_raw.items()}
            if isinstance(tracks_raw, dict)
            else {}
        )
        ch = str(data.get("channel") or "stable")
        if ch not in RELEASE_CHANNELS:
            ch = "stable"
        return cls(
            app_id=app_id,
            name=name,
            display_name=display_name,
            description=str(data.get("description") or ""),
            latest_version=str(data.get("latestVersion") or data.get("latest_version") or "1.0.0"),
            channel=ch,
            manifest_uri=data.get("manifestUri") or data.get("manifest_uri"),
            is_default=bool(data.get("isDefault", False)),
            tags=list(data.get("tags") or []),
            website_url=data.get("websiteUrl") or data.get("website_url"),
            repository_url=data.get("repositoryUrl") or data.get("repository_url"),
            versions=versions,
            tracks=tracks,
            created_at=str(data.get("createdAt") or data.get("created_at") or now_utc_iso()),
            updated_at=str(data.get("updatedAt") or data.get("updated_at") or now_utc_iso()),
            metadata={str(k): str(v) for k, v in (data.get("metadata") or {}).items()},
            custom=dict(data.get("custom") or {}) if isinstance(data.get("custom"), dict) else {},
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "appId": self.app_id,
            "name": self.name,
            "displayName": self.display_name,
            "latestVersion": self.latest_version,
            "channel": self.channel,
            "isDefault": self.is_default,
            "versions": {k: v.to_dict() for k, v in self.versions.items()},
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }
        if self.description:
            payload["description"] = self.description
        if self.website_url is not None:
            payload["websiteUrl"] = self.website_url
        if self.repository_url is not None:
            payload["repositoryUrl"] = self.repository_url
        if self.manifest_uri is not None:
            payload["manifestUri"] = self.manifest_uri
        if self.tags:
            payload["tags"] = list(self.tags)
        if self.tracks:
            payload["tracks"] = dict(self.tracks)
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        if self.custom:
            payload["custom"] = dict(self.custom)
        return payload


@dataclass
class CatalogManifest:
    """Canonical unified catalog matching `auragrid-api/schemas/catalog.schema.json`."""

    catalog_name: str = "AuraSprout Application Catalog"
    description: str = "Unified zero-privilege AuraCore application catalog"
    version: str = "1.0.0"
    base_url: Optional[str] = None
    updated_at: str = field(default_factory=now_utc_iso)
    apps: Dict[str, CatalogAppEntry] = field(default_factory=dict)
    attached_sources: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Dict[str, str] = field(default_factory=dict)
    custom: Dict[str, Any] = field(default_factory=dict)

    def get_app(self, app_id: str) -> Optional[CatalogAppEntry]:
        return self.apps.get(app_id)

    def register_app_version(
        self,
        app_id: str,
        display_name: str,
        version_entry: AppVersionEntry,
        description: str = "",
        tags: Optional[List[str]] = None,
        is_latest: bool = True,
        name: Optional[str] = None,
        website_url: Optional[str] = None,
        repository_url: Optional[str] = None,
        track: Optional[str] = None,
    ) -> CatalogAppEntry:
        self.updated_at = now_utc_iso()
        app = self.apps.get(app_id)
        if app is None:
            app = CatalogAppEntry(
                app_id=app_id,
                name=name or app_id,
                display_name=display_name or app_id,
                description=description,
                latest_version=version_entry.version,
                channel=version_entry.channel,
                tags=list(tags or []),
                website_url=website_url,
                repository_url=repository_url,
            )
            self.apps[app_id] = app
        else:
            if display_name:
                app.display_name = display_name
            if description:
                app.description = description
            if tags:
                app.tags = list(dict.fromkeys([*app.tags, *tags]))
            if website_url:
                app.website_url = website_url
            if repository_url:
                app.repository_url = repository_url

        app.add_version(version_entry, is_latest=is_latest, track=track)
        return app

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CatalogManifest":
        apps_raw = data.get("apps") or {}
        apps = {str(k): CatalogAppEntry.from_dict(v) for k, v in apps_raw.items()}
        return cls(
            catalog_name=str(
                data.get("catalogName")
                or data.get("catalog_name")
                or "AuraSprout Application Catalog"
            ),
            description=str(data.get("description") or ""),
            version=str(data.get("version") or "1.0.0"),
            base_url=data.get("baseUrl") or data.get("base_url"),
            updated_at=str(data.get("updatedAt") or data.get("updated_at") or now_utc_iso()),
            apps=apps,
            attached_sources=list(data.get("attachedSources") or []),
            metadata={str(k): str(v) for k, v in (data.get("metadata") or {}).items()},
            custom=dict(data.get("custom") or {}) if isinstance(data.get("custom"), dict) else {},
        )

    @classmethod
    def from_json(cls, raw_json: str) -> "CatalogManifest":
        return cls.from_dict(json.loads(raw_json))

    @classmethod
    def from_file(cls, path: Path) -> "CatalogManifest":
        return cls.from_json(Path(path).resolve().read_text(encoding="utf-8"))

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "catalogName": self.catalog_name,
            "description": self.description,
            "version": self.version,
            "baseUrl": self.base_url,
            "updatedAt": self.updated_at,
            "apps": {k: v.to_dict() for k, v in sorted(self.apps.items())},
        }
        if self.attached_sources:
            payload["attachedSources"] = list(self.attached_sources)
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        if self.custom:
            payload["custom"] = dict(self.custom)
        return _drop_none(payload) if self.base_url is not None else payload

    def to_file(self, path: Path) -> None:
        target = Path(path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, target)


def _parse_simple_yaml(raw_yaml: str) -> Dict[str, Any]:
    """Parse a Python MVenv sidecar YAML document (uses PyYAML if installed, else stdlib fallback)."""
    try:
        import yaml  # type: ignore[import-untyped]

        loaded = yaml.safe_load(raw_yaml)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        pass

    result: Dict[str, Any] = {}
    current_list_key: Optional[str] = None
    for raw_line in raw_yaml.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            item = stripped[2:].strip()
            if (item.startswith('"') and item.endswith('"')) or (
                item.startswith("'") and item.endswith("'")
            ):
                item = item[1:-1]
            result[current_list_key].append(item)
            continue
        current_list_key = None
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if val == "" or val == "[]":
            result[key] = []
            if val == "":
                current_list_key = key
            continue
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        elif val.lower() in ("true", "false"):
            result[key] = val.lower() == "true"
            continue
        result[key] = val
    return result


def _dump_simple_yaml(data: Dict[str, Any]) -> str:
    """Serialize a Python MVenv sidecar spec to clean deterministic YAML."""
    lines: List[str] = []
    for key, val in data.items():
        if val is None:
            continue
        if isinstance(val, bool):
            lines.append(f"{key}: {'true' if val else 'false'}")
        elif isinstance(val, list):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    s = str(item).replace('"', '\\"')
                    lines.append(f'  - "{s}"')
        else:
            s = str(val).replace('"', '\\"')
            lines.append(f'{key}: "{s}"')
    return "\n".join(lines) + "\n"


@dataclass
class MvenvProfileSpec:
    """Python-specific shared MVenv sidecar specification (`mvenvs/<name>.yaml`)."""

    name: str
    version: str = "1.0.0"
    description: str = ""
    python_version: Optional[str] = None
    preferred_python: Optional[str] = None
    sovereign: bool = True
    constraints: List[str] = field(default_factory=list)
    packages: List[str] = field(default_factory=list)
    smoke_imports: List[str] = field(default_factory=list)
    compatible_apps: List[str] = field(default_factory=list)
    updated_at: Optional[str] = None
    spec_uri: str = ""
    sha256: str = ""

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MvenvProfileSpec":
        name = validate_identifier(str(data.get("name") or ""), "mvenv name")
        return cls(
            name=name,
            version=str(data.get("version") or "1.0.0").strip(),
            description=str(data.get("description") or ""),
            python_version=(
                str(data.get("pythonVersion") or data.get("python_version")).strip()
                if (data.get("pythonVersion") or data.get("python_version"))
                else None
            ),
            preferred_python=(
                str(data.get("preferredPython") or data.get("preferred_python")).strip()
                if (data.get("preferredPython") or data.get("preferred_python"))
                else None
            ),
            sovereign=bool(data.get("sovereign", True)),
            constraints=[str(c) for c in (data.get("constraints") or [])],
            packages=[str(p) for p in (data.get("packages") or [])],
            smoke_imports=[
                str(m).strip()
                for m in (
                    (
                        data.get("smokeImports")
                        if data.get("smokeImports") is not None
                        else data.get("smoke_imports")
                    )
                    or []
                )
                if str(m).strip()
            ],
            compatible_apps=[
                str(a) for a in (data.get("compatibleApps") or data.get("compatible_apps") or [])
            ],
            updated_at=(
                str(data.get("updatedAt") or data.get("updated_at")).strip()
                if (data.get("updatedAt") or data.get("updated_at"))
                else None
            ),
            spec_uri=str(data.get("specUri") or data.get("spec_uri") or f"mvenvs/{name}.yaml"),
            sha256=str(data.get("sha256") or ""),
        )

    @classmethod
    def from_yaml(cls, raw_yaml: str, *, default_name: Optional[str] = None) -> "MvenvProfileSpec":
        data = _parse_simple_yaml(raw_yaml)
        if default_name and not data.get("name"):
            data["name"] = default_name
        return cls.from_dict(data)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "name": self.name,
            "version": self.version,
            "sovereign": self.sovereign,
        }
        if self.description:
            payload["description"] = self.description
        if self.python_version:
            payload["pythonVersion"] = self.python_version
        if self.preferred_python:
            payload["preferredPython"] = self.preferred_python
        if self.constraints:
            payload["constraints"] = list(self.constraints)
        if self.packages:
            payload["packages"] = list(self.packages)
        if self.smoke_imports:
            payload["smokeImports"] = list(self.smoke_imports)
        if self.compatible_apps:
            payload["compatibleApps"] = list(self.compatible_apps)
        if self.updated_at:
            payload["updatedAt"] = self.updated_at
        return payload

    def to_yaml(self) -> str:
        return _dump_simple_yaml(self.to_dict())
