"""Tests for the review server."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path
from httpx import ASGITransport, AsyncClient

from serve_review.models import Decision, ReviewDecision, ReviewRequest
from serve_review.server import ReviewServer, format_decision_human, format_decision_json


@pytest.fixture
def server(
    sample_review: ReviewRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ReviewServer]:
    monkeypatch.setattr("serve_review.cache.CACHE_DIR", tmp_path)
    revision = {
        "base": sample_review.push_info.remote_sha,
        "head": sample_review.push_info.local_sha,
        "description": None,
    }
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {"available": True, "current": revision, "error": None},
    )
    instance = ReviewServer(sample_review)
    try:
        yield instance
    finally:
        instance._release_waiter()


@pytest.fixture
async def client(server: ReviewServer) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=server.app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestReviewEndpoint:
    async def test_get_review(self, client: AsyncClient) -> None:
        resp = await client.get("/api/review")
        assert resp.status_code == 200
        data = resp.json()
        assert data["push_info"]["is_force_push"] is True
        assert len(data["commits"]) == 1
        assert len(data["files"]) == 1
        assert data["has_attention_flags"] is True
        assert data["draft_version"] == 0

    async def test_review_contains_flags(self, client: AsyncClient) -> None:
        resp = await client.get("/api/review")
        data = resp.json()
        first_line = data["files"][0]["hunks"][0]["lines"][0]
        assert len(first_line["flags"]) > 0
        assert first_line["flags"][0]["kind"] == "copyright"

    async def test_refresh_uses_stored_source(
        self,
        client: AsyncClient,
        server: ReviewServer,
        sample_review: ReviewRequest,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        original = server._workspace["source"].copy()
        source = {**original, "mode": "manual", "description": "updated"}
        server._store.open(source, sample_review)
        captured = []

        def build_review(source, review, revision):
            captured.append(source.copy())
            return review

        monkeypatch.setattr("serve_review.daemon.build_workspace_review", build_review)
        response = await client.post("/api/refresh")
        assert response.status_code == 200
        assert captured[-1] == original

        server._release_waiter()
        server._store.open(source, sample_review)
        response = await client.post("/api/refresh")
        assert response.status_code == 200
        assert captured[-1]["description"] == "updated"
        assert captured[-1]["mode"] == "manual"

    async def test_refresh_allows_new_decision_after_snapshot_changes(
        self,
        client: AsyncClient,
        server: ReviewServer,
        sample_review: ReviewRequest,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dataclasses import replace

        original = (await client.get("/api/review")).json()
        approved = await client.post(
            "/api/review/approve",
            json={
                "snapshot_id": original["snapshot_id"],
                "expected_draft": original["draft"],
                "expected_draft_version": original["draft_version"],
            },
        )
        assert approved.status_code == 200
        updated = ReviewRequest.from_dict(sample_review.to_dict())
        updated.push_info = replace(updated.push_info, local_sha="c" * 40)
        current = {
            "base": sample_review.push_info.remote_sha,
            "head": updated.push_info.local_sha,
            "description": None,
        }
        monkeypatch.setattr(
            "serve_review.workspace.source_status",
            lambda source: {"available": True, "current": current, "error": None},
        )
        monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: updated)
        refreshed = await client.post("/api/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["snapshot_id"] != original["snapshot_id"]
        assert refreshed.json()["decision"] is None
        assert server.decision is None
        denied = await client.post(
            "/api/review/deny",
            json={
                "snapshot_id": refreshed.json()["snapshot_id"],
                "expected_draft": refreshed.json()["draft"],
                "expected_draft_version": refreshed.json()["draft_version"],
            },
        )
        assert denied.status_code == 200
        assert (await server.wait_for_decision()).decision == Decision.APPROVE


@pytest.mark.parametrize("decide_before_refresh", [False, True])
async def test_waiter_survives_changed_refresh(
    client: AsyncClient,
    server: ReviewServer,
    sample_review: ReviewRequest,
    monkeypatch: pytest.MonkeyPatch,
    decide_before_refresh: bool,
) -> None:
    from dataclasses import replace

    original = (await client.get("/api/review")).json()
    waiting = asyncio.create_task(server.wait_for_decision())
    await asyncio.sleep(0)
    assert not waiting.done()
    updated = ReviewRequest.from_dict(sample_review.to_dict())
    updated.push_info = replace(updated.push_info, local_sha="c" * 40)
    current = {
        "base": sample_review.push_info.remote_sha,
        "head": updated.push_info.local_sha,
        "description": None,
    }
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {"available": True, "current": current, "error": None},
    )
    monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: updated)
    try:
        if decide_before_refresh:
            response = await client.post(
                "/api/review/deny",
                json={
                    "snapshot_id": original["snapshot_id"],
                    "expected_draft": original["draft"],
                    "expected_draft_version": original["draft_version"],
                },
            )
            assert response.status_code == 200
            assert not waiting.done()
        refreshed = await client.post("/api/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["snapshot_id"] != original["snapshot_id"]
        if decide_before_refresh:
            assert not waiting.done()
            assert refreshed.json()["decision"] is None
        else:
            assert not waiting.done()
            review = refreshed.json()
            response = await client.post(
                "/api/review/deny",
                json={
                    "snapshot_id": review["snapshot_id"],
                    "expected_draft": review["draft"],
                    "expected_draft_version": review["draft_version"],
                },
            )
            assert response.status_code == 200
        assert (await asyncio.wait_for(waiting, 1)).decision == Decision.DENY
    finally:
        if not waiting.done():
            waiting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiting


@pytest.mark.parametrize("endpoint", ["/api/draft", "/api/review/approve", "/api/review/deny"])
@pytest.mark.parametrize("missing", ["expected_draft", "expected_draft_version"])
async def test_mutations_require_draft_preconditions(
    client: AsyncClient, endpoint: str, missing: str
) -> None:
    review = (await client.get("/api/review")).json()
    body = {
        "snapshot_id": review["snapshot_id"],
        "expected_draft": review["draft"],
        "expected_draft_version": review["draft_version"],
    }
    if endpoint == "/api/draft":
        body.update(review["draft"])
    del body[missing]
    response = await client.post(endpoint, json=body)
    assert response.status_code == 400


@pytest.mark.parametrize("endpoint", ["/api/draft", "/api/review/approve", "/api/review/deny"])
@pytest.mark.parametrize("version", [None, -1, True, 1.5, "0"])
async def test_mutations_reject_invalid_draft_version(
    client: AsyncClient, endpoint: str, version: object
) -> None:
    review = (await client.get("/api/review")).json()
    body = {
        "snapshot_id": review["snapshot_id"],
        "expected_draft": review["draft"],
        "expected_draft_version": version,
    }
    if endpoint == "/api/draft":
        body.update(review["draft"])
    assert (await client.post(endpoint, json=body)).status_code == 400


async def test_legacy_workspace_defaults_draft_version_to_zero(
    client: AsyncClient, server: ReviewServer
) -> None:
    workspace = server._store.load(server._workspace["id"])
    assert workspace is not None
    workspace.pop("draft_version", None)
    server._store._write(workspace)
    review = (await client.get("/api/review")).json()
    assert review["draft_version"] == 0
    response = await client.post(
        "/api/draft",
        json={
            **review["draft"],
            "snapshot_id": review["snapshot_id"],
            "expected_draft": review["draft"],
            "expected_draft_version": 0,
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "saved", "draft_version": 1}


@pytest.mark.parametrize("endpoint", ["/api/draft", "/api/review/approve", "/api/review/deny"])
async def test_draft_version_checked_at_store_mutation(
    client: AsyncClient, server: ReviewServer, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    review = (await client.get("/api/review")).json()
    store = server._store
    save = store.save
    method_name = "save" if endpoint == "/api/draft" else "set_decision"
    mutate = getattr(store, method_name)

    def competing_save(*args, **kwargs):
        save(
            server._workspace["id"],
            review["draft"],
            review["snapshot_id"],
            expected_draft=review["draft"],
            expected_draft_version=review["draft_version"],
        )
        return mutate(*args, **kwargs)

    monkeypatch.setattr(store, method_name, competing_save)
    body = {
        "snapshot_id": review["snapshot_id"],
        "expected_draft": review["draft"],
        "expected_draft_version": review["draft_version"],
    }
    if endpoint == "/api/draft":
        body.update(review["draft"])
    response = await client.post(endpoint, json=body)
    assert response.status_code == 409
    assert response.json() == {
        "error": "draft_conflict",
        "draft": review["draft"],
        "draft_version": review["draft_version"] + 1,
    }
    assert server.decision is None


async def test_saving_unchanged_draft_increments_version(client: AsyncClient) -> None:
    review = (await client.get("/api/review")).json()
    response = await client.post(
        "/api/draft",
        json={
            **review["draft"],
            "snapshot_id": review["snapshot_id"],
            "expected_draft": review["draft"],
            "expected_draft_version": review["draft_version"],
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "status": "saved",
        "draft_version": review["draft_version"] + 1,
    }
    current = (await client.get("/api/review")).json()
    assert current["draft"] == review["draft"]
    assert current["draft_version"] == review["draft_version"] + 1


@pytest.mark.parametrize("action", ["approve", "deny"])
async def test_competing_draft_save_rejects_stale_save_and_verdict(
    client: AsyncClient, server: ReviewServer, action: str
) -> None:
    review = (await client.get("/api/review")).json()
    original = review["draft"]
    remote = {**original, "overall": "remote notes"}
    local = {**original, "overall": "local notes"}
    snapshot = review["snapshot_id"]
    version = review["draft_version"]
    response = await client.post(
        "/api/draft",
        json={
            **remote,
            "snapshot_id": snapshot,
            "expected_draft": original,
            "expected_draft_version": version,
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "saved", "draft_version": version + 1}
    response = await client.post(
        "/api/draft",
        json={
            **local,
            "snapshot_id": snapshot,
            "expected_draft": original,
            "expected_draft_version": version + 1,
        },
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": "draft_conflict",
        "draft": remote,
        "draft_version": version + 1,
    }
    response = await client.post(
        f"/api/review/{action}",
        json={
            "snapshot_id": snapshot,
            "expected_draft": original,
            "expected_draft_version": version + 1,
        },
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": "draft_conflict",
        "draft": remote,
        "draft_version": version + 1,
    }
    assert server.decision is None
    current = (await client.get("/api/review")).json()
    assert current["draft"] == remote
    assert current["draft_version"] == version + 1
    response = await client.post(
        f"/api/review/{action}",
        json={
            "snapshot_id": snapshot,
            "expected_draft": remote,
            "expected_draft_version": version + 1,
        },
    )
    assert response.status_code == 200
    assert (await server.wait_for_decision()).decision == Decision(action)


@pytest.mark.parametrize("action", ["approve", "deny"])
async def test_draft_aba_rejects_stale_save_and_verdict(
    client: AsyncClient, server: ReviewServer, action: str
) -> None:
    review = (await client.get("/api/review")).json()
    original = review["draft"]
    changed = {**original, "overall": "changed"}
    snapshot = review["snapshot_id"]
    version = review["draft_version"]
    for draft, expected, expected_version in (
        (changed, original, version),
        (original, changed, version + 1),
    ):
        response = await client.post(
            "/api/draft",
            json={
                **draft,
                "snapshot_id": snapshot,
                "expected_draft": expected,
                "expected_draft_version": expected_version,
            },
        )
        assert response.status_code == 200
        assert response.json() == {
            "status": "saved",
            "draft_version": expected_version + 1,
        }
    current = (await client.get("/api/review")).json()
    assert current["draft"] == original
    assert current["draft_version"] == version + 2
    stale = {
        "snapshot_id": snapshot,
        "expected_draft": original,
        "expected_draft_version": version,
    }
    response = await client.post("/api/draft", json={**changed, **stale})
    assert response.status_code == 409
    assert response.json() == {
        "error": "draft_conflict",
        "draft": original,
        "draft_version": version + 2,
    }
    response = await client.post(f"/api/review/{action}", json=stale)
    assert response.status_code == 409
    assert response.json() == {
        "error": "draft_conflict",
        "draft": original,
        "draft_version": version + 2,
    }
    assert server.decision is None
    response = await client.post(
        f"/api/review/{action}",
        json={**stale, "expected_draft_version": version + 2},
    )
    assert response.status_code == 200
    assert (await server.wait_for_decision()).decision == Decision(action)


async def test_reconcile_changed_snapshot_preserves_local_draft(
    client: AsyncClient, sample_review: ReviewRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = (await client.get("/api/review")).json()
    local = {
        **original["draft"],
        "overall": "local notes",
        "comments": [{"body": "description note", "section": "pr_description"}],
        "ticks": {"0:0": True},
    }
    updated = ReviewRequest.from_dict(sample_review.to_dict())
    updated.pr_description = "updated description"
    updated.files.clear()
    current = {
        "base": sample_review.push_info.remote_sha,
        "head": sample_review.push_info.local_sha,
        "description": "changed",
    }
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {"available": True, "current": current, "error": None},
    )
    monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: updated)
    response = await client.post("/api/refresh")
    assert response.status_code == 200
    refreshed = response.json()
    assert refreshed["snapshot_id"] != original["snapshot_id"]
    response = await client.post(
        "/api/reconcile",
        json={"snapshot_id": refreshed["snapshot_id"], "review": original, "draft": local},
    )
    assert response.status_code == 200
    merged = response.json()
    assert merged["draft"] == refreshed["draft"]
    assert merged["reconciled_draft"]["overall"] == "local notes"
    assert merged["reconciled_draft"]["comments"][0]["outdated"] is True
    assert merged["reconciled_draft"]["ticks"] == {}
    assert (await client.get("/api/review")).json()["draft"] == refreshed["draft"]
    stale = await client.post(
        "/api/reconcile",
        json={"snapshot_id": original["snapshot_id"], "review": original, "draft": local},
    )
    assert stale.status_code == 409
    saved = await client.post(
        "/api/draft",
        json={
            **merged["reconciled_draft"],
            "snapshot_id": refreshed["snapshot_id"],
            "expected_draft": merged["draft"],
            "expected_draft_version": merged["draft_version"],
        },
    )
    assert saved.status_code == 200
    assert (await client.get("/api/review")).json()["draft"] == merged["reconciled_draft"]


async def test_delete_rejects_pending_then_removes_decided_workspace(
    client: AsyncClient, server: ReviewServer
) -> None:
    review = (await client.get("/api/review")).json()
    waiting = asyncio.create_task(server.wait_for_decision())
    await asyncio.sleep(0)
    try:
        assert not waiting.done()
        response = await client.delete("/api/workspace")
        assert response.status_code == 409
        assert server._store.load(server._workspace["id"]) is not None
        response = await client.post(
            "/api/review/deny",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 200
        assert (await asyncio.wait_for(waiting, 1)).decision == Decision.DENY
        response = await client.delete("/api/workspace")
        assert response.status_code == 200
        assert response.json() == {"status": "removed"}
        assert server._store.load(server._workspace["id"]) is None
        assert (await client.get("/api/review")).status_code == 404
        assert (await client.get("/api/status")).status_code == 404
    finally:
        if not waiting.done():
            waiting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiting


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/status"),
        ("GET", "/api/review"),
        ("POST", "/api/refresh"),
        ("DELETE", "/api/workspace"),
    ],
)
async def test_missing_workspace_fails_pending_waiter(
    client: AsyncClient, server: ReviewServer, method: str, path: str
) -> None:
    waiting = asyncio.create_task(server.wait_for_decision())
    await asyncio.sleep(0)
    server._store._path(server._workspace["id"]).unlink()
    response = await client.request(method, path)
    assert response.status_code == 404
    with pytest.raises(OSError, match="Workspace not found"):
        await asyncio.wait_for(waiting, 1)
    assert server._closed.is_set()
    assert server._waiter_lease is None


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/api/status"), ("DELETE", "/api/workspace")]
)
async def test_missing_workspace_closes_after_decision(
    client: AsyncClient, server: ReviewServer, method: str, path: str
) -> None:
    review = (await client.get("/api/review")).json()
    body = {
        "snapshot_id": review["snapshot_id"],
        "expected_draft": review["draft"],
        "expected_draft_version": review["draft_version"],
    }
    assert (await client.post("/api/review/deny", json=body)).status_code == 200
    server._store._path(server._workspace["id"]).unlink()
    assert (await client.request(method, path)).status_code == 404
    assert server._closed.is_set()
    assert (await server.wait_for_decision()).decision == Decision.DENY


async def test_delete_waits_for_other_standalone_server(
    client: AsyncClient, server: ReviewServer, sample_review: ReviewRequest
) -> None:
    other = ReviewServer(sample_review, source=server._source)
    try:
        assert other._workspace["id"] == server._workspace["id"]
        transport = ASGITransport(app=other.app)  # type: ignore[arg-type]
        async with AsyncClient(transport=transport, base_url="http://test") as other_client:
            review = (await client.get("/api/review")).json()
            body = {
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            }
            response = await client.post("/api/review/approve", json=body)
            assert response.status_code == 200
            assert (await server.wait_for_decision()).decision == Decision.APPROVE
            response = await client.delete("/api/workspace")
            assert response.status_code == 409
            assert server._store.load(server._workspace["id"]) is not None
            response = await other_client.post("/api/review/deny", json=body)
            assert response.status_code == 200
            assert (await other.wait_for_decision()).decision == Decision.DENY
            response = await client.delete("/api/workspace")
            assert response.status_code == 200
            assert server._store.load(server._workspace["id"]) is None
    finally:
        other._release_waiter()


async def test_new_waiter_hides_persisted_decision(
    client: AsyncClient, server: ReviewServer, sample_review: ReviewRequest
) -> None:
    review = (await client.get("/api/review")).json()
    body = {
        "snapshot_id": review["snapshot_id"],
        "expected_draft": review["draft"],
        "expected_draft_version": review["draft_version"],
    }
    assert (await client.post("/api/review/approve", json=body)).status_code == 200

    other = ReviewServer(sample_review, source=server._source)
    try:
        transport = ASGITransport(app=other.app)  # type: ignore[arg-type]
        async with AsyncClient(transport=transport, base_url="http://test") as other_client:
            current = (await other_client.get("/api/review")).json()
            assert current["decision"] is None
            assert current["decision_revision"] is None
            assert (await other_client.post("/api/review/deny", json=body)).status_code == 200
            current = (await other_client.get("/api/review")).json()
            assert current["decision"]["decision"] == "deny"
            assert current["decision_revision"] == current["snapshot_id"]
    finally:
        other._release_waiter()


class TestContext:
    async def test_context_requires_file_and_revision_in_review(
        self, client: AsyncClient, server: ReviewServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataclasses import replace

        other_sha = "c" * 40
        server.review.commits.append(
            replace(server.review.commits[0], sha=other_sha, files=["other.txt"])
        )
        calls = []

        def context(repo, sha, path, start, count):
            calls.append((sha, path, start, count))
            return ["reviewed"]

        monkeypatch.setattr("serve_review.server.get_file_context", context)
        head_sha = server.review.push_info.local_sha
        for sha, path in (
            ("HEAD", "lib/header.h"),
            (head_sha, "secrets.txt"),
            (head_sha, "other.txt"),
            (other_sha, "lib/header.h"),
        ):
            response = await client.get("/api/context", params={"sha": sha, "file": path})
            assert response.status_code == 404
        assert calls == []

        for sha, path in (
            (head_sha, server.review.files[0].new_path),
            (head_sha, "lib/header.h"),
            (other_sha, "other.txt"),
        ):
            response = await client.get(
                "/api/context", params={"sha": sha, "file": path, "start": "-1", "count": "100"}
            )
            assert response.status_code == 200
            assert response.json()["lines"] == ["reviewed"]
        assert calls == [
            (head_sha, server.review.files[0].new_path, 1, 50),
            (head_sha, "lib/header.h", 1, 50),
            (other_sha, "other.txt", 1, 50),
        ]


@pytest.mark.parametrize("action", ["approve", "deny"])
@pytest.mark.parametrize("ticked", [True, False])
async def test_verdict_uses_saved_snapshot_and_ticks(
    client: AsyncClient,
    server: ReviewServer,
    sample_review: ReviewRequest,
    action: str,
    ticked: bool,
) -> None:
    review = (await client.get("/api/review")).json()
    draft = {**review["draft"], "ticks": {"0:0": ticked, "999:0": True}}
    response = await client.post(
        "/api/draft",
        json={
            **draft,
            "snapshot_id": review["snapshot_id"],
            "expected_draft": review["draft"],
            "expected_draft_version": review["draft_version"],
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "saved", "draft_version": review["draft_version"] + 1}
    response = await client.post(
        f"/api/review/{action}",
        json={
            "snapshot_id": review["snapshot_id"],
            "expected_draft": draft,
            "expected_draft_version": review["draft_version"] + 1,
            "reviewed_hunks": ["999:0"],
            "snapshot": {"base": "forged", "head": "forged"},
            "hunks": [{"new_path": "forged"}],
        },
    )
    assert response.status_code == 200
    decision = await server.wait_for_decision()
    assert decision.snapshot == {
        "id": review["snapshot_id"],
        "base": sample_review.push_info.remote_sha,
        "head": sample_review.push_info.local_sha,
        "description": None,
        "diff_base": None,
    }
    assert decision.reviewed_hunks == (["0:0"] if ticked else [])
    assert len(decision.hunks) == len(sample_review.files[0].hunks)
    hunk = decision.hunks[0]
    assert hunk["key"] == "0:0"
    assert hunk["old_path"] == sample_review.files[0].old_path
    assert hunk["new_path"] == sample_review.files[0].new_path
    assert hunk["header"] == sample_review.files[0].hunks[0].header
    assert hunk["reviewed"] is ticked
    assert hunk["lines"][0]["old_line_no"] == sample_review.files[0].hunks[0].lines[0].old_line_no
    assert ReviewDecision.from_dict(decision.to_dict()) == decision


async def test_hook_approval_checks_stored_snapshot(
    client: AsyncClient,
    server: ReviewServer,
    sample_review: ReviewRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    server._pending_push = True
    changed = ReviewRequest.from_dict(sample_review.to_dict())
    changed.push_info = replace(changed.push_info, local_sha="c" * 40)
    current = {
        "base": sample_review.push_info.remote_sha,
        "head": changed.push_info.local_sha,
        "description": None,
    }
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {"available": True, "current": current, "error": None},
    )
    state = server._store.refresh(server._workspace["id"], changed, source_revision=current)
    response = await client.post(
        "/api/review/approve",
        json={
            "snapshot_id": state["revision"],
            "expected_draft": state["draft"],
            "expected_draft_version": state.get("draft_version", 0),
        },
    )
    assert response.status_code == 409
    assert response.json()["error"] == (
        "Review differs from the pending push. Deny the push and retry it."
    )
    assert server.decision is None


class TestApprove:
    async def test_approve(self, client: AsyncClient, server: ReviewServer) -> None:
        review = (await client.get("/api/review")).json()
        resp = await client.post(
            "/api/review/approve",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
                "overall_comment": "Looks good",
                "comments": [{"body": "Check naming", "file": "main.py", "line": 4}],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "approved"

        decision = await asyncio.wait_for(server.wait_for_decision(), timeout=1.0)
        assert decision.decision == Decision.APPROVE
        assert decision.overall_comment == "Looks good"
        assert decision.comments[0].body == "Check naming"
        assert decision.comments[0].file == "main.py"

    async def test_double_submit_rejected(self, client: AsyncClient, server: ReviewServer) -> None:
        review = (await client.get("/api/review")).json()
        body = {
            "snapshot_id": review["snapshot_id"],
            "expected_draft": review["draft"],
            "expected_draft_version": review["draft_version"],
        }
        first = await client.post("/api/review/approve", json=body)
        assert first.status_code == 200
        resp = await client.post("/api/review/approve", json=body)
        assert resp.status_code == 409


class TestDeny:
    async def test_deny_with_comments(self, client: AsyncClient, server: ReviewServer) -> None:
        review = (await client.get("/api/review")).json()
        resp = await client.post(
            "/api/review/deny",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
                "overall_comment": "Fix copyright",
                "comments": [
                    {"body": "Wrong name here", "file": "header.h", "line": 1},
                ],
            },
        )
        assert resp.status_code == 200

        decision = await asyncio.wait_for(server.wait_for_decision(), timeout=1.0)
        assert decision.decision == Decision.DENY
        assert len(decision.comments) == 1
        assert decision.comments[0].body == "Wrong name here"

    async def test_deny_empty_comments(self, client: AsyncClient, server: ReviewServer) -> None:
        review = (await client.get("/api/review")).json()
        resp = await client.post(
            "/api/review/deny",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
                "overall_comment": "No good",
                "comments": [],
            },
        )
        assert resp.status_code == 200
        decision = await asyncio.wait_for(server.wait_for_decision(), timeout=1.0)
        assert decision.decision == Decision.DENY

    async def test_deny_requires_current_snapshot(
        self, client: AsyncClient, server: ReviewServer
    ) -> None:
        review = (await client.get("/api/review")).json()
        for supplied in (None, "stale"):
            body = {
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            }
            if supplied is not None:
                body["snapshot_id"] = supplied
            response = await client.post("/api/review/deny", json=body)
            assert response.status_code == 409
        assert server.decision is None
        response = await client.post(
            "/api/review/deny",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 200
        decision = await asyncio.wait_for(server.wait_for_decision(), timeout=1.0)
        assert decision.decision == Decision.DENY


class TestIndex:
    async def test_serves_html(self, client: AsyncClient) -> None:
        resp = await client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert "serve-review" in resp.text


class TestFormatters:
    def test_format_json_approve(self) -> None:
        from serve_review.models import ReviewDecision

        d = ReviewDecision(decision=Decision.APPROVE)
        result = format_decision_json(d)
        assert '"approve"' in result

    def test_format_human_deny(self) -> None:
        from serve_review.models import ReviewComment, ReviewDecision

        d = ReviewDecision(
            decision=Decision.DENY,
            overall_comment="Fix it",
            comments=[ReviewComment(body="Bad", file="f.py", line=10)],
        )
        result = format_decision_human(d)
        assert "CHANGES REQUESTED" in result
        assert "f.py:10" in result
        assert "Bad" in result

    def test_format_human_marks_only_outdated_comments(self) -> None:
        from serve_review.models import ReviewComment, ReviewDecision

        decision = ReviewDecision(
            decision=Decision.DENY,
            comments=[
                ReviewComment(body="old note", file="f.py", line=10, outdated=True),
                ReviewComment(body="current note", file="f.py", line=11),
            ],
        )
        result = format_decision_human(decision)
        assert "[outdated] f.py:10 - old note" in result
        assert "f.py:11 - current note" in result
        assert result.count("[outdated]") == 1


@pytest.mark.parametrize("action", ["approve", "deny", "cancel"])
async def test_standalone_retains_page_then_releases_port(
    server: ReviewServer,
    sample_review: ReviewRequest,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    import errno
    import socket

    import httpx

    from serve_review.server import run_server

    monkeypatch.setattr("serve_review.server._STANDALONE_IDLE_SECONDS", 0.75)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    task = asyncio.create_task(
        run_server(sample_review, host="127.0.0.1", port=port, source=server._source)
    )
    try:
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=1) as client:
            for _ in range(100):
                try:
                    response = await client.get("/api/review")
                    break
                except (httpx.ConnectError, httpx.ReadError):
                    if task.done():
                        await task
                        raise AssertionError(
                            "standalone server exited before a decision"
                        ) from None
                    await asyncio.sleep(0.01)
            else:
                if task.done():
                    await task
                raise AssertionError("standalone server did not start")
            assert response.status_code == 200
            if action == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            else:
                response = await client.post(
                    f"/api/review/{action}",
                    json={
                        "snapshot_id": response.json()["snapshot_id"],
                        "expected_draft": response.json()["draft"],
                        "expected_draft_version": response.json()["draft_version"],
                    },
                )
                assert response.status_code == 200
                decision = await asyncio.wait_for(task, 5)
                assert decision.decision == Decision(action)
                await asyncio.sleep(0.2)
                retained = await client.get("/api/review")
                assert retained.status_code == 200
                assert retained.json()["decision"]["decision"] == action
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    for _ in range(100):
        with socket.socket() as probe:
            result = probe.connect_ex(("127.0.0.1", port))
        if result == errno.ECONNREFUSED:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("standalone server did not stop")
    workspace = server._store.load(server._workspace["id"])
    assert workspace is not None
    if action != "cancel":
        assert workspace["decision"]["decision"] == action
