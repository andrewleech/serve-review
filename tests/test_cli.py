"""Tests for the CLI.

Focus: the daemon subcommand group's wiring and the --standalone flag's
plumbing. End-to-end CLI flows that spawn real daemons are not exercised here;
the underlying client / cache / daemon modules have their own tests.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from serve_review import cache, cli
from serve_review.models import compute_diff_hash

if TYPE_CHECKING:
    from serve_review.daemon import DaemonServer
    from serve_review.models import ReviewRequest


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect CACHE_DIR to a per-test tmp dir so tests can't see each other."""
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    return tmp_path


class TestCliStructure:
    """Static structural checks on the CLI."""

    def test_daemon_group_registered(self) -> None:
        assert "daemon" in cli.main.commands
        daemon_group = cli.main.commands["daemon"]
        # daemon is a click.Group with start/stop/status subcommands.
        assert hasattr(daemon_group, "commands")
        assert {"start", "stop", "status"}.issubset(set(daemon_group.commands))

    def test_run_review_accepts_standalone_kwarg(self) -> None:
        sig = inspect.signature(cli._run_review)
        assert "standalone" in sig.parameters
        assert sig.parameters["standalone"].default is False


def test_pr_description_cli_options_are_exclusive() -> None:
    result = CliRunner().invoke(
        cli.main, ["--pr-description", "inline", "--pr-description-file", "desc.md"]
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


def test_pr_description_file_preserves_exact_utf8_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "description.md"
    path.write_bytes("Title\r\n\ncafé".encode())
    captured: dict[str, object] = {}

    def capture(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(cli, "_run_review", capture)
    result = CliRunner().invoke(cli.main, ["--pr-description-file", str(path)])
    assert result.exit_code == 0, result.output
    assert captured["pr_description"] == "Title\r\n\ncafé"


def test_pr_description_file_reports_invalid_utf8(tmp_path: Path) -> None:
    path = tmp_path / "invalid.md"
    path.write_bytes(b"\xff")
    result = CliRunner().invoke(cli.main, ["--pr-description-file", str(path)])
    assert result.exit_code != 0
    assert "cannot read PR description file" in result.output


def test_pr_description_string_is_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(cli, "_run_review", lambda **kwargs: captured.update(kwargs))
    result = CliRunner().invoke(cli.main, ["--pr-description", "Exact\nMarkdown"])
    assert result.exit_code == 0, result.output
    assert captured["pr_description"] == "Exact\nMarkdown"


def test_install_skill_to_existing_claude_and_omp_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    claude_home = tmp_path / ".claude"
    omp_home = tmp_path / ".omp"
    claude_home.mkdir()
    omp_home.mkdir()

    result = CliRunner().invoke(cli.main, ["install-skill"])

    assert result.exit_code == 0, result.output
    for installed in (
        claude_home / "skills" / "serve-review" / "SKILL.md",
        omp_home / "agent" / "skills" / "serve-review" / "SKILL.md",
    ):
        assert (
            installed.read_text()
            == (Path(__file__).parents[1] / "src/serve_review/skill/SKILL.md").read_text()
        )
        assert str(installed.parent) in result.output
    assert not (omp_home / "skills" / "serve-review").exists()


def test_install_skill_uses_omp_home_when_it_is_the_only_existing_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    omp_home = tmp_path / ".omp"
    omp_home.mkdir()

    result = CliRunner().invoke(cli.main, ["install-skill"])

    assert result.exit_code == 0, result.output
    installed = omp_home / "agent" / "skills" / "serve-review" / "SKILL.md"
    assert installed.is_file()
    assert str(installed.parent) in result.output
    assert not (omp_home / "skills" / "serve-review").exists()
    assert not (tmp_path / ".claude").exists()


def test_install_skill_defaults_to_claude_when_no_config_home_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))

    result = CliRunner().invoke(cli.main, ["install-skill"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / ".claude/skills/serve-review/SKILL.md").is_file()
    assert not (tmp_path / ".omp").exists()


def test_description_only_review_is_not_skipped(
    sample_review: ReviewRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serve_review.models import Decision, ReviewDecision

    sample_review.commits.clear()
    sample_review.files.clear()
    captured: dict[str, object] = {}

    monkeypatch.setattr(cli, "_find_default_branch", lambda: "main")
    monkeypatch.setattr("serve_review.git_ops.run_git", lambda *args: "feature")
    monkeypatch.setattr(
        "serve_review.git_ops.build_review_from_refs", lambda base, head: sample_review
    )
    revision = {"base": "b" * 40, "head": "a" * 40, "description": None}
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {"available": True, "current": revision},
    )
    monkeypatch.setattr(
        "serve_review.daemon.build_workspace_review", lambda source, review, revision: review
    )

    def run_standalone(review, host, port, refresh_fn, source):
        captured["review"] = review
        captured["source"] = source
        return ReviewDecision(decision=Decision.APPROVE)

    monkeypatch.setattr(cli, "_run_standalone", run_standalone)
    cli._run_review(
        mode="manual",
        hook_args=(),
        base=None,
        head=None,
        host="127.0.0.1",
        port=8567,
        standalone=True,
        pr_description="Description only",
    )

    assert captured["review"] is sample_review
    assert sample_review.pr_description == "Description only"
    assert captured["source"]["description"] == "Description only"
    assert captured["source"]["source_revision"] == revision


@pytest.mark.parametrize(
    ("port", "fallback", "ephemeral"),
    [(8567, False, True), (9000, True, True), (9000, False, False)],
)
def test_standalone_keeps_daemon_port_available(
    sample_review: ReviewRequest,
    monkeypatch: pytest.MonkeyPatch,
    port: int,
    fallback: bool,
    ephemeral: bool,
) -> None:
    from serve_review.models import Decision, ReviewDecision

    selected = {}

    def resolve(host, preferred, *, ephemeral):
        selected.update(host=host, preferred=preferred, ephemeral=ephemeral)
        return 54321

    async def run_server(review, *, host, port, refresh_fn, source):
        selected["actual_port"] = port
        return ReviewDecision(decision=Decision.APPROVE)

    monkeypatch.setattr(cli, "_resolve_standalone_port", resolve)
    monkeypatch.setattr(cli, "_print_review_banner", lambda *args: None)
    monkeypatch.setattr("serve_review.server.run_server", run_server)
    decision = cli._run_standalone(sample_review, "127.0.0.1", port, None, fallback=fallback)
    assert decision.decision == Decision.APPROVE
    assert selected == {
        "host": "127.0.0.1",
        "preferred": port,
        "ephemeral": ephemeral,
        "actual_port": 54321,
    }


def test_new_branch_without_default_remote_is_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serve_review.models import Decision, ReviewDecision
    from tests.test_git_ops import _commit, _git, _init_repo

    repo = _init_repo(tmp_path)
    sha = _commit(repo, "new.txt", "new content\n", "new file")
    _git(repo, "remote", "add", "origin", str(tmp_path / "remote"))
    monkeypatch.chdir(repo)
    captured = {}

    def review_standalone(review, host, port, refresh_fn, source):
        captured["review"] = review
        captured["source"] = source
        return ReviewDecision(decision=Decision.APPROVE)

    monkeypatch.setattr(cli, "_run_standalone", review_standalone)
    result = CliRunner().invoke(
        cli.main,
        ["hook", "--standalone", "origin", str(tmp_path / "remote")],
        input=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n",
    )
    assert result.exit_code == 0, result.output
    assert captured["source"]["base"] == "0" * 40
    assert captured["review"].commits
    assert any(file.new_path == "new.txt" for file in captured["review"].files)


def test_hook_pushes_without_default_remote_reuse_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serve_review.models import Decision, ReviewDecision
    from serve_review.workspace import WorkspaceStore
    from tests.test_git_ops import _commit, _git, _init_repo

    repo = _init_repo(tmp_path)
    first_base = _git(repo, "rev-parse", "HEAD")
    first_head = _commit(repo, "first.txt", "first\n", "first")
    _git(repo, "remote", "add", "origin", str(tmp_path / "remote"))
    monkeypatch.chdir(repo)
    store = WorkspaceStore(tmp_path / "workspaces")
    states = []
    sources = []

    def review_standalone(review, host, port, refresh_fn, source):
        sources.append(source)
        states.append(store.open(source, review, source["source_revision"]))
        return ReviewDecision(decision=Decision.APPROVE)

    monkeypatch.setattr(cli, "_run_standalone", review_standalone)
    args = ["hook", "--standalone", "origin", str(tmp_path / "remote")]
    result = CliRunner().invoke(
        cli.main, args, input=f"refs/heads/main {first_head} refs/heads/main {first_base}\n"
    )
    assert result.exit_code == 0, result.output

    second_head = _commit(repo, "second.txt", "second\n", "second")
    result = CliRunner().invoke(
        cli.main, args, input=f"refs/heads/main {second_head} refs/heads/main {first_head}\n"
    )
    assert result.exit_code == 0, result.output
    assert sources[0]["source_revision"]["base"] == first_base
    assert sources[1]["source_revision"]["base"] == first_head
    assert sources[0]["source_revision"]["head"] == first_head
    assert sources[1]["source_revision"]["head"] == second_head
    assert states[0]["id"] == states[1]["id"]


def test_hook_annotated_tag_snapshot_uses_peeled_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serve_review.models import Decision, ReviewDecision
    from tests.test_git_ops import _commit, _git, _init_repo

    repo = _init_repo(tmp_path)
    commit = _commit(repo, "tagged.txt", "tagged\n", "tagged")
    _git(repo, "tag", "-a", "v1", "-m", "version 1")
    tag_object = _git(repo, "rev-parse", "refs/tags/v1")
    assert tag_object != commit
    _git(repo, "remote", "add", "origin", str(tmp_path / "remote"))
    monkeypatch.chdir(repo)
    captured = {}

    def review_standalone(review, host, port, refresh_fn, source):
        captured["review"] = review
        captured["source"] = source
        return ReviewDecision(decision=Decision.APPROVE)

    monkeypatch.setattr(cli, "_run_standalone", review_standalone)
    result = CliRunner().invoke(
        cli.main,
        ["hook", "--standalone", "origin", str(tmp_path / "remote")],
        input=f"refs/tags/v1 {tag_object} refs/tags/v1 {'0' * 40}\n",
    )
    assert result.exit_code == 0, result.output
    assert captured["source"]["source_revision"]["head"] == commit
    assert captured["review"].push_info.local_sha == commit
    assert any(file.new_path == "tagged.txt" for file in captured["review"].files)


@pytest.mark.parametrize(("command", "expected"), [("hook", 1), ("claude-hook", 2)])
def test_hook_failures_block_push(
    monkeypatch: pytest.MonkeyPatch, command: str, expected: int
) -> None:
    def fail(**kwargs):
        raise RuntimeError("collection failed")

    monkeypatch.setattr(cli, "_run_review", fail)
    result = CliRunner().invoke(cli.main, [command])
    assert result.exit_code == expected
    assert "blocking push" in result.stderr


def test_multi_ref_push_is_blocked_before_review() -> None:
    line = f"refs/heads/main {'a' * 40} refs/heads/main {'0' * 40}\n"
    result = CliRunner().invoke(cli.main, ["hook"], input=line * 2)
    assert result.exit_code == 1
    assert "multiple refs" in result.stderr


@pytest.mark.parametrize(("verdict", "exit_code"), [("approve", 0), ("deny", 2)])
def test_claude_hook_decision_does_not_grant_bash_permission(
    sample_review: ReviewRequest, monkeypatch: pytest.MonkeyPatch, verdict: str, exit_code: int
) -> None:
    from serve_review.models import Decision, ReviewDecision

    monkeypatch.setattr(cli, "_find_default_branch", lambda: "main")
    monkeypatch.setattr("serve_review.git_ops.run_git", lambda *args: "feature")
    monkeypatch.setattr("serve_review.git_ops.build_review_from_refs", lambda *_: sample_review)
    revision = {"base": "b" * 40, "head": "a" * 40, "description": None}
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {"available": True, "current": revision},
    )
    monkeypatch.setattr(
        "serve_review.daemon.build_workspace_review", lambda source, review, revision: review
    )
    monkeypatch.setattr(
        cli, "_run_standalone", lambda *args: ReviewDecision(decision=Decision(verdict))
    )
    result = CliRunner().invoke(cli.main, ["claude-hook", "--standalone"])
    assert result.exit_code == exit_code
    assert result.stdout == ""
    assert ("APPROVED" if verdict == "approve" else "CHANGES REQUESTED") in result.stderr


