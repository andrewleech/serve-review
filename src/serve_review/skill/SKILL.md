---
name: serve-review
description: Launch a serve-review web UI code review gate. This skill should be used when the user asks to "serve a review", "launch a serve-review", "local code review", "review before pushing", or any variant of starting a web-based local code review session.
---

# serve-review

## Tool disambiguation (read first)

Three similarly-named tools exist - pick the right one:

| Tool | What it is | Agent-launchable? |
|------|-----------|-------------------|
| `serve-review` CLI | Web UI review gate. **This is what "serve a review" means.** | Yes |
| `git-review` CLI | Terminal TUI reviewer | No - needs a real TTY; errors with "No such device or address" from a non-interactive shell |
| `git-serve-review` claude-net agent | Owns the tool / handles bugs | No - message it only to report bugs, not to launch reviews |

**To launch a review: use the `serve-review` CLI directly. Never use `git-review`. Never message the `git-serve-review` agent to do this.**

## Agent launch pattern

`serve-review` normally blocks in the foreground and prints the review URL to **stderr** after startup. It can also exit before printing a URL, for example when there is nothing to review or setup fails. When you run it as an agent:

1. Run it as a managed background task with stderr captured
2. Watch for either the URL or process exit
3. If the process exits before printing a URL, report that no review UI was launched and include the available error or result. A legacy review without a workspace can return a cached approval without opening the UI.
4. If it prints a URL, give it to the user and wait for the decision

```bash
# The tool prints to stderr: "Review: https://carbon.story-kettle.ts.net:8567"
# Capture that, give it to the user, then wait for the process to exit.
```

Note: `--help` says "do not background" - that warning is about naive `&` which drops the URL. Capturing stderr in a managed background task is the correct approach.

## Scoping the review range

```bash
# Default: the selected default-branch ref vs HEAD
serve-review

# Explicit range, served through the shared daemon
serve-review --base <ref> --head <ref>

# Review a non-merge commit
serve-review --base <commit>^ --head <commit>

# Include a PR description from a Markdown file
serve-review --base origin/main --head HEAD --pr-description-file description.md

# Or pass the description directly
serve-review --base origin/main --head HEAD --pr-description "## Summary: short description"
```

The default branch ref prefers `origin/HEAD` when available, then falls back to configured candidates such as `upstream/master` and `origin/main`; it does not use the current branch's tracking upstream. Specify `--base` and `--head` when a particular range is required.

The daemon keeps a persistent workspace across restarts and later pushes. Workspace identity uses the repository's resolved Git common directory, base identity and canonical head. Linked Git worktrees of the same repository reuse a workspace when these identities match; independent clones remain separate. Worktree-local refs, including `HEAD`, `refs/worktree/`, `refs/bisect/` and `refs/rewritten/`, are scoped to their checkout and keep linked worktrees separate even when the ref names match. A submission uses its caller's checkout path for refresh and approval when no waiter is active; while a waiter is active, the workspace keeps that waiter's source path. Refresh rejects concurrent source replacement. Existing workspaces are not merged automatically. Multiple legacy matches remain separate and appear in a grouped tab; unresolved-identity records follow the usual unavailable-workspace grace-period cleanup, while resolved duplicate groups are protected. New submissions use an active record when available, or a deterministic record; they are rejected only when multiple matching records have active waiters. Reuse the same base and head to reopen the workspace. It tracks the reviewed refs and PR description-file content. A changed ref or description file does not silently replace the current snapshot: the UI detects the update in the background and shows a dismissible notification. Select **Refresh** to load the updated snapshot.

When file diffs change, hunk review marks carry forward only if hunk content is unchanged and the match is unambiguous; changed or ambiguous hunks are unmarked. A description-only change does not change file hunks or reset their marks. Comments remain in the workspace; comments whose anchors cannot be mapped safely remain visible as outdated. Verdicts apply only to the exact snapshot they reviewed. A pending push must not proceed using an approval after the reviewed content changes.

After Approve or Request Changes, the decision returns to the waiting CLI and that process exits while the workspace remains available. A dismissible acknowledgement confirms submission. If another CLI verdict is needed, run `serve-review` again with the same base and head refs to attach a new waiter, then refresh the workspace when needed to retain applicable marks and comments.

