# serve-review

A pre-push hook that pauses `git push` so the developer can review the change in a web UI, then approve, or deny with targeted feedback. When the push was initiated by an AI agent, the denial feedback is returned as structured JSON the agent reads automatically and acts on.

## Why this exists

I had an AI coding agent fabricate a copyright attribution ("Copyright (c) 2022 Blake W. Garner") in a commit that got pushed to a public upstream repo under my name. The maintainer asked "Who is Blake Garner??" and trust was damaged. The agent had invented the name from nothing, buried it in a license header, and I'd approved the push without reading the diff.

Claude Code gives you a permission prompt before `git push`, but it doesn't show the actual diff. You're approving blind. serve-review fills that gap: it serves the diff on a static port so you can review on your phone, tablet, or any device on your network before the push goes through.

Particularly useful for the "iterate and force-push" workflow on existing PRs, where subsequent changes bypass the initial draft-PR review.

## How it works

1. You (or your AI agent) run `git push`.

2. The pre-push hook submits the diff to the serve-review daemon (auto-spawned the first time) and prints the review URL. The push is paused on this line until a decision arrives:

   <img src="assets/cli-banner.jpg" alt="Terminal output of a paused git push showing the review URL" width="800">

3. You open the URL on any device on your network: phone, tablet, laptop. The page is bookmarkable and installable as a PWA. When multiple repos push concurrently, each review is its own tab:

   <img src="assets/mobile-overview.png" alt="Mobile review UI: tab bar with two concurrent reviews, file diff with collapse controls" width="320">

4. Read the diff, mark reviewed hunks, tap a line to leave a comment, then **Approve** or **Request Changes**:

   <img src="assets/mobile-comment.png" alt="Composing an inline line comment in the mobile review UI" width="320">

5. The decision returns to the waiting CLI. Request Changes blocks the push and returns comments and the overall message as structured JSON. An AI agent that initiated the push reads that JSON directly and acts on each comment without further prompting. Approve lets the push proceed only for the reviewed content.

Review workspaces persist on the server across daemon restarts. Worktrees and clones that use the same remote repository URL and canonical remote branch ref reuse one workspace, including after a branch rewrite; a new submission replaces the review snapshot and reconciles the saved draft, marking comments that no longer match as outdated. Different remote repositories or branch refs use separate workspaces. Branches without a remote identity use linked-worktree and base/head identity instead. Worktree-local refs, including `HEAD`, `refs/worktree/`, `refs/bisect/` and `refs/rewritten/`, stay scoped to their checkout. A submission uses its caller's checkout path for refresh and approval; an active waiter keeps its source path until a new submission replaces the snapshot. Refresh rejects concurrent source replacement. Workspaces with different identities are not merged automatically. Unresolved-identity records follow the usual unavailable-workspace grace-period cleanup; unresolved duplicate groups remain separate and appear in a grouped tab. New submissions use an active record when available, or a deterministic record; they are rejected only when multiple matching records have active waiters.

Each verdict applies only to the exact review snapshot it approved or rejected. A pending push cannot use an approval if the reviewed content changes while that decision is pending. After a decision, a dismissible acknowledgement lets you leave the UI without waiting for the CLI. When refs or the PR description file change without a new submission, refresh the workspace explicitly with **Refresh** to load the new review snapshot; the UI detects that an update is available and shows a dismissible notification.

Use **Remove** and confirm to delete a saved workspace and its comments, hunk marks, and verdict. You can remove a decided or unavailable workspace. Removal is rejected while a hook is waiting for a decision, so an active push cannot lose its review.
Removing a workspace clears only the local draft on the page where you confirm removal; unsaved drafts from other pages remain available. If another page removes the workspace, the UI detects the missing workspace even if it missed the live notification, shows a notice, and preserves this page's nonempty draft, even if autosave completed, because the server copy is gone. On SSE reconnect, the UI reconciles the queue and checks saved drafts and snapshots; if the server draft or snapshot changed, reconcile before editing again. Recovery on reopen is explicit. If local storage is unavailable, the old review remains read-only so you can copy its draft.

If a draft update or decision conflicts with a concurrent change, the UI rejects the request and preserves the local draft and its merge base across reloads. Active pages detect newer server drafts, including changes made by another server, and ignore their own or older updates once the save queue settles. For same-snapshot remote draft updates, a page without local changes adopts the latest draft; if an editor is open, adoption waits until focus leaves it or the inline comment form closes. Adoption updates draft controls without rebuilding the diff, preserving file collapse and expanded context. Changed snapshots require explicit **Reconcile** or **Refresh**. A server draft-version check rejects delayed saves or decisions when the draft has changed, even if the values appear unchanged. On load, a prompt lists saved local drafts by time and comment count; choose one to recover it, or cancel to leave all records unchanged. Recovery records can include pending writes and reverted edits, even when the local draft matches the last acknowledged server draft. A record is retired from the recovery prompt only after queued writes acknowledge the latest local state; the underlying record remains stored, and later changes in its live tab can create a new recoverable version. Older recovery records without a saved server version need reconciliation before use. Use **Reconcile** to merge against the stored snapshot; this does not require source availability. **Refresh** checks the source and rebuilds the review only if it changed. If both copies changed the same item, choose the local or remote version; **Cancel** keeps the local draft unsaved. Review the reconciled workspace before submitting again.

