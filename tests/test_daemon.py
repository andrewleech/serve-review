"""Tests for the multi-review daemon server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import uvicorn

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

from httpx import ASGITransport, AsyncClient

from serve_review import cache
from serve_review.daemon import DaemonServer, build_workspace_review, workspace_commit_diff
from serve_review.models import (
    Decision,
    ReviewDecision,
    ReviewRequest,
    compute_diff_hash,
)
from serve_review.workspace import WorkspaceStore


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect CACHE_DIR to a per-test tmp dir so tests can't see each other."""
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def daemon() -> DaemonServer:
    return DaemonServer(host="127.0.0.1", port=8567)


@pytest.fixture
async def client(daemon: DaemonServer) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=daemon.app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _diff_hash(review: ReviewRequest) -> str:
    return compute_diff_hash(review.files)


async def _submit(client: AsyncClient, review: ReviewRequest) -> dict:
    resp = await client.post(
        "/api/queue",
        json={"review": review.to_dict(), "diff_hash": _diff_hash(review)},
    )
    return {"status": resp.status_code, "body": resp.json()}


async def _wait_for_subscribers(daemon: DaemonServer, count: int, timeout: float = 2.0) -> None:
    """Wait until the daemon has at least ``count`` browser SSE subscribers.

    Avoids racing the publisher against an SSE handler that hasn't yet
    registered itself.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while len(daemon.queue._browser_subscribers) < count:
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(
                f"only {len(daemon.queue._browser_subscribers)} subscribers after {timeout}s"
            )
        await asyncio.sleep(0.01)


def _free_port() -> int:
    """Pick an unused TCP port for binding a real uvicorn server."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


@pytest.fixture
async def live_daemon() -> AsyncIterator[tuple[DaemonServer, str]]:
    """Run a real uvicorn server in-process so SSE responses actually stream.

    httpx's ASGITransport buffers the entire response body before returning,
    which makes it unusable for testing Server-Sent Events. A real loopback
    server is the only way to exercise the streaming path end-to-end.
    """
    port = _free_port()
    server = DaemonServer(host="127.0.0.1", port=port)
    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    uvi = uvicorn.Server(config)
    serve_task = asyncio.create_task(uvi.serve())

    # Wait for the server to be ready to accept connections.
    deadline = asyncio.get_event_loop().time() + 5.0
    while not uvi.started:
        if asyncio.get_event_loop().time() > deadline:
            raise RuntimeError("uvicorn failed to start")
        await asyncio.sleep(0.01)

    base_url = f"http://127.0.0.1:{port}"
    try:
        yield server, base_url
    finally:
        uvi.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(serve_task, timeout=5.0)


async def _http_submit(base_url: str, review: ReviewRequest) -> dict:
    """Submit a review via a real HTTP client (used by SSE tests)."""
    async with AsyncClient(base_url=base_url) as c:
        resp = await c.post(
            "/api/queue",
            json={"review": review.to_dict(), "diff_hash": _diff_hash(review)},
        )
        return {"status": resp.status_code, "body": resp.json()}


