"""CLI entry point for serve-review."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import click

from serve_review import cache
from serve_review.models import Decision

if TYPE_CHECKING:
    from collections.abc import Callable

    from serve_review.models import ReviewDecision, ReviewRequest

DEFAULT_PORT = 8567


@click.group(invoke_without_command=True, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="serve-review")
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port to serve the review UI on.")
@click.option(
    "--host",
    default="0.0.0.0",
    help="Host to bind to.",
)
@click.option("--base", default=None, help="Base ref for manual diff (instead of hook stdin).")
@click.option("--head", default=None, help="Head ref for manual diff (defaults to HEAD).")
@click.option(
    "--pr-description",
    default=None,
    help="Markdown PR description to include in the review.",
)
@click.option(
    "--pr-description-file",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Read the Markdown PR description from a UTF-8 file.",
)
@click.option(
    "--standalone",
    is_flag=True,
    help="Bypass the daemon and run a one-shot standalone server.",
)
@click.pass_context
def main(
    ctx: click.Context,
    port: int,
    host: str,
    base: str | None,
    head: str | None,
    standalone: bool,
    pr_description: str | None,
    pr_description_file: Path | None,
) -> None:
    """Pre-push review gate with mobile-friendly web UI.

    Runs in the foreground and blocks until you approve or deny the review.
    The review URL is printed to stderr on startup - do not background this
    process, as the URL will be lost and the server will exit when the
    terminal closes.

    Examples:

    \b
      # Review current branch against its upstream
      serve-review

    \b
      # Review a specific range
      serve-review --base upstream/master --head my-branch
    """
    if ctx.invoked_subcommand is not None:
        return

    if pr_description is not None and pr_description_file is not None:
        raise click.UsageError("--pr-description and --pr-description-file are mutually exclusive")
    if pr_description_file is not None:
        try:
            pr_description = pr_description_file.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise click.ClickException(
                f"cannot read PR description file {pr_description_file}: {exc}"
            ) from exc

    try:
        _run_review(
            mode="manual",
            hook_args=(),
            base=base,
            head=head,
            host=host,
            port=port,
            standalone=standalone,
            pr_description=pr_description,
            pr_description_file=pr_description_file.resolve() if pr_description_file else None,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        click.echo(f"serve-review: error: {exc}", err=True)
        raise


@main.command(
    "hook",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port to serve the review UI on.")
@click.option(
    "--host",
    default="0.0.0.0",
    help="Host to bind to.",
)
@click.option(
    "--standalone",
    is_flag=True,
    help="Bypass the daemon and run a one-shot standalone server.",
)
@click.argument("hook_args", nargs=-1, type=click.UNPROCESSED)
def hook_cmd(
    port: int,
    host: str,
    standalone: bool,
    hook_args: tuple[str, ...],
) -> None:
    """Run as a git pre-push hook (reads stdin per the pre-push protocol).

    Git invokes pre-push hooks with two positional arguments: the remote name
    and the remote URL. They are forwarded here as HOOK_ARGS.
    """
    try:
        _run_review(
            mode="hook",
            hook_args=hook_args,
            base=None,
            head=None,
            host=host,
            port=port,
            standalone=standalone,
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        click.echo(f"serve-review: review failed, blocking push: {exc}", err=True)
        sys.exit(1)


@main.command(
    "claude-hook",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port to serve the review UI on.")
@click.option(
    "--host",
    default="0.0.0.0",
    help="Host to bind to.",
)
@click.option(
    "--standalone",
    is_flag=True,
    help="Bypass the daemon and run a one-shot standalone server.",
)
@click.argument("hook_args", nargs=-1, type=click.UNPROCESSED)
def claude_hook_cmd(
    port: int,
    host: str,
    standalone: bool,
    hook_args: tuple[str, ...],
) -> None:
    """Run as a Claude Code PreToolUse hook (intercepts git push)."""
    try:
        _run_review(
            mode="claude-hook",
            hook_args=hook_args,
            base=None,
            head=None,
            host=host,
            port=port,
            standalone=standalone,
        )
    except KeyboardInterrupt:
        click.echo("serve-review: review interrupted, blocking push", err=True)
        sys.exit(2)
    except SystemExit as exc:
        if exc.code:
            sys.exit(2)
        raise
    except Exception as exc:
        click.echo(f"serve-review: review failed, blocking push: {exc}", err=True)
        sys.exit(2)


def _print_review_banner(host: str, port: int, review: ReviewRequest) -> None:
    """Print the review URL and a one-line summary to stderr."""
    url = _build_review_url(host, port)
    click.echo(f"Review: {url}", err=True)
    click.echo(
        f"  {len(review.commits)} commit(s), {len(review.files)} file(s)"
        f"{', FORCE PUSH' if review.push_info.is_force_push else ''}",
        err=True,
    )
    click.echo("Blocking until review is approved or denied at the URL above", err=True)


def _run_review(
    *,
    mode: str,
    hook_args: tuple[str, ...],
    base: str | None,
    head: str | None,
    host: str,
    port: int,
    standalone: bool = False,
    pr_description: str | None = None,
    pr_description_file: Path | None = None,
) -> None:
    from serve_review.cache import cache_age_human
    from serve_review.client import (
        DaemonError,
        ReviewCancelled,
        ensure_daemon,
        submit_review,
        wait_for_decision,
    )
    from serve_review.git_ops import (
        build_review_from_refs,
        build_review_request,
        find_upstream_default,
        parse_push_stdin,
        run_git,
    )
    from serve_review.models import compute_diff_hash
    from serve_review.server import format_decision_human, format_decision_json

    is_hook = mode in ("hook", "claude-hook")

    refresh_fn: Callable[[], ReviewRequest] | None = None
    resolved_base = base
    resolved_head = head
    base_identity = None
    remote_name = "origin"
    remote_url = None
    branch_ref = None
    if mode == "hook":
        from io import StringIO

        # Git passes <remote-name> <remote-url> as positional args to pre-push hooks.
        remote_name = hook_args[0] if len(hook_args) > 0 else "origin"
        remote_url = hook_args[1] if len(hook_args) > 1 else None
        push_input = sys.stdin.read()
        if any(len(line.split()) != 4 for line in push_input.splitlines() if line.strip()):
            raise ValueError("invalid pre-push input")
        pushes = parse_push_stdin(
            StringIO(push_input),
            remote_name=remote_name,
            remote_url=remote_url or "",
        )
        if len(pushes) > 1:
            raise ValueError("push contains multiple refs; push each ref separately for review")
        if not pushes:
            sys.exit(0)
        push_info = pushes[0]
        review = build_review_request(push_info)
        resolved_base = find_upstream_default()
        if resolved_base is None:
            resolved_base = push_info.remote_sha
            base_identity = f"push:{push_info.remote_name}:{push_info.remote_ref}"
        resolved_head = (
            push_info.local_ref
            if push_info.local_ref.startswith("refs/heads/")
            else push_info.local_sha
        )
        branch_ref = push_info.remote_ref
        refresh_fn = lambda: build_review_request(push_info)  # noqa: E731
    elif base is not None or head is not None:
        resolved_base = base or _find_default_branch()
        resolved_head = head or "HEAD"
        if resolved_head == "HEAD":
            import subprocess

            try:
                resolved_head = run_git("symbolic-ref", "--short", "HEAD")
            except subprocess.CalledProcessError:
                resolved_head = run_git("rev-parse", "HEAD")
        review = build_review_from_refs(resolved_base, resolved_head)
        refresh_fn = lambda: build_review_from_refs(resolved_base, resolved_head)  # noqa: E731
    else:
        import subprocess

        try:
            resolved_head = run_git("symbolic-ref", "--short", "HEAD")
        except subprocess.CalledProcessError:
            click.echo("Not on a branch. Use --base and --head to specify refs.", err=True)
            sys.exit(1)
        resolved_base = _find_default_branch()
        click.echo(f"Reviewing current branch against {resolved_base}", err=True)
        review = build_review_from_refs(resolved_base, resolved_head)
        refresh_fn = lambda: build_review_from_refs(resolved_base, resolved_head)  # noqa: E731
    review.pr_description = pr_description
    if refresh_fn is not None:
        original_refresh: Callable[[], ReviewRequest] = refresh_fn

        def refresh_review() -> ReviewRequest:
            refreshed = original_refresh()
            refreshed.pr_description = (
                pr_description_file.read_text(encoding="utf-8")
                if pr_description_file is not None
                else pr_description
            )
            return refreshed

        refresh_fn = refresh_review

    remote_name = review.push_info.remote_name or remote_name
    remote_url = remote_url or review.push_info.remote_url or None
    if not remote_url:
        import subprocess

        try:
            remote_url = run_git("remote", "get-url", remote_name)
        except subprocess.CalledProcessError:
            remote_url = None
    if branch_ref is None and resolved_head and resolved_head.startswith("refs/heads/"):
        branch_ref = resolved_head
    source: dict[str, object] = {
        "repo_path": review.push_info.repo_path,
        "base": resolved_base,
        "base_identity": base_identity,
        "head": resolved_head,
        "remote_url": remote_url,
        "branch_ref": branch_ref,
        "description_path": str(pr_description_file) if pr_description_file else None,
        "description": pr_description,
        "mode": mode,
    }
    from serve_review.daemon import build_workspace_review
    from serve_review.workspace import source_status

    status_source = {**source, "head": push_info.local_sha} if mode == "hook" else source
    status = source_status(status_source)
    if not status["available"]:
        raise click.ClickException(f"cannot read review source: {status['error']}")
    revision = dict(status["current"])
    source["source_revision"] = revision
    review = build_workspace_review(source, review, revision)

    if not review.commits and not review.files and pr_description is None:
        if is_hook:
            raise ValueError("push review has no commits or changes to verify")
        click.echo("Nothing to review: no commits, changes, or PR description.", err=True)
        sys.exit(0)

    if standalone:
        decision = _run_standalone(review, host, port, refresh_fn, source)
    else:
        # Track whether the daemon was successfully reached. If we already
        # spawned/connected to a daemon and a later step (submit/wait) fails,
        # falling back to standalone on the SAME port would just collide. In
        # that case, surface the daemon error rather than retrying.
        daemon_ready = False
        try:
            ensure_daemon(host, port)
            daemon_ready = True
            diff_hash = compute_diff_hash(review.files, review.pr_description)
            review_id, cached_decision, cached_at = submit_review(port, review, diff_hash, source)
            if cached_decision is not None:
                age = cache_age_human(cached_at) if cached_at else "unknown age"
                click.echo(
                    f"serve-review: decision served from cache ({age})",
                    err=True,
                )
                decision = cached_decision
            else:
                _print_review_banner(host, port, review)
                decision = wait_for_decision(port, review_id)
        except ReviewCancelled:
            click.echo("serve-review: review cancelled in the browser; push blocked", err=True)
            sys.exit(1)
        except DaemonError as exc:
            if daemon_ready:
                # Daemon was healthy when we started but the protocol failed
                # mid-flight. Standalone on the same port would collide; just
                # report the error.
                click.echo(f"serve-review: daemon error: {exc}", err=True)
                sys.exit(1)
            click.echo(
                f"serve-review: daemon unavailable ({exc}), using standalone mode",
                err=True,
            )
            decision = _run_standalone(review, host, port, refresh_fn, source, fallback=True)

    click.echo(format_decision_human(decision), err=True)
    if mode != "claude-hook":
        click.echo(format_decision_json(decision))

    if decision.decision == Decision.DENY:
        sys.exit(1)


def _run_standalone(
    review: ReviewRequest,
    host: str,
    port: int,
    refresh_fn: Callable[[], ReviewRequest] | None,
    source: dict[str, object] | None = None,
    *,
    fallback: bool = False,
) -> ReviewDecision:
    """Run the standalone server fallback. Returns the ReviewDecision.

    Fallbacks and the default standalone port use an ephemeral port so they
    do not prevent the daemon from starting.
    """
    from serve_review.server import run_server

    actual_port = _resolve_standalone_port(host, port, ephemeral=fallback or port == DEFAULT_PORT)
    _print_review_banner(host, actual_port, review)
    try:
        decision = asyncio.run(
            run_server(review, port=actual_port, host=host, refresh_fn=refresh_fn, source=source)
        )
    except OSError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)

    return decision


def _resolve_standalone_port(host: str, preferred: int, *, ephemeral: bool = False) -> int:
    """Choose a free port, using an ephemeral port when requested or needed."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        if ephemeral:
            sock.bind((host, 0))
            return int(sock.getsockname()[1])
        try:
            sock.bind((host, preferred))
            return preferred
        except OSError:
            pass
        # Preferred is taken. Bind to port 0 to let the OS pick.
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


