"""Tests for durable review workspaces."""

from __future__ import annotations

import copy
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from serve_review.models import Decision, ReviewComment, ReviewDecision
from serve_review.workspace import (
    WorkspaceConflict,
    WorkspaceDraftConflict,
    WorkspaceInUse,
    WorkspaceStore,
    _digest,
    reconcile_draft,
    source_status,
)


@pytest.fixture
def source(tmp_path):
    subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
    return {
        "repo_path": str(tmp_path),
        "base": "main",
        "head": "feature",
        "description_path": None,
    }


@pytest.fixture
def revisions(monkeypatch):
    current = {"base": "b" * 40, "head": "a" * 40, "description": None}
    status = {"available": True, "current": current, "error": None}
    monkeypatch.setattr(
        "serve_review.workspace.source_status", lambda source: copy.deepcopy(status)
    )
    return status


def shifted(review, amount=10):
    result = copy.deepcopy(review)
    file = result.files[0]
    hunk = file.hunks[0]
    lines = [
        replace(
            line,
            new_line_no=line.new_line_no + amount if line.new_line_no else None,
            old_line_no=line.old_line_no + amount if line.old_line_no else None,
        )
        for line in hunk.lines
    ]
    result.files[0] = replace(file, hunks=[replace(hunk, header="@@ shifted @@", lines=lines)])
    return result


