"""Exercise the shared Reviewer allow-list through the shipped bundle."""

import copy
import json
import sys
from unittest.mock import Mock

import pytest
from github_automation_helpers import worker


def _entry(identity, repository, label, tone="concise", enabled=True):
    return {
        "id": identity,
        "repository": repository,
        "enabled": enabled,
        "labels": {"issue": "implement", "pull_request": label},
        "reviewer_login": "review-bot",
        "secret_refs": {
            "developer": "GITHUB_DEVELOPER_TOKEN",
            "reviewer": "GITHUB_REVIEWER_TOKEN",
        },
        "review": {"review_tone": tone, "maintainers": "alice,bob"},
    }


def _registry():
    return {
        "repositories": [
            _entry("first", "owner/first", "first-review"),
            _entry("second", "owner/second", "second-review", "friendly"),
            _entry("disabled", "owner/disabled", "disabled-review", enabled=False),
        ],
    }


def _setup(tmp_path, monkeypatch, config):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    (tmp_path / "config.json").write_text(json.dumps(config))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "test-token")
    monkeypatch.delenv("AUTOMATION_EVENT_PAYLOAD", raising=False)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    # These tests exercise legacy delivery helpers directly; production always
    # uses the restricted worker-published path.
    monkeypatch.setattr(
        module.PullRequestReviewer,
        "structured_reviews",
        property(lambda self: None),
    )
    return module


def test_one_scan_applies_each_policy_and_skips_disabled_repositories(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    observed = []
    monkeypatch.setattr(
        module.PullRequestReviewer, "run",
        lambda run: observed.append((run.repository, run.config, run.token_name)),
    )

    module.run_scan(Mock())

    assert [name for name, _, _ in observed] == ["owner/first", "owner/second"]
    assert [config["trigger_label"] for _, config, _ in observed] == ["first-review", "second-review"]
    assert [config["review_tone"] for _, config, _ in observed] == ["concise", "friendly"]
    assert all(config["maintainers"] == "alice,bob" for _, config, _ in observed)
    assert all(config["require_explicit_github_token"] for _, config, _ in observed)
    assert all(token == "GITHUB_REVIEWER_TOKEN" for _, _, token in observed)


@pytest.mark.parametrize("change", [
    lambda entries: entries.append(copy.deepcopy(entries[0])),
    lambda entries: entries[1].update(repository="OWNER/FIRST"),
    lambda entries: entries[1].update(repository="outside scope/repo"),
    lambda entries: entries[1].update(enabled="false"),
    lambda entries: entries[1].update(labels={}),
    lambda entries: entries[1].update(reviewer_login={}),
    lambda entries: entries[1].update(review={"max_new_per_run": 100}),
    lambda entries: entries[1].update(review={"review_tone": "invalid"}),
    lambda entries: entries[1].update(secret_refs={"reviewer": "OTHER_TOKEN"}),
])
def test_invalid_registry_fails_before_any_repository_runs(tmp_path, monkeypatch, change):
    config = _registry()
    change(config["repositories"])
    module = _setup(tmp_path, monkeypatch, config)
    run = Mock()
    monkeypatch.setattr(module.PullRequestReviewer, "run", run)

    with pytest.raises(RuntimeError):
        module.run_scan(Mock())

    run.assert_not_called()


def test_legacy_repository_list_remains_supported(tmp_path, monkeypatch):
    config = {"repos": ["owner/first", "owner/second"], "trigger_label": "legacy"}
    module = _setup(tmp_path, monkeypatch, config)
    observed = []
    monkeypatch.setattr(module.PullRequestReviewer, "run", lambda run: observed.append(run.config["trigger_label"]))
    module.run_scan(Mock())
    assert observed == ["legacy", "legacy"]


def test_all_disabled_registry_starts_no_worker(tmp_path, monkeypatch):
    config = _registry()
    for entry in config["repositories"]:
        entry["enabled"] = False
    module = _setup(tmp_path, monkeypatch, config)
    run = Mock()
    monkeypatch.setattr(module.PullRequestReviewer, "run", run)
    module.run_scan(Mock())
    run.assert_not_called()


@pytest.mark.parametrize("source", [None, "owner/first", {}, {"full_name": 123}, {"full_name": "unknown/repo"}])
def test_foreign_or_malformed_event_makes_no_github_calls(tmp_path, monkeypatch, source):
    module = _setup(tmp_path, monkeypatch, _registry())
    payload = {"repository": source, "action": "review_requested", "pull_request": {"number": 7}}
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"event": {"payload": payload}}))
    gh = Mock(side_effect=AssertionError("Foreign event reached GitHub"))
    monkeypatch.setattr(module.PullRequestReviewer, "gh", gh)
    module.run_scan(Mock())
    gh.assert_not_called()