def test_claude_hook_blocks_empty_push_review(
    sample_review: ReviewRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample_review.commits.clear()
    sample_review.files.clear()
    monkeypatch.setattr(cli, "_find_default_branch", lambda: "main")
    monkeypatch.setattr("serve_review.git_ops.run_git", lambda *args: "feature")
    monkeypatch.setattr("serve_review.git_ops.build_review_from_refs", lambda *_: sample_review)
    monkeypatch.setattr(
        "serve_review.workspace.source_status",
        lambda source: {
            "available": True,
            "current": {"base": "b" * 40, "head": "a" * 40, "description": None},
        },
    )
    monkeypatch.setattr(
        "serve_review.daemon.build_workspace_review", lambda source, review, revision: review
    )
    result = CliRunner().invoke(cli.main, ["claude-hook", "--standalone"])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "no commits or changes to verify" in result.stderr


@pytest.mark.parametrize(("args", "exit_code"), [([], 1), (["claude-hook"], 2)])
def test_detached_head_reports_error_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], exit_code: int
) -> None:
    from tests.test_git_ops import _git, _init_repo

    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "--detach", "-q")
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == exit_code
    assert "Not on a branch. Use --base and --head to specify refs." in result.stderr
    assert "Traceback" not in result.output


class TestDaemonStatus:
    def test_no_daemons(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.cache.list_daemons", lambda: [])
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "status"])
        assert result.exit_code == 0, result.output
        assert "No daemons running." in result.output

    def test_lists_running_daemons(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.cache.list_daemons", lambda: [(8567, 12345)])
        monkeypatch.setattr(cli, "_query_queue_depth", lambda port: 3)
        # Avoid network/subprocess calls in URL build.
        monkeypatch.setattr(cli, "_build_review_url", lambda host, port: f"http://h:{port}")
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "status"])
        assert result.exit_code == 0, result.output
        assert "1 daemon(s) running:" in result.output
        assert "port 8567" in result.output
        assert "pid 12345" in result.output
        assert "3 review(s) queued" in result.output

    def test_queue_unavailable_when_query_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.cache.list_daemons", lambda: [(9000, 99)])
        monkeypatch.setattr(cli, "_query_queue_depth", lambda port: None)
        monkeypatch.setattr(cli, "_build_review_url", lambda host, port: f"http://h:{port}")
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "status"])
        assert result.exit_code == 0, result.output
        assert "queue unavailable" in result.output


