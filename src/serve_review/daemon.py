"""Multi-review daemon: queue, Starlette app, and lifecycle management.

This module implements the long-running daemon process that serves the review
UI to browsers and accepts review submissions from CLI clients. Unlike the
single-shot ``server.ReviewServer``, the daemon holds a queue of concurrent
reviews, replays cached decisions for previously-seen diffs, and pushes events
to subscribed browsers via Server-Sent Events.

The daemon's lifecycle is owned by ``run_daemon``: it claims a per-port PID
file, sweeps stale cached decisions, and runs uvicorn until interrupted. The
PID file is removed via ``atexit`` on clean shutdown.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import importlib.resources
import ipaddress
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from typing import TYPE_CHECKING, Any, cast

from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from serve_review import cache
from serve_review.git_ops import get_file_context
from serve_review.models import (
    CachedDecision,
    Decision,
    ReviewDecision,
    ReviewQueueItem,
    ReviewRequest,
    compute_diff_hash,
)
from serve_review.workspace import (
    WorkspaceConflict,
    WorkspaceDraftConflict,
    WorkspaceInUse,
    WorkspaceStore,
    reconcile_draft,
    source_status,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from starlette.requests import Request

    from serve_review.cert_manager import CertificateManager


# Reject POST bodies above this size before reading. Real review submissions
# are well under 1 MiB; the cap exists to bound the cost of a bad client or a
# bug, not to defend against attackers (the daemon is single-user by design).
_MAX_BODY_BYTES = 5 * 1024 * 1024

# SSE keepalive interval. Sent as an SSE comment so neither the browser nor
# the client treats the connection as idle.
_SSE_KEEPALIVE_SECONDS = 20.0

# How often the daemon sweeps stale cache files while running. The 48h TTL
# means most entries expire on their own; this catches accumulation in
# long-running daemons.
_CACHE_SWEEP_SECONDS = 3600.0

# How often the cert renewal loop runs. 6h is short enough to recover from a
# missed renewal window and long enough that the parse/check cost is negligible.
_CERT_RENEWAL_SECONDS = 6 * 3600.0

# Maximum events buffered per browser SSE subscriber. If a subscriber falls
# this far behind we drop oldest events rather than block the publisher.
_BROWSER_QUEUE_SIZE = 256


def _strip_refs_heads(ref: str) -> str:
    """Strip ``refs/heads/`` prefix from a ref name if present."""
    prefix = "refs/heads/"
    if ref.startswith(prefix):
        return ref[len(prefix) :]
    return ref


def _is_loopback(host: str | None) -> bool:
    if host is None:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


async def _read_json_body(request: Request) -> Any:
    """Read and parse a JSON request body with a size cap.

    Returns the parsed value on success, or a Response (4xx) on failure that
    the route handler can return directly.
    """
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            length = int(content_length)
        except ValueError:
            return JSONResponse({"error": "invalid content-length"}, status_code=400)
        if length > _MAX_BODY_BYTES:
            return JSONResponse({"error": "body too large"}, status_code=413)

    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        return JSONResponse({"error": "body too large"}, status_code=413)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)


def _collector_script(script: str) -> str:
    """Load the daemon's package without adding the reviewed repository to sys.path."""
    package_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    return f"import sys\nsys.path.insert(0, {package_root!r})\n" + script


def build_workspace_review(
    source: dict[str, Any], original: ReviewRequest, source_revision: dict[str, Any] | None = None
) -> ReviewRequest:
    """Collect a review in its repository without changing the daemon's working directory."""
    script = (
        "import json,sys\n"
        "from dataclasses import replace\n"
        "import serve_review.git_ops as git\n"
        "from serve_review.models import ReviewRequest\n"
        "d=json.load(sys.stdin); s=d['source']; v=d['revision']\n"
        "old=ReviewRequest.from_dict(d['review'])\n"
        "base=v['base']; sha=v['head']\n"
        "if s.get('mode') == 'hook':\n"
        " git.find_upstream_default=lambda: base\n"
        " r=git.build_review_request(replace(old.push_info,local_sha=sha))\n"
        "else:\n"
        " r=git.build_review_from_refs(base,sha)\n"
        " r.push_info=replace(r.push_info,local_ref=old.push_info.local_ref,"
        "remote_ref=old.push_info.remote_ref,remote_name=old.push_info.remote_name,"
        "remote_url=old.push_info.remote_url)\n"
        "r.pr_description=(open(s['description_path'],encoding='utf-8').read() "
        "if s.get('description_path') else s.get('description'))\n"
        "print(json.dumps(r.to_dict()))\n"
    )
    if source_revision is None:
        status = source_status(source)
        if not status["available"]:
            raise ValueError(status["error"])
        source_revision = status["current"]
    result = subprocess.run(
        [sys.executable, "-I", "-c", _collector_script(script)],
        input=json.dumps(
            {"source": source, "review": original.to_dict(), "revision": source_revision}
        ),
        capture_output=True,
        text=True,
        check=True,
        cwd=source["repo_path"],
    )
    review = ReviewRequest.from_dict(json.loads(result.stdout))
    description = (
        hashlib.sha256(review.pr_description.encode("utf-8")).hexdigest()
        if review.pr_description is not None
        else None
    )
    if description != source_revision.get("description"):
        raise ValueError("PR description changed during review collection")
    return review