def test_forged_pr_base_in_matching_event_is_ignored(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    payload = {
        "repository": {"full_name": "owner/first"},
        "action": "review_requested",
        "requested_reviewer": {"login": "review-bot"},
        "pull_request": {"number": 7, "base": {"repo": {"full_name": "unknown/repo"}}},
    }
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"event": {"payload": payload}}))
    gh = Mock(side_effect=AssertionError("Foreign PR reached GitHub"))
    monkeypatch.setattr(module.PullRequestReviewer, "gh", gh)
    module.run_scan(Mock())
    gh.assert_not_called()


def test_malformed_event_never_falls_back_to_a_scheduled_scan(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"event": {"payload": []}}))
    gh = Mock()
    monkeypatch.setattr(module.PullRequestReviewer, "gh", gh)
    with pytest.raises(RuntimeError, match="payload must be an object"):
        module.run_scan(Mock())
    gh.assert_not_called()


def test_direct_github_event_payload_is_supported(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    payload = {
        "repository": {"full_name": "owner/first"},
        "action": "review_requested",
        "requested_reviewer": {"login": "review-bot"},
        "pull_request": {"number": 7},
    }
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"event": payload}))

    assert module.PullRequestReviewer._event_payload() == payload


def test_normalized_label_event_uses_pull_request_labels_when_event_label_is_missing(
    tmp_path, monkeypatch
):
    module = _setup(tmp_path, monkeypatch, _registry())
    run = object.__new__(module.PullRequestReviewer)
    run.repository = "owner/first"
    run.config = {
        "trigger_label": "first-review",
        "review_only_labeled_prs": True,
    }
    payload = {
        "action": "labeled",
        "repository": {"full_name": "owner/first"},
        "pull_request": {
            "number": 7,
            "labels": [{"name": "ordinary"}, {"name": "first-review"}],
        },
    }

    assert run._event_candidate(payload) == payload["pull_request"]


@pytest.mark.parametrize(
    "action,label",
    [("unlabeled", "first-review"), ("labeled", "another-review")],
)
def test_label_only_event_rejects_other_actions_and_labels(
    tmp_path, monkeypatch, action, label
):
    module = _setup(tmp_path, monkeypatch, _registry())
    run = object.__new__(module.PullRequestReviewer)
    run.repository = "owner/first"
    run.config = {
        "trigger_label": "first-review",
        "review_only_labeled_prs": True,
    }
    payload = {
        "action": action,
        "label": {"name": label},
        "repository": {"full_name": "owner/first"},
        "pull_request": {"number": 7, "labels": [{"name": label}]},
    }

    assert run._event_candidate(payload) is None


def test_label_only_scheduled_selector_excludes_unlabeled_prs(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    run = object.__new__(module.PullRequestReviewer)
    run.config = {"review_only_labeled_prs": True}
    prs = [
        {"number": 1, "labels": [{"name": "first-review"}]},
        {"number": 2, "labels": [{"name": "unrelated"}]},
        {"number": 3, "labels": []},
    ]

    assert run._label_candidates(prs, "first-review") == [prs[0]]


@pytest.mark.parametrize("setting", ["review_only_labeled_prs", "bypass_check_gate"])
def test_reviewer_policy_flags_must_be_booleans(tmp_path, monkeypatch, setting):
    module = _setup(tmp_path, monkeypatch, _registry())
    config = _registry()
    config[setting] = "true"

    with pytest.raises(ValueError, match=f"{setting} must be a boolean"):
        module.PullRequestReviewer.repository_configurations(config)


def test_automation_event_metadata_without_webhook_body_is_scheduled_run(
    tmp_path, monkeypatch
):
    module = _setup(tmp_path, monkeypatch, _registry())
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        json.dumps({"automation_id": "id", "event": {"trigger": "schedule"}}),
    )

    assert module.PullRequestReviewer._event_payload() is None


def test_null_event_in_scheduled_envelope_remains_supported(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "id", "event": None}))
    assert module.PullRequestReviewer._event_payload() is None


