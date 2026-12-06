"""Git-backed catalog synchronization, pull, commit, and push helpers for AuraSprout."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aurasprout.contracts.paths import validate_within_root, windowless_creationflags

_SCP_GIT_RE = re.compile(r"^[a-zA-Z0-9._-]+@[^:/\\]+:.+")
_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")


@dataclass
class GitSyncResult:
    """Result of a Git catalog clone, pull, or push operation."""

    repo_dir: Path
    remote_url: str
    branch: str
    commit_sha: str
    action: str
    changed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "repoDir": str(self.repo_dir),
            "remoteUrl": self.remote_url,
            "branch": self.branch,
            "commitSha": self.commit_sha,
            "action": self.action,
            "changed": self.changed,
        }


def _validate_git_arg(value: str, label: str = "value") -> str:
    cleaned = (value or "").strip()
    if not cleaned or "\x00" in cleaned or cleaned.startswith("-"):
        raise ValueError(f"Unsafe or invalid Git {label}: {value!r}")
    return cleaned


def is_local_git_repo(path: Path) -> bool:
    """Return True if *path* is an existing local git worktree or bare git repository."""
    if not path.is_dir():
        return False
    if (path / ".git").exists():
        return True
    return (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir()


def parse_git_source(source: str, branch: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Strip optional `git+` prefix and `#<ref>` fragment, returning `(remote_url, branch)`."""
    raw = _validate_git_arg(source, "source")
    parsed_branch = _validate_git_arg(branch, "branch") if branch else None

    if "#" in raw:
        url_part, frag = raw.split("#", 1)
        raw = _validate_git_arg(url_part, "source URL")
        if frag.strip() and not parsed_branch:
            parsed_branch = _validate_git_arg(frag, "branch")

    if raw.startswith("git+"):
        raw = _validate_git_arg(raw[4:], "source URL")

    return raw, parsed_branch


def is_git_source(source: str) -> bool:
    """Detect whether a catalog source string points to a Git repository."""
    s = (source or "").strip()
    if not s or s.startswith("-"):
        return False

    raw = s.split("#", 1)[0].strip()
    if raw.startswith("git+"):
        return True
    lower = raw.lower()
    if lower.startswith(("git://", "ssh://")):
        return True
    if not _WIN_DRIVE_RE.match(raw) and _SCP_GIT_RE.match(raw):
        return True
    if lower.startswith(("http://", "https://", "file://")):
        trimmed = lower.rstrip("/")
        if trimmed.endswith(".git"):
            return True
        if lower.startswith("file://"):
            local_candidate = _file_url_to_path(raw)
            if local_candidate is not None and is_local_git_repo(local_candidate):
                return True
        return False

    try:
        candidate = Path(raw).expanduser().resolve()
    except OSError:
        return False
    return is_local_git_repo(candidate)


def _file_url_to_path(url: str) -> Optional[Path]:
    import urllib.parse

    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "file":
        return None
    raw_path = urllib.parse.unquote(parsed.path or "")
    if re.match(r"^/[a-zA-Z]:", raw_path):
        raw_path = raw_path[1:]
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return Path(f"//{parsed.netloc}{raw_path}")
    return Path(raw_path).resolve()


def _run_git_raw(
    args: List[str],
    *,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=timeout,
        env=env,
        creationflags=windowless_creationflags(),
    )


def _run_git(
    args: List[str],
    *,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    proc = _run_git_raw(args, cwd=cwd, timeout=timeout)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or f"git {' '.join(args)} failed").strip()
        raise RuntimeError(f"Git command failed ({proc.returncode}): {msg}")
    return proc


def _head_sha(repo_dir: Path, timeout: float = 15.0) -> str:
    try:
        res = _run_git(["rev-parse", "HEAD"], cwd=repo_dir, timeout=timeout)
        return res.stdout.strip()
    except RuntimeError:
        return ""


