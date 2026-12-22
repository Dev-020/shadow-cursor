"""
Target state and trust checks (#056, #067 P2).

Qt-free: no PyQt imports. Manages the current orchestration target repository,
trust checks, and settings.json persistence.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import threading
from typing import Any

from src.orchestration import brief, worktree
from src.settings_store import MAX_RECENT, TrustedEntry, load, update_file


SOURCE_WORDS: dict[str, str] = {
    "launch": "set at launch",
    "settings": "from settings.json",
    "working_directory": "the working directory's repository",
    "none": "no target",
}


@dataclass(frozen=True)
class FolderRow:
    """A row in the Settings widget's folder list."""

    path: str
    trusted: bool
    current: bool


def folder_rows(snapshot: Mapping[str, Any]) -> list[FolderRow]:
    """Folder rows for the Settings widget: current folder, then recent, then other trusted folders.
    Deduplicated by path_key.
    """
    trusted_keys: set[str] = set()
    entries = snapshot.get("trusted_entries") or []
    for e in entries:
        if isinstance(e, dict) and "path" in e:
            trusted_keys.add(path_key(e["path"]))
        elif isinstance(e, str):
            trusted_keys.add(path_key(e))
        elif hasattr(e, "path"):
            trusted_keys.add(path_key(e.path))

    trusted_val = snapshot.get("trusted")
    if isinstance(trusted_val, (set, list, tuple)):
        for p in trusted_val:
            trusted_keys.add(path_key(p))
    elif isinstance(trusted_val, dict):
        for p in trusted_val:
            trusted_keys.add(path_key(p))

    curr = snapshot.get("path") or snapshot.get("current")
    if curr and snapshot.get("trusted") is True:
        trusted_keys.add(path_key(curr))

    rows: list[FolderRow] = []
    seen_keys: set[str] = set()

    if curr and str(curr).strip():
        curr_str = str(curr).strip()
        k = path_key(curr_str)
        seen_keys.add(k)
        rows.append(FolderRow(path=curr_str, trusted=k in trusted_keys, current=True))

    for p in snapshot.get("recent") or []:
        if not p or not str(p).strip():
            continue
        p_str = str(p).strip()
        k = path_key(p_str)
        if k not in seen_keys:
            seen_keys.add(k)
            rows.append(FolderRow(path=p_str, trusted=k in trusted_keys, current=False))

    for e in entries:
        raw_p = e.get("path") if isinstance(e, dict) else (getattr(e, "path", None) if hasattr(e, "path") else e)
        if not raw_p or not str(raw_p).strip():
            continue
        p_str = str(raw_p).strip()
        k = path_key(p_str)
        if k not in seen_keys:
            seen_keys.add(k)
            rows.append(FolderRow(path=p_str, trusted=True, current=False))

    if isinstance(trusted_val, (set, list, tuple, dict)):
        for raw_p in trusted_val:
            if not raw_p or not str(raw_p).strip():
                continue
            p_str = str(raw_p).strip()
            k = path_key(p_str)
            if k not in seen_keys:
                seen_keys.add(k)
                rows.append(FolderRow(path=p_str, trusted=True, current=False))

    return rows


def add_ignore_lines(path: str, lines: Sequence[str]) -> str | None:
    """Add lines to the repository's .git/info/exclude file.

    Returns None on success, or an error description string on failure. Never raises.
    """
    try:
        proc = worktree._run_git(["rev-parse", "--git-path", "info/exclude"], cwd=path)
        if proc.returncode != 0:
            return proc.stderr.strip() or f"{path} isn't a git repository"
        exclude_raw = proc.stdout.strip()
        if not exclude_raw:
            return f"could not resolve git exclude path for {path}"
        if not os.path.isabs(exclude_raw):
            exclude_path = os.path.normpath(os.path.join(path, exclude_raw))
        else:
            exclude_path = os.path.normpath(exclude_raw)

        raw_content = b""
        if os.path.isfile(exclude_path):
            with open(exclude_path, "rb") as f:
                raw_content = f.read()

        existing_lines = {line.strip() for line in raw_content.splitlines()}
        seen = set(existing_lines)
        to_append: list[bytes] = []
        for line in lines:
            clean = line.strip() if line else ""
            if not clean:
                continue
            clean_bytes = clean.encode("utf-8")
            if clean_bytes not in seen:
                seen.add(clean_bytes)
                to_append.append(clean_bytes)

        if not to_append:
            return None

        os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
        with open(exclude_path, "ab") as f:
            if raw_content and not (raw_content.endswith(b"\n") or raw_content.endswith(b"\r\n")):
                f.write(b"\n")
            for item in to_append:
                f.write(item + b"\n")

        return None
    except Exception as err:
        return str(err)


