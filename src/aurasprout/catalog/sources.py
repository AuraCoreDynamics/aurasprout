"""Attached Catalog Sources Registry for AuraSprout."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from aurasprout.catalog.git_catalog import is_git_source
from aurasprout.contracts.paths import SproutPaths

_SCP_GIT_RE = re.compile(r"^[a-zA-Z0-9._-]+@[^:/\\]+:.+")
_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")

DEFAULT_PUBLIC_CATALOG_URL = "https://auracoredynamics.com/aurasprout/catalog"
DEFAULT_PUBLIC_CATALOG_LABEL = "AuraCore Public Catalog"
DEFAULT_GITHUB_CATALOG_URL = "https://github.com/AuraCoreDynamics/aurasprout-catalog"
DEFAULT_GITHUB_CATALOG_LABEL = "AuraCore GitHub Catalog"


class CatalogSourcesRegistry:
    """Manages client-attached HTTP/REST, Git, and local/shared-FS application catalogs."""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        paths: Optional[SproutPaths] = None,
        default_source_url: Optional[str] = None,
    ) -> None:
        resolved_paths = paths or SproutPaths()
        self.config_path = (
            Path(config_path).resolve() if config_path else resolved_paths.sources_file
        )
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        explicit_default = default_source_url or os.environ.get("AURASPROUT_DEFAULT_CATALOG")
        self._default_source = explicit_default or DEFAULT_PUBLIC_CATALOG_URL
        if not self.config_path.exists():
            if explicit_default:
                norm = self._normalize_source(explicit_default)
                self._save_sources(
                    [
                        {
                            "url": norm,
                            "label": "Default Catalog"
                            if norm != str(resolved_paths.catalog_dir)
                            else "Local User Catalog",
                            "isDefault": True,
                            "kind": self._infer_kind(norm),
                        }
                    ]
                )
            else:
                local_norm = self._normalize_source(str(resolved_paths.catalog_dir))
                public_norm = self._normalize_source(DEFAULT_PUBLIC_CATALOG_URL)
                github_norm = self._normalize_source(DEFAULT_GITHUB_CATALOG_URL)
                self._save_sources(
                    [
                        {
                            "url": public_norm,
                            "label": DEFAULT_PUBLIC_CATALOG_LABEL,
                            "isDefault": True,
                            "kind": "http",
                        },
                        {
                            "url": github_norm,
                            "label": DEFAULT_GITHUB_CATALOG_LABEL,
                            "isDefault": False,
                            "kind": "git",
                        },
                        {
                            "url": local_norm,
                            "label": "Local User Catalog",
                            "isDefault": False,
                            "kind": "local",
                        },
                    ]
                )

    @staticmethod
    def _normalize_source(source: str) -> str:
        s = (source or "").strip()
        if "#" in s and s.startswith(
            ("http://", "https://", "file://", "git://", "ssh://", "git+")
        ):
            base, frag = s.split("#", 1)
            return f"{base.rstrip('/')}#{frag.strip()}"
        if s.startswith(("http://", "https://", "file://", "git://", "ssh://", "git+")):
            return s.rstrip("/")
        if not _WIN_DRIVE_RE.match(s) and _SCP_GIT_RE.match(s):
            return s
        return str(Path(s).resolve())

    @staticmethod
    def _infer_kind(url: str) -> str:
        if is_git_source(url):
            return "git"
        if url.lower().startswith(("http://", "https://")):
            return "http"
        return "local"

    def _read_sources(self) -> List[Dict[str, Any]]:
        if not self.config_path.exists():
            return []
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        out: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            url = str(item.get("url", ""))
            entry: Dict[str, Any] = {
                "url": url,
                "label": str(item.get("label", url)),
                "isDefault": bool(item.get("isDefault", item.get("is_default", False))),
                "kind": str(item.get("kind") or self._infer_kind(url)),
            }
            if item.get("branch"):
                entry["branch"] = str(item["branch"])
            out.append(entry)
        return out

    def _save_sources(self, sources: List[Dict[str, Any]]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_name(f"{self.config_path.name}.tmp")
        tmp.write_text(json.dumps(sources, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    def list_sources(self) -> List[Dict[str, Any]]:
        return self._read_sources()

    def attach_source(
        self,
        url: str,
        label: Optional[str] = None,
        set_default: bool = False,
        branch: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm = self._normalize_source(url)
        resolved_kind = str(kind or self._infer_kind(norm))
        sources = self._read_sources()
        for item in sources:
            if self._normalize_source(item["url"]) == norm:
                if label:
                    item["label"] = label
                item["kind"] = resolved_kind
                if branch:
                    item["branch"] = branch
                if set_default:
                    for other in sources:
                        other["isDefault"] = False
                    item["isDefault"] = True
                self._save_sources(sources)
                return item

        if set_default:
            for other in sources:
                other["isDefault"] = False

        entry: Dict[str, Any] = {
            "url": norm,
            "label": label or norm,
            "isDefault": bool(set_default or len(sources) == 0),
            "kind": resolved_kind,
        }
        if branch:
            entry["branch"] = branch
        sources.append(entry)
        self._save_sources(sources)
        return entry

    def remove_source(self, url: str) -> bool:
        norm = self._normalize_source(url)
        sources = self._read_sources()
        remaining = [s for s in sources if self._normalize_source(s["url"]) != norm]
        if len(remaining) == len(sources):
            return False
        if remaining and not any(s.get("isDefault") for s in remaining):
            remaining[0]["isDefault"] = True
        self._save_sources(remaining)
        return True

    def get_default_source(self) -> Optional[str]:
        sources = self._read_sources()
        for s in sources:
            if s.get("isDefault"):
                return str(s["url"])
        return sources[0]["url"] if sources else None