Use **Remove** and confirm only when the saved workspace should be deleted, including its comments, marks and verdict. Decided and unavailable workspaces can be removed. Removal asks every daemon with a matching waiting hook to cancel it and release its workspace lease before deletion. If a daemon does not release the lease within the wait period, removal fails and the workspace remains.
Removing a workspace clears only the local draft on the page where you confirm removal; unsaved drafts from other pages remain available. If another page removes the workspace, the UI detects the missing workspace even if it missed the live notification, shows a notice, and preserves this page's nonempty draft, even if autosave completed, because the server copy is gone. On SSE reconnect, the UI reconciles the queue and checks saved drafts and snapshots; if the server draft or snapshot changed, reconcile before editing again. Recovery on reopen is explicit. If local storage is unavailable, the old review remains read-only so you can copy its draft.

If a draft update or decision conflicts with a concurrent change, the UI rejects the request and preserves the local draft and its merge base across reloads. Active pages detect newer server drafts, including changes made by another server, and ignore their own or older updates once the save queue settles. For same-snapshot remote draft updates, a page without local changes adopts the latest draft; if an editor is open, adoption waits until focus leaves it or the inline comment form closes. Adoption updates draft controls without rebuilding the diff, preserving file collapse and expanded context. Changed snapshots require explicit **Reconcile** or **Refresh**. A server draft-version check rejects delayed saves or decisions when the draft has changed, even if the values appear unchanged. On load, a prompt lists saved local drafts by time and comment count; choose one to recover it, or cancel to leave all records unchanged. Recovery records can include pending writes and reverted edits, even when the local draft matches the last acknowledged server draft. A record is retired from the recovery prompt only after queued writes acknowledge the latest local state; the underlying record remains stored, and later changes in its live tab can create a new recoverable version. Older recovery records without a saved server version need reconciliation before use. Use **Reconcile** to merge against the stored snapshot; this does not require source availability. **Refresh** checks the source and rebuilds the review only if it changed. If both copies changed the same item, choose the local or remote version; **Cancel** keeps the local draft unsaved. Review the reconciled workspace before submitting again.

## Reading the verdict

Do not infer the verdict from the process exit status. Parse the JSON decision from stdout and treat only `"decision": "approve"` as approval. A missing or invalid JSON decision is not approval; report it as an operational or missing-decision result. A `"deny"` decision means changes were requested.

Both verdicts can include `overall_comment` and `comments`. Read both fields for either verdict, including approval comments, before deciding whether a push can proceed. Comments can be attached to a file and line or to the PR description. A comment can include `"outdated": true` when its anchor could not be mapped safely. It refers to an earlier snapshot which the verdict does not identify, so do not treat its location as authoritative. Ask the reviewer for clarification if its context cannot be established.

Example decision:

```json
{
  "decision": "deny",
  "overall_comment": "...",
  "comments": [
    {"body": "...", "file": "path/to/file.py", "line": 42, "outdated": true},
    {"body": "...", "file": null, "line": null, "section": "pr_description"}
  ],
  "reviewed_hunks": ["0:0"],
  "snapshot": {"id": "snapshot hash", "base": "base-ref tip or push remote SHA", "diff_base": "diff base object SHA", "head": "head commit SHA", "description": null},
  "hunks": [
    {
      "key": "0:0",
      "old_path": "path/to/file.py",
      "new_path": "path/to/file.py",
      "header": "@@ -42,1 +42,1 @@",
      "lines": [{"line_type": "+", "content": "replacement", "old_line_no": null, "new_line_no": 42}],
      "reviewed": true
    }
  ]
}
```

For workspace reviews, `snapshot.base` is the resolved base-ref tip; otherwise it is the push remote SHA. `snapshot.diff_base` is the exact base object used to generate the diff, usually the merge-base and possibly the empty-tree SHA for a new branch; older reviews may omit it. Use `snapshot.head` for the reviewed head commit. Each hunk's `key` is its zero-based `file_index:hunk_index`; entries in `reviewed_hunks` use the same key. Workspace verdicts are not reused from the diff-hash cache. Legacy cached verdicts are for reviews without a workspace, may omit snapshot and hunk details, and must not be described as a new human review.

## Workflow

1. Run `serve-review` with the requested scope.
2. Give the URL to the user and wait for their decision. They can mark reviewed hunks and add comments.
3. If the UI reports changed refs or description-file content, refresh explicitly to review the updated snapshot.
4. Parse the JSON decision and read `overall_comment` and `comments` for either verdict. Report the result; the verdict applies only to the reviewed snapshot.
5. Modify code, commit, or push only when the user has authorised those actions. When restarting a review, retain the original base and head refs to reopen its workspace.