class TestDaemonStop:
    def test_stop_specific_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.cache.read_pid_file", lambda port: 12345)
        killed: list[int] = []
        monkeypatch.setattr(
            "serve_review.client.kill_daemon",
            lambda port: killed.append(port),
        )
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "stop", "--port", "9000"])
        assert result.exit_code == 0, result.output
        assert killed == [9000]
        assert "Stopped daemon on port 9000." in result.output

    def test_stop_no_daemon(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.cache.read_pid_file", lambda port: None)
        # kill_daemon must not be called when no daemon is running.
        called: list[int] = []
        monkeypatch.setattr(
            "serve_review.client.kill_daemon",
            lambda port: called.append(port),
        )
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "stop"])
        assert result.exit_code == 1
        assert called == []
        assert "No daemon running on port" in result.output

    def test_stop_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "serve_review.cache.list_daemons",
            lambda: [(8567, 1), (9000, 2)],
        )
        killed: list[int] = []
        monkeypatch.setattr(
            "serve_review.client.kill_daemon",
            lambda port: killed.append(port),
        )
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "stop", "--all"])
        assert result.exit_code == 0, result.output
        assert killed == [8567, 9000]
        assert "Stopped daemon on port 8567." in result.output
        assert "Stopped daemon on port 9000." in result.output

    def test_stop_all_no_daemons(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.cache.list_daemons", lambda: [])
        called: list[int] = []
        monkeypatch.setattr(
            "serve_review.client.kill_daemon",
            lambda port: called.append(port),
        )
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "stop", "--all"])
        assert result.exit_code == 0, result.output
        assert called == []
        assert "No daemons running." in result.output


