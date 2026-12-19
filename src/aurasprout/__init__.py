"""AuraSprout canonical package."""

__version__ = "0.4.0"

from aurasprout.installer.pip_audit import (
    CancelToken,
    PipAuditReport,
    PipInstallFinding,
    ProgressCallback,
    RemovalBatchResult,
    RemovalItemResult,
    audit_shadow_installs,
    remove_shadow_install,
    remove_shadow_installs,
)

__all__ = [
    "__version__",
    "CancelToken",
    "PipAuditReport",
    "PipInstallFinding",
    "ProgressCallback",
    "RemovalBatchResult",
    "RemovalItemResult",
    "audit_shadow_installs",
    "remove_shadow_install",
    "remove_shadow_installs",
]