def _current_branch(repo_dir: Path, timeout: float = 15.0) -> str:
    try:
        res = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir, timeout=timeout)
        name = res.stdout.strip()
        return name if name and name != "HEAD" else ""
    except RuntimeError:
        return ""


def _ensure_origin_remote(repo_dir: Path, remote_url: str, timeout: float = 15.0) -> None:
    safe_url = _validate_git_arg(remote_url, "remote URL")
    remotes = _run_git(["remote"], cwd=repo_dir, timeout=timeout).stdout.splitlines()
    if "origin" in remotes:
        existing = _run_git(
            ["remote", "get-url", "origin"], cwd=repo_dir, timeout=timeout
        ).stdout.strip()
        if existing != safe_url:
            _run_git(["remote", "set-url", "origin", "--", safe_url], cwd=repo_dir, timeout=timeout)
    else:
        _run_git(["remote", "add", "origin", "--", safe_url], cwd=repo_dir, timeout=timeout)


def _default_git_identity(repo_dir: Path, timeout: float = 15.0) -> None:
    for key, fallback in (
        ("user.name", "AuraSprout Catalog"),
        ("user.email", "catalog@aurasprout.local"),
    ):
        proc = _run_git_raw(["config", "--get", key], cwd=repo_dir, timeout=timeout)
        if proc.returncode != 0 or not proc.stdout.strip():
            _run_git(["config", key, fallback], cwd=repo_dir, timeout=timeout)