class TestInstallHookCmd:
    def test_install_hook_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        class FakeResult:
            path = Path("/tmp/fake/.git/hooks/pre-push")
            chained = False
            message = ""

        def fake_install(force: bool = False) -> FakeResult:
            captured["force"] = force
            return FakeResult()

        monkeypatch.setattr("serve_review.hooks.install_pre_push_hook", fake_install)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["install-hook"])
        assert result.exit_code == 0, result.output
        assert captured["force"] is False
        assert "Installed pre-push hook at" in result.output
        assert str(FakeResult.path) in result.output

    def test_install_hook_force(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        class FakeResult:
            path = Path("/tmp/fake/.git/hooks/pre-push")
            chained = True
            message = "Original hook backed up to /tmp/fake/.git/hooks/pre-push.original"

        def fake_install() -> FakeResult:
            captured["called"] = True
            return FakeResult()

        monkeypatch.setattr("serve_review.hooks.install_pre_push_hook", fake_install)
        runner = CliRunner()
        # --force is accepted as a deprecated no-op flag.
        result = runner.invoke(cli.main, ["install-hook", "--force"])
        assert result.exit_code == 0, result.output
        assert captured["called"] is True
        assert "Original hook backed up to" in result.output

    def test_install_hook_file_exists_error_exits_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_install() -> object:
            raise FileExistsError("Pre-push hook already exists at /tmp/x.")

        monkeypatch.setattr("serve_review.hooks.install_pre_push_hook", fake_install)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["install-hook"])
        assert result.exit_code == 1
        # The error message goes to stderr (mix_stderr=True merges it into output by default).
        assert "Pre-push hook already exists" in result.output


