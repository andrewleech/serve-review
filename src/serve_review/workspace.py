"""Persistent review workspaces and snapshot reconciliation."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import builtins
    from collections.abc import Iterator

from serve_review import cache
from serve_review.models import Decision, ReviewDecision, ReviewRequest, compute_diff_hash


class WorkspaceConflict(ValueError):
    """A request targets a stale or unavailable workspace snapshot."""


class WorkspaceDraftConflict(WorkspaceConflict):
    """A draft no longer matches the version held by the client."""

    def __init__(self, draft: dict[str, Any], draft_version: int):
        super().__init__("Workspace draft changed")
        self.draft = copy.deepcopy(draft)
        self.draft_version = draft_version


class WorkspaceInUse(WorkspaceConflict):
    """A workspace has an active review waiter."""


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _description_hash(value: str | None) -> str | None:
    return hashlib.sha256(value.encode("utf-8")).hexdigest() if value is not None else None


def _source(source: dict[str, Any]) -> dict[str, Any]:
    repo = str(Path(source["repo_path"]).expanduser().resolve())
    description = source.get("description_path")
    if description:
        path = Path(description).expanduser()
        description = str((path if path.is_absolute() else Path(repo) / path).resolve())
    return {
        "repo_path": repo,
        "base": source["base"],
        "base_identity": source.get("base_identity"),
        "head": source["head"],
        "remote_url": source.get("remote_url"),
        "branch_ref": source.get("branch_ref"),
        "description_path": description,
        "description": source.get("description"),
        "mode": source.get("mode"),
    }


def _remote_identity(remote_url: str) -> str:
    """Normalise URL case and trailing Git suffixes for stable identity."""
    remote_url = remote_url.strip().rstrip("/")
    if remote_url.endswith(".git"):
        remote_url = remote_url[:-4]
    if "://" in remote_url:
        scheme, remainder = remote_url.split("://", 1)
        host, separator, path = remainder.partition("/")
        return f"{scheme.lower()}://{host.lower()}{separator}{path}"
    if ":" in remote_url and "@" in remote_url.split(":", 1)[0]:
        user_host, path = remote_url.split(":", 1)
        user, host = user_host.rsplit("@", 1)
        return f"{user.lower()}@{host.lower()}:{path}"
    return remote_url


def _canonical_ref(repo: str, ref: str) -> str:
    if ref == "HEAD" or ref.startswith("refs/"):
        return ref
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "rev-parse",
                "--symbolic-full-name",
                "--verify",
                "--end-of-options",
                ref,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ref
    return result if result.startswith("refs/") else ref


def _common_dir(repo: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--git-common-dir"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        if len(result) != 1 or not result[0]:
            raise WorkspaceConflict("Git returned an invalid common directory")
        return str((Path(repo) / result[0]).resolve())
    except (OSError, subprocess.CalledProcessError) as exc:
        raise WorkspaceConflict(f"Cannot resolve Git common directory for {repo}: {exc}") from exc


def _identity(source: dict[str, Any], common: str) -> str:
    remote_url = source.get("remote_url")
    branch_ref = source.get("branch_ref")
    if remote_url and branch_ref and branch_ref.startswith("refs/heads/"):
        return _digest(["remote-branch", _remote_identity(remote_url), branch_ref])

    def shared(ref: str) -> bool:
        if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref):
            return True
        return ref.startswith("refs/") and not ref.startswith(
            ("refs/worktree/", "refs/bisect/", "refs/rewritten/")
        )

    scope = common if shared(source["base"]) and shared(source["head"]) else source["repo_path"]
    return _digest([scope, source.get("base_identity") or source["base"], source["head"]])


def _workspace_source(source: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    source = _source(source)
    for name in ("base", "head"):
        source[name] = _canonical_ref(source["repo_path"], source[name])
    if source.get("branch_ref"):
        source["branch_ref"] = _canonical_ref(source["repo_path"], source["branch_ref"])
    elif source.get("head", "").startswith("refs/heads/"):
        source["branch_ref"] = source["head"]
    common = _common_dir(source["repo_path"])
    return source, common, _identity(source, common)


def _missing_worktree_common(repo: str, commons: set[str]) -> str | None:
    """Find a missing linked checkout from Git's retained worktree metadata."""
    matches = set()
    for common in commons:
        for gitdir in (Path(common) / "worktrees").glob("*/gitdir"):
            try:
                target = Path(gitdir.read_text(encoding="utf-8").strip())
                checkout = (gitdir.parent / target).parent.resolve()
                if str(checkout) == repo:
                    matches.add(common)
            except (OSError, UnicodeError):
                continue
    return next(iter(matches)) if len(matches) == 1 else None