The daemon stays running in the background, so multiple repos can submit reviews simultaneously and you'll see them as separate tabs in the UI.

## The daemon

```bash
# Show running daemons (port, pid, queue depth, URL)
serve-review daemon status

# Stop a daemon (defaults to port 8567)
serve-review daemon stop
serve-review daemon stop --port 9000
serve-review daemon stop --all

# Start in foreground (mostly for debugging)
serve-review daemon start
```

State lives in `~/.cache/serve-review/`:
- `daemon-{port}.pid` — one per running daemon
- `workspaces/` — persistent review workspaces, including comments, hunk marks, and snapshot-bound verdicts
- `decisions/{hash}.json` — cached approvals for legacy reviews without a workspace, swept after 48h; workspace verdicts are bound to their snapshot and are not cached
- `daemon.log` — uvicorn output, truncated on restart if over 10 MiB

By default the daemon binds to `0.0.0.0` so devices on your local network or Tailnet can reach it. The trust boundary is your network — there is no auth layer. Pass `--host 127.0.0.1` to bind loopback only. Enabling HTTPS (see below) is recommended whenever the daemon is reachable from another device.

If the daemon cannot be reached, the hook starts a standalone server on an ephemeral port. The standalone server uses persistent workspace storage and remains available after the CLI verdict. The `--standalone` flag bypasses the daemon and also uses an ephemeral port, so it does not conflict with the daemon.

## Install

```bash
uv tool install serve-review

# or with pip
pip install serve-review
```

## Setup

### Git pre-push hook (per repo)

```bash
serve-review install-hook
```

Installs a pre-push hook in `.git/hooks/pre-push`. Every `git push` in that repo requires review.

If you already have a pre-push hook (from pre-commit, husky, or otherwise), it's automatically wrapped: your existing hook runs first (for lint/format), then serve-review for human review. The original hook is backed up to `pre-push.original`.

To undo and restore the original hook:

```bash
serve-review uninstall-hook
```

### pre-commit framework

