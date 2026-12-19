"""AuraSprout canonical package.

Uses PEP 562 lazy re-exports for ``pip_audit`` symbols so importing ``aurasprout``
never triggers eager third-party imports or circular imports with ``catalog.manager``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__version__ = "0.4.0"

_LAZY_PIP_AUDIT_EXPORTS = frozenset(
    {
        "CancelToken",
        "PipAuditReport",
        "PipInstallFinding",
        "ProgressCallback",
        "RemovalBatchResult",
        "RemovalItemResult",
        "audit_shadow_installs",
        "remove_shadow_install",
        "remove_shadow_installs",
    }
)

if TYPE_CHECKING:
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


def __getattr__(name: str) -> Any:
    if name in _LAZY_PIP_AUDIT_EXPORTS:
        from aurasprout.installer import pip_audit as _pip_audit

        return getattr(_pip_audit, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(__all__))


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