def test_credential_login_mismatch_stops_before_scanning_prs(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    monkeypatch.setattr(module.PullRequestReviewer, "api", lambda *args: {"login": "other-bot"})
    gh = Mock()
    monkeypatch.setattr(module.PullRequestReviewer, "gh", gh)
    with pytest.raises(RuntimeError, match="reviewer_login"):
        module.run_scan(Mock())
    gh.assert_not_called()


def test_each_label_selects_its_own_event_and_review_prompt(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    events = [
        {"event": "labeled", "id": 10, "created_at": "earlier", "label": {"name": "first-review"}},
        {"event": "labeled", "id": 20, "created_at": "later", "label": {"name": "second-review"}},
    ]
    monkeypatch.setattr(module.workflow, "_get_issue_events", lambda *args: events)
    monkeypatch.setattr(module.PullRequestReviewer, "_trusted_head", lambda *args: True)
    prompts = []
    for repository, overrides in module.PullRequestReviewer.repository_configurations(_registry()):
        run = module.PullRequestReviewer(repository=repository, config_overrides=overrides, github_token_secret="GITHUB_REVIEWER_TOKEN")
        event = run.latest_label_event(7)
        pr = {"number": 7, "head": {"sha": "same-head"}, "base": {"ref": "main"}}
        prompts.append((event["id"], run._prompt(pr, event, run.config["trigger_label"])))
    assert [event for event, _ in prompts] == [10, 20]
    assert "latest `first-review` labeled event 10" in prompts[0][1]
    assert "brief, high-signal" in prompts[0][1]
    assert "latest `second-review` labeled event 20" in prompts[1][1]
    assert "constructive, encouraging" in prompts[1][1]


def test_same_numbered_prs_keep_scan_and_delivery_state_separate(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    stored = {}
    monkeypatch.setattr(module.workflow, "_kv_available", lambda: True)
    monkeypatch.setattr(module.workflow, "_kv_get", lambda key: stored.get(key))
    monkeypatch.setattr(module.workflow, "_kv_set", lambda key, value: stored.update({key: value}))
    first = module.ScanCursor("owner/first", "test-token")
    second = module.ScanCursor("owner/second", "test-token")
    first.advance(5)
    assert second.position(10) == 0
    second.advance(2)
    assert first.position(10) == 5

    dispatcher = Mock()
    dispatcher.deliver.return_value = {"disposition": "created", "conversation_id": "id"}
    for repository_id, (repository, overrides) in enumerate(module.PullRequestReviewer.repository_configurations(_registry()), 1):
        run = module.PullRequestReviewer(repository=repository, config_overrides=overrides, github_token_secret="GITHUB_REVIEWER_TOKEN", dispatcher=dispatcher)
        run._start_review(repository_id, {"number": 7}, {"id": 10}, "same-head", run.config["trigger_label"])
    assert [call.kwargs["subject"] for call in dispatcher.deliver.call_args_list] == ["1:pr:7", "2:pr:7"]


def test_shared_scan_dispatches_same_numbered_prs_with_their_own_policy(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    entries = _registry()["repositories"][:2]
    prs = {
        entry["repository"]: {
            "number": 7, "draft": True,
            "head": {"sha": "same-head"},
            "base": {"repo": {"full_name": entry["repository"]}},
            "labels": [{"name": entry["labels"]["pull_request"]}],
        }
        for entry in entries
    }
    events = {
        entry["repository"]: [{
            "id": index, "event": "labeled", "created_at": "now",
            "label": {"name": entry["labels"]["pull_request"]},
        }]
        for index, entry in enumerate(entries, 1)
    }

    def gh(run, method, path, body=None):
        assert method == "GET"
        return {"id": list(prs).index(run.repository) + 1} if path == "" else prs[run.repository]

    def pages(run, path):
        return [prs[run.repository]] if path.startswith("/pulls?") else []

    reviewer = module.PullRequestReviewer
    monkeypatch.setattr(reviewer, "gh", gh)
    monkeypatch.setattr(reviewer, "gh_pages", pages)
    monkeypatch.setattr(reviewer, "api", lambda *args: {"login": "review-bot"})
    monkeypatch.setattr(reviewer, "_trusted_head", lambda *args: True)
    for method in ("check_runs", "workflow_runs", "required_check_contexts"):
        monkeypatch.setattr(reviewer, method, lambda *args: [])
    monkeypatch.setattr(reviewer, "statuses", lambda *args: {})
    monkeypatch.setattr(module.workflow, "_get_issue_events", lambda token, repo, number: events[repo])
    dispatcher = Mock()
    dispatcher.deliver.return_value = {"disposition": "created", "conversation_id": "id"}

    module.run_scan(dispatcher)

    deliveries = [call.kwargs for call in dispatcher.deliver.call_args_list]
    assert [delivery["subject"] for delivery in deliveries] == ["1:pr:7", "2:pr:7"]
    assert [delivery["delivery"] for delivery in deliveries] == ["1:same-head", "2:same-head"]
    first_prompt = deliveries[0]["prompt"]("first-conversation")
    second_prompt = deliveries[1]["prompt"]("second-conversation")
    assert "first-review" in first_prompt and "brief, high-signal" in first_prompt
    assert "second-review" in second_prompt and "constructive, encouraging" in second_prompt


def test_registry_cannot_fall_back_to_a_connected_account(tmp_path, monkeypatch):
    module = _setup(tmp_path, monkeypatch, _registry())
    client = sys.modules["github_client"]
    monkeypatch.setattr(client, "is_cloud_run", lambda: True)
    monkeypatch.setattr(client, "_load_secret", Mock(side_effect=ValueError("missing Reviewer token")))
    fallback = Mock(side_effect=AssertionError("Connected account must not be used"))
    monkeypatch.setattr(client, "_load_cloud_secret", fallback)
    with pytest.raises(RuntimeError, match="missing Reviewer token"):
        module.run_scan(Mock())
    fallback.assert_not_called()
