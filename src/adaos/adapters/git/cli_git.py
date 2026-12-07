# src\adaos\adapters\git\cli_git.py
from __future__ import annotations
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
import logging
from typing import Any, Iterator, Optional, Final, Sequence, Union
from adaos.ports.git import GitClient
from adaos.adapters.git.process import run_bounded_git


class GitError(RuntimeError): ...


StrOrPath = Union[str, Path]

_log = logging.getLogger(__name__)
_REPO_LOCKS: dict[str, threading.RLock] = {}
_REPO_LOCKS_GUARD = threading.Lock()
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")


def _git_command_timeout_s() -> float:
    try:
        return max(1.0, float(str(os.getenv("ADAOS_GIT_COMMAND_TIMEOUT_S") or "90").strip()))
    except Exception:
        return 90.0


def _git_repo_lock_timeout_s() -> float:
    try:
        return max(1.0, float(str(os.getenv("ADAOS_GIT_REPO_LOCK_TIMEOUT_S") or "120").strip()))
    except Exception:
        return 120.0


def _git_index_lock_stale_after_s() -> float:
    try:
        return max(1.0, float(str(os.getenv("ADAOS_GIT_INDEX_LOCK_STALE_AFTER_S") or "30").strip()))
    except Exception:
        return 30.0


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path)
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _REPO_LOCKS[key] = lock
        return lock


def _git_dir_for_lock(cwd: StrOrPath) -> Path:
    root = Path(cwd)
    dotgit = root / ".git"
    if dotgit.is_dir():
        return dotgit
    if dotgit.is_file():
        try:
            raw = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            raw = ""
        prefix = "gitdir:"
        if raw.lower().startswith(prefix):
            target = raw[len(prefix) :].strip()
            git_dir = Path(target)
            if not git_dir.is_absolute():
                git_dir = root / git_dir
            return git_dir
    return dotgit


def _git_lock_path(cwd: StrOrPath) -> Path:
    root = Path(cwd)
    dotgit = root / ".git"
    if dotgit.exists():
        return _git_dir_for_lock(cwd) / "adaos.lock"
    return root.parent / f".{root.name}.adaos.git.lock"


@contextmanager
def _cross_process_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    timeout_s = _git_repo_lock_timeout_s()
    started = time.monotonic()
    with path.open("a+b") as fh:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() - started >= timeout_s:
                        raise GitError(f"timed out waiting for AdaOS git repo lock {path}")
                    time.sleep(0.1)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            return

        try:
            import fcntl
        except Exception:
            yield
            return

        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() - started >= timeout_s:
                    raise GitError(f"timed out waiting for AdaOS git repo lock {path}")
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def _git_repo_lock(cwd: Optional[StrOrPath]) -> Iterator[None]:
    if cwd is None:
        yield
        return
    try:
        lock_path = _git_lock_path(cwd).resolve()
    except Exception:
        lock_path = _git_lock_path(cwd).absolute()
    thread_lock = _thread_lock_for(lock_path)
    with thread_lock:
        with _cross_process_lock(lock_path):
            yield


def _git_index_lock_path(cwd: StrOrPath) -> Path:
    return _git_dir_for_lock(cwd) / "index.lock"


def _is_index_lock_error(details: str) -> bool:
    lowered = (details or "").lower()
    return "index.lock" in lowered and ("unable to create" in lowered or "file exists" in lowered)


def _is_corrupt_index_error(details: str) -> bool:
    lowered = (details or "").lower()
    return ".git/index" in lowered and (
        "index file smaller than expected" in lowered
        or "index file corrupt" in lowered
        or "bad index file sha1 signature" in lowered
        or "bad signature" in lowered
    )