def path_key(path: str | None) -> str:
    """The identity key of a folder: normcase of its real path."""
    if not path or not path.strip():
        return ""
    return os.path.normcase(os.path.realpath(path))


@dataclass(frozen=True)
class TrustReport:
    """The result of checking a folder for trust."""

    path: str
    refusals: tuple[str, ...] = ()
    gitignore_missing: tuple[str, ...] = ()
    instructions: tuple[str, ...] = ()
    suggested_verify: str | None = None

    @property
    def ok(self) -> bool:
        """True if there are no refusals."""
        return len(self.refusals) == 0


def check_for_trust(path: str) -> TrustReport:
    """Check whether a folder can be trusted. Never raises an exception."""
    try:
        # Check 1: folder exists and is a directory
        if not os.path.isdir(path):
            return TrustReport(
                path=path,
                refusals=(f"{path} doesn't exist or isn't a folder",),
            )

        real_folder = os.path.realpath(path)

        # Check 2: inside a git repo
        proc = worktree._run_git(["rev-parse", "--show-toplevel"], cwd=real_folder)
        if proc.returncode != 0:
            return TrustReport(
                path=real_folder,
                refusals=(f"{path} isn't a git repository",),
            )

        toplevel_raw = proc.stdout.strip()
        toplevel = os.path.realpath(toplevel_raw)

        # Check 3: is the top level
        if os.path.normcase(real_folder) != os.path.normcase(toplevel):
            return TrustReport(
                path=toplevel,
                refusals=(f"{path} is inside the repository {toplevel}; trust {toplevel} instead",),
            )

        # Check 4: HEAD exists
        if not worktree._git_ok("rev-parse", "--verify", "HEAD", cwd=toplevel):
            return TrustReport(
                path=toplevel,
                refusals=("the repository has no commits yet; make the first commit",),
            )

        # Check 5: gitignore covers __pycache__/ and .pytest_cache/
        gitignore_missing: list[str] = []
        if not worktree._git_ok("check-ignore", "-q", "--no-index", "__pycache__/x.pyc", cwd=toplevel):
            gitignore_missing.append("__pycache__/")
        if not worktree._git_ok("check-ignore", "-q", "--no-index", ".pytest_cache/x", cwd=toplevel):
            gitignore_missing.append(".pytest_cache/")

        # Check 6: instruction files at the top level
        instructions: list[str] = []
        for name in brief.REPO_INSTRUCTION_FILES:
            inst_path = os.path.join(toplevel, name)
            if os.path.isfile(inst_path):
                instructions.append(os.path.realpath(inst_path))

        # Check 7: suggested verify command
        from src.config import ORCHESTRATION_CONFIG

        suggested_verify: str | None = None
        ls_proc = worktree._run_git(["ls-files"], cwd=toplevel)
        if ls_proc.returncode == 0:
            has_tests = False
            for line in ls_proc.stdout.splitlines():
                base = os.path.basename(line.strip())
                if fnmatch.fnmatch(base, "test_*.py") or fnmatch.fnmatch(base, "*_test.py"):
                    has_tests = True
                    break
            if has_tests:
                suggested_verify = ORCHESTRATION_CONFIG.verify_command

        return TrustReport(
            path=toplevel,
            refusals=(),
            gitignore_missing=tuple(gitignore_missing),
            instructions=tuple(instructions),
            suggested_verify=suggested_verify,
        )
    except Exception as err:
        return TrustReport(
            path=path,
            refusals=(f"could not check trust for {path}: {err}",),
        )


