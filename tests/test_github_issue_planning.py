"""Contract tests for Task Understanding in the Issue-to-PR worker."""

import io
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from github_automation_helpers import worker


def _issue_worker(tmp_path, monkeypatch):
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    run = object.__new__(module.IssueToPR)
    run.repository = "slcosentino1/AskDoc"
    run.config = {"trigger_label": "openhands", "branch_prefix": "openhands/issue"}
    run.token_name = "GITHUB_TOKEN"
    run.token = "test-token"
    run.workspace = tmp_path / "workspace"
    run.dispatcher = SimpleNamespace(
        automation_id="automation-id",
        assessment_snapshot=Mock(return_value=("finished", "", ())),
        verify_restricted_launch_support=Mock(),
    )
    run._submit = Mock()
    run._repository_workspace = Mock(
        return_value=(SimpleNamespace(), "/workspace/repo")
    )
    run._cleanup_repository_workspace = Mock()
    issue = {
        "number": 51,
        "title": "Use separate GitHub identities for automation roles",
        "body": "Prevent Developer and Reviewer from sharing write credentials.",
        "html_url": "https://github.com/slcosentino1/AskDoc/issues/51",
        "labels": [{"name": "openhands"}],
    }
    return module, run, issue


def _runtime(assessment):
    class ExecutorReference:
        def __init__(self, kind, reference):
            self.kind = kind
            self.reference = reference

    class CapabilityEnvironment:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    return (
        object(),
        object(),
        object(),
        object(),
        lambda stage: UUID(
            "22222222-2222-4222-8222-222222222222"
            if stage == "assessment"
            else "33333333-3333-4333-8333-333333333333"
        ),
        ExecutorReference,
        CapabilityEnvironment,
    )


def _repository_archive(member_name="askdoc-main/README.md", contents=b"# AskDoc\n"):
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        member = tarfile.TarInfo(member_name)
        member.size = len(contents)
        archive.addfile(member, io.BytesIO(contents))
    return archive_bytes.getvalue()


def test_non_plan_classification_keeps_the_existing_issue_to_pr_route(
    tmp_path, monkeypatch
):
    module, run, issue = _issue_worker(tmp_path, monkeypatch)
    assessment = SimpleNamespace(
        assessment=SimpleNamespace(next_action=SimpleNamespace(value="execute"))
    )
    monkeypatch.setattr(module.agent_conversation, "_kv_request", lambda *_: None)
    run._task_assessment_runtime = lambda *_: _runtime(assessment)
    monkeypatch.setitem(
        sys.modules,
        "task_assessment",
        SimpleNamespace(assess_task=lambda *_: assessment),
    )

    run._route_ready_issue(issue, 10, "main", "base-sha")

    run._submit.assert_called_once_with(
        10, issue, "openhands/issue-51", "main", "base-sha"
    )
    run._repository_workspace.assert_not_called()


def test_issue_number_allowlist_skips_an_issue_before_assessment(
    tmp_path, monkeypatch, capsys
):
    module, run, issue = _issue_worker(tmp_path, monkeypatch)
    run.config["issue_number_allowlist"] = [52]
    run._task_assessment_runtime = Mock(
        side_effect=AssertionError("a non-allowlisted Issue must not launch an Agent")
    )

    run._route_ready_issue(issue, 10, "main", "base-sha")

    run._task_assessment_runtime.assert_not_called()
    run._submit.assert_not_called()
    assert (
        '"disposition": "issue_number_not_allowlisted"'
        in capsys.readouterr().out
    )