class TestUninstallHookCmd:
    def test_uninstall_when_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.hooks.uninstall_pre_push_hook", lambda: True)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["uninstall-hook"])
        assert result.exit_code == 0, result.output
        assert "Removed pre-push hook." in result.output

    def test_uninstall_when_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("serve_review.hooks.uninstall_pre_push_hook", lambda: False)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["uninstall-hook"])
        assert result.exit_code == 1
        assert "No serve-review pre-push hook found." in result.output


class TestPreCommitConfigCmd:
    def test_outputs_yaml_snippet(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli.main, ["pre-commit-config"])
        assert result.exit_code == 0, result.output
        assert "serve-review hook" in result.output
        # The CLI also prints follow-up guidance for installation.
        assert "pre-commit install" in result.output


class TestInstallClaudeHookCmd:
    def test_install_claude_hook_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        def fake_install(port: int = 8567, global_: bool = False) -> Path:
            captured["port"] = port
            captured["global_"] = global_
            return Path("/fake/.claude/settings.json")

        monkeypatch.setattr("serve_review.hooks.install_claude_code_hook", fake_install)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["install-claude-hook"])
        assert result.exit_code == 0, result.output
        assert captured == {"port": 8567, "global_": False}
        assert "/fake/.claude/settings.json" in result.output
        assert "(project)" in result.output

    def test_install_claude_hook_global(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        def fake_install(port: int = 8567, global_: bool = False) -> Path:
            captured["port"] = port
            captured["global_"] = global_
            return Path("/home/u/.claude/settings.json")

        monkeypatch.setattr("serve_review.hooks.install_claude_code_hook", fake_install)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["install-claude-hook", "--global"])
        assert result.exit_code == 0, result.output
        assert captured["global_"] is True
        assert captured["port"] == 8567
        assert "(global)" in result.output

    def test_install_claude_hook_custom_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        def fake_install(port: int = 8567, global_: bool = False) -> Path:
            captured["port"] = port
            captured["global_"] = global_
            return Path("/fake/.claude/settings.json")

        monkeypatch.setattr("serve_review.hooks.install_claude_code_hook", fake_install)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["install-claude-hook", "--port", "9000"])
        assert result.exit_code == 0, result.output
        assert captured["port"] == 9000
        assert captured["global_"] is False