@pytest.mark.parametrize("mode", ["refs", "hook"])
def test_collectors_ignore_repository_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_review: ReviewRequest, mode: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("-c", "init.defaultBranch=main", "init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    git("commit", "--allow-empty", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (repo / "change.txt").write_text("reviewed change\n")
    git("add", "change.txt")
    git("commit", "-q", "-m", "change")
    head = git("rev-parse", "HEAD")

    marker = tmp_path / "executed"
    payload = f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n"
    package = repo / "serve_review"
    package.mkdir()
    (package / "__init__.py").write_text(payload)
    (repo / "sitecustomize.py").write_text(payload)
    monkeypatch.setenv("PYTHONPATH", str(repo))

    source = {"repo_path": str(repo), "mode": mode}
    revision = {"base": base, "head": head, "description": None}
    review = build_workspace_review(source, sample_review, revision)
    commit_diff = workspace_commit_diff(str(repo), head)

    assert review.push_info.local_sha == head
    assert review.push_info.repo_path == str(repo)
    assert [file.new_path for file in review.files] == ["change.txt"]
    assert [file["new_path"] for file in commit_diff] == ["change.txt"]
    assert not marker.exists()


class TestSubmit:
    async def test_fresh_submit_returns_201(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        result = await _submit(client, sample_review)
        assert result["status"] == 201
        assert result["body"]["cached"] is False
        assert "review_id" in result["body"]

    async def test_cache_hit_returns_200_with_decision(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        # Pre-populate the cache for this exact diff.
        diff_hash = _diff_hash(sample_review)
        cache.store_decision(
            diff_hash,
            ReviewDecision(decision=Decision.APPROVE, overall_comment="cached ok"),
            branch="feature",
            remote="origin",
        )

        result = await _submit(client, sample_review)
        assert result["status"] == 200
        assert result["body"]["cached"] is True
        assert result["body"]["decision"]["decision"] == "approve"
        assert result["body"]["decision"]["overall_comment"] == "cached ok"

    async def test_cache_hit_includes_cached_at(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        diff_hash = _diff_hash(sample_review)
        cache.store_decision(
            diff_hash,
            ReviewDecision(decision=Decision.APPROVE),
        )

        result = await _submit(client, sample_review)
        assert result["status"] == 200
        assert "cached_at" in result["body"]
        # ISO 8601 timestamp; just sanity check the shape.
        assert "T" in result["body"]["cached_at"]


class TestQueue:
    async def test_empty_queue_returns_empty_list(self, client: AsyncClient) -> None:
        resp = await client.get("/api/queue")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_lists_submitted_reviews(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        await _submit(client, sample_review)
        resp = await client.get("/api/queue")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        item = data[0]
        assert item["branch"] == "feature"
        assert item["remote"] == "origin"
        assert item["commits_count"] == 1
        assert item["files_count"] == 1
        assert item["has_attention_flags"] is True
        assert item["is_force_push"] is True
        assert item["status"] == "pending"

    async def test_get_review_returns_full_data(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        submit = await _submit(client, sample_review)
        review_id = submit["body"]["review_id"]

        resp = await client.get(f"/api/queue/{review_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["push_info"]["is_force_push"] is True
        assert len(data["commits"]) == 1
        assert len(data["files"]) == 1
        assert data["has_attention_flags"] is True

    async def test_get_review_nonexistent_returns_404(self, client: AsyncClient) -> None:
        resp = await client.get("/api/queue/does-not-exist")
        assert resp.status_code == 404


class TestDecide:
    async def test_approve_persists_to_cache(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
    ) -> None:
        sample_review.diff_base = "d" * 40
        submit = await _submit(client, sample_review)
        review_id = submit["body"]["review_id"]

        resp = await client.post(
            f"/api/queue/{review_id}/approve",
            json={
                "overall_comment": "ship it",
                "reviewed_hunks": ["0:0", "999:0"],
                "comments": [{"body": "Rename this", "file": "src/main.py", "line": 8}],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "approved"

        cached = cache.lookup_cached_decision(_diff_hash(sample_review))
        assert cached is not None
        assert cached.decision.decision == Decision.APPROVE
        assert cached.decision.overall_comment == "ship it"
        assert cached.decision.comments[0].body == "Rename this"
        assert cached.decision.comments[0].file == "src/main.py"
        assert cached.decision.reviewed_hunks == ["0:0"]
        assert cached.decision.hunks[0]["key"] == "0:0"
        assert cached.decision.hunks[0]["reviewed"] is True
        assert cached.decision.hunks[0]["new_path"] == sample_review.files[0].new_path
        assert cached.decision.snapshot["head"] == sample_review.push_info.local_sha
        assert cached.decision.snapshot["diff_base"] == sample_review.diff_base
        replay = await _submit(client, sample_review)
        assert replay["body"]["decision"] == cached.decision.to_dict()
        assert cached.branch == "feature"
        assert cached.remote == "origin"

    async def test_deny_with_comments(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        submit = await _submit(client, sample_review)
        review_id = submit["body"]["review_id"]

        resp = await client.post(
            f"/api/queue/{review_id}/deny",
            json={
                "overall_comment": "needs work",
                "comments": [{"body": "fix this", "file": "lib/header.h", "line": 1}],
            },
        )
        assert resp.status_code == 200

    async def test_deny_does_not_persist_to_cache(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        # Replaying a cached deny would block legitimate retries of the same
        # diff, so denies must never reach the cache.
        submit = await _submit(client, sample_review)
        review_id = submit["body"]["review_id"]

        resp = await client.post(
            f"/api/queue/{review_id}/deny",
            json={"overall_comment": "Stale", "comments": []},
        )
        assert resp.status_code == 200
        assert cache.lookup_cached_decision(_diff_hash(sample_review)) is None

    async def test_approve_nonexistent_returns_404(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/api/queue/nope/approve",
            json={"overall_comment": ""},
        )
        assert resp.status_code == 404

    async def test_double_decide_returns_409(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        submit = await _submit(client, sample_review)
        review_id = submit["body"]["review_id"]

        first = await client.post(
            f"/api/queue/{review_id}/approve",
            json={"overall_comment": "ok"},
        )
        assert first.status_code == 200

        second = await client.post(
            f"/api/queue/{review_id}/approve",
            json={"overall_comment": "again"},
        )
        assert second.status_code == 409


class TestSSE:
    """SSE tests run against a real uvicorn server.

    httpx's ASGITransport buffers responses in full and never yields streamed
    bytes (it waits for the final ``more_body=False``), so a real loopback
    server is the only way to exercise the streaming path end-to-end.
    """

    async def test_client_sse_receives_decision(
        self,
        live_daemon: tuple[DaemonServer, str],
        sample_review: ReviewRequest,
    ) -> None:
        _, base_url = live_daemon
        submit = await _http_submit(base_url, sample_review)
        review_id = submit["body"]["review_id"]

        async def receive_decision() -> dict:
            async with (
                AsyncClient(base_url=base_url, timeout=10.0) as c,
                c.stream("GET", f"/api/queue/{review_id}/decision") as resp,
            ):
                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        return json.loads(line[len("data: ") :])
            raise AssertionError("stream ended without data line")

        receiver = asyncio.create_task(receive_decision())
        # Give the SSE handler a beat to attach itself.
        await asyncio.sleep(0.1)

        async with AsyncClient(base_url=base_url) as c:
            resp = await c.post(
                f"/api/queue/{review_id}/approve",
                json={"overall_comment": "yes"},
            )
        assert resp.status_code == 200

        decision_dict = await asyncio.wait_for(receiver, timeout=5.0)
        assert decision_dict["decision"] == "approve"
        assert decision_dict["overall_comment"] == "yes"

    async def test_browser_sse_receives_review_added(
        self,
        live_daemon: tuple[DaemonServer, str],
        sample_review: ReviewRequest,
    ) -> None:
        daemon, base_url = live_daemon

        async def receive_first_event() -> tuple[str, dict]:
            event_name: str | None = None
            async with (
                AsyncClient(base_url=base_url, timeout=10.0) as c,
                c.stream("GET", "/api/events") as resp,
            ):
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        event_name = line[len("event: ") :].strip()
                    elif line.startswith("data: ") and event_name is not None:
                        return event_name, json.loads(line[len("data: ") :])
            raise AssertionError("stream ended without data line")

        receiver = asyncio.create_task(receive_first_event())
        await _wait_for_subscribers(daemon, 1)
        await _http_submit(base_url, sample_review)

        name, payload = await asyncio.wait_for(receiver, timeout=5.0)
        assert name == "review_added"
        assert "id" in payload
        assert payload["summary"]["branch"] == "feature"

    async def test_browser_sse_receives_decided_then_removed(
        self,
        live_daemon: tuple[DaemonServer, str],
        sample_review: ReviewRequest,
    ) -> None:
        daemon, base_url = live_daemon

        async def collect_events(target_count: int) -> list[tuple[str, dict]]:
            events: list[tuple[str, dict]] = []
            event_name: str | None = None
            async with (
                AsyncClient(base_url=base_url, timeout=15.0) as c,
                c.stream("GET", "/api/events") as resp,
            ):
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        event_name = line[len("event: ") :].strip()
                    elif line.startswith("data: ") and event_name is not None:
                        events.append((event_name, json.loads(line[len("data: ") :])))
                        event_name = None
                        if len(events) >= target_count:
                            return events
            return events

        # We expect: review_added, review_decided, review_removed.
        receiver = asyncio.create_task(collect_events(3))
        await _wait_for_subscribers(daemon, 1)

        submit = await _http_submit(base_url, sample_review)
        review_id = submit["body"]["review_id"]
        async with AsyncClient(base_url=base_url) as c:
            await c.post(
                f"/api/queue/{review_id}/approve",
                json={"overall_comment": "ok"},
            )

        # ``decide`` schedules reap 3s later via call_later, so wait a bit
        # longer than that for the third event.
        events = await asyncio.wait_for(receiver, timeout=8.0)
        names = [name for name, _ in events]
        assert names == ["review_added", "review_decided", "review_removed"]
        assert events[1][1]["decision"]["decision"] == "approve"
        assert events[2][1]["id"] == review_id


class TestHealth:
    async def test_health_returns_status(self, client: AsyncClient) -> None:
        resp = await client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["port"] == 8567
        assert data["queued"] == 0

    async def test_health_includes_scheme(self, client: AsyncClient) -> None:
        resp = await client.get("/api/health")
        data = resp.json()
        assert data["scheme"] in ("http", "https")

    async def test_health_reflects_queued_count(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        await _submit(client, sample_review)
        resp = await client.get("/api/health")
        assert resp.json()["queued"] == 1


class TestRunDaemonHelpers:
    """Tests for helpers in run_daemon that we can exercise without uvicorn."""

    def test_serve_review_logging_is_idempotent(self) -> None:
        import logging

        from serve_review.daemon import _configure_serve_review_logging

        pkg_logger = logging.getLogger("serve_review")
        before = len(pkg_logger.handlers)
        _configure_serve_review_logging()
        _configure_serve_review_logging()
        after = len(pkg_logger.handlers)
        # Should add at most one handler regardless of how many times called.
        assert after - before <= 1


class TestDaemonServerScheme:
    """DaemonServer surfaces the configured scheme via /api/health."""

    async def test_https_scheme_in_health(self) -> None:
        from httpx import ASGITransport
        from httpx import AsyncClient as _AC

        from serve_review.daemon import DaemonServer as _DS

        server = _DS(host="127.0.0.1", port=8567, scheme="https")
        transport = ASGITransport(app=server.app)
        async with _AC(transport=transport, base_url="http://test") as ac:
            resp = await ac.get("/api/health")
            assert resp.json()["scheme"] == "https"


class TestCacheReplayDefense:
    """The server must recompute diff_hash from the submitted review.

    A client that supplies a hash matching a previously-approved diff but
    submits unrelated content must not get the cached APPROVE replayed.
    """

    async def test_client_supplied_hash_is_ignored(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        # Pre-populate cache under an unrelated, attacker-controlled hash.
        attacker_hash = "f" * 64
        cache.store_decision(
            attacker_hash,
            ReviewDecision(decision=Decision.APPROVE, overall_comment="forged"),
        )

        # Submit a fresh review claiming the cached hash. Server must
        # ignore the supplied hash and queue the review for real review.
        resp = await client.post(
            "/api/queue",
            json={"review": sample_review.to_dict(), "diff_hash": attacker_hash},
        )
        assert resp.status_code == 201
        assert resp.json()["cached"] is False


class TestBodyValidation:
    async def test_submit_missing_review_returns_400(self, client: AsyncClient) -> None:
        resp = await client.post("/api/queue", json={})
        assert resp.status_code == 400
        assert "error" in resp.json()

    async def test_submit_invalid_json_returns_400(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/api/queue",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 400

    async def test_oversized_body_returns_413(self, client: AsyncClient) -> None:
        # Lie about the size to skip actually allocating 5+ MiB in the test.
        resp = await client.post(
            "/api/queue",
            content=b"{}",
            headers={
                "content-type": "application/json",
                "content-length": str(10 * 1024 * 1024),
            },
        )
        assert resp.status_code == 413

    async def test_approve_invalid_json_returns_400(
        self, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        result = await _submit(client, sample_review)
        review_id = result["body"]["review_id"]
        resp = await client.post(
            f"/api/queue/{review_id}/approve",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 400


class TestOrphan:
    async def test_disconnect_marks_orphaned_and_reaps(
        self, daemon: DaemonServer, sample_review: ReviewRequest
    ) -> None:
        """Cancelling the client SSE stream transitions to orphaned, then reaps."""
        review_id, _ = daemon.queue.submit(sample_review, _diff_hash(sample_review))

        # Patch reap delay so the test runs in <1s.
        original_reap_delay = 3.0
        try:
            from serve_review import daemon as daemon_module

            daemon_module._REAP_DELAY = 0.05  # type: ignore[attr-defined]
        except AttributeError:
            pass

        # Simulate the SSE handler's CancelledError path.
        daemon.queue.mark_client_disconnected(review_id)
        item = daemon.queue.get_review(review_id)
        assert item is not None
        assert item.status == "orphaned"

        # Wait for the scheduled reap (3s default in this branch). Use a
        # short polling loop with generous deadline since we can't easily
        # patch the reap timer post-hoc.
        for _ in range(40):
            if daemon.queue.get_review(review_id) is None:
                break
            await asyncio.sleep(0.1)
        message = (
            f"review {review_id} not reaped after orphan; original delay {original_reap_delay}s"
        )
        assert daemon.queue.get_review(review_id) is None, message


class TestConcurrentReviews:
    async def test_two_concurrent_reviews_decide_independently(
        self,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
    ) -> None:
        """Two reviews submitted simultaneously each get their own decision."""
        # Submit two distinct reviews. We mutate sample_review's files to
        # produce two different diff hashes so the second one isn't a cache
        # hit on the first.
        from dataclasses import replace

        review_a = sample_review
        review_b = replace(sample_review, has_attention_flags=False)
        # Different content => different hash. Modify a line.
        from serve_review.models import DiffHunk, FileDiff

        first_file = review_b.files[0]
        modified_lines = [
            replace(line, content=line.content + " // b") for line in first_file.hunks[0].lines
        ]
        new_hunk = DiffHunk(header=first_file.hunks[0].header, lines=modified_lines)
        review_b = replace(
            review_b,
            files=[
                FileDiff(
                    old_path=first_file.old_path,
                    new_path=first_file.new_path,
                    is_new=first_file.is_new,
                    is_deleted=first_file.is_deleted,
                    is_rename=first_file.is_rename,
                    language=first_file.language,
                    hunks=[new_hunk],
                )
            ],
        )

        rid_a, _ = daemon.queue.submit(review_a, _diff_hash(review_a))
        rid_b, _ = daemon.queue.submit(review_b, _diff_hash(review_b))
        assert rid_a != rid_b
        assert daemon.queue.get_review(rid_a) is not None
        assert daemon.queue.get_review(rid_b) is not None

        # Decide them in interleaved order.
        wait_a = asyncio.create_task(daemon.queue.wait_for_decision(rid_a))
        wait_b = asyncio.create_task(daemon.queue.wait_for_decision(rid_b))
        await asyncio.sleep(0.01)
        assert daemon.queue.decide(
            rid_b, ReviewDecision(decision=Decision.DENY, overall_comment="b")
        )
        assert daemon.queue.decide(
            rid_a, ReviewDecision(decision=Decision.APPROVE, overall_comment="a")
        )

        decision_a = await asyncio.wait_for(wait_a, timeout=1.0)
        decision_b = await asyncio.wait_for(wait_b, timeout=1.0)
        assert decision_a.decision == Decision.APPROVE
        assert decision_a.overall_comment == "a"
        assert decision_b.decision == Decision.DENY
        assert decision_b.overall_comment == "b"


class TestCancel:
    async def test_cancel_marks_orphaned_and_reaps(
        self, daemon: DaemonServer, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        review_id, _ = daemon.queue.submit(sample_review, _diff_hash(sample_review))

        resp = await client.post(f"/api/queue/{review_id}/cancel")
        assert resp.status_code == 200
        assert resp.json() == {"status": "cancelled"}

        item = daemon.queue.get_review(review_id)
        assert item is not None
        assert item.status == "orphaned"

        for _ in range(40):
            if daemon.queue.get_review(review_id) is None:
                break
            await asyncio.sleep(0.1)
        assert daemon.queue.get_review(review_id) is None

    async def test_cancel_nonexistent_returns_409(self, client: AsyncClient) -> None:
        resp = await client.post("/api/queue/no-such-id/cancel")
        assert resp.status_code == 409

    async def test_cancel_already_decided_returns_409(
        self, daemon: DaemonServer, client: AsyncClient, sample_review: ReviewRequest
    ) -> None:
        review_id, _ = daemon.queue.submit(sample_review, _diff_hash(sample_review))
        daemon.queue.decide(review_id, ReviewDecision(decision=Decision.APPROVE))
        resp = await client.post(f"/api/queue/{review_id}/cancel")
        assert resp.status_code == 409

    async def test_cancel_wakes_wait_for_decision(
        self, daemon: DaemonServer, sample_review: ReviewRequest
    ) -> None:
        review_id, _ = daemon.queue.submit(sample_review, _diff_hash(sample_review))
        wait_task = asyncio.create_task(daemon.queue.wait_for_decision(review_id))
        await asyncio.sleep(0.01)
        daemon.queue.cancel(review_id)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(wait_task, timeout=1.0)


class TestWorkspaceEndpoints:
    @pytest.fixture
    def source_state(
        self, monkeypatch: pytest.MonkeyPatch, sample_review: ReviewRequest, tmp_path: Path
    ) -> tuple[dict, dict]:
        subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
        current = {
            "base": "b" * 40,
            "head": sample_review.push_info.local_sha,
            "description": None,
        }
        source = {"repo_path": str(tmp_path), "base": "main", "head": "feature"}

        def status(_source: dict) -> dict:
            return {"available": True, "current": dict(current), "error": None}

        monkeypatch.setattr("serve_review.workspace.source_status", status)
        monkeypatch.setattr("serve_review.daemon.source_status", status)
        return source, current

    async def open_workspace(
        self, client: AsyncClient, review: ReviewRequest, source: dict
    ) -> tuple[str, dict]:
        response = await client.post(
            "/api/queue", json={"review": review.to_dict(), "source": source}
        )
        assert response.status_code == 201
        review_id = response.json()["review_id"]
        response = await client.get(f"/api/queue/{review_id}")
        assert response.status_code == 200
        return review_id, response.json()

    async def test_linked_worktrees_share_tab_and_wake_both_waiters(
        self,
        tmp_path: Path,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
    ) -> None:
        repo = tmp_path / "repo"
        linked = tmp_path / "linked"
        repo.mkdir()

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("init", "-b", "main")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        )
        git("switch", "-c", "feature")
        git(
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
            sample_review.push_info, local_sha=git("rev-parse", "HEAD")
        )
        git("switch", "main")
        git("worktree", "add", "--detach", str(linked), "feature")
        source = {"repo_path": str(repo), "base": "main", "head": "feature"}
        first = await client.post(
            "/api/queue", json={"review": sample_review.to_dict(), "source": source}
        )
        assert first.status_code == 201
        review_id = first.json()["review_id"]
        first_waiter = asyncio.create_task(
            daemon.queue.wait_for_decision(review_id, first.json()["waiter_token"])
        )
        second = await client.post(
            "/api/queue",
            json={
                "review": sample_review.to_dict(),
                "source": {**source, "repo_path": str(linked)},
            },
        )
        assert second.status_code == 201
        other_id = second.json()["review_id"]
        second_waiter = asyncio.create_task(
            daemon.queue.wait_for_decision(other_id, second.json()["waiter_token"])
        )
        review = (await client.get(f"/api/queue/{review_id}")).json()
        try:
            assert other_id == review_id
            assert first.json()["waiter_token"] != second.json()["waiter_token"]
            queue = await client.get("/api/queue")
            assert queue.status_code == 200
            assert len(queue.json()) == 1
            response = await client.post(
                f"/api/queue/{review_id}/approve",
                json={
                    "snapshot_id": review["snapshot_id"],
                    "expected_draft": review["draft"],
                    "expected_draft_version": review["draft_version"],
                },
            )
            assert response.status_code == 200
            assert (await asyncio.wait_for(first_waiter, 1)).decision == Decision.APPROVE
            assert (await asyncio.wait_for(second_waiter, 1)).decision == Decision.APPROVE
        finally:
            for waiter in (first_waiter, second_waiter):
                if not waiter.done():
                    waiter.cancel()

    @pytest.mark.parametrize("transition", ["decision", "refresh", "submit"])
    async def test_orphaned_workspace_keeps_waiting_clients(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
        transition: str,
    ) -> None:
        source, _ = source_state
        review_id, review = await self.open_workspace(client, sample_review, source)
        waiting = asyncio.create_task(daemon.queue.wait_for_decision(review_id))
        await asyncio.sleep(0)
        daemon.queue.mark_client_disconnected(review_id)
        url = f"/api/queue/{review_id}"
        if transition == "refresh":
            events = daemon.queue.subscribe_browser()
            monkeypatch.setattr(
                "serve_review.daemon.build_workspace_review", lambda *_: sample_review
            )
            response = await client.post(f"{url}/refresh")
            assert response.status_code == 200
            event = events.get_nowait()
            assert event["event"] == "review_updated"
            assert event["id"] == review_id
            assert event["summary"]["status"] == "pending"
            review = response.json()
        elif transition == "submit":
            response = await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source}
            )
            assert response.status_code == 201
            assert response.json()["review_id"] == review_id
        response = await client.post(
            f"{url}/approve",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 200
        assert (await asyncio.wait_for(waiting, 1)).decision == Decision.APPROVE

    async def test_old_waiter_receives_decision_after_workspace_reopened(
        self, daemon: DaemonServer, sample_review: ReviewRequest, source_state: tuple[dict, dict]
    ) -> None:
        source, _ = source_state
        review_id, _, _ = daemon.queue.submit_workspace(source, sample_review)
        waiting = asyncio.create_task(daemon.queue.wait_for_decision(review_id))
        await asyncio.sleep(0)
        assert daemon.queue.decide(review_id, ReviewDecision(decision=Decision.APPROVE))
        daemon.queue.submit_workspace(source, sample_review)
        assert (await asyncio.wait_for(waiting, 1)).decision == Decision.APPROVE
        next_waiter = asyncio.create_task(daemon.queue.wait_for_decision(review_id))
        await asyncio.sleep(0)
        assert not next_waiter.done()
        assert daemon.queue.decide(review_id, ReviewDecision(decision=Decision.DENY))
        assert (await asyncio.wait_for(next_waiter, 1)).decision == Decision.DENY

    async def test_reconcile_preserves_server_draft_and_conditional_save_rejects_races(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source, current = source_state
        review_id, original = await self.open_workspace(client, sample_review, source)
        url = f"/api/queue/{review_id}"
        local = {
            **original["draft"],
            "overall": "local notes",
            "comments": [{"body": "description note", "section": "pr_description"}],
            "ticks": {"0:0": True},
        }
        updated = ReviewRequest.from_dict(sample_review.to_dict())
        updated.pr_description = "updated description"
        updated.files.clear()
        current["description"] = "changed"
        monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: updated)
        refreshed = await client.post(f"{url}/refresh")
        assert refreshed.status_code == 200
        snapshot = refreshed.json()["snapshot_id"]
        response = await client.post(
            f"{url}/reconcile",
            json={"snapshot_id": snapshot, "review": original, "draft": local},
        )
        assert response.status_code == 200
        merged = response.json()
        assert merged["draft"] == original["draft"]
        assert merged["reconciled_draft"]["overall"] == "local notes"
        assert merged["reconciled_draft"]["comments"][0]["outdated"] is True
        assert merged["reconciled_draft"]["ticks"] == {}
        assert (await client.get(url)).json()["draft"] == original["draft"]
        stale = await client.post(
            f"{url}/reconcile",
            json={"snapshot_id": original["snapshot_id"], "review": original, "draft": local},
        )
        assert stale.status_code == 409
        remote = {**merged["draft"], "overall": "remote notes"}
        assert (
            await client.post(
                f"{url}/draft",
                json={
                    **remote,
                    "snapshot_id": snapshot,
                    "expected_draft": merged["draft"],
                    "expected_draft_version": merged["draft_version"],
                },
            )
        ).status_code == 200
        conflict = await client.post(
            f"{url}/draft",
            json={
                **merged["reconciled_draft"],
                "snapshot_id": snapshot,
                "expected_draft": merged["draft"],
                "expected_draft_version": merged["draft_version"],
            },
        )
        assert conflict.status_code == 409
        assert conflict.json() == {
            "error": "draft_conflict",
            "draft": remote,
            "draft_version": merged["draft_version"] + 1,
        }
        assert (await client.get(url)).json()["draft"] == remote
        saved = await client.post(
            f"{url}/draft",
            json={
                **merged["reconciled_draft"],
                "snapshot_id": snapshot,
                "expected_draft": remote,
                "expected_draft_version": merged["draft_version"] + 1,
            },
        )
        assert saved.status_code == 200
        assert (await client.get(url)).json()["draft"] == merged["reconciled_draft"]

    async def test_mapped_loopback_can_submit_workspace(
        self, daemon: DaemonServer, sample_review: ReviewRequest, source_state: tuple[dict, dict]
    ) -> None:
        transport = ASGITransport(app=daemon.app, client=("::ffff:127.0.0.1", 12345))
        async with AsyncClient(transport=transport, base_url="http://test") as local:
            response = await local.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        assert response.status_code == 201
        assert response.json()["waiter_token"]

    async def test_draft_and_decision_require_expected_draft(
        self, client: AsyncClient, sample_review: ReviewRequest, source_state: tuple[dict, dict]
    ) -> None:
        review_id, review = await self.open_workspace(client, sample_review, source_state[0])
        url = f"/api/queue/{review_id}"
        snapshot = review["snapshot_id"]
        for action, body in (
            ("draft", {**review["draft"], "snapshot_id": snapshot}),
            ("approve", {"snapshot_id": snapshot}),
            ("deny", {"snapshot_id": snapshot}),
        ):
            response = await client.post(f"{url}/{action}", json=body)
            assert response.status_code == 400
        for action in ("draft", "approve", "deny"):
            body = {"snapshot_id": snapshot, "expected_draft": review["draft"]}
            if action == "draft":
                body.update(review["draft"])
            response = await client.post(f"{url}/{action}", json=body)
            assert response.status_code == 400
        assert (await client.get(url)).json()["draft"] == review["draft"]
        assert (await client.get(url)).json()["decision"] is None

    async def test_draft_save_notifies_each_subscriber_only_on_success(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        review_id, review = await self.open_workspace(client, sample_review, source_state[0])
        url = f"/api/queue/{review_id}/draft"
        subscribers = [daemon.queue.subscribe_browser(), daemon.queue.subscribe_browser()]
        original = review["draft"]
        updated = {**original, "overall": "private notes"}
        body = {
            "snapshot_id": review["snapshot_id"],
            "expected_draft": original,
            "expected_draft_version": review["draft_version"],
        }
        response = await client.post(url, json={**updated, **body})
        assert response.status_code == 200
        for events in subscribers:
            assert events.get_nowait() == {
                "event": "draft_updated",
                "id": review_id,
                "snapshot_id": review["snapshot_id"],
                "draft_version": review["draft_version"] + 1,
            }
            assert events.empty()

        current_body = {
            **body,
            "expected_draft": updated,
            "expected_draft_version": review["draft_version"] + 1,
        }
        response = await client.post(url, json={**updated, **current_body})
        assert response.status_code == 200
        for events in subscribers:
            assert events.get_nowait() == {
                "event": "draft_updated",
                "id": review_id,
                "snapshot_id": review["snapshot_id"],
                "draft_version": review["draft_version"] + 2,
            }
            assert events.empty()

        stale = await client.post(url, json={**updated, **body})
        assert stale.status_code == 409
        invalid = await client.post(
            url,
            json={
                **updated,
                **current_body,
                "expected_draft_version": review["draft_version"] + 2,
                "comments": {},
            },
        )
        assert invalid.status_code == 400
        for events in subscribers:
            assert events.empty()

    async def test_workspace_status_reports_draft_version_and_snapshot(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        review_id, review = await self.open_workspace(client, sample_review, source_state[0])
        url = f"/api/queue/{review_id}"
        store = daemon.queue.store
        with store._locked():
            state = store._load(review_id)
            assert state is not None
            state.pop("draft_version")
            store._write(state)
        status = (await client.get(f"{url}/status")).json()
        assert status["snapshot_id"] == review["snapshot_id"]
        assert status["draft_version"] == 0
        response = await client.post(
            f"{url}/draft",
            json={
                **review["draft"],
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": 0,
            },
        )
        assert response.status_code == 200
        status = (await client.get(f"{url}/status")).json()
        assert status["snapshot_id"] == review["snapshot_id"]
        assert status["draft_version"] == 1

    @pytest.mark.parametrize("action", ["draft", "approve", "deny"])
    async def test_draft_version_rejects_delayed_equal_draft(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        action: str,
    ) -> None:
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        ).json()
        review_id = submission["review_id"]
        token = submission["waiter_token"]
        url = f"/api/queue/{review_id}"
        review = (await client.get(url)).json()
        draft = review["draft"]
        version = review["draft_version"]
        body = {
            "snapshot_id": review["snapshot_id"],
            "expected_draft": draft,
            "expected_draft_version": version,
        }
        saved = await client.post(f"{url}/draft", json={**draft, **body})
        assert saved.status_code == 200
        current = (await client.get(url)).json()
        assert current["draft"] == draft
        assert current["draft_version"] == version + 1
        stale_body = {**draft, **body} if action == "draft" else body
        stale = await client.post(f"{url}/{action}", json=stale_body)
        assert stale.status_code == 409
        assert stale.json() == {
            "error": "draft_conflict",
            "draft": draft,
            "draft_version": version + 1,
        }
        current = (await client.get(url)).json()
        assert current["draft"] == draft
        assert current["draft_version"] == version + 1
        assert current["decision"] is None
        assert not daemon.queue._waiter_decisions[token].done()

    @pytest.mark.parametrize("action", ["approve", "deny"])
    async def test_stale_decision_cannot_overwrite_concurrent_draft(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        action: str,
    ) -> None:
        submission = await client.post(
            "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
        )
        review_id = submission.json()["review_id"]
        token = submission.json()["waiter_token"]
        url = f"/api/queue/{review_id}"
        review = (await client.get(url)).json()
        draft = {**review["draft"], "overall": "another reviewer"}
        saved = await client.post(
            f"{url}/draft",
            json={
                **draft,
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert saved.status_code == 200
        response = await client.post(
            f"{url}/{action}",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
                "overall_comment": "stale decision",
            },
        )
        assert response.status_code == 409
        assert response.json() == {
            "error": "draft_conflict",
            "draft": draft,
            "draft_version": review["draft_version"] + 1,
        }
        current = (await client.get(url)).json()
        assert current["draft"] == draft
        assert current["decision"] is None
        assert not daemon.queue._waiter_decisions[token].done()

    async def test_manual_retry_hides_previous_decision(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        body = {"review": sample_review.to_dict(), "source": source_state[0]}
        first = (await client.post("/api/queue", json=body)).json()
        url = f"/api/queue/{first['review_id']}"
        review = (await client.get(url)).json()
        response = await client.post(
            f"{url}/deny",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 200
        assert (await client.get(url)).json()["decision"]["decision"] == "deny"
        second = (await client.post("/api/queue", json=body)).json()
        assert second["review_id"] == first["review_id"]
        assert not daemon.queue._waiter_decisions[second["waiter_token"]].done()
        assert (await client.get(url)).json()["decision"] is None
        summary = next(
            item
            for item in (await client.get("/api/queue")).json()
            if item["id"] == first["review_id"]
        )
        assert summary["decision"] is None

    @pytest.mark.parametrize("mode", ["manual", "hook"])
    @pytest.mark.parametrize("connected", [False, True])
    async def test_delete_cancels_active_waiter(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        mode: str,
        connected: bool,
    ) -> None:
        source = {**source_state[0], "mode": mode}
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source}
            )
        ).json()
        review_id = submission["review_id"]
        token = submission["waiter_token"]
        future = daemon.queue._waiter_decisions[token]
        if connected:
            daemon.queue._connected_waiters.add(token)
        response = await client.delete(f"/api/workspaces/{review_id}")
        assert response.status_code == 200
        assert daemon.queue.store.load(review_id) is None
        assert not daemon.queue._pending_pushes.get(review_id)
        if connected:
            # The decision stream still owns the future and reports the cancellation.
            with pytest.raises(RuntimeError, match="review cancelled"):
                future.result()
        else:
            assert token not in daemon.queue._waiter_decisions

    async def test_delete_cancels_waiter_in_another_daemon(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        second = DaemonServer(host="127.0.0.1", port=8568)
        second.queue.store = WorkspaceStore(daemon.queue.store.root)
        source = {**source_state[0], "mode": "hook"}
        review_id, _, token = second.queue.submit_workspace(source, sample_review)
        second.queue._connected_waiters.add(token)
        future = second.queue._waiter_decisions[token]
        events = daemon.queue.subscribe_browser()
        response = await client.delete(f"/api/workspaces/{review_id}")
        assert response.status_code == 200
        assert second.queue._pending_pushes[review_id] == {}
        assert second.queue._waiter_leases == {}
        with pytest.raises(RuntimeError, match="review cancelled"):
            future.result()
        assert daemon.queue.store.load(review_id) is None
        assert events.get_nowait() == {"event": "review_removed", "id": review_id}
        reopened_id, _, reopened_token = second.queue.submit_workspace(source, sample_review)
        assert reopened_id == review_id
        assert not second.queue._waiter_decisions[reopened_token].done()
        second.queue.cancel_waiters(review_id)

    async def test_delete_reaps_workspace_removed_by_another_process(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        ).json()
        review_id = submission["review_id"]
        daemon.queue._expire_waiter(review_id, submission["waiter_token"])
        other_store = WorkspaceStore(daemon.queue.store.root)
        assert other_store.delete(review_id)
        events = daemon.queue.subscribe_browser()

        response = await client.delete(f"/api/workspaces/{review_id}")
        assert response.status_code == 200
        assert response.json() == {"status": "removed"}
        assert daemon.queue.get_review(review_id) is None
        assert review_id not in daemon.queue._workspace_ids
        assert events.get_nowait() == {"event": "review_removed", "id": review_id}
        assert events.empty()
        assert (await client.delete(f"/api/workspaces/{review_id}")).status_code == 404

    @pytest.mark.parametrize("suffix", ["", "/status"])
    async def test_get_reaps_workspace_removed_by_another_process(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        suffix: str,
    ) -> None:
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        ).json()
        review_id = submission["review_id"]
        daemon.queue._expire_waiter(review_id, submission["waiter_token"])
        assert WorkspaceStore(daemon.queue.store.root).delete(review_id)
        events = daemon.queue.subscribe_browser()

        response = await client.get(f"/api/queue/{review_id}{suffix}")
        assert response.status_code == 404
        assert daemon.queue.get_review(review_id) is None
        assert review_id not in daemon.queue._workspace_ids
        assert events.get_nowait() == {"event": "review_removed", "id": review_id}

    @pytest.mark.parametrize("suffix", ["", "/status"])
    async def test_get_missing_workspace_preserves_external_waiter(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        suffix: str,
    ) -> None:
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        ).json()
        review_id = submission["review_id"]
        daemon.queue._expire_waiter(review_id, submission["waiter_token"])
        store = WorkspaceStore(daemon.queue.store.root)
        _, lease = store.open_waiting(source_state[0], sample_review)
        events = daemon.queue.subscribe_browser()
        try:
            store._path(review_id).unlink()
            assert (await client.delete(f"/api/workspaces/{review_id}")).status_code == 409
            assert (await client.get(f"/api/queue/{review_id}{suffix}")).status_code == 404
            assert daemon.queue.get_review(review_id) is not None
            assert events.empty()
        finally:
            store.release_waiter(lease)
        assert (await client.get(f"/api/queue/{review_id}{suffix}")).status_code == 404
        assert daemon.queue.get_review(review_id) is None
        assert events.get_nowait() == {"event": "review_removed", "id": review_id}

    @pytest.mark.parametrize("state", ["unavailable", "decided"])
    async def test_delete_removes_inactive_workspace(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
        state: str,
    ) -> None:
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        ).json()
        review_id = submission["review_id"]
        token = submission["waiter_token"]
        url = f"/api/queue/{review_id}"
        if state == "decided":
            review = (await client.get(url)).json()
            response = await client.post(
                f"{url}/deny",
                json={
                    "snapshot_id": review["snapshot_id"],
                    "expected_draft": review["draft"],
                    "expected_draft_version": review["draft_version"],
                },
            )
            assert response.status_code == 200
            assert (
                await daemon.queue.wait_for_decision(review_id, token)
            ).decision == Decision.DENY
            daemon.queue._expire_waiter(review_id, token)
        else:
            daemon.queue._expire_waiter(review_id, token)
            monkeypatch.setattr(
                "serve_review.workspace.source_status",
                lambda _: {"available": False, "current": None, "error": "unavailable"},
            )
        decisions = []
        monkeypatch.setattr(daemon.queue, "decide", lambda *args: decisions.append(args))
        approvals = []
        monkeypatch.setattr(
            cache, "store_decision", lambda *args, **kwargs: approvals.append(args)
        )
        events = daemon.queue.subscribe_browser()
        response = await client.delete(f"/api/workspaces/{review_id}")
        assert response.status_code == 200
        assert daemon.queue.store.load(review_id) is None
        assert daemon.queue.get_review(review_id) is None
        assert (await client.get(url)).status_code == 404
        assert events.get_nowait() == {"event": "review_removed", "id": review_id}
        assert events.empty()
        assert decisions == []
        assert approvals == []

    async def test_remote_client_cannot_submit_workspace_source(
        self, daemon: DaemonServer, sample_review: ReviewRequest, source_state: tuple[dict, dict]
    ) -> None:
        transport = ASGITransport(app=daemon.app, client=("192.0.2.1", 12345))
        async with AsyncClient(transport=transport, base_url="http://test") as remote:
            response = await remote.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source_state[0]}
            )
        assert response.status_code == 403
        assert daemon.queue.get_summaries() == []

    @pytest.mark.parametrize(
        ("field", "value"),
        [("comments", {}), ("overall", []), ("descriptionComment", None), ("ticks", [])],
    )
    async def test_draft_rejects_invalid_field_types(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        field: str,
        value: object,
    ) -> None:
        review_id, review = await self.open_workspace(client, sample_review, source_state[0])
        draft = dict(review["draft"])
        draft[field] = value
        response = await client.post(
            f"/api/queue/{review_id}/draft",
            json={
                **draft,
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 400
        assert (await client.get(f"/api/queue/{review_id}")).json()["draft"] == review["draft"]

    async def test_draft_refresh_and_snapshot_bound_decisions(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source, current = source_state
        review_id, original = await self.open_workspace(client, sample_review, source)
        url = f"/api/queue/{review_id}"
        draft = {
            "comments": [],
            "overall": "notes",
            "descriptionComment": "",
            "ticks": {"0:0": True},
        }
        saved = await client.post(
            f"{url}/draft",
            json={
                **draft,
                "snapshot_id": original["snapshot_id"],
                "expected_draft": original["draft"],
                "expected_draft_version": original["draft_version"],
            },
        )
        assert saved.status_code == 200
        assert (await client.get(url)).json()["draft"] == draft
        status = (await client.get(f"{url}/status")).json()
        assert status["available"] is True
        assert status["changed"] is False

        updated = ReviewRequest.from_dict(sample_review.to_dict())
        updated.push_info = replace(updated.push_info, local_sha="c" * 40)
        current["head"] = updated.push_info.local_sha
        assert (await client.get(f"{url}/status")).json()["changed"] is True
        stale_source = await client.post(
            f"{url}/approve",
            json={
                "snapshot_id": original["snapshot_id"],
                "expected_draft": draft,
                "expected_draft_version": original["draft_version"] + 1,
            },
        )
        assert stale_source.status_code == 409
        captured = []

        def build(_source: dict, _review: ReviewRequest, revision: dict) -> ReviewRequest:
            captured.append(dict(revision))
            return updated

        monkeypatch.setattr("serve_review.daemon.build_workspace_review", build)
        response = await client.post(f"{url}/refresh")
        assert response.status_code == 200
        assert captured == [current]
        refreshed = response.json()
        assert refreshed["snapshot_id"] != original["snapshot_id"]
        assert refreshed["draft"]["overall"] == "notes"
        assert refreshed["draft"]["ticks"] == {"0:0": True}
        assert (await client.get(f"{url}/status")).json()["changed"] is False

        stale_draft = await client.post(
            f"{url}/draft",
            json={
                **draft,
                "snapshot_id": original["snapshot_id"],
                "expected_draft": refreshed["draft"],
                "expected_draft_version": refreshed["draft_version"],
            },
        )
        assert stale_draft.status_code == 409
        for action in ("approve", "deny"):
            response = await client.post(
                f"{url}/{action}",
                json={
                    "snapshot_id": original["snapshot_id"],
                    "expected_draft": refreshed["draft"],
                    "expected_draft_version": refreshed["draft_version"],
                },
            )
            assert response.status_code == 409
        assert (await client.get(url)).json()["draft"] == refreshed["draft"]

    @pytest.mark.parametrize("action", ["approve", "deny"])
    async def test_verdict_retains_workspace_and_delivers_reviewed_hunks(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        action: str,
    ) -> None:
        review_id, review = await self.open_workspace(client, sample_review, source_state[0])
        url = f"/api/queue/{review_id}"
        draft = {**review["draft"], "ticks": {"0:0": True, "999:0": True}}
        assert (
            await client.post(
                f"{url}/draft",
                json={
                    **draft,
                    "snapshot_id": review["snapshot_id"],
                    "expected_draft": review["draft"],
                    "expected_draft_version": review["draft_version"],
                },
            )
        ).status_code == 200
        response = await client.post(
            f"{url}/{action}",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": draft,
                "expected_draft_version": review["draft_version"] + 1,
                "reviewed_hunks": ["999:0"],
                "snapshot": {"base": "forged", "head": "forged"},
                "hunks": [{"new_path": "forged", "reviewed": True}],
                "overall_comment": "done",
            },
        )
        assert response.status_code == 200
        decision = await asyncio.wait_for(daemon.queue.wait_for_decision(review_id), timeout=1)
        assert decision.reviewed_hunks == ["0:0"]
        assert decision.snapshot == {
            "id": review["snapshot_id"],
            **source_state[1],
            "diff_base": None,
        }
        assert decision.hunks[0]["new_path"] == sample_review.files[0].new_path
        assert decision.hunks[0]["key"] == "0:0"
        assert decision.hunks[0]["header"] == sample_review.files[0].hunks[0].header
        assert decision.hunks[0]["reviewed"] is True
        assert (
            decision.hunks[0]["lines"][0]["content"]
            == sample_review.files[0].hunks[0].lines[0].content
        )
        stream = await client.get(f"{url}/decision")
        assert stream.status_code == 200
        assert '"reviewed_hunks": ["0:0"]' in stream.text
        retained = (await client.get(url)).json()
        assert retained["decision"]["decision"] == action
        assert retained["decision"]["reviewed_hunks"] == ["0:0"]
        assert retained["decision"]["snapshot"] == decision.snapshot
        assert retained["decision"]["hunks"] == decision.hunks
        assert retained["decision_revision"] == review["snapshot_id"]
        assert any(item["id"] == review_id for item in (await client.get("/api/queue")).json())
        restarted = DaemonServer(host="127.0.0.1", port=8567)
        assert restarted.queue.get_review(review_id) is not None
        assert restarted.queue.store.load(review_id)["decision"]["decision"] == action

    @pytest.mark.parametrize("mode", ["hook", "claude-hook"])
    async def test_hook_approval_uses_pinned_head_when_branch_moves(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        tmp_path: Path,
        mode: str,
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()

        git("-c", "init.defaultBranch=main", "init", "-q")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        git("config", "commit.gpgsign", "false")
        git("commit", "--allow-empty", "-q", "-m", "base")
        git("checkout", "-q", "-b", "feature")
        git("commit", "--allow-empty", "-q", "-m", "reviewed")
        pinned = git("rev-parse", "HEAD")
        review = ReviewRequest.from_dict(sample_review.to_dict())
        review.push_info = replace(review.push_info, repo_path=str(repo), local_sha=pinned)
        source = {"repo_path": str(repo), "base": "main", "head": "feature", "mode": mode}
        submission = await client.post(
            "/api/queue", json={"review": review.to_dict(), "source": source}
        )
        assert submission.status_code == 201
        review_id = submission.json()["review_id"]
        token = submission.json()["waiter_token"]
        url = f"/api/queue/{review_id}"
        workspace = (await client.get(url)).json()
        snapshot = workspace["snapshot_id"]
        git("commit", "--allow-empty", "-q", "-m", "later")
        assert (await client.get(f"{url}/status")).json()["changed"] is True

        response = await client.post(
            f"{url}/approve",
            json={
                "snapshot_id": snapshot,
                "expected_draft": workspace["draft"],
                "expected_draft_version": workspace["draft_version"],
            },
        )
        assert response.status_code == 200
        assert (
            await daemon.queue.wait_for_decision(review_id, token)
        ).decision == Decision.APPROVE

    @pytest.mark.parametrize("field", ["base", "description"])
    async def test_hook_approval_still_checks_other_source_inputs(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
        field: str,
    ) -> None:
        source, current = source_state
        source["mode"] = "hook"

        def status(resolved_source: dict) -> dict:
            resolved = dict(current)
            if resolved_source["head"] == sample_review.push_info.local_sha:
                resolved["head"] = sample_review.push_info.local_sha
            return {"available": True, "current": resolved, "error": None}

        monkeypatch.setattr("serve_review.workspace.source_status", status)
        review_id, review = await self.open_workspace(client, sample_review, source)
        current["head"] = "c" * 40
        current[field] = "changed"
        response = await client.post(
            f"/api/queue/{review_id}/approve",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 409

    async def test_hook_approval_rejects_unavailable_pinned_head(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source, current = source_state
        source["mode"] = "hook"
        review_id, review = await self.open_workspace(client, sample_review, source)

        def status(resolved_source: dict) -> dict:
            if resolved_source["head"] == sample_review.push_info.local_sha:
                return {"available": False, "current": None, "error": "missing commit"}
            return {"available": True, "current": dict(current), "error": None}

        monkeypatch.setattr("serve_review.workspace.source_status", status)
        response = await client.post(
            f"/api/queue/{review_id}/approve",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 409

    async def test_refreshed_hook_cannot_approve_different_pending_push(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source, current = source_state
        source["mode"] = "hook"
        submission = await client.post(
            "/api/queue", json={"review": sample_review.to_dict(), "source": source}
        )
        review_id = submission.json()["review_id"]
        token = submission.json()["waiter_token"]
        url = f"/api/queue/{review_id}"
        updated = ReviewRequest.from_dict(sample_review.to_dict())
        updated.push_info = replace(updated.push_info, local_sha="c" * 40)
        current["head"] = updated.push_info.local_sha
        monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: updated)
        refreshed = await client.post(f"{url}/refresh")
        assert refreshed.status_code == 200
        snapshot = refreshed.json()["snapshot_id"]
        response = await client.post(
            f"{url}/approve",
            json={
                "snapshot_id": snapshot,
                "expected_draft": refreshed.json()["draft"],
                "expected_draft_version": refreshed.json()["draft_version"],
            },
        )
        assert response.status_code == 409
        assert "Deny the push and retry" in response.json()["error"]
        assert not daemon.queue._waiter_decisions[token].done()
        assert (
            await client.post(
                f"{url}/deny",
                json={
                    "snapshot_id": snapshot,
                    "expected_draft": refreshed.json()["draft"],
                    "expected_draft_version": refreshed.json()["draft_version"],
                },
            )
        ).status_code == 200
        assert (await daemon.queue.wait_for_decision(review_id, token)).decision == Decision.DENY

    async def test_pending_push_retry_hides_previous_decision(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = {**source_state[0], "mode": "hook"}
        submission = await client.post(
            "/api/queue", json={"review": sample_review.to_dict(), "source": source}
        )
        review_id = submission.json()["review_id"]
        first_token = submission.json()["waiter_token"]
        url = f"/api/queue/{review_id}"
        review = (await client.get(url)).json()
        snapshot = review["snapshot_id"]
        assert (
            await client.post(
                f"{url}/approve",
                json={
                    "snapshot_id": snapshot,
                    "expected_draft": review["draft"],
                    "expected_draft_version": review["draft_version"],
                },
            )
        ).status_code == 200
        assert (
            await daemon.queue.wait_for_decision(review_id, first_token)
        ).decision == Decision.APPROVE
        assert (await client.get(url)).json()["decision"]["decision"] == "approve"

        retry = await client.post(
            "/api/queue", json={"review": sample_review.to_dict(), "source": source}
        )
        assert retry.status_code == 201
        assert retry.json()["review_id"] == review_id
        token = retry.json()["waiter_token"]
        assert not daemon.queue._waiter_decisions[token].done()
        assert (await client.get(url)).json()["decision"] is None
        summary = next(
            item for item in (await client.get("/api/queue")).json() if item["id"] == review_id
        )
        assert summary["decision"] is None
        reconciled = await client.post(
            f"{url}/reconcile",
            json={"snapshot_id": snapshot, "review": review, "draft": review["draft"]},
        )
        assert reconciled.status_code == 200
        assert reconciled.json()["decision"] is None
        monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: sample_review)
        refreshed = await client.post(f"{url}/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["decision"] is None
        snapshot = refreshed.json()["snapshot_id"]
        assert (
            await client.post(
                f"{url}/approve",
                json={
                    "snapshot_id": snapshot,
                    "expected_draft": refreshed.json()["draft"],
                    "expected_draft_version": refreshed.json()["draft_version"],
                },
            )
        ).status_code == 200
        assert (
            await daemon.queue.wait_for_decision(review_id, token)
        ).decision == Decision.APPROVE
        assert (await client.get(url)).json()["decision"]["decision"] == "approve"

    @pytest.mark.parametrize("difference", ["sha", "diff", "description"])
    async def test_approval_rejects_mismatched_pending_push(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        difference: str,
    ) -> None:
        source, _ = source_state
        source["mode"] = "hook"
        review_id, review = await self.open_workspace(client, sample_review, source)
        other = ReviewRequest.from_dict(sample_review.to_dict())
        if difference == "sha":
            other.push_info = replace(other.push_info, local_sha="c" * 40)
        elif difference == "diff":
            other.files.clear()
        else:
            other.pr_description = "different push"
        second = await client.post(
            "/api/queue", json={"review": other.to_dict(), "source": source}
        )
        assert second.status_code == 201
        assert second.json()["review_id"] == review_id
        response = await client.post(
            f"/api/queue/{review_id}/approve",
            json={
                "snapshot_id": review["snapshot_id"],
                "expected_draft": review["draft"],
                "expected_draft_version": review["draft_version"],
            },
        )
        assert response.status_code == 409
        assert (await client.get(f"/api/queue/{review_id}")).json()["decision"] is None

    async def test_push_waiter_disconnect_and_expiry(
        self,
        live_daemon: tuple[DaemonServer, str],
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        daemon, base_url = live_daemon
        source = {**source_state[0], "mode": "hook"}
        other = ReviewRequest.from_dict(sample_review.to_dict())
        other.push_info = replace(other.push_info, local_sha="c" * 40)
        async with AsyncClient(base_url=base_url, timeout=5) as client:
            first = await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source}
            )
            second = await client.post(
                "/api/queue", json={"review": other.to_dict(), "source": source}
            )
            third = await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source}
            )
            assert third.status_code == 201
            assert third.json()["review_id"] == first.json()["review_id"]
            assert first.status_code == second.status_code == 201
            review_id = first.json()["review_id"]
            assert second.json()["review_id"] == review_id
            first_token = first.json()["waiter_token"]
            second_token = second.json()["waiter_token"]
            assert first_token and second_token and first_token != second_token
            url = f"/api/queue/{review_id}"
            third_token = third.json()["waiter_token"]
            assert third_token and third_token not in (first_token, second_token)
            workspace = (await client.get(url)).json()
            snapshot_id = workspace["snapshot_id"]
            assert (
                await client.post(
                    f"{url}/approve",
                    json={
                        "snapshot_id": snapshot_id,
                        "expected_draft": workspace["draft"],
                        "expected_draft_version": workspace["draft_version"],
                    },
                )
            ).status_code == 409

            async with client.stream(
                "GET", f"{url}/decision", params={"waiter": second_token}
            ) as stream:
                assert stream.status_code == 200
                assert second_token in daemon.queue._connected_waiters
                daemon.queue._expire_waiter(review_id, second_token)
                assert second_token in daemon.queue._pending_pushes[review_id]
                daemon.queue._expire_waiter(review_id, first_token)
                assert first_token not in daemon.queue._pending_pushes[review_id]
                assert second_token in daemon.queue._pending_pushes[review_id]
                expired = await client.get(f"{url}/decision", params={"waiter": first_token})
                assert expired.status_code == 409
                assert (
                    await client.post(
                        f"{url}/approve",
                        json={
                            "snapshot_id": snapshot_id,
                            "expected_draft": workspace["draft"],
                            "expected_draft_version": workspace["draft_version"],
                        },
                    )
                ).status_code == 409

            async def wait_for_disconnect() -> None:
                while second_token in daemon.queue._pending_pushes.get(review_id, {}):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_disconnect(), timeout=2)
            assert third_token in daemon.queue._pending_pushes[review_id]
            daemon.queue._expire_waiter(review_id, third_token)
            expired = await client.get(f"{url}/decision", params={"waiter": second_token})
            assert expired.status_code == 409
            assert (
                await client.post(
                    f"{url}/approve",
                    json={
                        "snapshot_id": snapshot_id,
                        "expected_draft": workspace["draft"],
                        "expected_draft_version": workspace["draft_version"],
                    },
                )
            ).status_code == 200

    async def test_decision_revision_remains_stale_after_refresh_and_restart(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source, current = source_state
        review_id, original = await self.open_workspace(client, sample_review, source)
        url = f"/api/queue/{review_id}"
        verdict = await client.post(
            f"{url}/approve",
            json={
                "snapshot_id": original["snapshot_id"],
                "expected_draft": original["draft"],
                "expected_draft_version": original["draft_version"],
            },
        )
        assert verdict.status_code == 200
        updated = ReviewRequest.from_dict(sample_review.to_dict())
        updated.push_info = replace(updated.push_info, local_sha="c" * 40)
        current["head"] = updated.push_info.local_sha
        monkeypatch.setattr("serve_review.daemon.build_workspace_review", lambda *_: updated)
        refreshed = await client.post(f"{url}/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["snapshot_id"] != original["snapshot_id"]
        assert refreshed.json()["decision_revision"] == original["snapshot_id"]
        assert refreshed.json()["decision"] is None
        restarted = DaemonServer(host="127.0.0.1", port=8567)
        transport = ASGITransport(app=restarted.app)
        async with AsyncClient(transport=transport, base_url="http://test") as after_restart:
            restored = await after_restart.get(url)
        assert restored.status_code == 200
        assert restored.json()["snapshot_id"] == refreshed.json()["snapshot_id"]
        assert restored.json()["decision_revision"] == original["snapshot_id"]
        assert restored.json()["decision"] is None
        stored = restarted.queue.store.load(review_id)
        assert stored is not None
        assert stored["decision_revision"] == original["snapshot_id"]
        assert stored["decision"]["decision"] == "approve"

    async def test_sweep_removes_expired_workspace_but_protects_pending_push(
        self,
        client: AsyncClient,
        daemon: DaemonServer,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source, _ = source_state
        submission = (
            await client.post(
                "/api/queue", json={"review": sample_review.to_dict(), "source": source}
            )
        ).json()
        removable = submission["review_id"]
        daemon.queue._expire_waiter(removable, submission["waiter_token"])
        protected_source = {**source, "head": "other", "mode": "hook"}
        protected, _ = await self.open_workspace(client, sample_review, protected_source)
        monkeypatch.setattr(
            "serve_review.workspace.source_status",
            lambda _: {"available": False, "current": None, "error": "unavailable"},
        )
        store = daemon.queue.store
        store.cleanup(grace_seconds=0)
        cleanup = store.cleanup
        monkeypatch.setattr(
            store,
            "cleanup",
            lambda *, protected_ids: cleanup(grace_seconds=0, protected_ids=protected_ids),
        )
        calls = 0

        async def sleep_once(_seconds: float) -> None:
            nonlocal calls
            calls += 1
            if calls > 1:
                raise asyncio.CancelledError

        monkeypatch.setattr("serve_review.daemon.asyncio.sleep", sleep_once)
        events = daemon.queue.subscribe_browser()
        await daemon._cache_sweep_loop()
        assert store.load(removable) is None
        assert daemon.queue.get_review(removable) is None
        assert removable not in daemon.queue._workspace_ids
        assert (await events.get()) == {"event": "review_removed", "id": removable}
        assert store.load(protected) is not None
        assert daemon.queue.get_review(protected) is not None
        assert protected in daemon.queue._workspace_ids
        assert daemon.queue._pending_pushes[protected]

    async def test_remote_submission_cannot_read_repository(
        self, daemon: DaemonServer, sample_review: ReviewRequest
    ) -> None:
        transport = ASGITransport(app=daemon.app, client=("192.0.2.1", 12345))
        async with AsyncClient(transport=transport, base_url="http://test") as remote:
            submitted = await remote.post("/api/queue", json={"review": sample_review.to_dict()})
            review_id = submitted.json()["review_id"]
            context = await remote.get(
                f"/api/queue/{review_id}/context",
                params={"file": sample_review.files[0].new_path},
            )
            commit = await remote.get(
                f"/api/queue/{review_id}/commit",
                params={"sha": sample_review.commits[0].sha},
            )
        assert context.status_code == 403
        assert commit.status_code == 403

    async def test_workspace_context_uses_trusted_source_and_review_paths(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sample_review.push_info = replace(sample_review.push_info, repo_path="/untrusted")
        source, _ = source_state
        review_id, _ = await self.open_workspace(client, sample_review, source)
        calls = []
        monkeypatch.setattr(
            "serve_review.daemon.get_file_context",
            lambda *args: calls.append(args) or ["line"],
        )
        url = f"/api/queue/{review_id}/context"
        file_path = sample_review.files[0].new_path
        response = await client.get(url, params={"file": file_path})
        assert response.status_code == 200
        assert calls[0][0] == source["repo_path"]
        assert (await client.get(url, params={"file": "secret.txt"})).status_code == 404
        assert (
            await client.get(url, params={"file": file_path, "sha": "f" * 40})
        ).status_code == 404
        commit = sample_review.commits[0]
        assert (
            await client.get(url, params={"file": commit.files[0], "sha": commit.sha})
        ).status_code == 200
        assert len(calls) == 2

    async def test_submission_keeps_prior_waiter_decision(
        self,
        client: AsyncClient,
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
    ) -> None:
        source = {**source_state[0], "mode": "hook"}
        body = {"review": sample_review.to_dict(), "source": source}
        first = (await client.post("/api/queue", json=body)).json()
        url = f"/api/queue/{first['review_id']}"
        workspace = (await client.get(url)).json()
        snapshot = workspace["snapshot_id"]
        assert (
            await client.post(
                f"{url}/approve",
                json={
                    "snapshot_id": snapshot,
                    "expected_draft": workspace["draft"],
                    "expected_draft_version": workspace["draft_version"],
                },
            )
        ).status_code == 200
        second = (await client.post("/api/queue", json=body)).json()
        assert second["review_id"] == first["review_id"]
        prior = await client.get(f"{url}/decision", params={"waiter": first["waiter_token"]})
        assert '"decision": "approve"' in prior.text
        assert (
            await client.post(
                f"{url}/deny",
                json={
                    "snapshot_id": snapshot,
                    "expected_draft": workspace["draft"],
                    "expected_draft_version": workspace["draft_version"],
                },
            )
        ).status_code == 200
        later = await client.get(f"{url}/decision", params={"waiter": second["waiter_token"]})
        assert '"decision": "deny"' in later.text

    async def test_tokenless_disconnect_does_not_orphan_push(
        self,
        live_daemon: tuple[DaemonServer, str],
        sample_review: ReviewRequest,
        source_state: tuple[dict, dict],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        daemon, base_url = live_daemon
        monkeypatch.setattr("serve_review.daemon._SSE_KEEPALIVE_SECONDS", 0.01)
        source = {**source_state[0], "mode": "hook"}
        async with AsyncClient(base_url=base_url, timeout=5) as client:
            submitted = (
                await client.post(
                    "/api/queue", json={"review": sample_review.to_dict(), "source": source}
                )
            ).json()
            review_id = submitted["review_id"]
            token = submitted["waiter_token"]
            url = f"/api/queue/{review_id}"
            async with client.stream("GET", f"{url}/decision", params={"waiter": token}) as push:
                assert push.status_code == 200
                async with client.stream("GET", f"{url}/decision") as observer:
                    assert observer.status_code == 200
                await asyncio.sleep(0.05)
                assert daemon.queue.get_review(review_id).status == "pending"
                workspace = (await client.get(url)).json()
                snapshot = workspace["snapshot_id"]
                response = await client.post(
                    f"{url}/approve",
                    json={
                        "snapshot_id": snapshot,
                        "expected_draft": workspace["draft"],
                        "expected_draft_version": workspace["draft_version"],
                    },
                )
                assert response.status_code == 200
                chunks = []
                async for chunk in push.aiter_text():
                    chunks.append(chunk)
                assert '"decision": "approve"' in "".join(chunks)