def source_status(source: dict[str, Any]) -> dict[str, Any]:
    """Resolve a source without changing its workspace snapshot."""
    source = _source(source)
    try:
        resolved: dict[str, str | None] = {}
        for name in ("base", "head"):
            if name == "base" and source[name] in ("0" * 40, "0" * 64):
                resolved[name] = source[name]
                continue
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    source["repo_path"],
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    source[name] + "^{commit}",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            resolved[name] = result.stdout.strip()
        path = source["description_path"]
        resolved["description"] = _description_hash(
            Path(path).read_text(encoding="utf-8") if path else source.get("description")
        )
        return {"available": True, "current": resolved, "error": None}
    except (OSError, subprocess.CalledProcessError, UnicodeError) as exc:
        return {"available": False, "current": None, "error": str(exc)}


def _hunks(review: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any], dict[str, Any]]]:
    result = {}
    for fi, file in enumerate(review.get("files", [])):
        for hi, hunk in enumerate(file.get("hunks", [])):
            # Paths and file operations are part of the identity. Line numbers and
            # hunk headers are not, so a shift alone does not clear a tick.
            identity = [
                file["old_path"],
                file["new_path"],
                file["is_new"],
                file["is_deleted"],
                file["is_rename"],
                [[line["line_type"], line["content"]] for line in hunk["lines"]],
            ]
            result[f"{fi}:{hi}"] = (_digest(identity), file, hunk)
    return result


def reconcile_draft(
    draft: dict[str, Any], old: dict[str, Any], new: dict[str, Any]
) -> dict[str, Any]:
    """Carry state only through uniquely matched, unchanged hunks."""
    same_files = old.get("files", []) == new.get("files", [])
    old_hunks, new_hunks = _hunks(old), _hunks(new)
    old_by_hash: dict[str, list[str]] = defaultdict(list)
    new_by_hash: dict[str, list[str]] = defaultdict(list)
    for key, (fingerprint, _, _) in old_hunks.items():
        old_by_hash[fingerprint].append(key)
    for key, (fingerprint, _, _) in new_hunks.items():
        new_by_hash[fingerprint].append(key)
    mapping = {
        keys[0]: new_by_hash[fp][0]
        for fp, keys in old_by_hash.items()
        if len(keys) == 1 and len(new_by_hash[fp]) == 1
    }
    result = copy.deepcopy(draft)
    if not same_files:
        result["ticks"] = {
            mapping[key]: True
            for key, value in draft.get("ticks", {}).items()
            if value and key in mapping
        }
    comments = []
    for original in draft.get("comments", []):
        comment = copy.deepcopy(original)
        if comment.get("outdated"):
            comments.append(comment)
            continue
        if comment.get("section") == "pr_description":
            if old.get("pr_description") != new.get("pr_description"):
                comment["outdated"] = True
            comments.append(comment)
            continue
        if same_files:
            comments.append(comment)
            continue
        if comment.get("file") is None or comment.get("line") is None:
            comments.append(comment)
            continue
        matches = []
        for key, (_, file, hunk) in old_hunks.items():
            if file["new_path"] != comment["file"]:
                continue
            for index, line in enumerate(hunk["lines"]):
                if (line.get("new_line_no") or line.get("old_line_no")) == comment["line"]:
                    matches.append((key, index))
        if len(matches) == 1 and matches[0][0] in mapping:
            key, index = matches[0]
            _, file, hunk = new_hunks[mapping[key]]
            line = hunk["lines"][index]
            number = line.get("new_line_no") or line.get("old_line_no")
            # A rendered line number can also refer to another diff line.
            candidates = sum(
                1
                for _, f, h in new_hunks.values()
                if f["new_path"] == file["new_path"]
                for item in h["lines"]
                if (item.get("new_line_no") or item.get("old_line_no")) == number
            )
            if number is not None and candidates == 1:
                comment["file"], comment["line"] = file["new_path"], number
            else:
                comment["outdated"] = True
        else:
            comment["outdated"] = True
        comments.append(comment)
    result["comments"] = comments
    return result