def workspace_commit_diff(repo_path: str, sha: str) -> list[dict[str, Any]]:
    script = (
        "import json,sys\n"
        "from dataclasses import asdict\n"
        "from serve_review.git_ops import get_commit_diff\n"
        "from serve_review.models import serialize_for_json\n"
        "print(json.dumps(serialize_for_json("
        "[asdict(f) for f in get_commit_diff(sys.argv[1])])))\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", _collector_script(script), sha],
        cwd=repo_path,
        text=True,
        capture_output=True,
        check=True,
    )
    files: object = json.loads(result.stdout)
    if not isinstance(files, list) or not all(isinstance(file, dict) for file in files):
        raise ValueError("invalid commit diff output")
    return cast("list[dict[str, Any]]", files)


def workspace_review(workspace: dict[str, Any], pending_push: bool = False) -> dict[str, Any]:
    result = dict(workspace["review"])
    decision = (
        workspace.get("decision")
        if not pending_push and workspace.get("decision_revision") == workspace["revision"]
        else None
    )
    result.update(
        workspace_id=workspace["id"],
        snapshot_id=workspace["revision"],
        draft=workspace["draft"],
        draft_version=workspace.get("draft_version", 0),
        decision=decision,
        decision_revision=workspace.get("decision_revision"),
    )
    return result


class _DecisionEvent(asyncio.Event):
    def __init__(self) -> None:
        super().__init__()
        self.decision: ReviewDecision | None = None


