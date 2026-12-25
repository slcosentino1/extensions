"""Production Reviewer restriction, credential and publication tests."""

import json
import sys
from pathlib import Path

import pytest
from github_automation_helpers import worker

ROOT = Path(__file__).resolve().parents[1]


def _artifact(**changes):
    return json.dumps(
        {
            "head_sha": "abc",
            "code_assessment": "clean",
            "merge_readiness": "ready",
            "summary": "No material defects found.",
            "findings": [],
            "evidence": ["changed.py: inspected prepared checkout"],
            **changes,
        }
    )


class _Lease:
    def __init__(self, value=None):
        self.value = value if value is not None else {}

    def save(self, **changes):
        self.value.update(changes)

    def release(self):
        pass


class _Store:
    def __init__(self, lease):
        self.lease = lease

    def claim(self, subject, *, existing_only=False):
        return self.lease


class _Dispatcher:
    _selected_llm_profile_ref = None

    def __init__(self, snapshot=None):
        self.verified = False
        self.starts = []
        self.snapshot = snapshot or ("finished", _artifact())
        self.published = []

    def verify_reviewer_runtime(self):
        self.verified = True

    def start_review_work(self, conversation_id, subject, prompt, **kwargs):
        self.starts.append((conversation_id, subject, prompt, kwargs))
        return str(conversation_id)

    def review_snapshot(self, conversation_id):
        return self.snapshot

    def llm_provenance(self, conversation_id):
        return ("review-profile", "openai/review-model")


def _pr():
    return {
        "number": 3,
        "title": "Harden reviewer",
        "body": "Review this change safely.",
        "state": "open",
        "user": {"login": "human"},
        "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
        "head": {
            "sha": "abc",
            "ref": "feature",
            "repo": {"full_name": "owner/repo"},
        },
    }


def _production_reviewer(tmp_path, monkeypatch, dispatcher=None):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    sys.modules.pop("publication", None)
    lease = _Lease()
    store = _Store(lease)
    monkeypatch.setattr(
        module.agent_conversation, "ReviewCoordination", lambda: store
    )
    dispatcher = dispatcher or _Dispatcher()
    run = object.__new__(module.PullRequestReviewer)
    run.config = {}
    run.repository = "owner/repo"
    run.token = "WRITE_TOKEN"
    run.token_name = "GITHUB_REVIEWER_TOKEN"
    run.github_login = "review-bot"
    run.dispatcher = dispatcher
    reviews = []
    pr = _pr()

    def gh(method, path, body=None):
        if method == "GET":
            return pr
        if method == "POST" and path.endswith("/reviews"):
            reviews.append(body)
            return {"id": len(reviews), "html_url": "https://example/review"}
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    run.gh = gh
    run.gh_pages = lambda path: (
        [
            {
                "filename": "changed.py",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": "+print('review me')",
            }
        ]
        if "/files" in path
        else []
    )
    run._trusted_head = lambda pr: True
    run.check_runs = lambda sha: []
    run.workflow_runs = lambda sha: []
    run.required_check_contexts = lambda number: []
    run.statuses = lambda sha: {}
    run.latest_label_event = lambda number: None
    run._latest_reviewer_request = lambda number: None
    run._finish_completed_review = lambda *args: True
    monkeypatch.setattr(module.workflow, "_latest_trigger_label_event", lambda *a: None)
    prepared = []

    def prepare(pr, work):
        destination = (
            tmp_path / "review-workspaces" / str(work)[:32]
        ).resolve()
        repo = destination / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "changed.py").write_text("print('review me')\n")
        prepared.append(destination)
        return str(destination)

    run.prepare_review_workspace = prepare
    return module, run, dispatcher, reviews, lease, prepared, pr


def test_production_catalog_path_launches_restricted_reviewer_and_worker_publishes(
    tmp_path, monkeypatch
):
    module, run, dispatcher, reviews, lease, prepared, pr = _production_reviewer(
        tmp_path, monkeypatch
    )
    # Even an explicit structured_publication=False config cannot re-enable
    # agent-side publication or unrestricted delivery.
    run.config = {"structured_publication": False}

    started = run._start_review(99, pr, None, "abc", None)
    assert started["disposition"] == "created"
    assert dispatcher.verified is True
    assert prepared and prepared[0].is_dir()
    assert not hasattr(dispatcher, "deliver")

    [call] = dispatcher.starts
    _cid, _subject, prompt, kwargs = call
    assert kwargs["allowed_tool_types"] == [
        "FinishTool",
        "ReadOnlyFileEditorTool",
    ]
    assert kwargs["allowed_skill_names"] == []
    assert kwargs["workspace_path"] == str(prepared[0])
    assert kwargs["conversation_secrets"] == {}
    assert "GITHUB_REVIEWER_TOKEN" not in json.dumps(kwargs)
    assert "GITHUB_REVIEWER_TOKEN" not in prompt
    assert "git init" not in prompt
    assert "git fetch" not in prompt
    assert "gh auth" not in prompt
    assert "GH_TOKEN" not in prompt
    assert "Run focused tests" not in prompt
    assert "POST /repos" not in prompt
    assert "Use `gh`" not in prompt
    assert "Never use the GitHub CLI" in prompt
    assert "read-only file inspection tool" in prompt
    assert "repo/" in prompt
    assert "JSON object" in prompt
    assert "changed.py" in prompt
    assert "code_assessment" in prompt

    published = run.structured_reviews.advance(pr)
    assert published["disposition"] == "published"
    [review] = reviews
    assert review["event"] == "APPROVE"
    assert review["commit_id"] == "abc"
    assert "✅ APPROVED" in review["body"]
    assert review["body"].endswith(
        "LLM profile: `review-profile` · Model: `openai/review-model`"
    )
    assert lease.value["status"] == "published"
    assert lease.value["payload"]["body"] == review["body"]