@main.command()
@click.option("--force", is_flag=True, hidden=True)
def install_hook(force: bool) -> None:
    """Install git pre-push hook in the current repository.

    If an existing hook is present, it's automatically backed up and wrapped
    so both hooks run: the original hook first (for lint/format), then
    serve-review for human review.
    """
    # --force is accepted for backward compat but ignored; auto-wrapping is
    # now the default behavior.
    del force
    from serve_review.hooks import install_pre_push_hook

    try:
        result = install_pre_push_hook()
        click.echo(f"Installed pre-push hook at {result.path}")
        if result.chained:
            click.echo(f"  {result.message}")
            click.echo("  Original hook runs first, then serve-review for human review.")
    except FileExistsError as e:
        click.echo(str(e), err=True)
        sys.exit(1)


@main.command()
def uninstall_hook() -> None:
    """Remove the git pre-push hook and restore any backed-up original."""
    from serve_review.hooks import uninstall_pre_push_hook

    if uninstall_pre_push_hook():
        click.echo("Removed pre-push hook.")
    else:
        click.echo("No serve-review pre-push hook found.", err=True)
        sys.exit(1)


@main.group(context_settings={"help_option_names": ["-h", "--help"]})
def daemon() -> None:
    """Manage the review daemon."""


@daemon.command("start")
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port to bind the daemon to.")
@click.option(
    "--host",
    default="0.0.0.0",
    help="Host to bind the daemon to.",
)
@click.option(
    "--disable-tailscale",
    is_flag=True,
    help="Disable automatic Tailscale certificate provisioning.",
)
def daemon_start(port: int, host: str, disable_tailscale: bool) -> None:
    """Start the daemon in foreground (use for debugging)."""
    from serve_review.daemon import run_daemon

    run_daemon(host=host, port=port, disable_tailscale=disable_tailscale)