class TargetState:
    """The one source of the current orchestration target repository.

    Thread-safe. Manages target resolution, trusted repositories list,
    and target switching.
    """

    def __init__(
        self,
        *,
        settings_file: str,
        config: Any,
        cwd_repo: Callable[[], str | None] | str | None = None,
        launch_target: str | None = None,
    ) -> None:
        self.settings_file = settings_file
        self.config = config
        self._lock = threading.RLock()
        self._listeners: list[Callable[[str | None, str | None], Any]] = []
        self._active_runs_in: Callable[[str], list[str]] = lambda p: []
        self._stop_run: Callable[[str], dict] = lambda run_id: {}

        loaded = load(self.settings_file)
        self.recent: list[str] = list(loaded.target_recent)
        self._trusted: dict[str, TrustedEntry] = {
            path_key(entry.path): entry for entry in loaded.trusted
        }

        if launch_target and launch_target.strip():
            self.path: str | None = os.path.realpath(launch_target.strip())
            self.source: str = "launch"
        elif loaded.target_current and os.path.isdir(loaded.target_current):
            self.path = os.path.realpath(loaded.target_current)
            self.source = "settings"
        else:
            cwd_val = None
            if callable(cwd_repo):
                try:
                    cwd_val = cwd_repo()
                except Exception:
                    cwd_val = None
            elif isinstance(cwd_repo, str):
                cwd_val = cwd_repo

            if cwd_val and os.path.isdir(cwd_val):
                self.path = os.path.realpath(cwd_val)
                self.source = "working_directory"
            else:
                self.path = None
                self.source = "none"

        self.config.target_repo = self.path

    def snapshot(self) -> dict[str, Any]:
        """A point-in-time snapshot of the target state."""
        with self._lock:
            return {
                "path": self.path,
                "source": self.source,
                "trusted": (path_key(self.path) in self._trusted) if self.path else False,
                "locked": self.source == "launch",
                "exists": bool(self.path) and os.path.isdir(self.path),
                "recent": list(self.recent),
                "trusted_entries": [
                    {"path": e.path, "trusted_at": e.trusted_at, "verify": e.verify}
                    for e in self._trusted.values()
                ],
            }

    def is_trusted(self, path: str | None) -> bool:
        """True if the given folder is trusted (matching by key)."""
        if not path:
            return False
        with self._lock:
            return path_key(path) in self._trusted

    def trusted_entry(self, path: str | None) -> TrustedEntry | None:
        """The TrustedEntry for the given folder, or None."""
        if not path:
            return None
        with self._lock:
            return self._trusted.get(path_key(path))

    def verify_command_for(self, path: str | None) -> str | None:
        """The verify command configured for the given folder, or None when untrusted.

        An empty string indicates the folder is trusted with no tests."""
        if not path or not path.strip():
            return None
        with self._lock:
            entry = self._trusted.get(path_key(path))
            if entry is None:
                return None
            if entry.verify is None:
                return ""
            return entry.verify

    def trust(self, path: str, verify: str | None = None) -> dict[str, str]:
        """Trust a repository folder after running trust checks."""
        report = check_for_trust(path)
        if not report.ok:
            return {"refused": report.refusals[0]}

        real_path = os.path.realpath(path)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        clean_verify = verify.strip() if isinstance(verify, str) and verify.strip() else None
        new_entry = TrustedEntry(path=real_path, trusted_at=now_iso, verify=clean_verify)

        with self._lock:
            k = path_key(real_path)
            new_trusted = [e for e in self._trusted.values() if path_key(e.path) != k]
            new_trusted.append(new_entry)

            problem = update_file(self.settings_file, trusted=new_trusted)
            if problem is not None:
                return {"refused": problem}

            self._trusted[k] = new_entry
            return {"trusted": real_path}

    def revoke(self, path: str, *, force: bool = False) -> dict[str, Any]:
        """Revoke trust for a repository folder."""
        with self._lock:
            k = path_key(path)
            if k not in self._trusted:
                return {"refused": f"{path} isn't trusted"}

            active_runs = self._active_runs_in(path)
            if active_runs and not force:
                ids_str = ", ".join(active_runs)
                return {
                    "refused": f"run(s) {ids_str} active in {path}; stop them first, or force it",
                    "active_runs": list(active_runs),
                }

            real_path = os.path.realpath(path)
            new_trusted = [e for e in self._trusted.values() if path_key(e.path) != k]

            problem = update_file(self.settings_file, trusted=new_trusted)
            if problem is not None:
                return {"refused": problem}

            del self._trusted[k]
            runs_to_stop = list(active_runs) if (active_runs and force) else []

        stop_failed: dict[str, str] = {}
        for rid in runs_to_stop:
            try:
                res = self._stop_run(rid)
                if isinstance(res, dict) and "refused" in res:
                    stop_failed[rid] = str(res["refused"])
            except Exception as e:
                stop_failed[rid] = str(e)

        result: dict[str, Any] = {"revoked": real_path}
        if stop_failed:
            result["stop_failed"] = stop_failed
        return result

    def switch(self, path: str, *, force: bool = False) -> dict[str, Any]:
        """Switch the current target repository."""
        with self._lock:
            if self.source == "launch":
                return {
                    "refused": "the target was set at launch (--target-repo or SHADOW_CURSOR_TARGET_REPO); restart without it to switch"
                }

            if not os.path.isdir(path):
                return {"refused": f"{path} doesn't exist or isn't a folder"}

            from src.middleman.access import AccessError, check_root
            try:
                check_root(path)
            except AccessError as e:
                return {"refused": str(e)}

            real_folder = os.path.realpath(path)

            if self.path and path_key(real_folder) == path_key(self.path):
                return {"switched": self.path}

            active_runs = self._active_runs_in(self.path) if self.path else []
            if active_runs and not force:
                ids_str = ", ".join(active_runs)
                return {
                    "refused": f"run(s) {ids_str} active in {self.path}; stop them first, or force it",
                    "active_runs": list(active_runs),
                }

            old_path = self.path
            old_recent = list(self.recent)
            old_source = self.source

            self.path = real_folder
            self.config.target_repo = self.path
            self.source = "settings"

            seen_keys = {path_key(self.path)}
            new_recent = [self.path]
            for r in self.recent:
                k = path_key(r)
                if k not in seen_keys:
                    seen_keys.add(k)
                    new_recent.append(r)
            self.recent = new_recent[:MAX_RECENT]

            problem = update_file(
                self.settings_file,
                target_current=self.path,
                target_recent=self.recent,
            )
            if problem is not None:
                self.path = old_path
                self.config.target_repo = old_path
                self.recent = old_recent
                self.source = old_source
                return {"refused": problem}

            listeners = list(self._listeners)
            runs_to_stop = list(active_runs) if (active_runs and force) else []
            new_path = self.path

        # Outside the lock: stop runs first, then notify listeners
        stop_failed: dict[str, str] = {}
        for rid in runs_to_stop:
            try:
                res = self._stop_run(rid)
                if isinstance(res, dict) and "refused" in res:
                    stop_failed[rid] = str(res["refused"])
            except Exception as e:
                stop_failed[rid] = str(e)

        for listener in listeners:
            try:
                listener(old_path, new_path)
            except Exception:
                pass

        result: dict[str, Any] = {"switched": new_path}
        if stop_failed:
            result["stop_failed"] = stop_failed
        return result

    def add_listener(self, fn: Callable[[str | None, str | None], Any]) -> None:
        """Register a callback called with (old_path, new_path) on target switch."""
        with self._lock:
            self._listeners.append(fn)

    def set_run_control(
        self,
        active_runs_in: Callable[[str], list[str]],
        stop_run: Callable[[str], dict],
    ) -> None:
        """Set callbacks to query active runs and stop runs."""
        with self._lock:
            self._active_runs_in = active_runs_in
            self._stop_run = stop_run

    def migrate_from_ledger(self, repos: Sequence[str] | Callable[[], Sequence[str]]) -> list[str]:
        """Perform one-time trust migration for repositories already in the ledger."""
        loaded = load(self.settings_file)
        migrations = loaded.extra.get("migrations")
        if isinstance(migrations, dict) and "trust_from_ledger" in migrations:
            return []

        resolved_repos = repos() if callable(repos) else repos

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        trusted_paths: list[str] = []

        with self._lock:
            new_trusted = list(self._trusted.values())
            seen_keys = {path_key(e.path) for e in new_trusted}

            for repo in resolved_repos:
                if not repo or not isinstance(repo, str):
                    continue
                k = path_key(repo)
                if k in seen_keys:
                    continue
                report = check_for_trust(repo)
                if report.ok:
                    real_p = os.path.realpath(repo)
                    clean_verify = (
                        self.config.verify_command.strip()
                        if isinstance(self.config.verify_command, str) and self.config.verify_command.strip()
                        else None
                    )
                    entry = TrustedEntry(
                        path=real_p,
                        trusted_at=now_iso,
                        verify=clean_verify,
                    )
                    new_trusted.append(entry)
                    seen_keys.add(k)
                    trusted_paths.append(real_p)

            migrations_dict = dict(migrations) if isinstance(migrations, dict) else {}
            migrations_dict["trust_from_ledger"] = now_iso
            extra_updates = {"migrations": migrations_dict}

            problem = update_file(
                self.settings_file,
                trusted=new_trusted,
                extra_updates=extra_updates,
            )
            if problem is not None:
                return []

            self._trusted = {path_key(e.path): e for e in new_trusted}
            return trusted_paths