def test_persist_and_reopen_without_implicit_refresh(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    draft = {
        "comments": [{"body": "note", "file": "b/lib/header.h", "line": 1}],
        "overall": "draft",
        "descriptionComment": "text",
        "ticks": {"0:0": True},
    }
    store.save(state["id"], draft, state["revision"])
    other = WorkspaceStore(tmp_path / "store")
    reopened = other.open(source, shifted(sample_review))
    assert reopened["revision"] == state["revision"]
    assert reopened["draft"] == draft
    assert other.list() == [reopened]
    assert os.stat(other.root).st_mode & 0o777 == 0o700
    assert os.stat(other.root / (state["id"] + ".json")).st_mode & 0o777 == 0o600
    assert other.open({**source, "head": "another"}, sample_review)["id"] != state["id"]
    assert other.open({**source, "base": "other"}, sample_review)["id"] != state["id"]

    (tmp_path / "different").mkdir()
    subprocess.run(
        ["git", "-C", str(tmp_path / "different"), "init"], check=True, capture_output=True
    )
    assert (
        other.open({**source, "repo_path": str(tmp_path / "different")}, sample_review)["id"]
        != state["id"]
    )


@pytest.mark.parametrize(
    "update",
    [
        {"comments": "bad"},
        {"comments": [None]},
        {"comments": [{"body": 1}]},
        {"comments": [{"body": "text", "line": "1"}]},
        {"comments": [{"body": "text", "outdated": "false"}]},
        {"overall": []},
        {"descriptionComment": None},
        {"ticks": {"0:0": 1}},
        {"ticks": {"0:0": "yes"}},
    ],
)
def test_invalid_draft_is_not_saved(tmp_path, source, revisions, sample_review, update):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    draft = {**state["draft"], **update}
    with pytest.raises(ValueError):
        store.save(state["id"], draft, state["revision"])
    assert store.load(state["id"])["draft"] == state["draft"]


def test_reconcile_shift_and_mark_changed_comment_outdated(sample_review):
    old = sample_review.to_dict()
    new = shifted(sample_review).to_dict()
    draft = {
        "comments": [{"body": "note", "file": "b/lib/header.h", "line": 1}],
        "overall": "",
        "descriptionComment": "",
        "ticks": {"0:0": True},
    }
    carried = reconcile_draft(draft, old, new)
    assert carried["ticks"] == {"0:0": True}
    assert carried["comments"][0]["line"] == 11
    assert not carried["comments"][0].get("outdated")
    new["files"][0]["hunks"][0]["lines"][0]["content"] = "changed"
    changed = reconcile_draft(draft, old, new)
    assert changed["ticks"] == {}
    assert changed["comments"][0]["outdated"] is True
    assert changed["comments"][0]["body"] == "note"


def test_duplicate_hunks_are_ambiguous(sample_review):
    old = sample_review.to_dict()
    hunk = copy.deepcopy(old["files"][0]["hunks"][0])
    for line in hunk["lines"]:
        line["new_line_no"] += 20
    old["files"][0]["hunks"].append(hunk)
    draft = {
        "ticks": {"0:0": True, "0:1": True},
        "comments": [{"body": "note", "file": "b/lib/header.h", "line": 1}],
    }
    new = copy.deepcopy(old)
    new["files"][0]["hunks"][0]["header"] = "@@ shifted @@"
    result = reconcile_draft(draft, old, new)
    assert result["ticks"] == {}
    assert result["comments"][0]["outdated"] is True


def test_unchanged_files_keep_ambiguous_state_and_update_description(sample_review):
    old = sample_review.to_dict()
    old["files"][0]["hunks"].append(copy.deepcopy(old["files"][0]["hunks"][0]))
    draft = {
        "ticks": {"0:0": True, "0:1": True},
        "comments": [
            {"body": "note", "file": "b/lib/header.h", "line": 1},
            {"body": "description", "section": "pr_description"},
        ],
    }
    assert reconcile_draft(draft, old, copy.deepcopy(old)) == draft
    new = copy.deepcopy(old)
    new["pr_description"] = "updated"
    result = reconcile_draft(draft, old, new)
    assert result["ticks"] == draft["ticks"]
    assert result["comments"][0] == draft["comments"][0]
    assert result["comments"][1]["outdated"] is True


def test_refresh_unchanged_review_preserves_ambiguous_marks(
    tmp_path, source, revisions, sample_review
):
    file = sample_review.files[0]
    sample_review.files[0] = replace(file, hunks=[file.hunks[0], file.hunks[0]])
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    draft = {
        "ticks": {"0:0": True, "0:1": True},
        "comments": [{"body": "note", "file": file.new_path, "line": 1}],
        "overall": "",
        "descriptionComment": "",
    }
    saved = store.save(state["id"], draft, state["revision"])
    refreshed = store.refresh(state["id"], sample_review)
    assert refreshed["draft"] == draft
    assert refreshed["revision"] == state["revision"]
    assert refreshed["draft_version"] == saved["draft_version"] + 1
    changed_metadata = copy.deepcopy(sample_review)
    changed_metadata.push_info = replace(changed_metadata.push_info, remote_sha="d" * 40)
    again = store.refresh(state["id"], changed_metadata)
    assert again["draft"] == draft
    assert again["draft_version"] == refreshed["draft_version"] + 1


def test_return_to_prior_snapshot_does_not_restore_decision(
    tmp_path, source, revisions, sample_review
):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    approved = store.set_decision(state["id"], ReviewDecision(Decision.APPROVE), state["revision"])
    changed_review = copy.deepcopy(sample_review)
    changed_review.push_info = replace(changed_review.push_info, remote_sha="d" * 40)
    changed = store.refresh(state["id"], changed_review)
    assert changed["revision"] != state["revision"]
    restored = store.refresh(state["id"], sample_review)
    assert restored["review"] == state["review"]
    assert restored["source_revision"] == state["source_revision"]
    assert restored["revision"] not in (state["revision"], changed["revision"])
    assert restored["decision"] == approved["decision"]
    assert restored["decision_revision"] == state["revision"]
    assert restored["decision_revision"] != restored["revision"]
    with pytest.raises(WorkspaceConflict):
        store.set_decision(state["id"], ReviewDecision(Decision.APPROVE), state["revision"])


def test_description_comment_becomes_outdated(sample_review):
    old = sample_review.to_dict()
    new = copy.deepcopy(old)
    new["pr_description"] = "new description"
    draft = {
        "ticks": {},
        "comments": [{"section": "pr_description", "body": "note"}],
        "descriptionComment": "unsaved",
    }
    result = reconcile_draft(draft, old, new)
    assert result["comments"][0]["outdated"] is True
    assert result["descriptionComment"] == "unsaved"


def test_snapshot_conflicts_and_verdict_persistence(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    draft = {**state["draft"], "ticks": {"0:0": True}}
    store.save(state["id"], draft, state["revision"])
    decision = ReviewDecision(Decision.APPROVE, [ReviewComment("keep")], reviewed_hunks=["0:0"])
    saved = store.set_decision(state["id"], decision, state["revision"])
    assert ReviewDecision.from_dict(saved["decision"]).reviewed_hunks == ["0:0"]
    assert store.load(state["id"])["decision_revision"] == state["revision"]
    revisions["current"]["head"] = "c" * 40
    assert store.status(state["id"])["changed"]
    with pytest.raises(WorkspaceConflict):
        store.set_decision(state["id"], decision, state["revision"])
    new = shifted(sample_review)
    new.push_info = replace(new.push_info, local_sha="c" * 40)
    refreshed = store.refresh(state["id"], new)
    assert refreshed["decision_revision"] == state["revision"]
    assert refreshed["revision"] != state["revision"]
    with pytest.raises(WorkspaceConflict):
        store.save(state["id"], {}, state["revision"])
    with pytest.raises(WorkspaceConflict):
        store.set_decision(state["id"], decision, state["revision"])
    assert saved["decision"]["snapshot"]["diff_base"] is None
    with pytest.raises(WorkspaceConflict):
        store.refresh(state["id"], new, expected_revision=state["revision"])
    revisions["current"]["base"] = "d" * 40
    assert store.status(state["id"])["changed"]
    with pytest.raises(WorkspaceConflict):
        store.set_decision(state["id"], decision, refreshed["revision"])
    revisions.update(available=False, current=None, error="unavailable")
    with pytest.raises(WorkspaceConflict):
        store.set_decision(state["id"], decision, refreshed["revision"])


def test_draft_version_detects_aba_and_equal_saves(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    original = state["draft"]
    assert state["draft_version"] == 0
    changed = {**original, "overall": "changed"}
    first = store.save(state["id"], changed, state["revision"], expected_draft_version=0)
    assert first["draft_version"] == 1
    second = store.save(state["id"], original, state["revision"], expected_draft_version=1)
    assert second["draft_version"] == 2
    same = store.save(state["id"], original, state["revision"], expected_draft_version=2)
    assert same["draft_version"] == 3

    with pytest.raises(WorkspaceDraftConflict) as error:
        store.save(state["id"], changed, state["revision"], expected_draft_version=0)
    assert error.value.draft == original
    assert error.value.draft_version == 3
    with pytest.raises(WorkspaceDraftConflict) as error:
        store.set_decision(
            state["id"],
            ReviewDecision(Decision.APPROVE),
            state["revision"],
            expected_draft=original,
            expected_draft_version=0,
        )
    assert error.value.draft == original
    assert error.value.draft_version == 3
    assert store.load(state["id"]) == same

    accepted = store.set_decision(
        state["id"],
        ReviewDecision(Decision.APPROVE),
        state["revision"],
        expected_draft=original,
        expected_draft_version=3,
    )
    assert accepted["draft_version"] == 3


def test_decision_rejects_stale_expected_draft(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    original = state["draft"]
    decision = ReviewDecision(Decision.APPROVE)
    saved = store.set_decision(state["id"], decision, state["revision"], expected_draft=original)
    changed = {**original, "overall": "new draft", "ticks": {"0:0": True}}
    store.save(state["id"], changed, state["revision"])

    with pytest.raises(WorkspaceConflict):
        store.set_decision(
            state["id"], ReviewDecision(Decision.DENY), state["revision"], expected_draft=original
        )
    current = store.load(state["id"])
    assert current["draft"] == changed
    assert current["decision"] == saved["decision"]
    assert current["decision_revision"] == saved["decision_revision"]
    accepted = store.set_decision(
        state["id"], ReviewDecision(Decision.APPROVE), state["revision"], expected_draft=changed
    )
    assert accepted["decision"]["reviewed_hunks"] == ["0:0"]


def test_delete_workspace_is_explicit_and_idempotent(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    other = store.open({**source, "head": "other"}, sample_review)

    assert store.delete(state["id"]) is True
    assert store.load(state["id"]) is None
    assert store.load(other["id"]) == other
    assert store.delete(state["id"]) is False
    recreated = store.open(source, sample_review)
    assert recreated["id"] == state["id"]
    assert recreated["revision"] != state["revision"]
    with pytest.raises(WorkspaceConflict):
        store.save(state["id"], state["draft"], state["revision"])
    with pytest.raises(WorkspaceConflict):
        store.set_decision(state["id"], ReviewDecision(Decision.DENY), state["revision"])
    assert store.load(state["id"]) == recreated


def test_verdict_hunk_keys_include_files_without_hunks(tmp_path, source, revisions, sample_review):
    review = copy.deepcopy(sample_review)
    review.files.insert(
        0, replace(review.files[0], old_path="binary", new_path="binary", hunks=[])
    )
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, review)
    store.save(state["id"], {**state["draft"], "ticks": {"1:0": True}}, state["revision"])
    saved = store.set_decision(state["id"], ReviewDecision(Decision.DENY), state["revision"])
    verdict = saved["decision"]
    assert verdict["reviewed_hunks"] == ["1:0"]
    assert verdict["hunks"][0]["key"] == "1:0"
    assert verdict["hunks"][0]["reviewed"] is True


def test_legacy_workspace_without_diff_base(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    state["review"].pop("diff_base")
    store._write(state)
    saved = store.set_decision(state["id"], ReviewDecision(Decision.DENY), state["revision"])
    assert saved["decision"]["snapshot"]["diff_base"] is None


def test_legacy_workspace_without_generation(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    state.pop("generation")
    state["revision"] = _digest([state["review"], state["source_revision"]])
    store._write(state)

    reopened = store.open(source, sample_review)
    assert reopened["revision"] == state["revision"]
    saved = store.save(state["id"], state["draft"], state["revision"])
    assert saved["draft"] == state["draft"]
    decided = store.set_decision(state["id"], ReviewDecision(Decision.DENY), state["revision"])
    assert decided["decision_revision"] == state["revision"]
    refreshed = store.refresh(state["id"], sample_review)
    assert refreshed["revision"] == state["revision"]
    assert refreshed["draft"] == state["draft"]
    changed_review = copy.deepcopy(sample_review)
    changed_review.push_info = replace(changed_review.push_info, remote_sha="d" * 40)
    changed = store.refresh(state["id"], changed_review)
    assert changed["revision"] != state["revision"]
    restored = store.refresh(state["id"], sample_review)
    assert restored["revision"] not in (state["revision"], changed["revision"])


def test_unavailable_source_cleanup_has_grace(
    tmp_path, source, revisions, sample_review, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr("serve_review.workspace.time.time", lambda: now[0])
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    revisions.update(available=False, current=None, error="unavailable")
    assert store.cleanup(grace_seconds=10) == []
    now[0] += 9
    assert store.cleanup(grace_seconds=10) == []
    revisions.update(
        available=True,
        current={"base": "b" * 40, "head": "a" * 40, "description": None},
        error=None,
    )
    assert store.cleanup(grace_seconds=10) == []
    revisions.update(available=False, current=None, error="unavailable")
    assert store.cleanup(grace_seconds=10) == []
    now[0] += 10
    assert store.cleanup(grace_seconds=10, protected_ids={state["id"]}) == []
    assert store.load(state["id"]) is not None
    assert store.cleanup(grace_seconds=10) == [state["id"]]
    assert store.load(state["id"]) is None


def test_waiter_leases_protect_workspace_across_store_instances(
    tmp_path, source, revisions, sample_review
):
    first = WorkspaceStore(tmp_path / "store")
    second = WorkspaceStore(tmp_path / "store")
    state, first_fd = first.open_waiting(source, sample_review)
    other, second_fd = second.open_waiting(source, sample_review)
    assert other["id"] == state["id"]
    lease_path = first.root / (".lease-" + state["id"])
    assert lease_path.exists()
    try:
        with pytest.raises(WorkspaceInUse):
            second.delete(state["id"])
        revisions.update(available=False, current=None, error="unavailable")
        assert second.cleanup(grace_seconds=0) == []
        assert second.load(state["id"]) is not None
        assert lease_path.exists()

        first.release_waiter(first_fd)
        first_fd = None
        with pytest.raises(WorkspaceInUse):
            first.delete(state["id"])
        assert first.cleanup(grace_seconds=0) == []
    finally:
        if first_fd is not None:
            first.release_waiter(first_fd)
        second.release_waiter(second_fd)

    assert first.delete(state["id"]) is True
    assert second.load(state["id"]) is None
    assert not lease_path.exists()
    reopened, fd = second.open_waiting(source, sample_review)
    try:
        with pytest.raises(WorkspaceInUse):
            first.delete(reopened["id"])
    finally:
        second.release_waiter(fd)
    assert first.delete(reopened["id"])


def test_pending_cancel_blocks_new_waiters_until_cleared(tmp_path, source, sample_review):
    first = WorkspaceStore(tmp_path / "store")
    second = WorkspaceStore(tmp_path / "store")
    workspace, lease = first.open_waiting(source, sample_review)
    first.release_waiter(lease)

    generation = first.request_cancel(workspace["id"])
    with pytest.raises(WorkspaceInUse, match="deletion is pending"):
        second.open_waiting(source, sample_review)

    first.clear_cancel_request(workspace["id"], generation)
    reopened, lease = second.open_waiting(source, sample_review)
    try:
        assert reopened["id"] == workspace["id"]
    finally:
        second.release_waiter(lease)


def test_abandoned_cancel_request_expires(tmp_path, source, sample_review, monkeypatch):
    import serve_review.workspace as workspace_module

    now = [100.0]
    monkeypatch.setattr(workspace_module.time, "time", lambda: now[0])
    store = WorkspaceStore(tmp_path / "store")
    workspace, lease = store.open_waiting(source, sample_review)
    store.release_waiter(lease)
    store.request_cancel(workspace["id"])

    now[0] = 111.0
    reopened, lease = store.open_waiting(source, sample_review)
    try:
        assert reopened["id"] == workspace["id"]
    finally:
        store.release_waiter(lease)


def test_cleanup_removes_unavailable_workspace_after_waiter_releases(
    tmp_path, source, revisions, sample_review
):
    first = WorkspaceStore(tmp_path / "store")
    second = WorkspaceStore(tmp_path / "store")
    state, fd = first.open_waiting(source, sample_review)
    try:
        revisions.update(available=False, current=None, error="unavailable")
        assert second.cleanup(grace_seconds=0) == []
        assert second.load(state["id"]) is not None
    finally:
        first.release_waiter(fd)
    removed = second.cleanup(grace_seconds=0)
    if not removed:
        removed = second.cleanup(grace_seconds=0)
    assert removed == [state["id"]]
    assert first.load(state["id"]) is None
    assert not (first.root / (".lease-" + state["id"])).exists()


def test_source_status_resolves_refs_and_description(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    description = tmp_path / "description.md"
    description.write_text("first", encoding="utf-8")
    source = {
        "repo_path": str(tmp_path),
        "base": "0" * 40,
        "head": "HEAD",
        "description_path": str(description),
    }
    status = source_status(source)
    assert status["available"]
    assert status["current"]["base"] == "0" * 40
    assert status["current"]["head"] == git("rev-parse", "HEAD")
    description.write_text("second", encoding="utf-8")
    assert source_status(source)["current"]["description"] != status["current"]["description"]
    description.unlink()
    assert not source_status(source)["available"]


def test_annotated_tag_snapshot_uses_peeled_commit(tmp_path, sample_review):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "tag",
        "-a",
        "v1",
        "-m",
        "release",
    )
    commit = git("rev-parse", "HEAD")
    assert git("rev-parse", "v1") != commit
    sample_review.push_info = replace(sample_review.push_info, local_sha=commit)
    source = {"repo_path": str(tmp_path), "base": "v1", "head": "v1"}
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    assert state["source_revision"]["base"] == commit
    assert state["source_revision"]["head"] == commit
    assert not store.status(state["id"])["changed"]
    store.set_decision(state["id"], ReviewDecision(Decision.APPROVE), state["revision"])


def test_crlf_description_matches_review_snapshot(tmp_path, sample_review):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    description = tmp_path / "description.md"
    description.write_bytes(b"first\r\nsecond\r\n")
    sample_review.pr_description = description.read_text(encoding="utf-8")
    sample_review.push_info = replace(sample_review.push_info, local_sha=git("rev-parse", "HEAD"))
    source = {
        "repo_path": str(tmp_path),
        "base": "HEAD",
        "head": "HEAD",
        "description_path": str(description),
    }
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    assert not store.status(state["id"])["changed"]
    store.set_decision(state["id"], ReviewDecision(Decision.APPROVE), state["revision"])
    description.write_bytes(b"changed\r\n")
    assert store.status(state["id"])["changed"]


def test_branch_ref_spellings_share_workspace(tmp_path, sample_review):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    git("branch", "feature")
    sample_review.push_info = replace(sample_review.push_info, local_sha=git("rev-parse", "HEAD"))
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(tmp_path), "base": "HEAD", "head": "feature"}
    state = store.open(source, sample_review)
    assert state["source"]["head"] == "refs/heads/feature"
    assert store.open({**source, "head": "refs/heads/feature"}, sample_review)["id"] == state["id"]


@pytest.fixture
def linked_repositories(tmp_path, sample_review):
    repo = tmp_path / "repo"
    linked = tmp_path / "linked"
    clone = tmp_path / "clone"
    repo.mkdir()

    def git(path, *args):
        return subprocess.run(
            ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git(repo, "init", "-b", "main")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    git(repo, "branch", "other-base")
    git(repo, "switch", "-c", "feature")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "feature",
    )
    sample_review.push_info = replace(
        sample_review.push_info, local_sha=git(repo, "rev-parse", "HEAD")
    )
    git(repo, "switch", "main")
    git(repo, "worktree", "add", "--detach", str(linked), "feature")
    git(tmp_path, "clone", str(repo), str(clone))
    git(clone, "branch", "feature", "origin/feature")
    return repo, linked, clone


def test_linked_worktrees_share_workspace_but_clone_and_base_do_not(
    tmp_path, sample_review, linked_repositories
):
    repo, linked, clone = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": "feature"}
    first = store.open(source, sample_review)
    draft = {**first["draft"], "overall": "keep this draft"}
    store.save(first["id"], draft, first["revision"])
    second = store.open({**source, "repo_path": str(linked)}, sample_review)
    assert second["id"] == first["id"]
    assert second["draft"] == draft
    assert second["source"]["repo_path"] == str(linked)
    assert store.open({**source, "repo_path": str(clone)}, sample_review)["id"] != first["id"]
    assert store.open({**source, "base": "other-base"}, sample_review)["id"] != first["id"]


def test_same_remote_branch_reuses_workspace_across_clones_and_reconciles(
    tmp_path, sample_review, linked_repositories
):
    repo, _, clone = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    remote_url = str(repo)
    source = {
        "repo_path": str(repo),
        "base": "main",
        "head": "feature",
        "remote_url": remote_url,
        "branch_ref": "refs/heads/feature",
    }
    first = store.open(source, sample_review)
    draft = {
        **first["draft"],
        "comments": [{"body": "keep this comment", "file": "b/lib/header.h", "line": 1}],
    }
    store.save(first["id"], draft, first["revision"])
    store.set_decision(first["id"], ReviewDecision(Decision.APPROVE), first["revision"])

    changed_review = copy.deepcopy(sample_review)
    changed_file = changed_review.files[0]
    changed_hunk = changed_file.hunks[0]
    changed_lines = list(changed_hunk.lines)
    changed_lines[0] = replace(changed_lines[0], content="changed")
    changed_review.files[0] = replace(
        changed_file,
        hunks=[replace(changed_hunk, lines=changed_lines)],
    )
    changed_source = {
        **source,
        "repo_path": str(clone),
        "base": "other-base",
    }
    changed = store.open(
        changed_source,
        changed_review,
        source_revision={
            "base": "b" * 40,
            "head": "c" * 40,
            "description": None,
        },
    )

    assert changed["id"] == first["id"]
    assert changed["source"]["repo_path"] == str(clone)
    assert changed["source_revision"]["head"] == "c" * 40
    assert changed["source_revision"]["base"] == "b" * 40
    assert changed["draft"]["comments"][0]["body"] == "keep this comment"
    assert changed["draft"]["comments"][0]["outdated"] is True
    assert changed["decision"] is None
    with pytest.raises(WorkspaceConflict, match="snapshot changed"):
        store.set_decision(first["id"], ReviewDecision(Decision.APPROVE), first["revision"])


def test_remote_branch_submission_replaces_legacy_clone_duplicates(
    tmp_path, sample_review, linked_repositories
):
    repo, _, clone = linked_repositories
    remote_url = "https://example.test/project/repo.git"
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", remote_url],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(clone), "remote", "set-url", "origin", remote_url],
        check=True,
        capture_output=True,
    )
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": "feature"}
    first = store.open(source, sample_review)
    draft = {
        **first["draft"],
        "comments": [{"body": "preserve legacy comment", "file": "b/lib/header.h", "line": 1}],
    }
    store.save(first["id"], draft, first["revision"])
    store.open({**source, "repo_path": str(clone)}, sample_review)

    updated = store.open(
        {
            **source,
            "repo_path": str(clone),
            "remote_url": remote_url,
            "branch_ref": "refs/heads/feature",
        },
        sample_review,
    )

    assert updated["source"]["repo_path"] == str(clone)
    assert any(
        comment["body"] == "preserve legacy comment" for comment in updated["draft"]["comments"]
    )
    assert len(store.list()) == 1


def test_same_branch_name_on_different_remotes_stays_separate(
    tmp_path, sample_review, linked_repositories
):
    repo, _, clone = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {
        "repo_path": str(repo),
        "base": "main",
        "head": "feature",
        "remote_url": "https://example.test/first/repo.git",
        "branch_ref": "refs/heads/feature",
    }
    first = store.open(source, sample_review)
    second = store.open(
        {
            **source,
            "repo_path": str(clone),
            "remote_url": "https://example.test/second/repo.git",
        },
        sample_review,
    )
    assert second["id"] != first["id"]


@pytest.mark.parametrize("ref", ["HEAD", "feature~1", "refs/worktree/local"])
def test_checkout_local_refs_do_not_share_workspace(
    tmp_path, sample_review, linked_repositories, ref
):
    repo, linked, _ = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": ref}
    first = store.open(source, sample_review)
    second = store.open({**source, "repo_path": str(linked)}, sample_review)
    assert first["id"] != second["id"]


def test_refresh_rejects_source_changed_by_linked_worktree(
    tmp_path, sample_review, linked_repositories
):
    repo, linked, _ = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": "feature"}
    original = store.open(source, sample_review)
    reopened = store.open({**source, "repo_path": str(linked)}, sample_review)
    assert reopened["id"] == original["id"]
    with pytest.raises(WorkspaceConflict):
        store.refresh(
            original["id"],
            sample_review,
            expected_revision=original["revision"],
            expected_source=original["source"],
        )
    assert store.load(original["id"]) == reopened


def test_linked_worktree_concurrent_open_and_waiter_leases(
    tmp_path, sample_review, linked_repositories
):
    repo, linked, _ = linked_repositories
    first = WorkspaceStore(tmp_path / "store")
    second = WorkspaceStore(tmp_path / "store")
    sources = [
        {"repo_path": str(path), "base": "main", "head": "feature"} for path in (repo, linked)
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(store.open_waiting, source, sample_review)
            for store, source in zip((first, second), sources, strict=True)
        ]
        opened = [future.result() for future in futures]
    try:
        assert opened[0][0]["id"] == opened[1][0]["id"]
        with pytest.raises(WorkspaceInUse):
            first.delete(opened[0][0]["id"])
        first.release_waiter(opened[0][1])
        opened[0] = (opened[0][0], None)
        with pytest.raises(WorkspaceInUse):
            second.delete(opened[1][0]["id"])
    finally:
        for _, fd in opened:
            if fd is not None:
                first.release_waiter(fd)


def test_unresolved_legacy_workspace_cleanup_respects_grace(
    tmp_path, source, revisions, sample_review, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr("serve_review.workspace.time.time", lambda: now[0])
    store = WorkspaceStore(tmp_path / "store")
    state = store.open(source, sample_review)
    state["source"]["repo_path"] = str(tmp_path / "missing")
    state.pop("git_common_dir", None)
    store._write(state)
    revisions.update(available=False, current=None, error="unavailable")
    assert store.cleanup(grace_seconds=10) == []
    now[0] += 9
    assert store.cleanup(grace_seconds=10) == []
    now[0] += 1
    assert store.cleanup(grace_seconds=10) == [state["id"]]
    assert store.load(state["id"]) is None


def test_missing_legacy_worktree_resolves_relative_gitdir(
    tmp_path, sample_review, linked_repositories
):
    repo, _, _ = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": "feature"}
    current = store.open(source, sample_review)
    missing = tmp_path / "missing-checkout"
    gitdir = next((repo / ".git" / "worktrees").glob("*/gitdir"))
    gitdir.write_text(os.path.relpath(missing / ".git", gitdir.parent) + "\n")
    legacy = copy.deepcopy(current)
    legacy["source"]["repo_path"] = str(missing)
    legacy["id"] = _digest([str(missing), "refs/heads/main", "refs/heads/feature"])
    legacy.pop("git_common_dir", None)
    legacy["draft"]["overall"] = "missing checkout draft"
    store._write(legacy)

    assert store.open(source, sample_review)["id"] == current["id"]
    restored = store.load(legacy["id"])
    assert restored["git_common_dir"] == current["git_common_dir"]
    assert restored["draft"] == legacy["draft"]
    assert store.identity(restored) == store.identity(current)


def test_linked_worktree_reuses_single_legacy_record(tmp_path, sample_review, linked_repositories):
    repo, linked, _ = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": "feature"}
    state = store.open(source, sample_review)
    store.delete(state["id"])
    state["id"] = _digest([str(repo), "refs/heads/main", "refs/heads/feature"])
    state["draft"]["overall"] = "legacy draft"
    store._write(state)
    reopened, fd = store.open_waiting({**source, "repo_path": str(linked)}, sample_review)
    try:
        assert reopened["id"] == state["id"]
        assert reopened["draft"] == state["draft"]
        with pytest.raises(WorkspaceInUse):
            store.delete(state["id"])
    finally:
        store.release_waiter(fd)


def test_linked_worktree_legacy_divergent_records_and_waiters_are_preserved(
    tmp_path, sample_review, linked_repositories, monkeypatch
):
    repo, linked, _ = linked_repositories
    store = WorkspaceStore(tmp_path / "store")
    source = {"repo_path": str(repo), "base": "main", "head": "feature"}
    template = store.open(source, sample_review)
    store.delete(template["id"])
    legacy = []
    for path, text in ((repo, "first draft"), (linked, "second draft")):
        state = copy.deepcopy(template)
        state["source"]["repo_path"] = str(path)
        state["id"] = _digest([str(path), "refs/heads/main", "refs/heads/feature"])
        state["draft"]["overall"] = text
        store._write(state)
        decided = store.set_decision(
            state["id"], ReviewDecision(Decision.DENY, overall_comment=text), state["revision"]
        )
        legacy.append(decided)
    with store._locked():
        fd = store._lease(legacy[1]["id"], exclusive=False)
    try:
        reopened = store.open(source, sample_review)
        assert reopened["id"] == legacy[1]["id"]
        with store._locked():
            other_fd = store._lease(legacy[0]["id"], exclusive=False)
        try:
            with pytest.raises(WorkspaceConflict):
                store.open_waiting({**source, "repo_path": str(linked)}, sample_review)
        finally:
            store.release_waiter(other_fd)
        for state in legacy:
            preserved = store.load(state["id"])
            assert preserved["draft"] == state["draft"]
            assert preserved["decision"] == state["decision"]
        with pytest.raises(WorkspaceInUse):
            store.delete(legacy[1]["id"])
    finally:
        store.release_waiter(fd)
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda _: {"available": False, "current": None, "error": "unavailable"},
    )
    store.cleanup(grace_seconds=0)
    assert store.cleanup(grace_seconds=0) == []
    for state in legacy:
        preserved = store.load(state["id"])
        assert preserved["draft"] == state["draft"]
        assert preserved["decision"] == state["decision"]


def test_inline_description_and_mode_are_preserved(tmp_path, source, revisions, sample_review):
    store = WorkspaceStore(tmp_path / "store")
    sample_review.pr_description = "first"
    source = {**source, "description": "first", "mode": "hook"}
    state = store.open(source, sample_review)
    assert state["source"]["description"] == "first"
    assert state["source"]["mode"] == "hook"
    reopened = store.open({**source, "description": "second", "mode": "manual"}, sample_review)
    assert reopened["id"] == state["id"]
    assert reopened["source"]["description"] == "second"
    assert reopened["source"]["mode"] == "manual"
    assert reopened["revision"] == state["revision"]
    reopened = store.open({**source, "mode": "manual", "description": None}, sample_review)
    assert reopened["source"]["description"] == "second"
    path = str(tmp_path / "description.md")
    reopened = store.open({**source, "description": None, "description_path": path}, sample_review)
    assert reopened["source"]["description_path"] == path
    assert reopened["source"]["description"] is None
    reopened = store.open({**source, "mode": "manual", "description": None}, sample_review)
    assert reopened["source"]["description_path"] == path


@pytest.mark.parametrize("old_description", ["inline", "missing_file"])
@pytest.mark.parametrize("mode", ["hook", "claude-hook"])
def test_hook_open_does_not_inherit_description(
    tmp_path, source, revisions, sample_review, old_description, mode
):
    store = WorkspaceStore(tmp_path / "store")
    if old_description == "inline":
        old_source = {**source, "description": "old description", "mode": "manual"}
    else:
        path = tmp_path / "old-description.md"
        path.write_text("old description", encoding="utf-8")
        old_source = {**source, "description_path": str(path), "mode": "manual"}
    state = store.open(old_source, sample_review)
    if old_description == "missing_file":
        path.unlink()

    reopened = store.open({**source, "mode": mode}, sample_review)
    assert reopened["id"] == state["id"]
    assert reopened["source"]["description"] is None
    assert reopened["source"]["description_path"] is None
    assert store.load(state["id"])["source"] == reopened["source"]


def test_decision_parsers_preserve_reviewed_hunks_and_outdated_comments():
    body = {
        "reviewed_hunks": ["0:0"],
        "comments": [{"body": "keep", "file": "file.c", "line": 3, "outdated": True}],
    }
    for parser in (ReviewDecision.from_approve_body, ReviewDecision.from_deny_body):
        decision = parser(body)
        assert decision.reviewed_hunks == ["0:0"]
        assert decision.comments[0].outdated
        assert ReviewDecision.from_dict(decision.to_dict()) == decision