If you use the [pre-commit](https://pre-commit.com/) framework:

```bash
serve-review pre-commit-config
```

Prints a YAML snippet for `.pre-commit-config.yaml`. Then:

```bash
pre-commit install --hook-type pre-push
```

### Claude Code and omp skill

Installs a skill that teaches agents how to launch reviews correctly (tool disambiguation, agent launch pattern, scoping):

```bash
serve-review install-skill
```

Installs the skill at `~/.claude/skills/serve-review/` if `~/.claude` exists, and at `~/.omp/agent/skills/serve-review/` if `~/.omp` exists. If neither exists, it creates the Claude Code destination.

### Claude Code hook

Intercepts `git push` commands the agent attempts via a `PreToolUse` hook:

```bash
# Project-level (.claude/settings.json)
serve-review install-claude-hook

# User-wide (~/.claude/settings.json)
serve-review install-claude-hook --global
```

### Manual

```bash
# Diff current branch against the default branch
serve-review

# Diff between specific refs
serve-review --base origin/main --head HEAD

# Include the PR description inline or from a UTF-8 Markdown file
serve-review --base origin/main --head HEAD --pr-description "## Summary: short description"
serve-review --base origin/main --head HEAD --pr-description-file description.md
```

The command blocks in the foreground and prints the review URL to stderr. Do not background it with `&` - the URL output will be lost and the process will exit when the terminal closes.

## The review UI

Dark-themed, mobile-first diff viewer on port 8567. Prism.js and Mermaid 11.12.2 are bundled for offline use.

- PR descriptions support GitHub-style Markdown, including tables, task lists, alerts, and Mermaid fenced diagrams. Invalid diagrams display their source. A saved description comment appears in the comment summary and jumps back to the description.
- Line-level inline comments, similar to GitHub's review UI
- Mark reviewed hunks; marks persist with the workspace and carry forward only when hunk content is unchanged and unambiguous.
- Comments persist across reviews. Comments that cannot be mapped safely to the current diff remain visible as outdated.
- Use **Refresh** to load changed base/head refs or PR description-file content. The UI detects an available update in the background and shows a dismissible notification.
- Approve / Request Changes buttons in a fixed bottom bar. Verdicts are bound to the review snapshot; a pending push cannot proceed on an approval for changed content.

Verdict JSON includes `snapshot` with the snapshot ID, `base`, `head`, and `diff_base`. For workspace reviews, `base` is the resolved base-ref tip; otherwise it is the push remote SHA. `diff_base` is the exact base object used to generate the diff, usually the merge-base and possibly the empty-tree SHA for a new branch; it is null in older reviews that lack this field. `hunks` contains each hunk's paths, header, lines, and `reviewed` tick state. Each hunk's key is its zero-based `file_index:hunk_index`; `reviewed_hunks` contains the keys of ticked hunks. For legacy submissions without a workspace, the snapshot ID is null and `base` and `head` are the submitted revisions.

Installable as a PWA on Android Chrome. Static port means you can pin it to your home screen and it stays at the same address. **Note:** PWA installation requires HTTPS; see [HTTPS setup](#https) below.

## Configuration

```bash
# Change the port (default 8567); a separate daemon runs per port
serve-review --port 9000

# Bind to a specific interface (default 0.0.0.0; trust boundary is your network)
serve-review --host 127.0.0.1

# Standalone server (no daemon; persistent workspaces; remains available after the verdict)
serve-review --standalone
```

Port and host apply to hook installation too:

```bash
serve-review install-claude-hook --port 9000
```

## HTTPS

HTTPS is required to install the review UI as a PWA, and is useful when accessing the daemon over Tailscale or other networks.

### Automatic provisioning (Tailscale)

If you're on a Tailscale network and Tailscale is installed, the daemon automatically provisions TLS certificates on startup and manages renewals in the background:

```bash
serve-review daemon start
```

The daemon detects Tailscale availability, provisions a certificate for your machine's Tailscale hostname, stores it in `~/.cache/serve-review/certs/`, and renews it automatically when it falls within 30 days of expiry.

**First-time setup:** Grant certificate provisioning permission (one-time):

```bash
sudo tailscale set --operator=$USER
```

This allows the daemon to call `tailscale cert` without needing sudo. After running this once, restart the daemon and it will provision HTTPS certificates automatically.

Disable auto-provisioning if you prefer to provide your own certificates or run without HTTPS:

```bash
serve-review daemon start --disable-tailscale
export SERVE_REVIEW_DISABLE_TAILSCALE=1  # or set this env var for auto-spawn case
```

### Manual certificates

Provide your own certificate and key as environment variables:

```bash
export SERVE_REVIEW_SSL_CERT=/path/to/cert.pem
export SERVE_REVIEW_SSL_KEY=/path/to/key.pem
serve-review daemon start
```

These take precedence over auto-provisioning. The daemon falls back to HTTP if no certificates are configured and auto-provisioning is disabled or unavailable.

### Loopback verification

Browsers loading the review UI at `https://machine.ts.net:8567` perform normal certificate verification (the cert is signed via Tailscale's Let's Encrypt chain). The git pre-push hook, however, talks to `https://127.0.0.1:8567` because all daemon clients connect via loopback; the cert is issued for the `*.ts.net` hostname so verification would always fail. The hook client therefore skips certificate verification on the loopback connection. The trust boundary is the loopback socket itself: an attacker who can intercept loopback traffic on this machine already has user-level access.

### Certificate management

Inspect the provisioned certificate:

```bash
serve-review cert status
```

Manually trigger renewal:

```bash
serve-review cert renew
```

Delete cached certificates (next daemon start will re-provision):

```bash
serve-review cert forget
```

### Cache layout

Certificates and daemon metadata are stored in `~/.cache/serve-review/`:

- `certs/{hostname}.crt`, `certs/{hostname}.key` — provisioned TLS certificates
- `daemon-{port}.scheme` — sidecar file indicating daemon's transport (http or https)
- Other files: PID files, decision cache, logs

## Denial output

When you deny, comments are written to stdout as JSON. An AI agent that called `git push` sees this in the hook's output and uses it directly; there's no separate plumbing to wire up.

```json
{
  "decision": "deny",
  "overall_comment": "The copyright attribution on line 1 is fabricated",
  "comments": [
    {
      "body": "This name doesn't exist in the project, remove it",
      "file": "lib/header.h",
      "line": 1
    },
    {
      "body": "This description does not match the implementation",
      "file": null,
      "line": null,
      "section": "pr_description"
    },
  ]
}
```

Each comment has a `body`. A line comment also has `file` and `line`; a PR description comment has `section: "pr_description"` instead. Description comments appear in the saved-comment summary and link to the PR description. A human-readable summary of the same content goes to stderr.

## Development

```bash
git clone https://github.com/andrewleech/serve-review.git
cd serve-review
uv sync
uv run pytest -v
uv run ruff check src/ tests/
uv run mypy src/
```