def test_planning_only_issue_does_not_start_developer_on_execute(
    tmp_path, monkeypatch, capsys
):
    module, run, issue = _issue_worker(tmp_path, monkeypatch)
    run.config["planning_only_issue_numbers"] = [51]
    assessment = SimpleNamespace(
        assessment=SimpleNamespace(next_action=SimpleNamespace(value="execute"))
    )
    monkeypatch.setattr(module.agent_conversation, "_kv_request", lambda *_: None)
    run._task_assessment_runtime = lambda *_: _runtime(assessment)
    monkeypatch.setitem(
        sys.modules,
        "task_assessment",
        SimpleNamespace(assess_task=lambda *_: assessment),
    )

    run._route_ready_issue(issue, 10, "main", "base-sha")

    run._submit.assert_not_called()
    run._repository_workspace.assert_not_called()
    assert (
        '"disposition": "planning_only_guard_blocked_execute"'
        in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "next_action", ["investigate", "propose", "clarify", "needs_approval"]
)
def test_non_executable_assessments_do_not_start_implementation(
    tmp_path, monkeypatch, capsys, next_action
):
    module, run, issue = _issue_worker(tmp_path, monkeypatch)
    assessment = SimpleNamespace(
        assessment=SimpleNamespace(next_action=SimpleNamespace(value=next_action))
    )
    monkeypatch.setattr(module.agent_conversation, "_kv_request", lambda *_: None)
    run._task_assessment_runtime = lambda *_: _runtime(assessment)
    monkeypatch.setitem(
        sys.modules,
        "task_assessment",
        SimpleNamespace(assess_task=lambda *_: assessment),
    )

    run._route_ready_issue(issue, 10, "main", "base-sha")

    output = capsys.readouterr().out
    run._submit.assert_not_called()
    run._repository_workspace.assert_not_called()
    assert '"disposition": "assessment_deferred"' in output
    assert f'"next_action": "{next_action}"' in output


def test_plan_classification_mounts_read_only_repo_and_publishes_original_issue(
    tmp_path, monkeypatch
):
    module, run, issue = _issue_worker(tmp_path, monkeypatch)
    assessment = SimpleNamespace(
        assessment=SimpleNamespace(next_action=SimpleNamespace(value="plan")),
        rejected_candidates=(),
    )
    writes = []
    monkeypatch.setattr(
        module.agent_conversation,
        "_kv_request",
        lambda key, method, value=None: (
            writes.append((key, method, value)) if method == "PUT" else None
        ),
    )
    run._task_assessment_runtime = lambda *_: _runtime(assessment)

    class CapabilityEnvironment:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class ExecutorReference:
        def __init__(self, kind, reference):
            self.kind = kind
            self.reference = reference

    plan_result = SimpleNamespace(
        plan=object(), assessment=SimpleNamespace(rejected_candidates=())
    )
    calls = []

    def assess_plan(interpreter, request, environment, planner, **kwargs):
        calls.append((interpreter, request, environment, planner, kwargs))
        return plan_result

    fake_platform = SimpleNamespace(
        assess_task=lambda *_: assessment,
        assess_github_issue_and_plan=assess_plan,
        OpenHandsImplementationPlanner=lambda *args, **kwargs: SimpleNamespace(
            args=args, kwargs=kwargs
        ),
        ExecutorReference=ExecutorReference,
        CapabilityEnvironment=CapabilityEnvironment,
    )
    monkeypatch.setitem(sys.modules, "task_assessment", fake_platform)

    run._route_ready_issue(issue, 10, "main", "base-sha")

    assert run._submit.call_count == 0
    run._repository_workspace.assert_called_once_with("base-sha")
    assert calls[0][4]["repository"] == "slcosentino1/AskDoc"
    assert calls[0][4]["github_client"] is run
    assert calls[0][4]["assessment"] is assessment
    assert calls[0][3].kwargs["workspace_path"] == "/workspace/repo"
    assert writes and writes[0][1] == "PUT"
    run._cleanup_repository_workspace.assert_called_once()


def test_planning_cache_skips_reclassification_and_duplicate_issue_comment(
    tmp_path, monkeypatch
):
    module, run, issue = _issue_worker(tmp_path, monkeypatch)
    run._task_assessment_runtime = Mock(side_effect=AssertionError("must not classify"))
    monkeypatch.setattr(
        module.agent_conversation,
        "_kv_request",
        lambda _key, method, _value=None: (
            {"state": "published"} if method == "GET" else None
        ),
    )

    run._route_ready_issue(issue, 10, "main", "base-sha")

    run._task_assessment_runtime.assert_not_called()
    run._submit.assert_not_called()