def _remote_has_any_refs(repo_dir: Path, timeout: float = 15.0) -> bool:
    proc = _run_git_raw(
        ["for-each-ref", "--count=1", "refs/remotes/origin"],
        cwd=repo_dir,
        timeout=timeout,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def git_repo_status(repo_dir: Path, timeout: float = 15.0) -> Dict[str, Any]:
    """Return local/remote status for a Git working tree (dirty, ahead count, branch, HEAD)."""
    target = Path(repo_dir).resolve()
    if not (target / ".git").is_dir():
        return {
            "isGit": False,
            "dirty": False,
            "ahead": 0,
            "branch": "",
            "commitSha": "",
            "remoteUrl": "",
        }
    branch = _current_branch(target, timeout=timeout)
    head = _head_sha(target, timeout=timeout)
    dirty_proc = _run_git_raw(["status", "--porcelain"], cwd=target, timeout=timeout)
    dirty = bool(dirty_proc.stdout.strip()) if dirty_proc.returncode == 0 else False
    remote_url = ""
    rem_proc = _run_git_raw(["remote", "get-url", "origin"], cwd=target, timeout=timeout)
    if rem_proc.returncode == 0:
        remote_url = rem_proc.stdout.strip()
    ahead = 0
    if branch and head:
        chk = _run_git_raw(["rev-list", "--count", f"origin/{branch}..HEAD"], cwd=target, timeout=timeout)
        if chk.returncode == 0 and chk.stdout.strip().isdigit():
            ahead = int(chk.stdout.strip())
        elif not _remote_has_any_refs(target, timeout=timeout):
            ahead = 1
    return {
        "isGit": True,
        "dirty": dirty,
        "ahead": ahead,
        "branch": branch,
        "commitSha": head,
        "remoteUrl": remote_url,
    }


def git_checkout_dir_for(source: str, cache_root: Path, *, branch: Optional[str] = None) -> Path:
    """Return deterministic cache/work checkout directory for *source* + *branch*."""
    remote_url, target_branch = parse_git_source(source, branch=branch)
    root = Path(cache_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key_material = f"{remote_url}#{target_branch or ''}".encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    return validate_within_root(root, digest)


def ls_remote_refs(git_url: str, timeout: float = 30.0) -> Dict[str, str]:
    """Query remote heads and tags via `git ls-remote` without mutating any catalog/checkout."""
    remote_url, _ = parse_git_source(git_url)
    proc = _run_git(["ls-remote", "--heads", "--tags", remote_url], timeout=timeout)
    refs: Dict[str, str] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            sha, ref_name = parts
            refs[ref_name] = sha
    return refs


def read_git_head_info(repo_dir: Path, timeout: float = 15.0) -> Dict[str, str]:
    """Return local branch and HEAD SHA for a directory inside a Git repo (empty values if none)."""
    target = Path(repo_dir).resolve()
    if not is_local_git_repo(target) and not (target / ".git").exists():
        # Walk up to check parent repo when subdir inside monorepo
        probe = _run_git_raw(["rev-parse", "--is-inside-work-tree"], cwd=target, timeout=timeout)
        if probe.returncode != 0 or probe.stdout.strip().lower() != "true":
            return {"remoteUrl": "", "branch": "", "commitSha": ""}
    sha = _head_sha(target, timeout=timeout)
    branch = _current_branch(target, timeout=timeout)
    remote = _run_git_raw(["remote", "get-url", "origin"], cwd=target, timeout=timeout)
    return {
        "remoteUrl": remote.stdout.strip() if remote.returncode == 0 else "",
        "branch": branch,
        "commitSha": sha,
    }


def clone_or_update_git_app(
    git_url: str,
    dest_dir: Path,
    *,
    ref: Optional[str] = None,
    commit_sha: Optional[str] = None,
    pin_commit: bool = False,
    timeout: float = 120.0,
) -> GitSyncResult:
    """Clone or update an app Git repository into *dest_dir* (branch-tracking or commit-pinned)."""
    remote_url, target_ref = parse_git_source(git_url, branch=ref)
    pinned_sha = _validate_git_arg(commit_sha, "commitSha") if commit_sha else None
    target = Path(dest_dir).resolve()

    def _checkout_pinned(repo_dir: Path, sha: str) -> str:
        chk_obj = _run_git_raw(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, timeout=15.0)
        if chk_obj.returncode != 0:
            fetch_sha = _run_git_raw(["fetch", "origin", sha], cwd=repo_dir, timeout=timeout)
            if fetch_sha.returncode != 0:
                _run_git_raw(["fetch", "origin", "--tags"], cwd=repo_dir, timeout=timeout)
        chk_after = _run_git_raw(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, timeout=15.0)
        if chk_after.returncode != 0:
            raise RuntimeError(
                f"Pinned commit {sha} is unreachable on remote {remote_url!r} "
                f"(referenced branch {target_ref!r} may have been deleted)."
            )
        _run_git(["checkout", "--detach", sha], cwd=repo_dir, timeout=timeout)
        return _head_sha(repo_dir, timeout=15.0)

    if (target / ".git").is_dir():
        st = git_repo_status(target, timeout=min(timeout, 20.0))
        if st["dirty"]:
            raise RuntimeError(
                f"Editable checkout at {target} has uncommitted local changes; "
                "commit or stash them before updating."
            )
        _ensure_origin_remote(target, remote_url, timeout=min(timeout, 20.0))
        _run_git(["fetch", "origin", "--prune"], cwd=target, timeout=timeout)
        before_sha = _head_sha(target, timeout=15.0)
        if pin_commit and pinned_sha:
            after_sha = _checkout_pinned(target, pinned_sha)
            return GitSyncResult(
                repo_dir=target,
                remote_url=remote_url,
                branch=target_ref or "",
                commit_sha=after_sha,
                action="pull",
                changed=before_sha != after_sha,
            )
        resolved = (
            target_ref
            or _current_branch(target, timeout=15.0)
            or _remote_default_branch(target, timeout=15.0)
        )
        if resolved:
            chk_remote = _run_git_raw(
                ["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{resolved}"],
                cwd=target,
                timeout=15.0,
            )
            if chk_remote.returncode == 0:
                cur = _current_branch(target, timeout=15.0)
                if cur != resolved:
                    _run_git(["checkout", resolved], cwd=target, timeout=timeout)
                _run_git(["merge", "--ff-only", f"origin/{resolved}"], cwd=target, timeout=timeout)
            else:
                _run_git(["checkout", resolved], cwd=target, timeout=timeout)
        after_sha = _head_sha(target, timeout=15.0)
        return GitSyncResult(
            repo_dir=target,
            remote_url=remote_url,
            branch=resolved or _current_branch(target, timeout=15.0),
            commit_sha=after_sha,
            action="pull",
            changed=before_sha != after_sha,
        )

    if target.exists():
        if any(target.iterdir()):
            raise RuntimeError(
                f"Target checkout directory {target} already exists and is not a Git repository."
            )
    else:
        target.parent.mkdir(parents=True, exist_ok=True)

    clone_args = ["clone"]
    if target_ref and not (pin_commit and pinned_sha):
        clone_args.extend(["--branch", target_ref])
    clone_args.extend(["--", remote_url, str(target)])
    try:
        _run_git(clone_args, timeout=timeout)
    except RuntimeError:
        if not target_ref:
            raise
        if target.exists():
            import shutil

            shutil.rmtree(target, ignore_errors=True)
        _run_git(["clone", "--", remote_url, str(target)], timeout=timeout)
        if not (pin_commit and pinned_sha):
            _run_git(["checkout", target_ref], cwd=target, timeout=timeout)

    if pin_commit and pinned_sha:
        sha = _checkout_pinned(target, pinned_sha)
        return GitSyncResult(
            repo_dir=target,
            remote_url=remote_url,
            branch=target_ref or "",
            commit_sha=sha,
            action="clone",
            changed=True,
        )

    active_branch = target_ref or _current_branch(target, timeout=15.0)
    return GitSyncResult(
        repo_dir=target,
        remote_url=remote_url,
        branch=active_branch,
        commit_sha=_head_sha(target, timeout=15.0),
        action="clone",
        changed=True,
    )


def _remote_default_branch(repo_dir: Path, timeout: float = 15.0) -> str:
    proc = _run_git_raw(
        ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        cwd=repo_dir,
        timeout=timeout,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        ref = proc.stdout.strip()
        if ref.startswith("origin/"):
            return ref[len("origin/") :]
        return ref
    for candidate in ("main", "master"):
        chk = _run_git_raw(
            ["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{candidate}"],
            cwd=repo_dir,
            timeout=timeout,
        )
        if chk.returncode == 0:
            return candidate
    return ""


def sync_git_checkout(
    source: str,
    cache_root: Path,
    *,
    branch: Optional[str] = None,
    refresh: bool = True,
    timeout: float = 60.0,
) -> GitSyncResult:
    """Clone or update a cached checkout of *source* under *cache_root*."""
    remote_url, target_branch = parse_git_source(source, branch=branch)
    root = Path(cache_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key_material = f"{remote_url}#{target_branch or ''}".encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    checkout_dir = validate_within_root(root, digest)

    if not (checkout_dir / ".git").is_dir():
        if checkout_dir.exists():
            # Recover cleanly if directory exists without .git
            import shutil

            shutil.rmtree(checkout_dir, ignore_errors=True)
        clone_args = ["clone"]
        if target_branch:
            clone_args.extend(["--branch", target_branch])
        clone_args.extend(["--", remote_url, str(checkout_dir)])
        _run_git(clone_args, timeout=timeout)
        active_branch = target_branch or _current_branch(checkout_dir, timeout=timeout)
        return GitSyncResult(
            repo_dir=checkout_dir,
            remote_url=remote_url,
            branch=active_branch,
            commit_sha=_head_sha(checkout_dir, timeout=timeout),
            action="clone",
            changed=True,
        )

    before_sha = _head_sha(checkout_dir, timeout=timeout)
    if not refresh:
        return GitSyncResult(
            repo_dir=checkout_dir,
            remote_url=remote_url,
            branch=target_branch or _current_branch(checkout_dir, timeout=timeout),
            commit_sha=before_sha,
            action="cached",
            changed=False,
        )

    _ensure_origin_remote(checkout_dir, remote_url, timeout=timeout)
    _run_git(["fetch", "origin", "--prune"], cwd=checkout_dir, timeout=timeout)

    if not _remote_has_any_refs(checkout_dir, timeout=timeout):
        return GitSyncResult(
            repo_dir=checkout_dir,
            remote_url=remote_url,
            branch=target_branch or _current_branch(checkout_dir, timeout=timeout) or "main",
            commit_sha=before_sha,
            action="fetch",
            changed=False,
        )

    resolved_branch = (
        target_branch
        or _current_branch(checkout_dir, timeout=timeout)
        or _remote_default_branch(checkout_dir, timeout=timeout)
    )
    if resolved_branch:
        target_ref = f"origin/{resolved_branch}"
        chk = _run_git_raw(
            ["show-ref", "--verify", "--quiet", f"refs/remotes/{target_ref}"],
            cwd=checkout_dir,
            timeout=timeout,
        )
        if chk.returncode == 0:
            _run_git(
                ["checkout", "-B", resolved_branch, target_ref], cwd=checkout_dir, timeout=timeout
            )
            _run_git(["reset", "--hard", target_ref], cwd=checkout_dir, timeout=timeout)
        else:
            _run_git(["fetch", "origin", resolved_branch], cwd=checkout_dir, timeout=timeout)
            _run_git(
                ["checkout", "-B", resolved_branch, "FETCH_HEAD"], cwd=checkout_dir, timeout=timeout
            )
            _run_git(["reset", "--hard", "FETCH_HEAD"], cwd=checkout_dir, timeout=timeout)
    else:
        _run_git(["reset", "--hard", "FETCH_HEAD"], cwd=checkout_dir, timeout=timeout)

    after_sha = _head_sha(checkout_dir, timeout=timeout)
    return GitSyncResult(
        repo_dir=checkout_dir,
        remote_url=remote_url,
        branch=resolved_branch or _current_branch(checkout_dir, timeout=timeout),
        commit_sha=after_sha,
        action="fetch",
        changed=before_sha != after_sha,
    )


def pull_git_repo(
    repo_dir: Path,
    *,
    remote_url: Optional[str] = None,
    branch: Optional[str] = None,
    timeout: float = 60.0,
) -> GitSyncResult:
    """Initialize (if needed), fetch, and fast-forward/checkout *repo_dir* from *remote_url* or `origin`."""
    target = Path(repo_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    parsed_url: Optional[str] = None
    parsed_branch = _validate_git_arg(branch, "branch") if branch else None
    if remote_url:
        parsed_url, frag_branch = parse_git_source(remote_url, branch=parsed_branch)
        parsed_branch = frag_branch or parsed_branch

    had_git = (target / ".git").is_dir()
    if not had_git:
        if not parsed_url:
            raise ValueError(
                f"Directory {target} is not a Git repository and no remote URL was provided"
            )
        _run_git(["init"], cwd=target, timeout=timeout)

    if parsed_url:
        _ensure_origin_remote(target, parsed_url, timeout=timeout)
    else:
        parsed_url = _run_git(
            ["remote", "get-url", "origin"], cwd=target, timeout=timeout
        ).stdout.strip()

    before_sha = _head_sha(target, timeout=timeout)
    _run_git(["fetch", "origin", "--prune"], cwd=target, timeout=timeout)

    if not _remote_has_any_refs(target, timeout=timeout):
        resolved_branch = parsed_branch or _current_branch(target, timeout=timeout) or "main"
        if not before_sha and _current_branch(target, timeout=timeout) != resolved_branch:
            _run_git(["checkout", "-B", resolved_branch], cwd=target, timeout=timeout)
        return GitSyncResult(
            repo_dir=target,
            remote_url=parsed_url,
            branch=resolved_branch,
            commit_sha=before_sha,
            action="clone" if not had_git else "pull",
            changed=False,
        )

    resolved_branch = (
        parsed_branch
        or _current_branch(target, timeout=timeout)
        or _remote_default_branch(target, timeout=timeout)
    )
    if resolved_branch:
        target_ref = f"origin/{resolved_branch}"
        chk = _run_git_raw(
            ["show-ref", "--verify", "--quiet", f"refs/remotes/{target_ref}"],
            cwd=target,
            timeout=timeout,
        )
        ref_to_checkout = target_ref if chk.returncode == 0 else "FETCH_HEAD"
        if chk.returncode != 0:
            _run_git(["fetch", "origin", resolved_branch], cwd=target, timeout=timeout)
        if not had_git or not before_sha:
            _run_git(
                ["checkout", "-f", "-B", resolved_branch, ref_to_checkout],
                cwd=target,
                timeout=timeout,
            )
        else:
            _run_git(["checkout", resolved_branch], cwd=target, timeout=timeout)
            _run_git(["merge", "--ff-only", ref_to_checkout], cwd=target, timeout=timeout)
    elif before_sha:
        _run_git(["merge", "--ff-only", "FETCH_HEAD"], cwd=target, timeout=timeout)
    else:
        _run_git(["checkout", "-f", "FETCH_HEAD"], cwd=target, timeout=timeout)

    after_sha = _head_sha(target, timeout=timeout)
    return GitSyncResult(
        repo_dir=target,
        remote_url=parsed_url,
        branch=resolved_branch or _current_branch(target, timeout=timeout),
        commit_sha=after_sha,
        action="clone" if not had_git else "pull",
        changed=before_sha != after_sha,
    )


def push_git_repo(
    repo_dir: Path,
    *,
    remote_url: Optional[str] = None,
    branch: Optional[str] = None,
    commit_message: Optional[str] = None,
    timeout: float = 60.0,
) -> GitSyncResult:
    """Stage, commit (if dirty), and push catalog changes from *repo_dir*."""
    target = Path(repo_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    parsed_url: Optional[str] = None
    parsed_branch = _validate_git_arg(branch, "branch") if branch else None
    if remote_url:
        parsed_url, frag_branch = parse_git_source(remote_url, branch=parsed_branch)
        parsed_branch = frag_branch or parsed_branch

    if not (target / ".git").is_dir():
        if not parsed_url:
            raise ValueError(
                f"Directory {target} is not a Git repository and no remote URL was provided"
            )
        _run_git(["init"], cwd=target, timeout=timeout)

    if parsed_url:
        _ensure_origin_remote(target, parsed_url, timeout=timeout)
    else:
        parsed_url = _run_git(
            ["remote", "get-url", "origin"], cwd=target, timeout=timeout
        ).stdout.strip()

    _default_git_identity(target, timeout=timeout)
    _run_git(["add", "-A"], cwd=target, timeout=timeout)
    status_out = _run_git(["status", "--porcelain"], cwd=target, timeout=timeout).stdout.strip()

    resolved_branch = parsed_branch or _current_branch(target, timeout=timeout) or "main"
    committed = False
    if status_out:
        msg = (commit_message or "chore(catalog): update AuraSprout catalog").strip()
        if (
            not _head_sha(target, timeout=timeout)
            and _current_branch(target, timeout=timeout) != resolved_branch
        ):
            _run_git(["checkout", "-B", resolved_branch], cwd=target, timeout=timeout)
        _run_git(["commit", "-m", msg], cwd=target, timeout=timeout)
        committed = True

    active_branch = _current_branch(target, timeout=timeout) or resolved_branch
    _run_git(
        ["push", "-u", "origin", f"HEAD:refs/heads/{active_branch}"], cwd=target, timeout=timeout
    )
    return GitSyncResult(
        repo_dir=target,
        remote_url=parsed_url,
        branch=active_branch,
        commit_sha=_head_sha(target, timeout=timeout),
        action="push",
        changed=committed,
    )