@daemon.command("stop")
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port of the daemon to stop.")
@click.option("--all", "all_", is_flag=True, help="Stop every running daemon.")
def daemon_stop(port: int, all_: bool) -> None:
    """Stop a running daemon."""
    from serve_review.cache import list_daemons
    from serve_review.client import kill_daemon

    if all_:
        running = list_daemons()
        if not running:
            click.echo("No daemons running.")
            return
        for daemon_port, _pid in running:
            kill_daemon(daemon_port)
            click.echo(f"Stopped daemon on port {daemon_port}.")
        return

    pid = cache.read_pid_file(port)
    if pid is None:
        click.echo(f"No daemon running on port {port}.", err=True)
        sys.exit(1)
    kill_daemon(port)
    click.echo(f"Stopped daemon on port {port}.")


@daemon.command("status")
def daemon_status() -> None:
    """Show all running daemons and their queue depths."""
    from serve_review.cache import list_daemons

    running = list_daemons()
    if not running:
        click.echo("No daemons running.")
        return

    click.echo(f"{len(running)} daemon(s) running:")
    for port, pid in running:
        # We don't know the actual bind host here, so probe both names. Using
        # 0.0.0.0 makes _build_review_url prefer the Tailscale FQDN when
        # available; if not, it falls back to the system hostname.
        url = _build_review_url("0.0.0.0", port)
        queued = _query_queue_depth(port)
        queued_str = f"{queued} review(s) queued" if queued is not None else "queue unavailable"
        click.echo(f"  port {port}  pid {pid}  {queued_str}  url {url}")