class TestQueryQueueDepth:
    async def test_returns_one_when_review_queued(
        self,
        live_daemon: tuple[DaemonServer, int],
        sample_review: ReviewRequest,
    ) -> None:
        server, port = live_daemon
        # Submit a review through the daemon's queue directly so /api/health
        # reflects a non-zero queued count.
        diff_hash = compute_diff_hash(sample_review.files)
        server.queue.submit(sample_review, diff_hash)

        depth = await asyncio.get_event_loop().run_in_executor(None, cli._query_queue_depth, port)
        assert depth == 1

    def test_returns_none_when_daemon_unreachable(self) -> None:
        # Pick an unbound port; urlopen will fail and the helper returns None.
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()

        assert cli._query_queue_depth(port) is None


class TestCertCli:
    """Tests for the cert subcommand group."""

    def test_cert_status_no_cert(self, tmp_path: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(cli.main, ["cert", "status"])
        assert result.exit_code == 0
        assert "No certificate provisioned." in result.output

    def test_cert_renew_fails_when_tailscale_disconnected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from serve_review.cert_manager import TailscaleDetector

        monkeypatch.setattr(TailscaleDetector, "is_connected", lambda self: False)

        runner = CliRunner()
        result = runner.invoke(cli.main, ["cert", "renew"])
        assert result.exit_code == 1
        assert "Tailscale is not connected" in result.output

    def test_cert_forget_no_cache(self, tmp_path: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(cli.main, ["cert", "forget"])
        assert result.exit_code == 0
        assert "No certificate cache found." in result.output

    def test_cert_forget_removes_files(self, tmp_path: Path) -> None:
        certs_dir = tmp_path / "certs"
        certs_dir.mkdir()
        (certs_dir / "host.ts.net.crt").write_text("dummy")
        (certs_dir / "host.ts.net.key").write_text("dummy")

        runner = CliRunner()
        result = runner.invoke(cli.main, ["cert", "forget"])
        assert result.exit_code == 0
        assert "Deleted certificate cache" in result.output
        assert not certs_dir.exists()

    def test_cert_forget_refuses_symlink(self, tmp_path: Path) -> None:
        # Create a symlink at the certs_dir path; cert forget should refuse.
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        certs_dir = tmp_path / "certs"
        certs_dir.symlink_to(elsewhere)

        runner = CliRunner()
        result = runner.invoke(cli.main, ["cert", "forget"])
        assert result.exit_code == 1
        assert "Refusing to follow symlink" in result.output


class TestDaemonStartFlag:
    """Tests for daemon start --disable-tailscale flag plumbing."""

    def test_disable_tailscale_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        def fake_run_daemon(host: str, port: int, disable_tailscale: bool | None = None) -> None:
            captured["disable_tailscale"] = disable_tailscale

        monkeypatch.setattr("serve_review.daemon.run_daemon", fake_run_daemon)
        runner = CliRunner()
        result = runner.invoke(cli.main, ["daemon", "start", "--disable-tailscale"])
        assert result.exit_code == 0, result.output
        assert captured["disable_tailscale"] is True