def test_production_worker_prepares_checkout_under_workspace_base(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    calls = []

    def fake_prepare(token, repo, number, head, *, destination=None):
        calls.append((token, repo, number, head, destination))
        (destination / "repo").mkdir(parents=True)
        return destination

    monkeypatch.setattr(module.workflow, "_prepare_repository", fake_prepare)
    run = object.__new__(module.PullRequestReviewer)
    run.token = "WRITE_TOKEN"
    run.repository = "owner/repo"
    workspace = run.prepare_review_workspace(_pr(), "a" * 64)

    assert workspace == str((tmp_path / "review-workspaces" / ("a" * 32)).resolve())
    [call] = calls
    assert call[:4] == ("WRITE_TOKEN", "owner/repo", 3, "abc")
    assert Path(call[4]).is_relative_to((tmp_path / "review-workspaces").resolve())


def test_invalid_or_error_agent_output_never_approves_and_posts_nothing(
    tmp_path, monkeypatch
):
    _module, run, dispatcher, reviews, lease, _prepared, pr = _production_reviewer(
        tmp_path, monkeypatch, _Dispatcher(snapshot=("finished", "not json"))
    )
    run._start_review(99, pr, None, "abc", None)
    with pytest.raises(ValueError):
        run.structured_reviews.advance(pr)
    assert not reviews
    assert lease.value["status"] == "invalid"

    second = tmp_path / "second"
    second.mkdir()
    _module2, run2, dispatcher2, reviews2, lease2, _prepared2, pr2 = (
        _production_reviewer(
            second,
            monkeypatch,
            _Dispatcher(snapshot=("error", "")),
        )
    )
    run2._start_review(99, pr2, None, "abc", None)
    with pytest.raises(RuntimeError, match="ended in 'error'"):
        run2.structured_reviews.advance(pr2)
    assert not reviews2
    assert lease2.value["status"] == "invalid"


def test_publication_failure_is_not_reported_as_published(tmp_path, monkeypatch):
    _module, run, dispatcher, reviews, lease, _prepared, pr = _production_reviewer(
        tmp_path, monkeypatch
    )
    original = run.gh

    def failing_gh(method, path, body=None):
        if method == "POST" and path.endswith("/reviews"):
            raise RuntimeError("GitHub rejected the review")
        return original(method, path, body)

    run.gh = failing_gh
    run._start_review(99, pr, None, "abc", None)
    with pytest.raises(RuntimeError, match="GitHub rejected"):
        run.structured_reviews.advance(pr)
    assert not reviews
    assert lease.value["status"] == "posting"


def test_standalone_reviewer_uses_registered_tool_name_and_no_plaintext_secrets(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    workflow = module.workflow
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"agent_settings": {"llm": {"model": "test-model"}}}'

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.header_items())
        return Response()

    monkeypatch.setattr(workflow.urllib.request, "urlopen", fake_urlopen)
    assert workflow._fetch_settings("http://agent", "key") == {
        "agent_settings": {"llm": {"model": "test-model"}}
    }
    assert "X-expose-secrets" not in {
        key.lower() for key in captured["headers"]
    }

    agent = workflow._get_agent_dict("http://agent", "key")
    assert agent["tools"] == [{"name": "read_only_file_editor"}]

    requests = []

    def request(url, key, method, path, payload=None):
        requests.append((method, path, payload))
        if method == "GET" and path == "/openapi.json":
            return {
                "components": {
                    "schemas": {
                        "AgentLaunchAdditions": {
                            "properties": {
                                "allowed_tool_types": {"type": "array"},
                                "allowed_skill_names": {"type": "array"},
                            }
                        }
                    }
                }
            }
        if method == "GET" and path == "/api/tools/":
            return ["read_only_file_editor"]
        assert (method, path) == ("POST", "/api/conversations")
        return {"id": "conversation"}

    monkeypatch.setattr(workflow, "_oh_request", request)
    monkeypatch.setattr(workflow, "_fetch_settings", lambda *_: {
        "agent_settings": {"llm": {"model": "test-model"}}
    })
    workflow.create_conversation(
        "http://agent",
        "key",
        "review",
        tmp_path,
        github_token_secret="GITHUB_REVIEWER_TOKEN",
    )
    post = [payload for method, path, payload in requests if method == "POST"][0]
    assert "secrets" not in post
    assert post["agent"]["tools"] == [{"name": "read_only_file_editor"}]
    assert post["agent_launch_additions"] == {
        "allowed_tool_types": ["FinishTool", "ReadOnlyFileEditorTool"],
        "allowed_skill_names": [],
    }