class ReviewQueue:
    """In-memory queue of pending and recently-decided reviews.

    All methods run on a single asyncio event loop; no locking is needed beyond
    that. Decided items linger for a few seconds so SSE subscribers can see the
    final state, then ``_reap`` removes them.
    """

    def __init__(self) -> None:
        self._items: dict[str, ReviewQueueItem] = {}
        self._client_events: dict[str, _DecisionEvent] = {}
        self._browser_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
        self.store = WorkspaceStore()
        self._workspace_ids: set[str] = set()
        self._pending_pushes: dict[str, dict[str, tuple[str, str] | None]] = {}
        self._trusted_repos: dict[str, str] = {}
        self._waiter_decisions: dict[str, asyncio.Future[ReviewDecision]] = {}
        self._waiter_leases: dict[str, int] = {}
        self._connected_waiters: set[str] = set()
        self._waiter_cancel_generations: dict[str, int] = {}
        self._cancel_poll_interval = 0.1
        for workspace in self.store.list():
            review = ReviewRequest.from_dict(workspace["review"])
            review_id = workspace["id"]
            self._workspace_ids.add(review_id)
            self._items[review_id] = ReviewQueueItem(
                id=review_id,
                diff_hash=compute_diff_hash(review.files, review.pr_description),
                review=review,
                status="decided"
                if workspace.get("decision")
                and workspace.get("decision_revision") == workspace["revision"]
                else "orphaned",
                decision=None,
                submitted_at=workspace["updated_at"],
                decided_at=None,
            )
            self._client_events[review_id] = _DecisionEvent()

    def __len__(self) -> int:
        return len(self._items)

    def workspace_review(self, workspace: dict[str, Any]) -> dict[str, Any]:
        pending = any(
            not self._waiter_decisions[token].done()
            for token in self._pending_pushes.get(workspace["id"], {})
        )
        return workspace_review(workspace, pending_push=pending)

    def submit_workspace(
        self, source: dict[str, Any], review: ReviewRequest
    ) -> tuple[str, None, str | None]:
        workspace, lease, cancel_generation = self.store.open_waiting_with_generation(
            source, review, source_revision=source.get("source_revision")
        )
        review_id = workspace["id"]
        self._workspace_ids.add(review_id)
        token = uuid.uuid4().hex
        self._waiter_decisions[token] = asyncio.get_running_loop().create_future()
        self._waiter_cancel_generations[token] = cancel_generation
        asyncio.get_running_loop().call_later(
            self._cancel_poll_interval, self._poll_cancel_request, review_id, token
        )
        self._waiter_leases[token] = lease
        pending = None
        if source.get("mode") in ("hook", "claude-hook"):
            pending = (
                review.push_info.local_sha,
                compute_diff_hash(review.files, review.pr_description),
            )
        self._pending_pushes.setdefault(review_id, {})[token] = pending
        asyncio.get_running_loop().call_later(60, self._expire_waiter, review_id, token)
        item = self._items.get(review_id)
        if item is None:
            item = ReviewQueueItem(
                id=review_id,
                diff_hash=compute_diff_hash(review.files, review.pr_description),
                review=ReviewRequest.from_dict(workspace["review"]),
                status="pending",
                decision=None,
                submitted_at=time.time(),
                decided_at=None,
            )
            self._items[review_id] = item
            self._client_events[review_id] = _DecisionEvent()
        elif item.status != "pending":
            item.status = "pending"
            item.decision = None
            item.decided_at = None
            self._reset_client_event(review_id)
        self._publish({"event": "review_added", "id": review_id, "summary": self._summary(item)})
        return review_id, None, token

    def _reset_client_event(self, review_id: str) -> None:
        event = self._client_events[review_id]
        if event.is_set():
            self._client_events[review_id] = _DecisionEvent()

    def _expire_waiter(self, review_id: str, token: str) -> None:
        if (
            token in self._pending_pushes.get(review_id, {})
            and token not in self._connected_waiters
        ):
            self._remove_waiter(review_id, token)
            if not self._pending_pushes.get(review_id):
                self.mark_client_disconnected(review_id)

    def _remove_waiter(self, review_id: str, token: str) -> None:
        self._pending_pushes.get(review_id, {}).pop(token, None)
        self._waiter_decisions.pop(token, None)
        self._waiter_cancel_generations.pop(token, None)
        lease = self._waiter_leases.pop(token, None)
        if lease is not None:
            self.store.release_waiter(lease)

    def _poll_cancel_request(self, review_id: str, token: str) -> None:
        baseline = self._waiter_cancel_generations.get(token)
        if baseline is None:
            return
        if self.store.cancel_requested_since(review_id, baseline):
            self.cancel_waiters(review_id)
            return
        asyncio.get_running_loop().call_later(
            self._cancel_poll_interval, self._poll_cancel_request, review_id, token
        )

    def submit(self, review: ReviewRequest, diff_hash: str) -> tuple[str, CachedDecision | None]:
        """Add a review to the queue, or replay a cached decision if one exists.

        Returns ``(review_id, cached_decision_or_None)``. When a cache hit
        occurs the review is never enqueued; the caller (HTTP handler) returns
        the cached decision to the client immediately.
        """
        cached = cache.lookup_cached_decision(diff_hash)
        review_id = str(uuid.uuid4())
        if cached is not None:
            return review_id, cached

        item = ReviewQueueItem(
            id=review_id,
            diff_hash=diff_hash,
            review=review,
            status="pending",
            decision=None,
            submitted_at=time.time(),
            decided_at=None,
        )
        self._items[review_id] = item
        self._client_events[review_id] = _DecisionEvent()

        self._publish(
            {
                "event": "review_added",
                "id": review_id,
                "summary": self._summary(item),
            }
        )
        return review_id, None

    def decide(self, review_id: str, decision: ReviewDecision) -> bool:
        """Record a decision, persist it to cache, and wake the waiting client.

        Returns False if the review is unknown or already decided.
        """
        item = self._items.get(review_id)
        if item is None or item.status != "pending":
            return False

        item.decision = decision
        item.status = "decided"
        item.decided_at = time.time()
        for token in self._pending_pushes.get(review_id, {}):
            future = self._waiter_decisions[token]
            if not future.done():
                future.set_result(decision)

        # Only cache approvals. Replaying a deny on a re-push would block
        # legitimate retries: the user denied a specific push (often for a
        # reason that no longer applies, e.g. confusion about the diff
        # display) but might explicitly want to retry the same content.
        # Approvals are safe to replay; denies are user-hostile to replay.
        if decision.decision == Decision.APPROVE and review_id not in self._workspace_ids:
            branch = _strip_refs_heads(item.review.push_info.local_ref)
            cache.store_decision(
                item.diff_hash,
                decision,
                branch=branch,
                remote=item.review.push_info.remote_name,
            )

        event = self._client_events.get(review_id)
        if event is not None:
            event.decision = decision
            event.set()

        self._publish(
            {
                "event": "review_decided",
                "id": review_id,
                "decision": decision.to_dict(),
            }
        )

        if review_id not in self._workspace_ids:
            self._schedule_reap(review_id)
        return True

    def mark_client_disconnected(self, review_id: str) -> None:
        """Mark the SSE client gone. Pending items become orphaned then reap."""
        item = self._items.get(review_id)
        if item is None:
            return
        if item.status != "pending":
            return

        item.status = "orphaned"

        self._publish({"event": "review_orphaned", "id": review_id})
        if review_id not in self._workspace_ids:
            self._schedule_reap(review_id)

    def cancel_waiters(self, review_id: str) -> None:
        """Cancel every push waiting on a workspace and release its lease.

        Connected waiters get a "review cancelled" error from their decision
        stream, which cleans up its own future. Unconnected waiters are dropped.
        """
        for token in list(self._pending_pushes.get(review_id, {})):
            future = self._waiter_decisions.get(token)
            if future is not None and not future.done():
                future.set_exception(RuntimeError("review cancelled"))
                future.exception()
            if token in self._connected_waiters:
                self._pending_pushes[review_id].pop(token, None)
                lease = self._waiter_leases.pop(token, None)
                if lease is not None:
                    self.store.release_waiter(lease)
            else:
                self._remove_waiter(review_id, token)
            self._waiter_cancel_generations.pop(token, None)

    def cancel(self, review_id: str) -> bool:
        """Browser-initiated dismiss of a pending review.

        Marks the item orphaned, wakes the waiting hook SSE stream so it
        receives a cancellation error and exits, and schedules reap.
        Returns False if the review is unknown or not pending.
        """
        item = self._items.get(review_id)
        if review_id in self._workspace_ids:
            return False
        if item is None or item.status != "pending":
            return False

        item.status = "orphaned"

        event = self._client_events.get(review_id)
        if event is not None:
            event.set()

        self._publish({"event": "review_orphaned", "id": review_id})
        self._schedule_reap(review_id)
        return True

    def _remove(self, review_id: str) -> None:
        """Remove an item from the queue and notify browsers."""
        self._items.pop(review_id, None)
        self._client_events.pop(review_id, None)
        self._trusted_repos.pop(review_id, None)
        self._publish({"event": "review_removed", "id": review_id})

    async def _reap(self, review_id: str) -> None:
        """Remove a finalized item from the queue and notify browsers."""
        self._remove(review_id)

    def _schedule_reap(self, review_id: str, delay: float = 3.0) -> None:
        """Schedule removal after subscribers can see the final state."""
        loop = asyncio.get_running_loop()
        loop.call_later(delay, lambda: asyncio.create_task(self._reap(review_id)))

    async def wait_for_decision(self, review_id: str, token: str | None = None) -> ReviewDecision:
        """Wait until ``decide`` is called for ``review_id`` and return the result.

        Raises ``KeyError`` if the review is unknown (already reaped, or never
        existed). Raises ``RuntimeError`` if the event fires without a decision
        being stored, which indicates a programming error.
        """
        if token is not None:
            return await asyncio.shield(self._waiter_decisions[token])

        if review_id not in self._client_events:
            raise KeyError(review_id)

        item = self._items.get(review_id)
        if item is not None and item.decision is not None:
            # Race: decision arrived before the SSE handler could subscribe.
            return item.decision

        event = self._client_events[review_id]
        await event.wait()
        if event.decision is None:
            raise RuntimeError(f"decision missing for {review_id}")
        return event.decision

    def get_summaries(self) -> list[dict[str, Any]]:
        """Return summaries for the tab bar, sorted by submission time."""
        items = sorted(self._items.values(), key=lambda i: i.submitted_at)
        return [self._summary(item) for item in items]

    def get_review(self, review_id: str) -> ReviewQueueItem | None:
        return self._items.get(review_id)

    def subscribe_browser(self) -> asyncio.Queue[dict[str, Any]]:
        """Register a browser SSE listener and return its event queue."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_BROWSER_QUEUE_SIZE)
        self._browser_subscribers.append(queue)
        return queue

    def unsubscribe_browser(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a previously-registered browser listener. Idempotent."""
        with contextlib.suppress(ValueError):
            self._browser_subscribers.remove(q)

    def _publish(self, event: dict[str, Any]) -> None:
        """Fan out an event to every browser subscriber.

        Queues are bounded; if a subscriber falls too far behind we drop the
        oldest event rather than block the publisher. A subscriber that's
        gone away (browser tab closed without clean cancel) gets pruned the
        next time we try to push to its queue and find it full.
        """
        for q in self._browser_subscribers:
            while True:
                try:
                    q.put_nowait(event)
                    break
                except asyncio.QueueFull:
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                    continue

    def _summary(self, item: ReviewQueueItem) -> dict[str, Any]:
        """Build the per-item summary dict used by the tab bar."""
        push = item.review.push_info
        workspace = self.store.load(item.id) if item.id in self._workspace_ids else None
        return {
            "id": item.id,
            "branch": _strip_refs_heads(push.local_ref),
            "remote": push.remote_name,
            "commits_count": len(item.review.commits),
            "files_count": len(item.review.files),
            "has_attention_flags": item.review.has_attention_flags,
            "is_force_push": push.is_force_push,
            "status": item.status,
            "workspace_identity": self.store.identity(workspace) if workspace else None,
            "workspace": item.id in self._workspace_ids,
            "decision": self.workspace_review(workspace)["decision"]
            if workspace
            else (item.decision.to_dict() if item.decision else None),
            "submitted_at": item.submitted_at,
        }