def _clear_stale_workspace_index_lock(cwd: Optional[StrOrPath], details: str) -> bool:
    if cwd is None or not _is_index_lock_error(details) or not _is_adaos_workspace_repo(cwd):
        return False
    lock_path = _git_index_lock_path(cwd)
    stale_after_s = _git_index_lock_stale_after_s()
    deadline = time.monotonic() + stale_after_s
    while lock_path.exists():
        try:
            age_s = time.time() - lock_path.stat().st_mtime
        except OSError:
            return False
        if age_s >= stale_after_s:
            try:
                lock_path.unlink()
                _log.warning("removed stale git index.lock repo=%s lock=%s age_s=%.1f", str(Path(cwd)), lock_path, age_s)
                return True
            except OSError as exc:
                _log.warning("failed to remove stale git index.lock repo=%s lock=%s err=%s", str(Path(cwd)), lock_path, exc)
                return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def _rebuild_workspace_index(cwd: Optional[StrOrPath], details: str) -> bool:
    if cwd is None or not _is_corrupt_index_error(details) or not _is_adaos_workspace_repo(cwd):
        return False
    git_dir = _git_dir_for_lock(cwd)
    index_path = git_dir / "index"
    lock_path = git_dir / "index.lock"
    for path in (lock_path, index_path):
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            _log.warning("failed to remove corrupt git index artifact repo=%s path=%s err=%s", str(Path(cwd)), path, exc)
            return False
    timeout_s = _git_command_timeout_s()
    try:
        proc = run_bounded_git(
            ["git", "reset", "--mixed", "HEAD"],
            cwd=str(Path(cwd)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            bind_repository=True,
        )
    except subprocess.TimeoutExpired as exc:
        _log.warning("git index rebuild timed out repo=%s timeout_s=%.1f", str(Path(cwd)), timeout_s)
        raise GitError(f"git reset --mixed HEAD timed out after {timeout_s:.1f}s cwd={cwd}") from exc
    if proc.returncode != 0:
        details = proc.stderr.strip() or proc.stdout.strip()
        _log.warning("git index rebuild failed repo=%s err=%s", str(Path(cwd)), details)
        return False
    _log.warning("rebuilt corrupt git index repo=%s", str(Path(cwd)))
    return True


def _run_git(args: list[str], cwd: Optional[StrOrPath] = None) -> str:
    if cwd is not None:
        cwd = str(Path(cwd))  # единая точка приведения к str
    timeout_s = _git_command_timeout_s()
    with _git_repo_lock(cwd):
        try:
            p = run_bounded_git(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                bind_repository=cwd is not None,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {' '.join(args)} timed out after {timeout_s:.1f}s cwd={cwd or '-'}") from exc
        if p.returncode != 0:
            stderr = p.stderr.strip()
            stdout = p.stdout.strip()
            details = stderr
            if stdout:
                details = f"{details}\n{stdout}".strip()
            if _clear_stale_workspace_index_lock(cwd, details):
                try:
                    p = run_bounded_git(
                        ["git", *args],
                        cwd=cwd,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_s,
                        bind_repository=cwd is not None,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise GitError(f"git {' '.join(args)} timed out after {timeout_s:.1f}s cwd={cwd or '-'}") from exc
            if p.returncode != 0:
                stderr = p.stderr.strip()
                stdout = p.stdout.strip()
                details = stderr
                if stdout:
                    details = f"{details}\n{stdout}".strip()
                if _rebuild_workspace_index(cwd, details):
                    try:
                        p = run_bounded_git(
                            ["git", *args],
                            cwd=cwd,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=timeout_s,
                            bind_repository=cwd is not None,
                        )
                    except subprocess.TimeoutExpired as exc:
                        raise GitError(f"git {' '.join(args)} timed out after {timeout_s:.1f}s cwd={cwd or '-'}") from exc
    # TODO Проверить, git нет, но папка не пустая. Вместо операции c git даем дружественную ошибку
    # destination path 'C:\git\MUIV\adaos_test\adaos\.adaos_1\workspace' already exists and is not an empty directory
    if p.returncode != 0:
        stderr = p.stderr.strip()
        stdout = p.stdout.strip()
        details = stderr
        if stdout:
            details = f"{details}\n{stdout}".strip()
        raise GitError(f"git {' '.join(args)} failed: {details}")
    return p.stdout.strip()


def _safe_git(dir: StrOrPath, args: list[str]) -> Optional[str]:
    try:
        return _run_git(args, cwd=dir).strip()
    except Exception:
        return None


def _is_adaos_workspace_repo(dir: StrOrPath) -> bool:
    """
    Guardrail: only apply auto-reconciliation to the AdaOS workspace monorepo.

    The original incident happens on "/root/adaos/.adaos/workspace" where
    operational code expects the worktree to be fully materialized by sync.
    """
    try:
        p = Path(dir).resolve()
    except Exception:
        p = Path(dir)
    parts = [str(x).lower() for x in p.parts]
    if not parts:
        return False
    if parts[-1] != "workspace":
        return False
    return any(part == ".adaos" for part in parts)


def _git_path_exists(dir: StrOrPath, git_path: str) -> bool:
    resolved = _safe_git(dir, ["rev-parse", "--git-path", git_path])
    if not resolved:
        return False
    return Path(dir, resolved).exists()


def _rebase_in_progress(dir: StrOrPath) -> bool:
    return _git_path_exists(dir, "rebase-merge") or _git_path_exists(dir, "rebase-apply")


def _abort_rebase_if_needed(dir: StrOrPath) -> bool:
    if not _rebase_in_progress(dir):
        return False
    try:
        _run_git(["rebase", "--abort"], cwd=dir)
        return True
    except GitError as exc:
        _log.warning("git rebase abort failed repo=%s err=%s", str(Path(dir)), exc)
        return False


def _is_rebase_conflict_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "conflict (content)",
            "could not apply",
            "resolve all conflicts manually",
            "you have unmerged files",
            "fix them up in the work tree",
            "exiting because of an unresolved conflict",
        )
    )


def _format_rebase_push_conflict(exc: BaseException, *, aborted: bool) -> str:
    suffix = (
        "The interrupted rebase was aborted and the workspace is back at the local commit. "
        "Resolve the merge conflict or retry after the remote branch is reconciled."
        if aborted
        else "A merge conflict interrupted the rebase. Check the workspace before retrying."
    )
    return f"{exc}\n\n{suffix}"


def _truncate(text: str, *, limit: int = 12000) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n... (truncated)"


def _log_git_snapshot(dir: StrOrPath) -> None:
    repo_path = str(Path(dir))
    try:
        st = _run_git(["status"], cwd=dir)
        _log.warning("git snapshot repo=%s\n%s", repo_path, _truncate(st, limit=8000))
    except Exception as exc:
        _log.warning("git snapshot status failed repo=%s err=%s", repo_path, exc)
    try:
        lg = _run_git(["log", "--oneline", "--decorate", "-5"], cwd=dir)
        _log.warning("git snapshot log repo=%s\n%s", repo_path, _truncate(lg, limit=8000))
    except Exception as exc:
        _log.warning("git snapshot log failed repo=%s err=%s", repo_path, exc)


def _log_git_replacement_diff(dir: StrOrPath, *, target_ref: str) -> None:
    """
    Emit a best-effort diff that shows what will change if we hard-reset to target_ref.
    """
    repo_path = str(Path(dir))
    head = _safe_git(dir, ["rev-parse", "HEAD"]) or ""
    target = _safe_git(dir, ["rev-parse", target_ref]) or ""
    if head and target:
        _log.warning("git reconcile reset repo=%s from=%s to=%s", repo_path, head[:12], target[:12])
    try:
        lr = _run_git(["log", "--oneline", "--left-right", "--cherry", f"HEAD...{target_ref}"], cwd=dir)
        if lr.strip():
            _log.warning("git reconcile commits repo=%s\n%s", repo_path, _truncate(lr, limit=12000))
    except Exception as exc:
        _log.warning("git reconcile commits failed repo=%s err=%s", repo_path, exc)
    for args, title in (
        (["diff", "--stat", f"HEAD..{target_ref}"], "git reconcile diff --stat"),
        (["diff", "--name-status", f"HEAD..{target_ref}"], "git reconcile diff --name-status"),
        (["diff", f"HEAD..{target_ref}"], "git reconcile diff"),
    ):
        try:
            out = _run_git(args, cwd=dir)
            if out.strip():
                _log.warning("%s repo=%s\n%s", title, repo_path, _truncate(out))
        except Exception as exc:
            _log.warning("%s failed repo=%s err=%s", title, repo_path, exc)


def _format_divergence_hint(dir: StrOrPath) -> Optional[str]:
    """
    Best-effort explanation for non-fast-forward pulls.
    Returns None if we can't compute a helpful hint.
    """
    branch = _safe_git(dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    upstream = _safe_git(dir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    if not branch or not upstream:
        return None
    counts = _safe_git(dir, ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"])
    ahead = behind = None
    if counts:
        parts = counts.replace("\t", " ").split()
        if len(parts) >= 2:
            try:
                ahead = int(parts[0])
                behind = int(parts[1])
            except Exception:
                ahead = behind = None
    repo_path = str(Path(dir))
    lines: list[str] = [
        "Non fast-forward pull detected.",
        f"repo: {repo_path}",
        f"branch: {branch}",
        f"upstream: {upstream}",
    ]
    if ahead is not None and behind is not None:
        lines.append(f"ahead/behind: {ahead}/{behind}")
    lines += [
        "To resolve, choose ONE of:",
        f"  - Rebase (keeps linear history): git -C \"{repo_path}\" pull --rebase --autostash",
        f"  - Merge: git -C \"{repo_path}\" pull --no-rebase",
        f"  - Discard local commits (DANGEROUS): git -C \"{repo_path}\" reset --hard {upstream}",
    ]
    return "\n".join(lines)


def _ensure_origin_remote(dir: StrOrPath, url: str) -> None:
    # A failed get-url (lock, I/O, permissions) does not prove remote absence.
    # Read the names with errors intact, and tolerate only a verified same-URL
    # creation race with a writer outside our repository setup lock.
    if "origin" not in _run_git(["remote"], cwd=dir).splitlines():
        try:
            _run_git(["remote", "add", "origin", url], cwd=dir)
        except GitError:
            if _run_git(["remote", "get-url", "origin"], cwd=dir).strip() != str(url).strip():
                raise GitError("Origin remote changed during repository preparation") from None
        return
    current = _run_git(["remote", "get-url", "origin"], cwd=dir)
    if current.strip() != str(url).strip():
        _run_git(["remote", "set-url", "origin", url], cwd=dir)


def _pull_reset_target_ref(dir: StrOrPath) -> str:
    upstream = _safe_git(dir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    if upstream:
        return upstream
    branch = _safe_git(dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch and branch != "HEAD":
        return f"origin/{branch}"
    return "origin/main"


def _remote_from_ref(ref: str) -> str:
    token = str(ref or "").split("/", 1)[0].strip()
    return token or "origin"


def _append_exclude(dir: str, lines: list[str]) -> None:
    p = Path(dir) / ".git" / "info" / "exclude"
    existing = set()
    if p.exists():
        existing = set(p.read_text(encoding="utf-8").splitlines())
    merged = existing.union(lines)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(sorted(merged)) + "\n", encoding="utf-8")


def _sanitize_sparse_checkout_file(dir: StrOrPath) -> bool:
    sp = Path(dir) / ".git" / "info" / "sparse-checkout"
    if not sp.exists():
        return False
    try:
        lines = sp.read_text(encoding="utf-8").splitlines()
    except Exception:
        return False
    cleaned = [line for line in lines if not line.strip().startswith("--")]
    if cleaned == lines:
        return False
    content = "\n".join(cleaned)
    if content:
        content += "\n"
    sp.write_text(content, encoding="utf-8")
    _log.warning("git sparse-checkout patterns sanitized repo=%s removed_cli_flags=%s", str(Path(dir)), len(lines) - len(cleaned))
    return True


_SPARSE_OVERWRITE_RE = re.compile(
    r"Working tree file '([^']+)' would be overwritten by sparse checkout update"
)


def _sparse_checkout_overwrite_paths(message: str) -> list[str]:
    paths: list[str] = []
    for match in _SPARSE_OVERWRITE_RE.finditer(message or ""):
        rel = match.group(1).strip()
        if rel and rel not in paths:
            paths.append(rel)
    return paths


def _sparse_checkout_blocker_retry_limit() -> int:
    try:
        return max(1, int(str(os.getenv("ADAOS_SPARSE_CHECKOUT_BLOCKER_RETRIES") or "200").strip()))
    except Exception:
        return 200


def _remove_sparse_checkout_blockers(dir: StrOrPath, paths: Sequence[str]) -> list[str]:
    root = Path(dir).resolve()
    removed: list[str] = []
    for rel in paths:
        rel_path = Path(rel)
        if rel_path.is_absolute():
            continue
        target = (root / rel_path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            continue
        if target == root or ".git" in target.relative_to(root).parts:
            continue
        if not target.exists() and not target.is_symlink():
            continue
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed.append(rel.replace("\\", "/"))
    return removed


def _normalize_sparse_path(path: str) -> str:
    token = str(path or "").strip().replace("\\", "/")
    while token.startswith("./"):
        token = token[2:]
    token = token.lstrip("/")
    return token.rstrip("/")


def _dirty_paths_covered_by_sparse_request(dirty: Sequence[str], paths: Sequence[str]) -> bool:
    requested = [
        _normalize_sparse_path(path)
        for path in paths
        if str(path or "").strip() and not str(path or "").strip().startswith("!")
    ]
    requested = [path for path in requested if path]
    if not requested:
        return False
    for item in dirty:
        dirty_path = _normalize_sparse_path(str(item))
        if not dirty_path:
            return False
        if not any(dirty_path == root or dirty_path.startswith(f"{root}/") for root in requested):
            return False
    return True


def _status_lines(dir: StrOrPath) -> list[str]:
    out = _run_git(["status", "--porcelain"], cwd=dir)
    return [line.rstrip("\r\n") for line in out.splitlines() if line.strip()]


def _status_is_staged_deletions_only(lines: Sequence[str]) -> bool:
    return bool(lines) and all(line[:2] == "D " for line in lines)


def _status_payload(line: str) -> str:
    payload = line[3:] if len(line) > 3 and line[2] == " " else line[2:]
    payload = payload.strip()
    if " -> " in payload:
        payload = payload.split(" -> ", 1)[1].strip()
    return payload


def _status_staged_deletion_paths_if_safe(lines: Sequence[str]) -> list[str]:
    paths: list[str] = []
    for line in lines:
        if not line:
            continue
        if line.startswith("??"):
            continue
        index_status = line[0]
        if index_status == " ":
            continue
        if index_status != "D":
            return []
        path = _status_payload(line)
        if not path:
            return []
        paths.append(path)
    return paths


def _staged_deletion_restore_min_files() -> int:
    try:
        return max(1, int(str(os.getenv("ADAOS_STAGED_DELETION_RESTORE_MIN") or "20").strip()))
    except Exception:
        return 20


def _restore_staged_deletions_if_safe(dir: StrOrPath, *, context: str) -> bool:
    lines = _status_lines(dir)
    min_files = _staged_deletion_restore_min_files()
    if _status_is_staged_deletions_only(lines):
        if len(lines) < min_files:
            return False
        repo_path = str(Path(dir))
        _log.warning(
            "git %s found staged deletion-only workspace; restoring tracked files repo=%s files=%s threshold=%s",
            context,
            repo_path,
            len(lines),
            min_files,
        )
        _run_git(["reset", "--hard", "HEAD"], cwd=dir)
        return True
    deletion_paths = _status_staged_deletion_paths_if_safe(lines)
    if len(deletion_paths) < min_files:
        return False
    repo_path = str(Path(dir))
    _log.warning(
        "git %s found mass staged deletions; restoring tracked files repo=%s files=%s threshold=%s",
        context,
        repo_path,
        len(deletion_paths),
        min_files,
    )
    _run_git(["restore", "--staged", "--worktree", "--", *deletion_paths], cwd=dir)
    return True


class CliGitClient(GitClient):
    def __init__(self, depth: int = 1) -> None:
        self._depth: Final[int] = depth

    def ensure_repo(self, dir: StrOrPath, url: str, branch: Optional[str] = None) -> None:
        from adaos.services.mutation_lock import mutation_lock
        target = Path(dir).expanduser().resolve()
        # Stable across clone/init and later retries. Holding the per-command
        # Git lock across setup would deadlock nested _run_git on Windows.
        with mutation_lock(target.parent / f".{target.name}.adaos-setup.lock",
                timeout_s=_git_repo_lock_timeout_s()):
            self._ensure_repo(target, url, branch)

    def _ensure_repo(self, dir: StrOrPath, url: str, branch: Optional[str] = None) -> None:
        d = Path(dir)
        d.mkdir(parents=True, exist_ok=True)
        git_dir = d / ".git"
        # A failed/legacy sparse-add can leave only .git/info behind. Treat
        # that as an incomplete checkout and repair it in place instead of
        # assuming that any directory named .git is a usable repository.
        repo_ready = (git_dir / "HEAD").is_file() and (git_dir / "config").is_file()
        managed_repo_created = not repo_ready
        if not repo_ready:
            # Prefer clone into empty directory; if directory is non-empty, fall back to init+fetch
            try:
                args = ["-c", "core.autocrlf=false", "clone", "--config", "core.longpaths=true", url, str(d)]
                if self._depth > 0:
                    args += [f"--depth={self._depth}"]
                if branch:
                    args += ["--branch", branch]
                _run_git(args, cwd=None)
                try:
                    _run_git(["sparse-checkout", "init", "--cone"], cwd=str(d))
                except Exception:
                    pass
            except GitError:
                # Non-empty destination — initialize in place and attach remote
                _run_git(["init"], cwd=str(d))
                _run_git(["config", "core.autocrlf", "false"], cwd=str(d))
                _run_git(["config", "core.longpaths", "true"], cwd=str(d))
                _ensure_origin_remote(d, url)
                # Fetch and checkout the desired branch (or main)
                target_branch = branch or "main"
                try:
                    fetch_args = ["fetch", "--prune", "origin"]
                    if self._depth > 0:
                        fetch_args += [f"--depth={self._depth}"]
                    fetch_args += [target_branch]
                    _run_git(fetch_args, cwd=str(d))
                except GitError:
                    # try fetching all if branch-specific fetch failed
                    _run_git(["fetch", "--prune", "origin"], cwd=str(d))
                try:
                    _run_git(["checkout", "-B", target_branch, f"origin/{target_branch}"], cwd=str(d))
                except GitError:
                    # Last resort: checkout whatever HEAD points to
                    _run_git(["checkout", target_branch], cwd=str(d))
                try:
                    _run_git(["sparse-checkout", "init", "--cone"], cwd=str(d))
                except Exception:
                    pass
        if managed_repo_created and git_dir.exists():
            # Persist the clone-time setting for later sparse rehydration and
            # source verification. Existing repositories are left untouched:
            # changing their checkout filter after files exist can manufacture
            # a dirty worktree from line-ending conversions.
            _run_git(["config", "core.autocrlf", "false"], cwd=str(d))
        _append_exclude(
            dir,
            [
                "*.pyc",
                "__pycache__/",
                ".venv/",
                "state/",
                "cache/",
                "logs/",
                "skills/**/.skill_env.json",
                "scenarios/**/.skill_env.json",
            ],
        )
        if git_dir.exists():
            _ensure_origin_remote(d, url)
            if branch:
                current_branch = _safe_git(d, ["rev-parse", "--abbrev-ref", "HEAD"])
                if current_branch == branch:
                    remote_ref = f"origin/{branch}"
                    branch_refspec = (
                        f"+refs/heads/{branch}:refs/remotes/{remote_ref}"
                    )
                    fetch_specs = {
                        item.strip()
                        for item in _safe_git(
                            d,
                            ["config", "--get-all", "remote.origin.fetch"],
                        ).splitlines()
                        if item.strip()
                    }
                    if branch_refspec not in fetch_specs:
                        _run_git(
                            [
                                "config",
                                "--add",
                                "remote.origin.fetch",
                                branch_refspec,
                            ],
                            cwd=str(d),
                        )
                    try:
                        tracked_ref = f"refs/remotes/{remote_ref}"
                        if not _safe_git(
                            d,
                            ["rev-parse", "--verify", tracked_ref],
                        ):
                            _run_git(
                                ["fetch", "origin", branch],
                                cwd=str(d),
                            )
                        _run_git(
                            ["branch", "--set-upstream-to", remote_ref, branch],
                            cwd=str(d),
                        )
                    except GitError:
                        # Keep an existing local checkout usable while its remote
                        # branch is temporarily unavailable.
                        pass

    def align_to_remote_branch(
        self,
        dir: StrOrPath,
        *,
        remote: str = "origin",
        branch: str = "main",
        local_branch: Optional[str] = None,
    ) -> dict[str, str]:
        remote_name = str(remote or "").strip()
        branch_name = str(branch or "").strip().strip("/")
        if not _REMOTE_NAME_RE.fullmatch(remote_name):
            raise GitError(f"invalid git remote name: {remote_name or '-'}")
        if not _BRANCH_NAME_RE.fullmatch(branch_name) or ".." in branch_name or branch_name.endswith("."):
            raise GitError(f"invalid git branch name: {branch_name or '-'}")

        runtime_branch = str(local_branch or "").strip()
        if not runtime_branch:
            suffix = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{remote_name}-{branch_name}").strip("-.")
            runtime_branch = f"adaos/runtime-{suffix[:180]}"
        if not _BRANCH_NAME_RE.fullmatch(runtime_branch) or ".." in runtime_branch or runtime_branch.endswith("."):
            raise GitError(f"invalid local git branch name: {runtime_branch or '-'}")

        remote_ref = f"refs/remotes/{remote_name}/{branch_name}"
        remote_tracking = f"{remote_name}/{branch_name}"
        refspec = f"+refs/heads/{branch_name}:{remote_ref}"
        previous_branch = _safe_git(dir, ["rev-parse", "--abbrev-ref", "HEAD"]) or "HEAD"
        previous_revision = _safe_git(dir, ["rev-parse", "HEAD"]) or ""
        fetch_args = ["fetch", "--prune", remote_name]
        if self._depth > 0:
            fetch_args.append(f"--depth={self._depth}")
        fetch_args.append(refspec)
        _run_git(fetch_args, cwd=dir)
        _run_git(["rev-parse", "--verify", remote_ref], cwd=dir)
        _run_git(["checkout", "--force", "-B", runtime_branch, remote_ref], cwd=dir)
        # Production workspaces are derived materializations. Project releases
        # may leave files that do not exist in the registry revision anymore.
        _run_git(["clean", "-fd"], cwd=dir)
        _run_git(["branch", "--set-upstream-to", remote_tracking, runtime_branch], cwd=dir)
        revision = _run_git(["rev-parse", "HEAD"], cwd=dir)

        _log.info(
            "git aligned managed workspace branch repo=%s source=%s local=%s revision=%s previous=%s/%s",
            str(Path(dir)),
            remote_tracking,
            runtime_branch,
            revision,
            previous_branch,
            previous_revision,
        )
        return {
            "remote": remote_name,
            "branch": branch_name,
            "remote_ref": remote_tracking,
            "local_branch": runtime_branch,
            "revision": revision,
            "previous_branch": previous_branch,
            "previous_revision": previous_revision,
        }

    def pull(self, dir: StrOrPath) -> None:
        try:
            _run_git(["pull", "--ff-only"], cwd=dir)
        except GitError as exc:
            msg = str(exc)
            lowered = msg.lower()
            if "no tracking information for the current branch" in lowered or "set the remote as upstream" in lowered:
                branch = _safe_git(dir, ["rev-parse", "--abbrev-ref", "HEAD"])
                if branch and branch != "HEAD":
                    # repo was likely initialized via `git init` + `fetch` and lacks upstream config.
                    # Pull explicitly from origin/<branch> as a best-effort fix.
                    _run_git(["pull", "--ff-only", "origin", branch], cwd=dir)
                    return
            if "not possible to fast-forward" in lowered or "diverging branches" in lowered or "non-fast-forward" in lowered:
                # Auto-reconcile only for AdaOS workspace monorepo.
                if _is_adaos_workspace_repo(dir):
                    env_type = str(os.getenv("ENV_TYPE", "prod") or "prod").strip().lower()
                    repo_path = str(Path(dir))
                    if env_type == "dev":
                        # In dev, keep history by rebasing and autostashing, and log a snapshot for diagnostics.
                        _log.warning("git pull divergence detected; auto-rebasing (ENV_TYPE=dev) repo=%s", repo_path)
                        _log_git_snapshot(dir)
                        _run_git(["pull", "--rebase", "--autostash"], cwd=dir)
                        return
                    # In non-dev (prod/stage), prefer a deterministic state: reset to the configured upstream.
                    target_ref = _pull_reset_target_ref(dir)
                    _log.warning(
                        "git pull divergence detected; auto-resetting to %s (ENV_TYPE=%s) repo=%s",
                        target_ref,
                        env_type,
                        repo_path,
                    )
                    _run_git(["fetch", _remote_from_ref(target_ref)], cwd=dir)
                    _log_git_snapshot(dir)
                    _log_git_replacement_diff(dir, target_ref=target_ref)
                    _run_git(["reset", "--hard", target_ref], cwd=dir)
                    return

                hint = _format_divergence_hint(dir)
                if hint:
                    raise GitError(f"{msg}\n\n{hint}") from exc
            raise

    def fetch(self, dir: StrOrPath, remote: str = "origin", branch: Optional[str] = None, depth: Optional[int] = None) -> None:
        args = ["fetch", "--prune", remote]
        eff_depth = self._depth if depth is None else depth
        if eff_depth and eff_depth > 0:
            args += [f"--depth={eff_depth}"]
        if branch:
            args.append(branch)
        _run_git(args, cwd=dir)

    def current_commit(self, dir: StrOrPath) -> str:
        return _run_git(["rev-parse", "HEAD"], cwd=dir)

    def remote_url(self, dir: StrOrPath, remote: str = "origin") -> str:
        remote_name = str(remote or "").strip()
        if not _REMOTE_NAME_RE.fullmatch(remote_name):
            raise GitError(f"invalid git remote name: {remote_name or '-'}")
        value = _safe_git(dir, ["config", "--get", f"remote.{remote_name}.url"])
        if not value.strip():
            raise GitError(f"git remote is not configured: {remote_name}")
        return value.strip()

    def show(self, dir: StrOrPath, spec: str) -> str:
        return _run_git(["show", spec], cwd=dir)

    def latest_commit_for_path(self, dir: StrOrPath, path: str) -> dict[str, Any]:
        raw = _run_git(["log", "-1", "--format=%H%x00%B", "--", str(path)], cwd=dir)
        commit, separator, message = raw.partition("\0")
        return {
            "commit": commit.strip(),
            "message": message.strip() if separator else "",
            "path": str(path),
        }

    # --- sparse ---
    def sparse_init(self, dir: StrOrPath, cone: bool = True) -> None:
        args = ["sparse-checkout", "init"]
        if cone:
            args.append("--cone")
        is_workspace = _is_adaos_workspace_repo(dir)
        auto_stash_ref: str | None = None
        if is_workspace:
            env_type = str(os.getenv("ENV_TYPE", "prod") or "prod").strip().lower()
            if env_type != "dev":
                dirty = self.changed_files(dir)
                if dirty:
                    repo_path = str(Path(dir))
                    if _restore_staged_deletions_if_safe(dir, context="sparse-checkout init"):
                        dirty = self.changed_files(dir)
                    if dirty:
                        _log.warning(
                            "git sparse-checkout init with dirty worktree; auto-stashing repo=%s env_type=%s files=%s",
                            repo_path,
                            env_type,
                            len(dirty),
                        )
                        _log_git_snapshot(dir)
                        auto_stash_ref = self.stash_push(
                            str(dir),
                            "adaos:auto-stash sparse-checkout init",
                            include_untracked=True,
                        )
                        if auto_stash_ref:
                            _log.warning("git auto-stashed local changes repo=%s stash=%s", repo_path, auto_stash_ref)
        try:
            _run_git(args, cwd=dir)
        finally:
            if auto_stash_ref:
                self.stash_pop(dir, auto_stash_ref)
                _log.info("git restored auto-stashed local changes repo=%s stash=%s", dir, auto_stash_ref)

    def sparse_set(self, dir: StrOrPath, paths: Sequence[str], no_cone: bool = True) -> None:
        args = ["sparse-checkout", "set"]
        if no_cone:
            args.append("--no-cone")
        is_workspace = _is_adaos_workspace_repo(dir)
        env_type = str(os.getenv("ENV_TYPE", "prod") or "prod").strip().lower()
        auto_stash_ref: str | None = None
        if is_workspace:
            dirty = self.changed_files(dir)
            if dirty:
                repo_path = str(Path(dir))
                if _dirty_paths_covered_by_sparse_request(dirty, paths):
                    _log.info(
                        "git sparse-checkout set preserves dirty files inside requested scope repo=%s files=%s",
                        repo_path,
                        len(dirty),
                    )
                else:
                    if env_type != "dev" and _restore_staged_deletions_if_safe(dir, context="sparse-checkout set"):
                        dirty = self.changed_files(dir)
                    if dirty:
                        if _dirty_paths_covered_by_sparse_request(dirty, paths):
                            _log.info(
                                "git sparse-checkout set preserves dirty files inside requested scope repo=%s files=%s",
                                repo_path,
                                len(dirty),
                            )
                        else:
                            _log.warning(
                                "git sparse-checkout set with dirty worktree; auto-stashing repo=%s files=%s",
                                repo_path,
                                len(dirty),
                            )
                            _log_git_snapshot(dir)
                            auto_stash_ref = self.stash_push(str(dir), "adaos:auto-stash sparse-checkout set", include_untracked=True)
                            if auto_stash_ref:
                                _log.warning("git auto-stashed local changes repo=%s stash=%s", repo_path, auto_stash_ref)
        def _apply_sparse_set() -> None:
            _run_git([*args, "--", *paths], cwd=dir)
            if _sanitize_sparse_checkout_file(dir):
                self.sparse_reapply(dir)

        stashed_after_error = False
        removed_blockers = 0
        blocker_retry_limit = _sparse_checkout_blocker_retry_limit()
        try:
            while True:
                try:
                    _apply_sparse_set()
                    return
                except GitError as exc:
                    lowered = str(exc).lower()
                    if is_workspace and "unstaged changes" in lowered and "sparse-checkout" in lowered and not stashed_after_error:
                        repo_path = str(Path(dir))
                        _log.warning("git sparse-checkout set blocked by dirty worktree; auto-stashing repo=%s", repo_path)
                        _log_git_snapshot(dir)
                        auto_stash_ref = self.stash_push(str(dir), "adaos:auto-stash sparse-checkout set", include_untracked=True)
                        if auto_stash_ref:
                            _log.warning("git auto-stashed local changes repo=%s stash=%s", repo_path, auto_stash_ref)
                        stashed_after_error = True
                        continue
                    overwrite_paths = _sparse_checkout_overwrite_paths(str(exc))
                    if is_workspace and overwrite_paths and env_type != "dev":
                        repo_path = str(Path(dir))
                        if removed_blockers + len(overwrite_paths) > blocker_retry_limit:
                            raise GitError(
                                f"{exc}\n\nSparse checkout blocker recovery exceeded "
                                f"{blocker_retry_limit} file(s); refusing to continue."
                            ) from exc
                        _log.warning(
                            "git sparse-checkout set blocked by stale workspace files; removing blockers repo=%s env_type=%s files=%s",
                            repo_path,
                            env_type,
                            len(overwrite_paths),
                        )
                        _log_git_snapshot(dir)
                        removed = _remove_sparse_checkout_blockers(dir, overwrite_paths)
                        if not removed:
                            raise
                        removed_blockers += len(removed)
                        _log.warning("git sparse-checkout stale blockers removed repo=%s files=%s", repo_path, removed)
                        continue
                    raise
        finally:
            if auto_stash_ref:
                self.stash_pop(dir, auto_stash_ref)
                _log.info("git restored auto-stashed local changes repo=%s stash=%s", dir, auto_stash_ref)

    def sparse_add(self, dir: StrOrPath, path: str) -> None:
        try:
            _run_git(["sparse-checkout", "add", path], cwd=dir)
        except GitError:
            # ``sparse-checkout add`` was introduced after the Git version
            # shipped by Ubuntu 20.04.  Merely appending a path to the
            # patterns file is not equivalent: a freshly cloned workspace is
            # in cone mode, so a literal ``projects/foo`` line is interpreted
            # as a cone pattern and does not materialize the directory.
            # Rebuild the full selection through the older, supported ``set``
            # command and explicitly switch to non-cone mode so both
            # directories and top-level files remain valid selections.
            selected = [
                item.strip()
                for item in _safe_git(
                    dir,
                    ["sparse-checkout", "list"],
                ).splitlines()
                if item.strip()
            ]
            patterns_path = Path(dir) / ".git" / "info" / "sparse-checkout"
            literal_patterns: list[str] = []
            if patterns_path.is_file():
                literal_patterns = [
                    item.strip()
                    for item in patterns_path.read_text(encoding="utf-8").splitlines()
                    if item.strip()
                    and not item.lstrip().startswith(("/", "!", "#", "-"))
                ]
            # Repair the exact malformed shape produced by the historical
            # fallback (Git reports ``projects/foo`` as ``rojects/foo`` when
            # the literal was appended to a cone-mode patterns file).
            malformed = {item[1:] for item in literal_patterns if len(item) > 1}
            selected = [item for item in selected if item not in malformed]
            for item in (*literal_patterns, str(path).strip()):
                if item and item not in selected:
                    selected.append(item)
            if not selected:
                raise
            _run_git(
                ["sparse-checkout", "set", "--no-cone", "--", *selected],
                cwd=dir,
            )

    def sparse_reapply(self, dir: StrOrPath) -> None:
        try:
            _run_git(["sparse-checkout", "reapply"], cwd=dir)
        except GitError:
            # Non sparse worktrees raise an error — ignore silently to keep idempotent.
            pass

    def rm_cached(self, dir: StrOrPath, path: str) -> None:
        try:
            _run_git(["rm", "--cached", "-r", "--ignore-unmatch", path], cwd=dir)
        except GitError:
            # Nothing tracked for the path — ignore.
            pass

    def changed_files(self, dir: StrOrPath, subpath: Optional[str] = None) -> list[str]:
        # untracked (-o) + modified (-m), исключая игнор по .gitignore
        args = ["status", "--porcelain"]
        if subpath:
            args += ["--", subpath]
        out = _run_git(args, cwd=dir)
        files: list[str] = []
        for raw in out.splitlines():
            line = raw.rstrip("\n").rstrip("\r")
            if not line.strip():
                continue
            payload = line[3:] if len(line) > 3 and line[2] == " " else line[2:]
            payload = payload.strip()
            if " -> " in payload:
                payload = payload.split(" -> ", 1)[1].strip()
            if payload:
                files.append(payload)
        return files

    def stash_push(self, dir: StrOrPath, message: str, include_untracked: bool = True) -> Optional[str]:
        marker = f"{message} [{uuid.uuid4().hex}]"
        args = ["stash", "push"]
        if include_untracked:
            args.append("-u")
        args += ["-m", marker]
        out = _run_git(args, cwd=dir)
        if "No local changes" in out:
            return None
        stashes = _run_git(["stash", "list"], cwd=dir)
        for line in stashes.splitlines():
            if marker in line:
                return line.split(":", 1)[0].strip()
        return None

    def stash_pop(self, dir: StrOrPath, stash_ref: str) -> None:
        if not stash_ref:
            return
        _run_git(["stash", "pop", stash_ref], cwd=dir)

    def _current_branch(self, dir: StrOrPath) -> str:
        out = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=dir).strip()
        return out or "main"

    def commit_subpath(
        self,
        dir: StrOrPath,
        subpath: str | Sequence[str],
        message: str,
        author_name: str,
        author_email: str,
        signoff: bool = False,
    ) -> str:
        # stage только подпуть
        # В sparse-checkout репозитории git add без --sparse откажется
        # индексировать пути за пределами sparse-набора. Используем
        # --sparse, чтобы корректно работать и с узкой sparse-конфигурацией.
        if isinstance(subpath, str):
            paths = [subpath]
        else:
            paths = [str(item).strip() for item in subpath if str(item).strip()]
        if not paths:
            return "nothing-to-commit"
        try:
            _run_git(["add", "--sparse", "--", *paths], cwd=dir)
        except GitError as exc:
            # На очень старых версиях git флаг --sparse может быть не поддержан.
            # В этом случае пробуем ещё раз без него, сохраняя прежнее поведение.
            if "unknown option" in str(exc) and "--sparse" in str(exc):
                _run_git(["add", "--", *paths], cwd=dir)
            else:
                raise
        # пустой ли индекс?
        status = _run_git(["diff", "--cached", "--name-only"], cwd=dir)
        if not status.strip():
            return "nothing-to-commit"
        # автор в -c для изоляции от глобальных конфигов
        args = ["-c", f"user.name={author_name}", "-c", f"user.email={author_email}", "commit", "-m", message]
        if signoff:
            args.append("--signoff")
        _run_git(args, cwd=dir)
        return _run_git(["rev-parse", "HEAD"], cwd=dir).strip()

    def publish_commit(self, dir: StrOrPath, *, commit: str, ref: str, remote: str = "origin") -> None:
        """Publish qualified bytes without pulling, rebasing or force-updating refs."""
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise GitError("exact publication requires a full commit identity")
        if not _REMOTE_NAME_RE.fullmatch(remote) or not ref.startswith(("refs/heads/", "refs/tags/")):
            raise GitError("exact publication requires a named remote and full branch or tag ref")
        _run_git(["check-ref-format", ref], cwd=dir)
        if _run_git(["rev-parse", f"{commit}^{{commit}}"], cwd=dir).strip() != commit:
            raise GitError("exact publication object is not the qualified commit")
        _run_git(["push", "--porcelain", remote, f"{commit}:{ref}"], cwd=dir)
        observed = _run_git(["ls-remote", "--refs", remote, ref], cwd=dir).strip().splitlines()
        if observed != [f"{commit}\t{ref}"]:
            raise GitError("exact publication readback differs from the qualified commit")

    def push(self, dir: StrOrPath, remote: str = "origin", branch: Optional[str] = None) -> None:
        branch = branch or self._current_branch(dir)
        # 1) сначала пробуем обычный fast-forward pull (быстро и дёшево)
        try:
            _run_git(["pull", "--ff-only", remote, branch], cwd=dir)
        except GitError:
            # 2) если не вышло (non-ff), делаем rebase с автосбросом стэша
            #    но shallow-репо могут не иметь базовой истории → разшалловим и повторим
            try:
                _run_git(["-c", "rebase.autoStash=true", "pull", "--rebase", remote, branch], cwd=dir)
            except GitError as rebase_exc:
                if _is_rebase_conflict_error(rebase_exc):
                    aborted = _abort_rebase_if_needed(dir)
                    raise GitError(_format_rebase_push_conflict(rebase_exc, aborted=aborted)) from rebase_exc
                _abort_rebase_if_needed(dir)
                # попытка «расшалловить» историю и снова rebase
                try:
                    _run_git(["fetch", "--prune", "--unshallow", remote], cwd=dir)
                except GitError:
                    # если git старый и не знает --unshallow, просто увеличим глубину
                    _run_git(["fetch", "--prune", "--depth=50", remote], cwd=dir)
                try:
                    _run_git(["-c", "rebase.autoStash=true", "pull", "--rebase", remote, branch], cwd=dir)
                except GitError as retry_exc:
                    aborted = _abort_rebase_if_needed(dir)
                    if _is_rebase_conflict_error(retry_exc):
                        raise GitError(_format_rebase_push_conflict(retry_exc, aborted=aborted)) from retry_exc
                    raise
        # 3) когда локальная ветка на вершине origin/<branch> — пушим
        _run_git(["push", remote, branch], cwd=dir)