def _configured_remote(repo: str, head: str) -> str | None:
    branch_ref = _canonical_ref(repo, head)
    if not branch_ref.startswith("refs/heads/"):
        return None
    branch = branch_ref.removeprefix("refs/heads/")
    try:
        remote = subprocess.run(
            ["git", "-C", repo, "config", "--get", f"branch.{branch}.remote"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        remote = "origin"
    if not remote or remote == ".":
        return None
    try:
        return (
            subprocess.run(
                ["git", "-C", repo, "remote", "get-url", remote],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.CalledProcessError):
        return None


class WorkspaceStore:
    """Store workspaces as private, atomically replaced JSON files."""

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else cache.CACHE_DIR / "workspaces"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _path(self, workspace_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", workspace_id):
            raise ValueError("Invalid workspace ID")
        return self.root / (workspace_id + ".json")

    def _lease(self, workspace_id: str, *, exclusive: bool) -> int:
        # Callers hold _locked while opening the lease, so removal can unlink
        # its file under the same lock after obtaining an exclusive lease.
        self._path(workspace_id)
        fd = os.open(self.root / (".lease-" + workspace_id), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            flags = fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH
            fcntl.flock(fd, flags)
        except BlockingIOError:
            os.close(fd)
            raise WorkspaceInUse("Workspace has active waiters") from None
        except BaseException:
            os.close(fd)
            raise
        return fd

    @staticmethod
    def release_waiter(fd: int) -> None:
        os.close(fd)

    @contextlib.contextmanager
    def missing_unleased(self, workspace_id: str) -> Iterator[bool]:
        """Hold the store lock while confirming a workspace is absent and unused."""
        with self._locked():
            if self._load(workspace_id) is not None:
                yield False
                return
            try:
                fd = self._lease(workspace_id, exclusive=True)
            except WorkspaceInUse:
                yield False
                return
            try:
                yield True
            finally:
                with contextlib.suppress(OSError):
                    (self.root / (".lease-" + workspace_id)).unlink()
                os.close(fd)

    def open_waiting(
        self,
        source: dict[str, Any],
        review: ReviewRequest,
        source_revision: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int]:
        state, fd, _ = self.open_waiting_with_generation(source, review, source_revision)
        return state, fd

    def open_waiting_with_generation(
        self,
        source: dict[str, Any],
        review: ReviewRequest,
        source_revision: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int, int]:
        source, common, identity = _workspace_source(source)
        with self._locked():
            state = self._open_locked(source, common, identity, review, source_revision)
            generation, pending = self._cancel_state_locked(state["id"])
            if pending:
                raise WorkspaceInUse("Workspace deletion is pending")
            fd = self._lease(state["id"], exclusive=False)
            return state, fd, generation

    def _cancel_path(self, workspace_id: str) -> Path:
        self._path(workspace_id)
        return self.root / (".cancel-" + workspace_id)

    def _cancel_state_locked(self, workspace_id: str) -> tuple[int, bool]:
        try:
            value = json.loads(self._cancel_path(workspace_id).read_text(encoding="ascii"))
        except FileNotFoundError:
            return 0, False
        if isinstance(value, int):
            return value, False
        generation = int(value["generation"])
        pending = bool(value["pending"])
        if pending and float(value["expires_at"]) <= time.time():
            self._write_cancel_state(workspace_id, generation, False)
            pending = False
        return generation, pending

    def _cancel_generation_locked(self, workspace_id: str) -> int:
        return self._cancel_state_locked(workspace_id)[0]

    def cancel_requested_since(self, workspace_id: str, generation: int) -> bool:
        with self._locked():
            current, pending = self._cancel_state_locked(workspace_id)
            return pending and current != generation

    def _write_cancel_state(
        self,
        workspace_id: str,
        generation: int,
        pending: bool,
        expires_at: float | None = None,
    ) -> None:
        path = self._cancel_path(workspace_id)
        fd, name = tempfile.mkstemp(prefix=".cancel-", dir=self.root)
        try:
            value: dict[str, int | float | bool] = {
                "generation": generation,
                "pending": pending,
            }
            if expires_at is not None:
                value["expires_at"] = expires_at
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                json.dump(value, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)

    def cancel_generation(self, workspace_id: str) -> int:
        with self._locked():
            return self._cancel_generation_locked(workspace_id)

    def request_cancel(self, workspace_id: str) -> int:
        with self._locked():
            generation = self._cancel_generation_locked(workspace_id) + 1
            self._write_cancel_state(workspace_id, generation, True, time.time() + 10)
            return generation

    def clear_cancel_request(self, workspace_id: str, generation: int) -> None:
        with self._locked():
            current, pending = self._cancel_state_locked(workspace_id)
            if pending and current == generation:
                self._write_cancel_state(workspace_id, generation, False)

    def _load(self, workspace_id: str) -> dict[str, Any] | None:
        try:
            with self._path(workspace_id).open(encoding="utf-8") as stream:
                return cast("dict[str, Any]", json.load(stream))
        except FileNotFoundError:
            return None

    def _write(self, state: dict[str, Any]) -> None:
        fd, name = tempfile.mkstemp(prefix=".workspace-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self._path(state["id"]))
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)

    @staticmethod
    def _require(state: dict[str, Any] | None) -> dict[str, Any]:
        if state is None:
            raise KeyError("Workspace not found")
        return state

    def load(self, workspace_id: str) -> dict[str, Any] | None:
        with self._locked():
            return self._load(workspace_id)

    def delete(self, workspace_id: str) -> bool:
        with self._locked():
            path = self._path(workspace_id)
            if not path.exists():
                return False
            fd = self._lease(workspace_id, exclusive=True)
            try:
                path.unlink()
                with contextlib.suppress(OSError):
                    (self.root / (".lease-" + workspace_id)).unlink()
                with contextlib.suppress(OSError):
                    self._cancel_path(workspace_id).unlink()
            finally:
                os.close(fd)
            return True

    def _list_locked(self, *, migrate_remote_branches: bool = False) -> list[dict[str, Any]]:
        states = []
        for path in self.root.glob("*.json"):
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                continue
            try:
                state = self._load(path.stem)
                if state is not None:
                    states.append(state)
            except (OSError, ValueError):
                continue
        commons = {state["git_common_dir"] for state in states if state.get("git_common_dir")}
        for state in states:
            if not state.get("git_common_dir"):
                if not Path(state["source"]["repo_path"]).is_dir():
                    continue
                try:
                    common = _common_dir(state["source"]["repo_path"])
                except WorkspaceConflict:
                    continue
                state["git_common_dir"] = common
                commons.add(common)
                self._write(state)
        for state in states:
            if not state.get("git_common_dir"):
                found_common = _missing_worktree_common(state["source"]["repo_path"], commons)
                if found_common:
                    state["git_common_dir"] = found_common
                    self._write(state)
        if migrate_remote_branches:
            for state in states:
                source = state["source"]
                repo = source.get("repo_path")
                if source.get("remote_url") or not repo or not Path(repo).is_dir():
                    continue
                branch_ref = _canonical_ref(repo, source.get("head", ""))
                if not branch_ref.startswith("refs/heads/"):
                    continue
                remote_url = _configured_remote(repo, branch_ref)
                if not remote_url:
                    continue
                source["remote_url"] = remote_url
                source["branch_ref"] = branch_ref
                try:
                    fd = self._lease(state["id"], exclusive=True)
                except WorkspaceInUse:
                    continue
                else:
                    try:
                        self._write(state)
                    finally:
                        os.close(fd)
        return states

    def list(self) -> list[dict[str, Any]]:
        with self._locked():
            return self._list_locked()

    def identity(self, state: dict[str, Any]) -> str | None:
        common = state.get("git_common_dir")
        return _identity(state["source"], common) if common else None

    @staticmethod
    def _snapshot(
        source: dict[str, Any], review: ReviewRequest, source_revision: dict[str, Any] | None
    ) -> dict[str, Any]:
        status = source_status(source)
        current = source_revision or status["current"]
        if current is None:
            # Keep the source unavailable, rather than treating it as unchanged.
            current = {"base": None, "head": review.push_info.local_sha, "description": None}
        current = dict(current)
        if current["head"] is None:
            current["head"] = review.push_info.local_sha
        if source.get("description_path") or source.get("description") is not None:
            current["description"] = _description_hash(review.pr_description)
        return current

    def open(
        self,
        source: dict[str, Any],
        review: ReviewRequest,
        source_revision: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        source, common, identity = _workspace_source(source)
        with self._locked():
            return self._open_locked(source, common, identity, review, source_revision)

    def _open_locked(
        self,
        source: dict[str, Any],
        common: str,
        identity: str,
        review: ReviewRequest,
        source_revision: dict[str, Any] | None,
    ) -> dict[str, Any]:
        remote_branch_identity = bool(
            source.get("remote_url")
            and source.get("branch_ref")
            and source["branch_ref"].startswith("refs/heads/")
        )
        states = self._list_locked(migrate_remote_branches=remote_branch_identity)
        # A missing legacy checkout can still be identified from the incoming
        # repository's retained worktree metadata.
        for state in states:
            if not state.get("git_common_dir"):
                resolved = _missing_worktree_common(state["source"]["repo_path"], {common})
                if resolved:
                    state["git_common_dir"] = resolved
                    self._write(state)
        matches = [state for state in states if self.identity(state) == identity]
        if any(self._cancel_state_locked(state["id"])[1] for state in matches):
            raise WorkspaceInUse("Workspace deletion is pending")
        active = []
        for state in matches:
            try:
                fd = self._lease(state["id"], exclusive=True)
            except WorkspaceInUse:
                active.append(state)
            else:
                os.close(fd)
        if len(active) > 1:
            raise WorkspaceConflict("Multiple matching workspaces have active waiters")
        if matches:
            same_checkout = [
                state for state in matches if state["source"]["repo_path"] == source["repo_path"]
            ]
            state = (
                active[0] if active else min(same_checkout or matches, key=lambda item: item["id"])
            )
            if (
                source["mode"] == "manual"
                and source["description_path"] is None
                and source["description"] is None
            ):
                source["description_path"] = state["source"].get("description_path")
                source["description"] = state["source"].get("description")
            if not remote_branch_identity:
                if not active and state["source"] != source:
                    state["source"] = source
                    self._write(state)
                return state

            snapshot = self._snapshot(source, review, source_revision)
            data = review.to_dict()
            changed = data != state["review"] or snapshot != state["source_revision"]
            if active:
                if changed:
                    raise WorkspaceConflict(
                        "Remote branch workspace has active waiters and a changed snapshot"
                    )
                return state

            state["source"] = source
            if changed:
                state["draft"] = reconcile_draft(state["draft"], state["review"], data)
                state["draft_version"] = state.get("draft_version", 0) + 1
                state["review"] = data
                state["source_revision"] = snapshot
                state["generation"] = uuid.uuid4().hex
                state["revision"] = _digest([data, snapshot, state["generation"]])
                state["decision"] = None
                state["decision_revision"] = None

            merged_comments = list(state["draft"].get("comments", []))
            for duplicate in matches:
                if duplicate is state:
                    continue
                carried = reconcile_draft(duplicate["draft"], duplicate["review"], data)[
                    "comments"
                ]
                for comment in carried:
                    if comment not in merged_comments:
                        merged_comments.append(comment)
                fd = self._lease(duplicate["id"], exclusive=True)
                try:
                    self._path(duplicate["id"]).unlink()
                    with contextlib.suppress(OSError):
                        (self.root / (".lease-" + duplicate["id"])).unlink()
                finally:
                    os.close(fd)
            if merged_comments != state["draft"].get("comments", []):
                state["draft"]["comments"] = merged_comments
                state["draft_version"] = state.get("draft_version", 0) + 1
            self._write(state)
            return state
        snapshot = self._snapshot(source, review, source_revision)
        data = review.to_dict()
        generation = uuid.uuid4().hex
        state = {
            "id": identity,
            "git_common_dir": common,
            "source": source,
            "generation": generation,
            "revision": _digest([data, snapshot, generation]),
            "source_revision": snapshot,
            "review": data,
            "draft": {"comments": [], "overall": "", "descriptionComment": "", "ticks": {}},
            "draft_version": 0,
            "decision": None,
            "decision_revision": None,
            "updated_at": time.time(),
            "unavailable_since": None,
        }
        self._write(state)
        return state

    @staticmethod
    def _validate_draft(draft: dict[str, Any]) -> None:
        if not isinstance(draft, dict):
            raise ValueError("Invalid draft")
        comments = draft.get("comments")
        ticks = draft.get("ticks")
        if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
            raise ValueError("Invalid draft comments")
        for comment in comments:
            if not isinstance(comment.get("body"), str):
                raise ValueError("Invalid comment body")
            if any(
                comment.get(key) is not None and not isinstance(comment[key], str)
                for key in ("file", "section")
            ):
                raise ValueError("Invalid comment anchor")
            if comment.get("line") is not None and type(comment["line"]) is not int:
                raise ValueError("Invalid comment line")
            if "outdated" in comment and not isinstance(comment["outdated"], bool):
                raise ValueError("Invalid comment status")
        if not isinstance(draft.get("overall"), str) or not isinstance(
            draft.get("descriptionComment"), str
        ):
            raise ValueError("Invalid draft text")
        if not isinstance(ticks, dict) or not all(
            isinstance(k, str) and isinstance(v, bool) for k, v in ticks.items()
        ):
            raise ValueError("Invalid draft ticks")

    @staticmethod
    def _check_expected_draft(
        state: dict[str, Any],
        expected_draft: dict[str, Any] | None,
        expected_draft_version: int | None,
    ) -> None:
        if expected_draft is not None:
            WorkspaceStore._validate_draft(expected_draft)
        if expected_draft_version is not None and (
            type(expected_draft_version) is not int or expected_draft_version < 0
        ):
            raise ValueError("Invalid draft version")
        version = state.get("draft_version", 0)
        if (expected_draft is not None and state["draft"] != expected_draft) or (
            expected_draft_version is not None and version != expected_draft_version
        ):
            raise WorkspaceDraftConflict(state["draft"], version)

    def save(
        self,
        workspace_id: str,
        draft: dict[str, Any],
        revision: str,
        expected_draft: dict[str, Any] | None = None,
        expected_draft_version: int | None = None,
    ) -> dict[str, Any]:
        with self._locked():
            state = self._require(self._load(workspace_id))
            if state["revision"] != revision:
                raise WorkspaceConflict("Workspace snapshot changed")
            self._check_expected_draft(state, expected_draft, expected_draft_version)
            self._validate_draft(draft)
            state["draft"] = copy.deepcopy(draft)
            state["draft_version"] = state.get("draft_version", 0) + 1
            state["updated_at"] = time.time()
            self._write(state)
            return state

    def status(self, workspace_id: str) -> dict[str, Any]:
        with self._locked():
            state = self._require(self._load(workspace_id))
            return self._status(state)

    @staticmethod
    def _status(state: dict[str, Any]) -> dict[str, Any]:
        status = source_status(state["source"])
        status["snapshot"] = state["source_revision"]
        status["snapshot_id"] = state["revision"]
        status["draft_version"] = state.get("draft_version", 0)
        status["changed"] = not status["available"] or status["current"] != status["snapshot"]
        return status

    def refresh(
        self,
        workspace_id: str,
        review: ReviewRequest,
        source_revision: dict[str, Any] | None = None,
        expected_revision: str | None = None,
        expected_source: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._locked():
            state = self._require(self._load(workspace_id))
            if expected_revision is not None and state["revision"] != expected_revision:
                raise WorkspaceConflict("Workspace snapshot changed")
            if expected_source is not None and state["source"] != expected_source:
                raise WorkspaceConflict("Workspace source changed")
            snapshot = self._snapshot(state["source"], review, source_revision)
            data = review.to_dict()
            changed = data != state["review"] or snapshot != state["source_revision"]
            state["draft"] = reconcile_draft(state["draft"], state["review"], data)
            state["draft_version"] = state.get("draft_version", 0) + 1
            state["review"] = data
            state["source_revision"] = snapshot
            if changed:
                state["generation"] = uuid.uuid4().hex
                state["revision"] = _digest([data, snapshot, state["generation"]])
            state["updated_at"] = time.time()
            self._write(state)
            return state

    def set_decision(
        self,
        workspace_id: str,
        decision: ReviewDecision,
        revision: str,
        pending: builtins.list[tuple[str, str]] | None = None,
        expected_draft: dict[str, Any] | None = None,
        expected_draft_version: int | None = None,
    ) -> dict[str, Any]:
        with self._locked():
            state = self._require(self._load(workspace_id))
            if state["revision"] != revision:
                raise WorkspaceConflict("Workspace snapshot changed")
            self._check_expected_draft(state, expected_draft, expected_draft_version)
            review = ReviewRequest.from_dict(state["review"])
            if decision.decision == Decision.APPROVE and pending:
                current = (
                    review.push_info.local_sha,
                    compute_diff_hash(review.files, review.pr_description),
                )
                if any(expected != current for expected in pending):
                    raise WorkspaceConflict(
                        "Review differs from the pending push. Deny the push and retry it."
                    )
            if decision.decision == Decision.APPROVE:
                source = state["source"]
                if pending or source.get("mode") in ("hook", "claude-hook"):
                    source = {**source, "head": state["source_revision"]["head"]}
                status = source_status(source)
                if not status["available"] or status["current"] != state["source_revision"]:
                    raise WorkspaceConflict("Workspace source changed or is unavailable")
            decision.bind_review(
                review,
                state["draft"]["ticks"],
                {"id": state["revision"], **state["source_revision"]},
            )
            state["decision"] = decision.to_dict()
            state["decision_revision"] = revision
            state["updated_at"] = time.time()
            self._write(state)
            return state

    def cleanup(
        self, grace_seconds: float = 30 * 24 * 60 * 60, protected_ids: set[str] | None = None
    ) -> builtins.list[str]:
        """Remove unambiguous sources unavailable continuously for the grace period."""
        removed: builtins.list[str] = []
        now = time.time()
        with self._locked():
            states = self._list_locked()
            counts: dict[str, int] = defaultdict(int)
            for state in states:
                identity = self.identity(state)
                if identity:
                    counts[identity] += 1
            for path in self.root.glob("*.json"):
                if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                    continue
                if protected_ids and path.stem in protected_ids:
                    continue
                try:
                    state = self._require(self._load(path.stem))
                    available = source_status(state["source"])["available"]
                    since = state.get("unavailable_since")
                    if available and since is not None:
                        state["unavailable_since"] = None
                        self._write(state)
                    elif not available and since is None:
                        state["unavailable_since"] = now
                        self._write(state)
                    elif not available and since is not None and now - since >= grace_seconds:
                        identity = self.identity(state)
                        if identity and counts[identity] > 1:
                            continue
                        fd = self._lease(path.stem, exclusive=True)
                        try:
                            path.unlink()
                            with contextlib.suppress(OSError):
                                (self.root / (".lease-" + path.stem)).unlink()
                            removed.append(path.stem)
                        finally:
                            os.close(fd)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        return removed