def test_repository_workspace_downloads_scanned_revision_read_only_and_cleans_up(
    tmp_path, monkeypatch
):
    module, run, _issue = _issue_worker(tmp_path, monkeypatch)
    run.workspace.mkdir()
    requests = []

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return Response(_repository_archive())

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)

    temporary, checkout = module.IssueToPR._repository_workspace(
        run, "scanned-base-sha"
    )
    checkout_path = tmp_path / "workspace" / Path(temporary.name).name / "askdoc-main"

    assert requests[0][0].full_url.endswith("/tarball/scanned-base-sha")
    assert requests[0][0].get_header("Authorization") == "Bearer test-token"
    assert requests[0][1] == 90
    assert (checkout_path / "README.md").read_text() == "# AskDoc\n"
    assert checkout_path.stat().st_mode & 0o777 == 0o555
    assert (checkout_path / "README.md").stat().st_mode & 0o777 == 0o444

    module.IssueToPR._cleanup_repository_workspace(temporary, checkout)

    assert not Path(temporary.name).exists()


def test_repository_workspace_rejects_path_traversal_and_cleans_up(
    tmp_path, monkeypatch
):
    module, run, _issue = _issue_worker(tmp_path, monkeypatch)
    run.workspace.mkdir()
    temporary_roots = []
    create_temporary_directory = module.tempfile.TemporaryDirectory

    def create_tracked_temporary_directory(*args, **kwargs):
        temporary = create_temporary_directory(*args, **kwargs)
        temporary_roots.append(Path(temporary.name))
        return temporary

    monkeypatch.setattr(
        module.tempfile, "TemporaryDirectory", create_tracked_temporary_directory
    )

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    monkeypatch.setattr(
        module.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: Response(
            _repository_archive("askdoc-main/../../outside.txt", b"still contained")
        ),
    )

    with pytest.raises(tarfile.OutsideDestinationError):
        module.IssueToPR._repository_workspace(run, "scanned-base-sha")

    assert len(temporary_roots) == 1
    assert not temporary_roots[0].exists()


def test_repository_workspace_cleans_up_unexpected_archive_layout(
    tmp_path, monkeypatch
):
    module, run, _issue = _issue_worker(tmp_path, monkeypatch)
    run.workspace.mkdir()

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
        for name in ("askdoc-main/README.md", "unexpected-root/README.md"):
            contents = b"archive member"
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))

    monkeypatch.setattr(
        module.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: Response(archive_bytes.getvalue()),
    )

    with pytest.raises(RuntimeError, match="unexpected repository archive"):
        module.IssueToPR._repository_workspace(run, "scanned-base-sha")

    assert list((tmp_path / "workspace").iterdir()) == []


def test_issue_processing_failures_fail_the_poll_after_other_issues_run(
    tmp_path, monkeypatch, capsys
):
    _module, run, issue = _issue_worker(tmp_path, monkeypatch)
    second_issue = {**issue, "number": 52}
    run.config.update({"base_branch": "main"})
    run.gh = Mock(
        side_effect=[
            {"id": 10, "default_branch": "main"},
            {"object": {"sha": "base-sha"}},
        ]
    )
    run.open_issues = Mock(return_value=[issue, second_issue])
    run.gh_pages = Mock(return_value=[])
    run.dependencies_complete = Mock(return_value=True)
    run._route_ready_issue = Mock(
        side_effect=[
            RuntimeError("SDK launch restrictions unavailable: Bearer test-token"),
            None,
        ]
    )

    with pytest.raises(
        RuntimeError, match="#51.*SDK launch restrictions unavailable"
    ) as error:
        run.run()

    assert run._route_ready_issue.call_count == 2
    assert "test-token" not in str(error.value)
    assert "test-token" not in capsys.readouterr().out
