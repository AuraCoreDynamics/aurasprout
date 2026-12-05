"""Windows Sandbox demo & E2E verification harness for AuraSprout + AuraSeed."""

from aurasprout.demo.sandbox.catalog_host import DemoCatalogHost
from aurasprout.demo.sandbox.wsb import (
    SandboxInstanceRecord,
    SandboxLaunchSpec,
    SandboxSpawner,
    build_bootstrap_ps1,
    generate_wsb_xml,
)


def launch_demo_sandbox_gui(*args, **kwargs):  # type: ignore[no-untyped-def]
    """Launch the host-side Demo Sandbox & Git Catalog Console GUI."""
    from aurasprout.demo.sandbox.gui import launch_demo_sandbox_gui as _launch

    return _launch(*args, **kwargs)


__all__ = [
    "DemoCatalogHost",
    "SandboxInstanceRecord",
    "SandboxLaunchSpec",
    "SandboxSpawner",
    "build_bootstrap_ps1",
    "generate_wsb_xml",
    "launch_demo_sandbox_gui",
]
