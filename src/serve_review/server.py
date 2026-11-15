"""Async web server for the review UI."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.resources
import json
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.middleware.base import RequestResponseEndpoint
    from starlette.requests import Request
    from starlette.types import ASGIApp

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from serve_review.git_ops import get_commit_diff, get_file_context
from serve_review.models import (
    Decision,
    ReviewDecision,
    ReviewRequest,
    serialize_for_json,
)
from serve_review.workspace import (
    WorkspaceConflict,
    WorkspaceDraftConflict,
    WorkspaceInUse,
    WorkspaceStore,
    reconcile_draft,
)

_STANDALONE_IDLE_SECONDS = 300.0


class _ActivityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, touch: Callable[[], None]) -> None:
        super().__init__(app)
        self._touch = touch

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        self._touch()
        return await call_next(request)


class ReviewServer:
    """Serves the review UI and blocks until a decision is made."""

    def __init__(
        self,
        review: ReviewRequest,
        refresh_fn: Callable[[], ReviewRequest] | None = None,
        source: dict[str, Any] | None = None,
    ) -> None:
        self._submitted_review = review
        self._refresh_fn = refresh_fn
        self._source = source or {
            "repo_path": review.push_info.repo_path or ".",
            "base": review.push_info.remote_sha,
            "head": review.push_info.local_sha,
        }
        self._pending_push = self._source.get("mode") in ("hook", "claude-hook")
        self._store = WorkspaceStore()
        self._workspace, waiter_lease = self._store.open_waiting(
            self._source, review, source_revision=self._source.get("source_revision")
        )
        self._waiter_lease: int | None = waiter_lease
        self._source = self._workspace["source"]
        self.review = ReviewRequest.from_dict(self._workspace["review"])
        self.decision: ReviewDecision | None = None
        self._waiter_decision: ReviewDecision | None = None
        self._waiter_error: str | None = None
        self._decided = asyncio.Event()
        self._closed = asyncio.Event()
        self.app = self._build_app()

    def _release_waiter(self) -> None:
        if self._waiter_lease is not None:
            self._store.release_waiter(self._waiter_lease)
            self._waiter_lease = None

    def _missing_workspace(self) -> JSONResponse:
        if self._waiter_decision is None and self._waiter_error is None:
            self._waiter_error = "Workspace not found"
            self._release_waiter()
            self._decided.set()
        self._closed.set()
        return JSONResponse({"error": "Workspace not found"}, status_code=404)

    def _build_app(self) -> Starlette:
        routes = [
            Route("/", self._index),
            Route("/api/review", self._get_review),
            Route("/api/status", self._get_status),
            Route("/api/refresh", self._refresh, methods=["POST"]),
            Route("/api/draft", self._save_draft, methods=["POST"]),
            Route("/api/reconcile", self._reconcile, methods=["POST"]),
            Route("/api/workspace", self._close, methods=["DELETE"]),
            Route("/api/review/approve", self._approve, methods=["POST"]),
            Route("/api/review/deny", self._deny, methods=["POST"]),
            Route("/api/context", self._get_context, methods=["GET"]),
            Route("/api/commit", self._get_commit_diff, methods=["GET"]),
            Mount(
                "/static",
                app=StaticFiles(
                    directory=str(importlib.resources.files("serve_review").joinpath("static"))
                ),
                name="static",
            ),
        ]
        return Starlette(routes=routes)

    async def _index(self, request: Request) -> Response:
        static_dir = importlib.resources.files("serve_review").joinpath("static")
        index_path = static_dir.joinpath("index.html")
        html = index_path.read_text(encoding="utf-8")
        return HTMLResponse(html)

    def _review_response(self) -> dict[str, Any]:
        return {
            **self._workspace["review"],
            "workspace_id": self._workspace["id"],
            "snapshot_id": self._workspace["revision"],
            "draft": self._workspace["draft"],
            "draft_version": self._workspace.get("draft_version", 0),
            "decision": (
                self._workspace.get("decision")
                if self._waiter_decision is not None
                and self._workspace.get("decision_revision") == self._workspace["revision"]
                else None
            ),
            "decision_revision": (
                self._workspace.get("decision_revision") if self._waiter_decision else None
            ),
        }

    async def _get_review(self, request: Request) -> Response:
        state = self._store.load(self._workspace["id"])
        if state is None:
            return self._missing_workspace()
        if state["revision"] != self._workspace["revision"]:
            self.decision = None
        self._workspace = state
        self.review = ReviewRequest.from_dict(state["review"])
        return JSONResponse(self._review_response())

    async def _get_status(self, request: Request) -> Response:
        try:
            return JSONResponse(self._store.status(self._workspace["id"]))
        except KeyError:
            return self._missing_workspace()

    async def _refresh(self, request: Request) -> Response:
        workspace = self._store.load(self._workspace["id"])
        if workspace is None:
            return self._missing_workspace()
        self._source = workspace["source"]
        try:
            status = self._store.status(self._workspace["id"])
        except KeyError:
            return self._missing_workspace()
        if not status["available"]:
            return JSONResponse(
                {"error": status.get("error") or "Source unavailable"}, status_code=409
            )
        try:
            if self._source.get("mode") or self._refresh_fn is None:
                from serve_review.daemon import build_workspace_review

                review = build_workspace_review(
                    self._source, ReviewRequest.from_dict(workspace["review"]), status["current"]
                )
            else:
                review = self._refresh_fn()
            after = self._store.status(self._workspace["id"])
            if not after["available"] or after["current"] != status["current"]:
                raise WorkspaceConflict("Workspace source changed during refresh")
            previous_revision = self._workspace["revision"]
            self._workspace = self._store.refresh(
                self._workspace["id"],
                review,
                source_revision=status["current"],
                expected_revision=workspace["revision"],
                expected_source=workspace["source"],
            )
        except WorkspaceConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except KeyError:
            return self._missing_workspace()
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        if self._workspace["revision"] != previous_revision:
            self.decision = None
        self.review = ReviewRequest.from_dict(self._workspace["review"])
        return JSONResponse(self._review_response())

    async def _reconcile(self, request: Request) -> Response:
        from serve_review.daemon import _read_json_body

        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        workspace = self._store.load(self._workspace["id"])
        if workspace is None:
            return self._missing_workspace()
        try:
            if body["snapshot_id"] != workspace["revision"]:
                return JSONResponse({"error": "workspace snapshot changed"}, status_code=409)
            old = ReviewRequest.from_dict(body["review"]).to_dict()
            draft = body["draft"]
            self._store._validate_draft(draft)
            reconciled = reconcile_draft(draft, old, workspace["review"])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if workspace["revision"] != self._workspace["revision"]:
            self.decision = None
        self._workspace = workspace
        self.review = ReviewRequest.from_dict(workspace["review"])
        return JSONResponse({**self._review_response(), "reconciled_draft": reconciled})

    async def _close(self, request: Request) -> Response:
        if self._store.load(self._workspace["id"]) is None:
            return self._missing_workspace()
        if self._waiter_decision is None and self._waiter_error is None:
            self._waiter_error = "review cancelled"
            self._release_waiter()
            self._decided.set()
        try:
            if not self._store.delete(self._workspace["id"]):
                return self._missing_workspace()
        except WorkspaceInUse:
            return JSONResponse({"error": "Review has a pending waiter"}, status_code=409)
        self._closed.set()
        return JSONResponse({"status": "removed"})

    async def _save_draft(self, request: Request) -> Response:
        from serve_review.daemon import _read_json_body

        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        try:
            draft = {
                key: body[key] for key in ("comments", "overall", "descriptionComment", "ticks")
            }
            self._store._validate_draft(body["expected_draft"])
            version = body["expected_draft_version"]
            if type(version) is not int or version < 0:
                raise ValueError("Invalid draft version")
            self._workspace = self._store.save(
                self._workspace["id"],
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
        except KeyError as exc:
            if self._store.load(self._workspace["id"]) is None:
                return self._missing_workspace()
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"status": "saved", "draft_version": self._workspace["draft_version"]})

    async def _submit_decision(self, request: Request, approve: bool) -> Response:
        from serve_review.daemon import _read_json_body

        body = await _read_json_body(request)
        if isinstance(body, Response):
            return body
        if self._waiter_error is not None:
            return JSONResponse({"error": self._waiter_error}, status_code=409)
        if self.decision is not None:
            return JSONResponse({"error": "already decided"}, status_code=409)
        try:
            self._store._validate_draft(body["expected_draft"])
            version = body["expected_draft_version"]
            if type(version) is not int or version < 0:
                raise ValueError("Invalid draft version")
            decision = (
                ReviewDecision.from_approve_body(body)
                if approve
                else ReviewDecision.from_deny_body(body)
            )
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        pending = None
        if self._waiter_decision is None and self._pending_push:
            from serve_review.models import compute_diff_hash

            submitted = self._submitted_review
            pending = [
                (
                    submitted.push_info.local_sha,
                    compute_diff_hash(submitted.files, submitted.pr_description),
                )
            ]
        try:
            self._workspace = self._store.set_decision(
                self._workspace["id"],
                decision,
                body.get("snapshot_id", ""),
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
        except KeyError:
            return self._missing_workspace()
        self.decision = decision
        if self._waiter_decision is None:
            self._waiter_decision = decision
            self._release_waiter()
            self._decided.set()
        return JSONResponse({"status": "approved" if approve else "denied"})

    async def _approve(self, request: Request) -> Response:
        return await self._submit_decision(request, True)

    async def _deny(self, request: Request) -> Response:
        return await self._submit_decision(request, False)

    async def _get_context(self, request: Request) -> Response:
        file_path = request.query_params.get("file", "")
        sha = request.query_params.get("sha", self.review.push_info.local_sha)
        paths = {
            path for commit in self.review.commits if commit.sha == sha for path in commit.files
        }
        if sha == self.review.push_info.local_sha:
            paths.update(file.new_path for file in self.review.files)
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
            self._source.get("repo_path") or self.review.push_info.repo_path,
            sha,
            file_path,
            start,
            count,
        )
        return JSONResponse({"lines": lines, "start": start})

    async def _get_commit_diff(self, request: Request) -> Response:
        sha = request.query_params.get("sha", "")
        if not sha:
            return JSONResponse({"error": "missing sha"}, status_code=400)
        valid_shas = {c.sha for c in self.review.commits}
        if sha not in valid_shas:
            return JSONResponse({"error": "unknown commit"}, status_code=404)
        if self._source.get("repo_path"):
            from serve_review.daemon import workspace_commit_diff

            return JSONResponse(workspace_commit_diff(self._source["repo_path"], sha))
        else:
            files = get_commit_diff(sha)
        return JSONResponse(serialize_for_json([asdict(f) for f in files]))

    async def wait_for_decision(self) -> ReviewDecision:
        """Block until the reviewer makes a decision."""
        await self._decided.wait()
        if self._waiter_error is not None:
            raise OSError(self._waiter_error)
        assert self._waiter_decision is not None
        return self._waiter_decision


async def run_server(
    review: ReviewRequest,
    port: int = 8567,
    host: str = "0.0.0.0",
    refresh_fn: Callable[[], ReviewRequest] | None = None,
    source: dict[str, Any] | None = None,
) -> ReviewDecision:
    """Return the first decision while retaining the page for active browsers."""
    import os
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(socket.SOMAXCONN)
    except OSError:
        sock.close()
        owner = _identify_port_owner(port)
        msg = f"serve-review: port {port} is already in use"
        if owner:
            msg += f" by {owner}"
        msg += f"\n  Kill it:  fuser -k {port}/tcp\n  Or use:   serve-review --port <other>"
        raise OSError(msg) from None

    server = None
    try:
        server = ReviewServer(review, refresh_fn=refresh_fn, source=source)
        decision_read, decision_write = os.pipe()
        try:
            live_read, live_write = os.pipe()
        except BaseException:
            os.close(decision_read)
            os.close(decision_write)
            raise
    except BaseException:
        if server is not None:
            server._release_waiter()
        sock.close()
        raise
    try:
        pid = os.fork()
    except BaseException:
        server._release_waiter()
        sock.close()
        for fd in (decision_read, decision_write, live_read, live_write):
            os.close(fd)
        raise
    if pid == 0:
        os.close(decision_read)
        os.close(live_write)
        pipe = os.fdopen(decision_write, "w", encoding="utf-8")
        try:
            os.setsid()
            if os.fork():
                os._exit(0)
            null_fd = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null_fd, fd)
            if null_fd > 2:
                os.close(null_fd)
            asyncio.events._set_running_loop(None)
            asyncio.run(_serve_detached(server, sock, host, port, pipe, live_read))
        except BaseException as exc:
            if not pipe.closed:
                with contextlib.suppress(OSError):
                    pipe.write(json.dumps({"error": str(exc)}) + "\n")
                    pipe.flush()
        finally:
            os._exit(0)
    server._release_waiter()

    sock.close()
    os.close(decision_write)
    os.close(live_read)
    try:
        os.waitpid(pid, 0)
        line = await _read_pipe(decision_read)
    finally:
        os.close(live_write)
    if not line:
        raise OSError("serve-review: standalone server exited before a decision")
    result = json.loads(line)
    if "error" in result:
        raise OSError(f"serve-review: standalone server failed: {result['error']}")
    return ReviewDecision.from_dict(result["decision"])


async def _read_pipe(fd: int) -> bytes:
    import os

    loop = asyncio.get_running_loop()
    result: asyncio.Future[bytes] = loop.create_future()
    data = bytearray()
    os.set_blocking(fd, False)

    def read_ready() -> None:
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError as exc:
            if not result.done():
                result.set_exception(exc)
            return
        data.extend(chunk)
        if (not chunk or b"\n" in chunk) and not result.done():
            result.set_result(bytes(data))

    try:
        loop.add_reader(fd, read_ready)
        return await result
    finally:
        loop.remove_reader(fd)
        os.close(fd)


async def _serve_detached(
    server: ReviewServer, sock: Any, host: str, port: int, pipe: Any, live_fd: int
) -> None:
    import uvicorn

    loop = asyncio.get_running_loop()
    last_activity = loop.time()

    def track_activity() -> None:
        nonlocal last_activity
        last_activity = loop.time()

    server.app.add_middleware(_ActivityMiddleware, touch=track_activity)

    async def wait_for_idle() -> None:
        while True:
            remaining = _STANDALONE_IDLE_SECONDS - (loop.time() - last_activity)
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 1.0))

    config = uvicorn.Config(server.app, host=host, port=port, log_level="warning")
    uvi = uvicorn.Server(config)
    server_task = asyncio.create_task(uvi.serve(sockets=[sock]))
    decision_task = asyncio.create_task(server.wait_for_decision())
    disconnect_task = asyncio.create_task(_read_pipe(live_fd))
    try:
        done, _ = await asyncio.wait(
            (server_task, decision_task, disconnect_task), return_when=asyncio.FIRST_COMPLETED
        )
        if decision_task not in done:
            if server_task in done:
                await server_task
                raise OSError("standalone server stopped before a decision")
            return
        payload = {"decision": decision_task.result().to_dict()}
        try:
            pipe.write(json.dumps(payload) + "\n")
            pipe.flush()
        except BrokenPipeError:
            return
        finally:
            with contextlib.suppress(BrokenPipeError):
                pipe.close()
        disconnect_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await disconnect_task
        last_activity = loop.time()
        idle_task = asyncio.create_task(wait_for_idle())
        close_task = asyncio.create_task(server._closed.wait())
        try:
            await asyncio.wait(
                (server_task, idle_task, close_task), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (idle_task, close_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
    finally:
        server._release_waiter()
        uvi.should_exit = True
        for pending_task in (decision_task, disconnect_task):
            pending_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, OSError):
                await pending_task
        await server_task


def format_decision_json(decision: ReviewDecision) -> str:
    """Format the decision as JSON for stdout (machine-readable)."""
    return json.dumps(decision.to_dict(), indent=2)


def format_decision_human(decision: ReviewDecision) -> str:
    """Format the decision as human-readable text for stderr."""
    lines: list[str] = []

    if decision.decision == Decision.APPROVE:
        lines.append("APPROVED")
    else:
        lines.append("CHANGES REQUESTED")

    if decision.overall_comment:
        lines.append(f"\n{decision.overall_comment}")

    for comment in decision.comments:
        if comment.section == "pr_description":
            loc = "[PR description] "
        else:
            loc = ""
            if comment.file:
                loc = comment.file
                if comment.line is not None:
                    loc += f":{comment.line}"
                loc += " - "
        outdated = "[outdated] " if comment.outdated else ""
        lines.append(f"\n  {outdated}{loc}{comment.body}")

    return "\n".join(lines)


def _identify_port_owner(port: int) -> str:
    """Try to identify the process using a port. Returns a description or empty string."""
    import subprocess

    # Try ss first (most Linux systems)
    for cmd in (
        ["ss", "-tlnp", f"sport = :{port}"],
        ["fuser", f"{port}/tcp"],
    ):
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
            if result.returncode == 0 and result.stdout.strip():
                # ss output contains pid and process name
                out = result.stdout.strip()
                # Extract pid from ss output like: users:(("serve-review",pid=12345,fd=6))
                import re

                m = re.search(r'"([^"]+)",pid=(\d+)', out)
                if m:
                    return f"pid {m.group(2)} ({m.group(1)})"
                # Extract pid from fuser output like: 12345
                m = re.search(r"(\d+)", out)
                if m:
                    pid = m.group(1)
                    # Try to get the command name
                    try:
                        ps = subprocess.run(
                            ["ps", "-p", pid, "-o", "comm="],
                            capture_output=True,
                            text=True,
                            timeout=2,
                        )
                        name = ps.stdout.strip()
                        if name:
                            return f"pid {pid} ({name})"
                    except (subprocess.TimeoutExpired, FileNotFoundError):
                        pass
                    return f"pid {pid}"
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue

    return ""