def _query_queue_depth(port: int) -> int | None:
    """Return the daemon's queued-review count via /api/health, or None on error."""
    from serve_review.client import DaemonError, get_health

    try:
        data = get_health(port)
    except DaemonError:
        return None
    queued = data.get("queued")
    if isinstance(queued, int):
        return queued
    return None


def _configure_cert_cli_logging() -> None:
    """Attach a stderr handler to the serve_review logger for cert CLI commands.

    cert_manager logs failure reasons through ``logging``; without a handler
    those messages would never reach the user. We attach the same handler the
    daemon uses so the user sees actionable error context (e.g. "Tailscale not
    connected", "tailscale cert failed: Access denied").
    """
    import logging

    pkg_logger = logging.getLogger("serve_review")
    if any(getattr(h, "_serve_review_handler", False) for h in pkg_logger.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    handler._serve_review_handler = True  # type: ignore[attr-defined]
    pkg_logger.addHandler(handler)
    pkg_logger.setLevel(logging.INFO)


@main.group(context_settings={"help_option_names": ["-h", "--help"]})
def cert() -> None:
    """Manage TLS certificates.

    Subcommands:
      status  Show details of the currently-provisioned certificate.
      renew   Force a renewal via tailscale cert.
      forget  Remove cached certificates so the next daemon start re-provisions.
    """
    _configure_cert_cli_logging()


@cert.command("status")
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port of the daemon.")
def cert_status(port: int) -> None:
    """Show TLS certificate status."""
    from datetime import UTC, datetime

    from serve_review import cache
    from serve_review.cert_manager import CertificateManager

    cert_manager = CertificateManager(cache.certs_dir())
    crt_path, key_path = cert_manager.get_cert_paths()

    if not crt_path or not key_path:
        click.echo("No certificate provisioned.")
        return

    try:
        from cryptography import x509
        from cryptography.hazmat.backends import default_backend

        with open(crt_path, "rb") as f:
            cert_data = f.read()
        cert_obj = x509.load_pem_x509_certificate(cert_data, default_backend())
        expiry = cert_obj.not_valid_after_utc

        now = datetime.now(UTC)
        days_left = (expiry - now).days
        hours_left = int(((expiry - now).total_seconds() % 86400) / 3600)

        click.echo(f"Certificate path: {crt_path}")
        click.echo(f"Key path: {key_path}")
        click.echo(f"Expires: {expiry.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        click.echo(f"Time remaining: {days_left}d {hours_left}h")

        if days_left < 0:
            click.echo("warning: Certificate has already expired")
        elif days_left < 7:
            click.echo("warning: Renewal imminent (< 7 days)")
        elif days_left < 30:
            click.echo("note: Renewal will occur within 30 days")

    except ImportError:
        click.echo("cryptography not available; cannot read certificate details")
        click.echo(f"Certificate: {crt_path}")
        click.echo(f"Key: {key_path}")
    except Exception as exc:
        click.echo(f"Error reading certificate: {exc}", err=True)


@cert.command("renew")
def cert_renew() -> None:
    """Manually trigger certificate renewal."""
    from serve_review import cache
    from serve_review.cert_manager import CertificateManager

    cert_manager = CertificateManager(cache.certs_dir())

    # Surface specific failure reasons rather than the generic "renewal failed".
    if not cert_manager.detector.is_connected():
        click.echo(
            "Certificate renewal failed: Tailscale is not connected. "
            "Ensure 'tailscale up' has been run.",
            err=True,
        )
        sys.exit(1)

    if cert_manager.renew():
        click.echo("Certificate renewed successfully.")
        click.echo(
            "Note: a running daemon must be restarted to serve the new cert "
            "(uvicorn caches the SSL context at startup)."
        )
    else:
        click.echo(
            "Certificate renewal failed. See above for the underlying error. "
            "If you see 'Access denied', run: sudo tailscale set --operator=$USER",
            err=True,
        )
        sys.exit(1)


@cert.command("forget")
def cert_forget() -> None:
    """Delete cached certificates. Next daemon start will re-provision."""
    from serve_review import cache

    certs_dir = cache.certs_dir()
    if certs_dir.is_symlink():
        click.echo(
            f"Refusing to follow symlink at {certs_dir}; remove it manually if intended.",
            err=True,
        )
        sys.exit(1)
    files = list(certs_dir.glob("*")) if certs_dir.exists() else []
    if not files:
        click.echo("No certificate cache found.")
        return
    try:
        # Remove individual files rather than rmtree to avoid traversing
        # symlinks in subdirectories.
        for path in files:
            if path.is_symlink() or path.is_file():
                path.unlink()
        certs_dir.rmdir()
        click.echo(f"Deleted certificate cache at {certs_dir}")
    except Exception as exc:
        click.echo(f"Error deleting certificate cache: {exc}", err=True)


@main.command()
def pre_commit_config() -> None:
    """Print a .pre-commit-config.yaml snippet for serve-review."""
    from serve_review.hooks import generate_pre_commit_config

    click.echo("Add this to your .pre-commit-config.yaml under 'repos:':\n")
    click.echo(generate_pre_commit_config())
    click.echo("Then run: pre-commit install --hook-type pre-push")


@main.command()
@click.option("--port", "-p", default=DEFAULT_PORT, help="Port for the review UI.")
@click.option(
    "--global", "global_", is_flag=True, help="Install user-wide (~/.claude/settings.json)."
)
def install_claude_hook(port: int, global_: bool) -> None:
    """Install Claude Code PreToolUse hook.

    By default installs to the project (.claude/settings.json).
    Use --global for all projects (~/.claude/settings.json).
    """
    from serve_review.hooks import install_claude_code_hook

    path = install_claude_code_hook(port=port, global_=global_)
    scope = "global" if global_ else "project"
    click.echo(f"Installed Claude Code hook ({scope}) in {path}")


@main.command("install-skill")
def install_skill() -> None:
    """Install the skill to existing Claude Code and omp configuration homes.

    The skill teaches agents how to launch serve-review reviews correctly,
    including tool disambiguation and the agent launch pattern.
    """
    import importlib.resources

    skill_src = importlib.resources.files("serve_review").joinpath("skill")
    home = Path.home()
    config_destinations = [
        (home / ".claude", home / ".claude" / "skills" / "serve-review"),
        (home / ".omp", home / ".omp" / "agent" / "skills" / "serve-review"),
    ]
    destinations = [dest for config_home, dest in config_destinations if config_home.is_dir()]
    if not destinations:
        destinations = [home / ".claude" / "skills" / "serve-review"]

    for dest in destinations:
        dest.mkdir(parents=True, exist_ok=True)

        for item in skill_src.iterdir():
            dest_file = dest / item.name
            dest_file.write_bytes(item.read_bytes())

        click.echo(f"Installed serve-review skill to {dest}")


def _find_default_branch() -> str:
    """Find the best base ref to diff against.

    Tries upstream remotes first (common in fork workflows), then origin.
    """
    import subprocess

    from serve_review.git_ops import run_git

    candidates = [
        "upstream/master",
        "upstream/main",
        "origin/master",
        "origin/main",
    ]

    try:
        ref = run_git("symbolic-ref", "refs/remotes/origin/HEAD")
        candidates.insert(0, ref.replace("refs/remotes/", ""))
    except subprocess.CalledProcessError:
        pass

    for candidate in candidates:
        try:
            run_git("rev-parse", "--verify", candidate)
            return candidate
        except subprocess.CalledProcessError:
            continue

    click.echo(
        "Could not determine default branch. Use --base to specify.",
        err=True,
    )
    sys.exit(1)


def _build_review_url(host: str, port: int) -> str:
    """Build a useful review URL, preferring the Tailscale FQDN.

    Queries /api/health to determine the actual scheme (http vs https).
    """
    import socket
    import subprocess

    from serve_review.client import DaemonError, get_health

    # Query daemon for actual scheme
    scheme = "http"
    try:
        health = get_health(port)
        scheme = health.get("scheme", "http")
    except DaemonError:
        # Daemon not reachable yet, use http
        pass

    if host not in ("0.0.0.0", "::"):
        return f"{scheme}://{host}:{port}"

    try:
        result = subprocess.run(
            ["tailscale", "status", "--self", "--json"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            dns_name = data.get("Self", {}).get("DNSName", "")
            if dns_name:
                return f"{scheme}://{dns_name.rstrip('.')}:{port}"
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError):
        pass

    hostname = socket.getfqdn() or socket.gethostname()
    return f"{scheme}://{hostname}:{port}"