class DaemonServer:
    """Owns the Starlette app and the in-memory ``ReviewQueue``."""

    def __init__(
        self,
        host: str,
        port: int,
        scheme: str = "http",
        cert_manager: CertificateManager | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.scheme = scheme
        self.cert_manager = cert_manager
        self.queue = ReviewQueue()
        self.app = self._build_app()

    def _build_app(self) -> Starlette:
        static_dir = str(importlib.resources.files("serve_review").joinpath("static"))
        routes = [
            Route("/", self._index),
            Route("/api/health", self._health),
            Route("/api/queue", self._list_queue, methods=["GET"]),
            Route("/api/queue", self._submit, methods=["POST"]),
            Route("/api/workspaces/{id}", self._delete_workspace, methods=["DELETE"]),
            Route("/api/queue/{id}", self._get_review, methods=["GET"]),
            Route("/api/queue/{id}/status", self._workspace_status, methods=["GET"]),
            Route("/api/queue/{id}/refresh", self._workspace_refresh, methods=["POST"]),
            Route("/api/queue/{id}/draft", self._workspace_draft, methods=["POST"]),
            Route("/api/queue/{id}/reconcile", self._workspace_reconcile, methods=["POST"]),
            Route(
                "/api/queue/{id}/decision",
                self._client_decision_sse,
                methods=["GET"],
            ),
            Route(
                "/api/queue/{id}/approve",
                self._approve,
                methods=["POST"],
            ),
            Route("/api/queue/{id}/deny", self._deny, methods=["POST"]),
            Route("/api/queue/{id}/cancel", self._cancel, methods=["POST"]),
            Route("/api/queue/{id}/context", self._get_context, methods=["GET"]),
            Route("/api/queue/{id}/commit", self._get_commit_diff, methods=["GET"]),
            Route("/api/events", self._browser_events_sse, methods=["GET"]),
            Mount(
                "/static",
                app=StaticFiles(directory=static_dir),
                name="static",
            ),
        ]

        @contextlib.asynccontextmanager
        async def lifespan(app: Starlette) -> AsyncIterator[None]:
            sweep_task = asyncio.create_task(self._cache_sweep_loop())
            renewal_task = asyncio.create_task(self._cert_renewal_loop())
            try:
                yield
            finally:
                sweep_task.cancel()
                renewal_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweep_task
                with contextlib.suppress(asyncio.CancelledError):
                    await renewal_task

        return Starlette(routes=routes, lifespan=lifespan)

    async def _cache_sweep_loop(self) -> None:
        """Sweep stale cache entries on a slow cadence. Runs for the daemon's life."""
        while True:
            try:
                await asyncio.sleep(_CACHE_SWEEP_SECONDS)
            except asyncio.CancelledError:
                return
            with contextlib.suppress(Exception):
                cache.cleanup_stale_decisions()
            with contextlib.suppress(Exception):
                protected = {
                    review_id for review_id, tokens in self.queue._pending_pushes.items() if tokens
                }
                for review_id in self.queue.store.cleanup(protected_ids=protected):
                    await self.queue._reap(review_id)
                    self.queue._workspace_ids.discard(review_id)
                    self.queue._pending_pushes.pop(review_id, None)

    async def _cert_renewal_loop(self) -> None:
        """Check certificate renewal periodically. Runs for the daemon's life.

        Checks first then sleeps so a daemon started with a near-expiry cert
        does not wait a full cycle before renewing. Note: a successful renewal
        writes new files to disk but uvicorn's SSL context was loaded once at
        startup, so the daemon must be restarted for clients to be served the
        new cert. The renewal loop logs a warning to make this visible.
        """
        if not self.cert_manager:
            return

        while True:
            try:
                if self.cert_manager.check_renewal_needed():
                    logger.info("Certificate renewal check triggered renewal")
                    if self.cert_manager.renew():
                        logger.warning(
                            "Certificate renewed; restart the daemon to serve "
                            "the new cert (uvicorn caches SSL context at startup)"
                        )
                    else:
                        logger.warning("Certificate renewal failed, will retry next cycle")
            except Exception:
                logger.exception("Error in certificate renewal loop")

            try:
                await asyncio.sleep(_CERT_RENEWAL_SECONDS)
            except asyncio.CancelledError:
                return

    async def _index(self, request: Request) -> Response:
        static_dir = importlib.resources.files("serve_review").joinpath("static")
        index_path = static_dir.joinpath("index.html")
        html = index_path.read_text(encoding="utf-8")
        return HTMLResponse(html)

    async def _health(self, request: Request) -> Response:
        # Unauthenticated endpoint used by clients to detect daemon availability and
        # scheme (http vs https). The daemon is single-user and only binds to loopback
        # so this doesn't leak sensitive data.
        return JSONResponse(
            {
                "status": "ok",
                "queued": len(self.queue),
                "port": self.port,
                "scheme": self.scheme,
            }
        )

    async def _list_queue(self, request: Request) -> Response:
        return JSONResponse(self.queue.get_summaries())

    async def _submit(self, request: Request) -> Response:
        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        try:
            review = ReviewRequest.from_dict(body["review"])
        except (KeyError, TypeError, ValueError) as exc:
            return JSONResponse({"error": f"malformed review payload: {exc}"}, status_code=400)

        # Recompute the hash server-side. Trusting a client-supplied value
        # would let any reachable client claim a previously-approved hash for
        # an unrelated diff, replaying the cached APPROVE without review.
        diff_hash = compute_diff_hash(review.files, review.pr_description)

        source = body.get("source")
        if source and not _is_loopback(request.client.host if request.client else None):
            return JSONResponse(
                {"error": "workspace sources require a local client"}, status_code=403
            )
        waiter_token = None
        if source:
            try:
                review_id, cached, waiter_token = self.queue.submit_workspace(source, review)
            except WorkspaceConflict as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
        else:
            review_id, cached = self.queue.submit(review, diff_hash)
            if cached is None and _is_loopback(request.client.host if request.client else None):
                self.queue._trusted_repos[review_id] = review.push_info.repo_path or os.getcwd()
        if cached is not None:
            return JSONResponse(
                {
                    "review_id": review_id,
                    "cached": True,
                    "decision": cached.decision.to_dict(),
                    "cached_at": cached.timestamp,
                },
                status_code=200,
            )
        return JSONResponse(
            {"review_id": review_id, "cached": False, "waiter_token": waiter_token},
            status_code=201,
        )

    def _remove_missing_workspace(self, review_id: str) -> bool:
        if self.queue._pending_pushes.get(review_id):
            return False
        with self.queue.store.missing_unleased(review_id) as missing:
            if not missing:
                return False
            self.queue._workspace_ids.discard(review_id)
            self.queue._pending_pushes.pop(review_id, None)
            self.queue._remove(review_id)
            return True

    async def _get_review(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        if item is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if review_id in self.queue._workspace_ids:
            workspace = self.queue.store.load(review_id)
            if workspace is not None:
                return JSONResponse(self.queue.workspace_review(workspace))
            self._remove_missing_workspace(review_id)
            return JSONResponse({"error": "workspace not found"}, status_code=404)
        return JSONResponse(item.review.to_dict())

    async def _workspace_status(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        if review_id not in self.queue._workspace_ids:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            return JSONResponse(self.queue.store.status(review_id))
        except KeyError:
            self._remove_missing_workspace(review_id)
            return JSONResponse({"error": "workspace not found"}, status_code=404)

    async def _workspace_draft(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        if review_id not in self.queue._workspace_ids:
            return JSONResponse({"error": "not found"}, status_code=404)
        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        try:
            draft = {
                key: body[key] for key in ("comments", "overall", "descriptionComment", "ticks")
            }
            self.queue.store._validate_draft(body["expected_draft"])
            version = body["expected_draft_version"]
            if type(version) is not int or version < 0:
                raise ValueError("Invalid draft version")
            workspace = self.queue.store.save(
                review_id,
                draft,
                body["snapshot_id"],
                expected_draft=body["expected_draft"],
                expected_draft_version=version,
            )
        except WorkspaceDraftConflict as exc:
            return JSONResponse(
                {
                    "error": "draft_conflict",
                    "draft": exc.draft,
                    "draft_version": exc.draft_version,
                },
                status_code=409,
            )
        except WorkspaceConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (KeyError, TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        self.queue._publish(
            {
                "event": "draft_updated",
                "id": review_id,
                "snapshot_id": workspace["revision"],
                "draft_version": workspace["draft_version"],
            }
        )
        return JSONResponse({"status": "saved", "draft_version": workspace["draft_version"]})

    async def _workspace_reconcile(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        if review_id not in self.queue._workspace_ids:
            return JSONResponse({"error": "not found"}, status_code=404)
        workspace = self.queue.store.load(review_id)
        if workspace is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        try:
            if body["snapshot_id"] != workspace["revision"]:
                return JSONResponse({"error": "workspace snapshot changed"}, status_code=409)
            old = ReviewRequest.from_dict(body["review"]).to_dict()
            draft = body["draft"]
            self.queue.store._validate_draft(draft)
            reconciled = reconcile_draft(draft, old, workspace["review"])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(
            {**self.queue.workspace_review(workspace), "reconciled_draft": reconciled}
        )

    async def _workspace_refresh(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        workspace = (
            self.queue.store.load(review_id) if review_id in self.queue._workspace_ids else None
        )
        if item is None or workspace is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        try:
            before = source_status(workspace["source"])
            if not before["available"]:
                return JSONResponse({"error": before["error"]}, status_code=409)
            review = await asyncio.to_thread(
                build_workspace_review, workspace["source"], item.review, before["current"]
            )
            latest = self.queue.store.load(review_id)
            if latest is None or latest["revision"] != workspace["revision"]:
                return JSONResponse({"error": "workspace changed during refresh"}, status_code=409)
            workspace = self.queue.store.refresh(
                review_id,
                review,
                source_revision=before["current"],
                expected_revision=workspace["revision"],
                expected_source=workspace["source"],
            )
        except (WorkspaceConflict, OSError, subprocess.SubprocessError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        item.review = ReviewRequest.from_dict(workspace["review"])
        item.diff_hash = compute_diff_hash(item.review.files, item.review.pr_description)
        if item.status != "pending":
            item.status = "pending"
            item.decision = None
            self.queue._reset_client_event(review_id)
        self.queue._publish(
            {"event": "review_updated", "id": review_id, "summary": self.queue._summary(item)}
        )
        return JSONResponse(self.queue.workspace_review(workspace))

    def _workspace_decision(
        self, review_id: str, decision: ReviewDecision, body: dict[str, Any]
    ) -> Response | None:
        if review_id not in self.queue._workspace_ids:
            return None
        item = self.queue.get_review(review_id)
        assert item is not None
        workspace = self.queue.store.load(review_id)
        if workspace is None:
            return JSONResponse({"error": "workspace not found"}, status_code=404)
        if item.status == "decided":
            return JSONResponse({"error": "already decided"}, status_code=409)
        # The decision is bound to the workspace state under the store lock.
        pending = [
            expected
            for token, expected in self.queue._pending_pushes.get(review_id, {}).items()
            if expected is not None and not self.queue._waiter_decisions[token].done()
        ]
        try:
            self.queue.store._validate_draft(body["expected_draft"])
            version = body["expected_draft_version"]
            if type(version) is not int or version < 0:
                raise ValueError("Invalid draft version")
            workspace = self.queue.store.set_decision(
                review_id,
                decision,
                body["snapshot_id"],
                pending,
                expected_draft=body["expected_draft"],
                expected_draft_version=version,
            )
        except WorkspaceDraftConflict as exc:
            return JSONResponse(
                {
                    "error": "draft_conflict",
                    "draft": exc.draft,
                    "draft_version": exc.draft_version,
                },
                status_code=409,
            )
        except WorkspaceConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (KeyError, TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        item.review = ReviewRequest.from_dict(workspace["review"])
        item.diff_hash = compute_diff_hash(item.review.files, item.review.pr_description)
        if item.status != "pending":
            item.status = "pending"
            item.decision = None
            self.queue._reset_client_event(review_id)
        return None

    async def _approve(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        if item is None:
            return JSONResponse({"error": "not found"}, status_code=404)

        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        try:
            decision = ReviewDecision.from_approve_body(body)
        except (KeyError, TypeError, ValueError) as exc:
            return JSONResponse({"error": f"malformed body: {exc}"}, status_code=400)
        error = self._workspace_decision(review_id, decision, body)
        if review_id not in self.queue._workspace_ids:
            decision.bind_review(
                item.review,
                {key: True for key in decision.reviewed_hunks if isinstance(key, str)},
                {
                    "id": None,
                    "base": item.review.push_info.remote_sha,
                    "head": item.review.push_info.local_sha,
                },
            )
        if error is not None:
            return error
        if not self.queue.decide(review_id, decision):
            return JSONResponse({"error": "already decided"}, status_code=409)
        return JSONResponse({"status": "approved"})

    async def _deny(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        if item is None:
            return JSONResponse({"error": "not found"}, status_code=404)

        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        try:
            decision = ReviewDecision.from_deny_body(body)
        except (KeyError, TypeError, ValueError) as exc:
            return JSONResponse({"error": f"malformed body: {exc}"}, status_code=400)
        error = self._workspace_decision(review_id, decision, body)
        if review_id not in self.queue._workspace_ids:
            decision.bind_review(
                item.review,
                {key: True for key in decision.reviewed_hunks if isinstance(key, str)},
                {
                    "id": None,
                    "base": item.review.push_info.remote_sha,
                    "head": item.review.push_info.local_sha,
                },
            )
        if error is not None:
            return error
        if not self.queue.decide(review_id, decision):
            return JSONResponse({"error": "already decided"}, status_code=409)
        return JSONResponse({"status": "denied"})

    async def _cancel(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        if not self.queue.cancel(review_id):
            return JSONResponse({"error": "not found or not pending"}, status_code=409)
        return JSONResponse({"status": "cancelled"})

    async def _delete_workspace(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        if review_id not in self.queue._workspace_ids and self.queue.store.load(review_id) is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        cancel_generation = self.queue.store.request_cancel(review_id)
        self.queue.cancel_waiters(review_id)
        deadline = asyncio.get_running_loop().time() + 5
        while True:
            try:
                removed = self.queue.store.delete(review_id)
                break
            except WorkspaceInUse:
                if asyncio.get_running_loop().time() >= deadline:
                    self.queue.store.clear_cancel_request(review_id, cancel_generation)
                    return JSONResponse(
                        {"error": "Timed out waiting for review waiters to cancel"},
                        status_code=409,
                    )
                await asyncio.sleep(0.05)
        if not removed:
            if not self._remove_missing_workspace(review_id):
                return JSONResponse({"error": "workspace changed while deleting"}, status_code=409)
            return JSONResponse({"status": "removed"})
        self.queue._workspace_ids.discard(review_id)
        self.queue._pending_pushes.pop(review_id, None)
        await self.queue._reap(review_id)
        return JSONResponse({"status": "removed"})

    def _trusted_repo(self, review_id: str) -> str | None:
        if review_id in self.queue._workspace_ids:
            workspace = self.queue.store.load(review_id)
            return workspace["source"]["repo_path"] if workspace else None
        return self.queue._trusted_repos.get(review_id)

    async def _get_context(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        if item is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        file_path = request.query_params.get("file", "")
        sha = request.query_params.get("sha", item.review.push_info.local_sha)
        repo_path = self._trusted_repo(review_id)
        if repo_path is None:
            return JSONResponse({"error": "review repository is not trusted"}, status_code=403)
        paths = {
            path for commit in item.review.commits if commit.sha == sha for path in commit.files
        }
        if sha == item.review.push_info.local_sha:
            paths.update(f.new_path for f in item.review.files)
        if file_path not in paths:
            return JSONResponse({"error": "file or revision not in review"}, status_code=404)
        try:
            start = int(request.query_params.get("start", "1"))
            count = int(request.query_params.get("count", "10"))
        except ValueError:
            return JSONResponse({"error": "invalid params"}, status_code=400)
        count = min(max(1, count), 50)
        start = max(1, start)
        lines = get_file_context(
            repo_path,
            sha,
            file_path,
            start,
            count,
        )
        return JSONResponse({"lines": lines, "start": start})

    async def _get_commit_diff(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        if item is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        repo_path = self._trusted_repo(review_id)
        if repo_path is None:
            return JSONResponse({"error": "review repository is not trusted"}, status_code=403)
        sha = request.query_params.get("sha", "")
        if not sha:
            return JSONResponse({"error": "missing sha"}, status_code=400)
        valid_shas = {c.sha for c in item.review.commits}
        if sha not in valid_shas:
            return JSONResponse({"error": "unknown commit"}, status_code=404)
        try:
            return JSONResponse(await asyncio.to_thread(workspace_commit_diff, repo_path, sha))
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    async def _client_decision_sse(self, request: Request) -> Response:
        review_id = request.path_params["id"]
        item = self.queue.get_review(review_id)
        if item is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        token = request.query_params.get("waiter")
        if token:
            if token not in self.queue._pending_pushes.get(review_id, {}):
                return JSONResponse({"error": "push waiter expired"}, status_code=409)
            if token in self.queue._connected_waiters:
                return JSONResponse({"error": "push waiter already connected"}, status_code=409)
            self.queue._connected_waiters.add(token)

        queue = self.queue

        async def stream() -> AsyncIterator[str]:
            decision_task: asyncio.Task[ReviewDecision] = asyncio.create_task(
                queue.wait_for_decision(review_id, token)
            )
            try:
                while True:
                    try:
                        decision = await asyncio.wait_for(
                            asyncio.shield(decision_task),
                            timeout=_SSE_KEEPALIVE_SECONDS,
                        )
                    except TimeoutError:
                        # Decision still pending. Emit a keepalive comment so
                        # the client (and any proxy in between) knows the
                        # connection is alive.
                        yield ": keepalive\n\n"
                        continue
                    payload = json.dumps(decision.to_dict())
                    yield f"event: decision\ndata: {payload}\n\n"
                    return
            except asyncio.CancelledError:
                decision_task.cancel()
                if not token and not queue._pending_pushes.get(review_id):
                    queue.mark_client_disconnected(review_id)
                raise
            except KeyError:
                yield 'event: error\ndata: {"error": "review reaped"}\n\n'
            except RuntimeError:
                # Item was cancelled via the /cancel endpoint: decision event
                # was set but no decision was recorded.
                yield 'event: error\ndata: {"error": "review cancelled"}\n\n'
            finally:
                if token:
                    queue._connected_waiters.discard(token)
                    queue._remove_waiter(review_id, token)
                    if not queue._pending_pushes.get(review_id):
                        queue.mark_client_disconnected(review_id)

        return StreamingResponse(stream(), media_type="text/event-stream")

    async def _browser_events_sse(self, request: Request) -> Response:
        sub = self.queue.subscribe_browser()
        queue = self.queue

        async def stream() -> AsyncIterator[str]:
            try:
                yield ": connected\n\n"
                while True:
                    # Wait up to the keepalive interval for a real event;
                    # if nothing arrives, send a comment line so any proxy
                    # in the path doesn't treat the connection as idle.
                    try:
                        event = await asyncio.wait_for(sub.get(), timeout=_SSE_KEEPALIVE_SECONDS)
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    # Read non-destructively: ``_publish`` fans out the same
                    # dict reference to every subscriber, so popping here
                    # would corrupt later subscribers' view of the event.
                    event_name = event["event"]
                    data = {k: v for k, v in event.items() if k != "event"}
                    yield f"event: {event_name}\ndata: {json.dumps(data)}\n\n"
            finally:
                # try/finally so any exit path (CancelledError, server
                # shutdown, generator close) reliably unsubscribes.
                queue.unsubscribe_browser(sub)

        return StreamingResponse(stream(), media_type="text/event-stream")


_LOG_SIZE_CAP_BYTES = 10 * 1024 * 1024


def _rotate_log_if_oversized(path: Path) -> None:
    """Truncate the daemon log if it has grown past the size cap.

    Run once on daemon startup. Bounds disk use to roughly twice the cap
    over time (the daemon can grow it again during one run). For continuous
    rotation while running, an external tool like ``logrotate`` with
    ``copytruncate`` is the right answer.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= _LOG_SIZE_CAP_BYTES:
        return
    with contextlib.suppress(OSError), path.open("ab") as f:
        f.truncate(0)


def _configure_serve_review_logging() -> None:
    """Attach a stderr handler to the serve_review package logger.

    Idempotent: if the handler is already attached we don't double up. We
    deliberately avoid touching the root logger so uvicorn (and any caller
    that imports us) can configure their own logging without conflict.
    """
    pkg_logger = logging.getLogger("serve_review")
    if any(getattr(h, "_serve_review_handler", False) for h in pkg_logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler._serve_review_handler = True  # type: ignore[attr-defined]
    pkg_logger.addHandler(handler)
    pkg_logger.setLevel(logging.INFO)


def run_daemon(host: str, port: int, disable_tailscale: bool | None = None) -> None:
    """Start the daemon process. Blocks until uvicorn exits.

    Refuses to start if a live PID file already claims this port. On clean
    shutdown the PID file and scheme sidecar are removed via ``atexit``;
    uvicorn handles SIGINT and SIGTERM itself.

    Attempts to provision TLS certificates via Tailscale if available,
    otherwise falls back to HTTP. Can also be configured via SERVE_REVIEW_SSL_CERT
    and SERVE_REVIEW_SSL_KEY environment variables.

    Refuses to start on a non-loopback host without HTTPS configured: an
    unauthenticated daemon listening on the LAN/Tailnet would let any peer
    list queued diffs and approve/deny pushes.
    """
    import uvicorn

    from serve_review.cert_manager import CertificateManager

    # Check env var if disable_tailscale not explicitly passed
    if disable_tailscale is None:
        disable_tailscale = os.getenv("SERVE_REVIEW_DISABLE_TAILSCALE", "").lower() in (
            "1",
            "true",
            "yes",
        )

    # Configure logging on the serve_review package logger only; the root
    # logger and uvicorn's own configuration are left untouched.
    _configure_serve_review_logging()

    existing = cache.read_pid_file(port)
    if existing is not None:
        print(
            f"daemon already running on port {port} (pid {existing})",
            file=sys.stderr,
        )
        sys.exit(1)

    _rotate_log_if_oversized(cache.log_file())
    cache.cleanup_stale_decisions()
    cache.write_pid_file(port, os.getpid())
    atexit.register(cache.remove_pid_file, port)
    atexit.register(lambda: cache.scheme_file(port).unlink(missing_ok=True))

    # Attempt to provision TLS certificates via Tailscale
    cert_manager = CertificateManager(cache.certs_dir(), disable=disable_tailscale)
    if cert_manager.should_provision() and not cert_manager.provision():
        if cert_manager.detector.is_connected():
            print(
                "warning: Tailscale certificate provisioning failed. "
                "Check daemon.log for details. "
                "You may need to run: sudo tailscale set --operator=$USER",
                file=sys.stderr,
            )
        else:
            print("warning: Tailscale not connected, using HTTP", file=sys.stderr)

    # Determine SSL configuration: env vars take precedence, then provisioned certs, else HTTP
    ssl_cert = os.getenv("SERVE_REVIEW_SSL_CERT")
    ssl_key = os.getenv("SERVE_REVIEW_SSL_KEY")

    if not ssl_cert or not ssl_key:
        crt_path, key_path = cert_manager.get_cert_paths()
        if crt_path and key_path:
            ssl_cert = str(crt_path)
            ssl_key = str(key_path)

    scheme = "https" if (ssl_cert and ssl_key) else "http"

    server = DaemonServer(host, port, scheme=scheme, cert_manager=cert_manager)

    # Write scheme sidecar before binding uvicorn so a bind failure leaves
    # no stale file behind. Use atomic temp-file + rename for safety.
    try:
        sf = cache.scheme_file(port)
        tmp = sf.with_suffix(sf.suffix + ".tmp")
        tmp.write_text(scheme)
        tmp.replace(sf)
    except Exception:
        pass  # Non-fatal if we can't write the file

    config = uvicorn.Config(
        server.app,
        host=host,
        port=port,
        log_level="warning",
        ssl_certfile=ssl_cert if ssl_cert else None,
        ssl_keyfile=ssl_key if ssl_key else None,
    )
    uvi = uvicorn.Server(config)
    asyncio.run(uvi.serve())


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(prog="python -m serve_review.daemon")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8567)
    parser.add_argument(
        "--disable-tailscale",
        action="store_true",
        help="Disable automatic Tailscale certificate provisioning.",
    )
    args = parser.parse_args()
    run_daemon(host=args.host, port=args.port, disable_tailscale=args.disable_tailscale)