def test_standalone_launch_contract_rejects_runtime_without_readonly_tool(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    workflow = module.workflow

    def request(url, key, method, path, payload=None):
        if path == "/openapi.json":
            return {
                "components": {
                    "schemas": {
                        "AgentLaunchAdditions": {
                            "properties": {
                                "allowed_tool_types": {"type": "array"},
                                "allowed_skill_names": {"type": "array"},
                            }
                        }
                    }
                }
            }
        if path == "/api/tools/":
            return []
        raise AssertionError(path)

    monkeypatch.setattr(workflow, "_oh_request", request)
    with pytest.raises(RuntimeError, match="read_only_file_editor"):
        workflow._verify_reviewer_launch_contract("http://agent", "key")




def test_standalone_reviewer_prefers_server_resolved_profile_credentials(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    workflow = module.workflow
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    payloads = []

    def request(url, key, method, path, payload=None):
        if method == "GET" and path == "/openapi.json":
            return {
                "components": {
                    "schemas": {
                        "AgentLaunchAdditions": {
                            "properties": {
                                "allowed_tool_types": {"type": "array"},
                                "allowed_skill_names": {"type": "array"},
                            }
                        }
                    }
                }
            }
        if method == "GET" and path == "/api/tools/":
            return ["read_only_file_editor"]
        assert (method, path) == ("POST", "/api/conversations")
        payloads.append(payload)
        return {"id": "conversation"}

    monkeypatch.setattr(workflow, "_oh_request", request)
    monkeypatch.setattr(
        workflow,
        "_get_agent_dict",
        lambda *_: pytest.fail("profile launch must not fetch client-side settings"),
    )
    workflow.create_conversation("http://agent", "key", "review", tmp_path)
    [payload] = payloads
    assert payload["agent_profile_id"] == "11111111-1111-4111-8111-111111111111"
    assert "agent" not in payload
    assert "secrets" not in payload


def test_bundle_version_is_bumped_and_release_dependency_is_documented():
    sdk_hash = "ece6295eb7299d1552b09f893fbe6ba526a74fc708882d4270c6b490370d362f"
    tools_hash = "8332d0ee18b17da8269cba42b964c1b662c5b810dd0f03192919f4067422e3cf"
    manifest = json.loads(
        (ROOT / "automations/catalog/github-pr-reviewer/manifest.json").read_text()
    )
    assert manifest["version"] == manifest["setup"]["bundle"]["version"]
    assert manifest["version"] != "1.13.4"
    assert "restricted" in manifest["description"].lower()
    assert "read-only" in manifest["exampleImplementation"].lower()
    readme = (ROOT / "skills/github-pr-reviewer/README.md").read_text()
    assert "1.69.4" in readme
    assert "not yet released" not in readme
    assert sdk_hash in readme and tools_hash in readme

    issue_manifest = json.loads(
        (ROOT / "automations/catalog/github-issue-to-pr/manifest.json").read_text()
    )
    assert issue_manifest["version"] == issue_manifest["setup"]["bundle"]["version"]

    for path in (
        "pyproject.toml",
        "skills/github/scripts/automation-runtime/pyproject.toml",
        "skills/github/scripts/automation-runtime/requirements.txt",
        "skills/github/scripts/automation-runtime/uv.lock",
    ):
        text = (ROOT / path).read_text()
        assert "releases/download/v1.69.4" in text
        assert "1.69.4" in text
        assert sdk_hash in text
        assert tools_hash in text
        assert "v1.69.0" not in text
        assert "v1.69.1" not in text

    downloader = (
        ROOT / "skills/github/scripts/automation-runtime/download_private_sdk_wheels.py"
    ).read_text()
    assert 'VERSION = "1.69.4"' in downloader
    assert "openhands_sdk-1.69.4-py3-none-any.whl" in downloader
    assert "openhands_tools-1.69.4-py3-none-any.whl" in downloader
    assert sdk_hash in downloader and tools_hash in downloader
    assert "1.69.1" not in downloader
