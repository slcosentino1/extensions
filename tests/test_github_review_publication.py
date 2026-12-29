"""Real publisher/lease paths; only external KV, GitHub and SDK are simulated."""

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/github-pr-reviewer/scripts"))
from agent_conversation import ReviewCoordination
import main as reviewer_workflow

SPEC = importlib.util.spec_from_file_location("review_publication", ROOT / "skills/github-pr-reviewer/scripts/publication.py")
publication = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publication)


def artifact(**changes):
    return json.dumps({"head_sha": "abc", "code_assessment": "clean", "merge_readiness": "ready",
                       "summary": "No material defects found.", "findings": [], "evidence": ["pytest: 10 passed"], **changes})


@pytest.mark.parametrize("assessment,ready,findings,event,footer", [
    ("clean", "ready", [], "APPROVE", "✅ APPROVED"),
    ("clean", "blocked", [], "COMMENT", "⏸ INCONCLUSIVE"),
    ("material_findings", "blocked", ["file.py:2 crashes"], "COMMENT", "🔄 CHANGES REQUESTED"),
    ("inconclusive", "unknown", [], "COMMENT", "⏸ INCONCLUSIVE"),
])
def test_derived_outcome(assessment, ready, findings, event, footer):
    payload = publication.review_payload(artifact(code_assessment=assessment, merge_readiness=ready, findings=findings), "abc", "marker")
    assert payload["event"] == event
    assert payload["body"].endswith(footer)


@pytest.mark.parametrize("changes", [
    {"findings": ["bug"]}, {"code_assessment": "material_findings"},
    {"code_assessment": "inconclusive"}, {"evidence": []}, {"head_sha": "stale"},
    {"event": "APPROVE"}, {"summary": "✅ APPROVED"}, {"findings": "not a list"},
])
def test_reject_contradictions(changes):
    with pytest.raises(ValueError):
        publication.review_payload(artifact(**changes), "abc", "marker")


def test_clean_structured_review_always_requests_formal_approval():
    payload = publication.review_payload(artifact(), "abc", "marker")
    assert payload["event"] == "APPROVE"


def _kv_token(automation_id):
    import base64

    payload = base64.urlsafe_b64encode(
        json.dumps({"automation_id": automation_id}).encode()
    ).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{payload}.signature"


TEST_AUTOMATION_ID = "11111111-1111-4111-8111-111111111111"
TEST_KV_TOKEN = _kv_token(TEST_AUTOMATION_ID)


@pytest.fixture
def kv(monkeypatch):
    # HTTP boundary implements the documented namespace-global CAS contract.
    state, lock = {"version": 0, "values": {}}, threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_request(self):
            from urllib.parse import parse_qs, urlsplit
            query = parse_qs(urlsplit(self.path).query)
            key = urlsplit(self.path).path.rsplit("/", 1)[-1]
            assert query["automation_id"] == ["11111111-1111-4111-8111-111111111111"]
            assert self.headers["Authorization"] == f"Bearer {TEST_KV_TOKEN}"
            with lock:
                value = state["values"].get(key)
                code = 200
                if self.command == "PUT":
                    incoming = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if ("nx" in query and value is not None) or ("if_version" in query and int(query["if_version"][0]) != state["version"]):
                        code = 409
                    else:
                        state["values"][key] = value = incoming
                        state["version"] += 1
                elif value is None:
                    code = 404
                body = json.dumps({"value": value, "version": state["version"]}).encode()
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)

        do_GET = do_PUT = handle_request

    class Server(ThreadingHTTPServer):
        # Eight claimants connect together; the default backlog is only five.
        request_queue_size = 16

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("AUTOMATION_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", TEST_KV_TOKEN)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        json.dumps({"automation_id": "11111111-1111-4111-8111-111111111111"}),
    )
    monkeypatch.delenv("REVIEW_COORDINATION_API_KEY", raising=False)
    monkeypatch.delenv("REVIEW_COORDINATION_AUTOMATION_ID", raising=False)
    yield state
    server.shutdown()
    thread.join()
    server.server_close()


def test_review_coordination_uses_existing_automation_identity_without_extra_secrets(
    monkeypatch,
):
    import io
    from urllib.error import HTTPError

    monkeypatch.setenv("AUTOMATION_API_URL", "https://automation.example")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", TEST_KV_TOKEN)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        json.dumps({"automation_id": TEST_AUTOMATION_ID}),
    )
    monkeypatch.delenv("REVIEW_COORDINATION_API_KEY", raising=False)
    monkeypatch.delenv("REVIEW_COORDINATION_AUTOMATION_ID", raising=False)
    requests = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout):
        requests.append(request)
        return Response()

    monkeypatch.setattr("agent_conversation.urlopen", fake_urlopen)
    store = ReviewCoordination()
    assert store.request("review-state") is not None
    [request] = requests
    assert f"automation_id={TEST_AUTOMATION_ID}" in request.full_url
    assert request.get_header("Authorization") == f"Bearer {TEST_KV_TOKEN}"


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"AUTOMATION_EVENT_PAYLOAD": None}, "event payload"),
        (
            {"AUTOMATION_EVENT_PAYLOAD": json.dumps({"automation_id": "not-a-uuid"})},
            "valid Automation ID",
        ),
        ({"AUTOMATION_KV_TOKEN": None, "AUTOMATION_CALLBACK_API_KEY": None, "OPENHANDS_API_KEY": None}, "credential"),
        (
            {"AUTOMATION_KV_TOKEN": "not-a-jwt"},
            "not a valid Automation KV token",
        ),
        (
            {
                "AUTOMATION_KV_TOKEN": _kv_token(
                    "22222222-2222-4222-8222-222222222222"
                )
            },
            "does not match the running Automation identity",
        ),
        ({"AUTOMATION_API_URL": None}, "AUTOMATION_API_URL"),
    ],
)
def test_review_coordination_rejects_missing_or_invalid_configuration(
    monkeypatch, updates, message
):
    monkeypatch.setenv("AUTOMATION_API_URL", "https://automation.example")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", TEST_KV_TOKEN)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        json.dumps({"automation_id": TEST_AUTOMATION_ID}),
    )
    for name, value in updates.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=message):
        ReviewCoordination()


def test_review_coordination_is_isolated_between_automation_instances(monkeypatch):
    monkeypatch.setenv("AUTOMATION_API_URL", "https://automation.example")
    urls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout):
        urls.append(request.full_url)
        return Response()

    monkeypatch.setattr("agent_conversation.urlopen", fake_urlopen)
    first_id = "11111111-1111-4111-8111-111111111111"
    second_id = "22222222-2222-4222-8222-222222222222"
    for automation_id in (first_id, second_id):
        monkeypatch.setenv("AUTOMATION_KV_TOKEN", _kv_token(automation_id))
        monkeypatch.setenv(
            "AUTOMATION_EVENT_PAYLOAD",
            json.dumps({"automation_id": automation_id}),
        )
        ReviewCoordination().request("review-work-shared-key")
    assert f"automation_id={first_id}" in urls[0]
    assert f"automation_id={second_id}" in urls[1]
    assert first_id not in urls[1] and second_id not in urls[0]


def test_atomic_claim_and_fencing(kv):
    store = ReviewCoordination()
    barrier = threading.Barrier(8)
    leases = []
    def claim():
        barrier.wait()
        leases.append(store.claim("common-subject"))
    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(leases) == len(threads)
    winners = [lease for lease in leases if lease]
    assert len(winners) == 1
    old = winners[0]
    old.release()
    new = store.claim("common-subject")
    with pytest.raises(RuntimeError, match="lease lost"):
        old.save(status="posting")
    new.release()


@pytest.fixture
def runner(kv):
    assert callable(reviewer_workflow._with_llm_provenance)
    pr = {"number": 3, "head": {"sha": "abc"}, "user": {"login": "human"}, "state": "open"}
    reviews, starts = [], []
    run = SimpleNamespace(repository="Owner/Repo", github_login="bot", token_name="WRITE_TOKEN",
                          config={})
    run.prepare_review_workspace = lambda pr, work: "repo"
    run.dispatcher = SimpleNamespace(start_review_work=lambda *args, **kwargs: starts.append((args, kwargs)), review_snapshot=lambda cid: ("finished", artifact()),
                                     llm_provenance=lambda cid: None,
                                     verify_reviewer_runtime=lambda: None)
    def gh(method, path, body=None):
        if method == "GET":
            return pr
        review = {**body, "id": len(reviews) + 1, "state": "APPROVED" if body["event"] == "APPROVE" else "COMMENTED", "user": {"login": "bot"}}
        reviews.append(review)
        return review
    run.latest_label_event = lambda number: {"id": 1}
    run._trusted_head = lambda pr: True
    run.checkout_dir = "repo"
    run._finish_completed_review = lambda *args: True
    run.gh = gh
    run.gh_pages = lambda path: reviews
    return run, pr, reviews, starts


def test_async_publish_and_stop(runner):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    assert publisher.advance(pr, start=True)["disposition"] == "created"
    assert not reviews
    assert publisher.advance(pr)["disposition"] == "published"
    for _ in range(3):
        assert publisher.advance(pr, start=True)["disposition"] == "deduplicated"
    assert len(reviews) == len(starts) == 1
    import re as _re
    markers = _re.findall(r"<!-- openhands-review-run: ([0-9a-f-]{36}) -->", reviews[0]["body"])
    assert markers == [starts[0][0][0]]
    assert "openhands-review-work" not in reviews[0]["body"]


def test_structured_review_persists_and_rejects_changed_initial_llm(monkeypatch):
    starts = []

    class Lease:
        value = {}

        def save(self, **changes):
            self.value.update(changes)

        def release(self):
            pass

    lease = Lease()

    class Store:
        def claim(self, subject, *, existing_only=False):
            return lease

    monkeypatch.setattr(publication, "ReviewCoordination", Store)
    run = SimpleNamespace(
        repository="Owner/Repo",
        github_login="bot",
        token_name="WRITE_TOKEN",
        checkout_dir="repo",
        config={},
        prepare_review_workspace=lambda pr, work: "repo",
        dispatcher=SimpleNamespace(
            _selected_llm_profile_ref="fast",
            start_review_work=lambda *args, **kwargs: starts.append((args, kwargs)),
            verify_reviewer_runtime=lambda: None,
        ),
    )
    run._trusted_head = lambda pr: True
    pr = {"number": 3, "head": {"sha": "abc"}, "user": {"login": "human"}}

    publisher = publication.StructuredReviews(run)
    assert publisher.advance(pr, start=True)["disposition"] == "created"
    assert starts[0][1]["selected_llm_profile_ref"] == "fast"
    assert starts[0][1]["allowed_tool_types"] == [
        "FinishTool",
        "ReadOnlyFileEditorTool",
    ]
    assert starts[0][1]["allowed_skill_names"] == []
    assert starts[0][1]["conversation_secrets"] == {}

    run.dispatcher._selected_llm_profile_ref = "smart"
    with pytest.raises(RuntimeError, match="differs from the active structured review"):
        publisher.advance(pr)


def test_structured_prompt_uses_repository_review_tone(runner):
    run, pr, _, _ = runner
    run.config["review_tone"] = "friendly"
    assert "constructive, encouraging" in publication.structured_prompt(run, pr, "initial")


@pytest.mark.parametrize("failure", ["missing", "error"])
def test_unavailable_metadata_cannot_persist_agent_written_attribution(runner, kv, failure):
    run, pr, reviews, starts = runner
    run.dispatcher.review_snapshot = lambda cid: (
        "finished",
        artifact(summary="No material defects.\n\nLLM profile: `invented` · Model: `invented`"),
    )
    if failure == "error":
        def unavailable(cid):
            raise RuntimeError("metadata API unavailable")
        run.dispatcher.llm_provenance = unavailable
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)

    assert publisher.advance(pr)["disposition"] == "published"

    [review] = reviews
    assert "LLM profile:" not in review["body"]
    assert review["body"].endswith("✅ APPROVED")
    [record] = kv["values"].values()
    assert record["payload"]["body"] == review["body"]


def test_uncertain_post_reconciles_without_retry(runner, kv):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)
    original = run.gh
    def uncertain(method, path, body=None):
        result = original(method, path, body)
        if method == "POST":
            raise TimeoutError("response lost")
        return result
    run.gh = uncertain
    with pytest.raises(TimeoutError):
        publisher.advance(pr)
    run.gh_pages = lambda path: []
    assert publisher.advance(pr)["disposition"] == "in_progress"
    assert len(reviews) == 1
    run.gh_pages = lambda path: reviews
    assert publisher.advance(pr)["disposition"] == "deduplicated"
    assert next(iter(kv["values"].values()))["receipt"]["id"] == 1
    assert len(reviews) == 1


def test_stale_head_and_invalid_artifact_never_post(runner):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)
    pr["head"]["sha"] = "new"
    publisher.advance(pr)
    assert not reviews
    publisher.advance(pr, start=True)
    with pytest.raises(ValueError, match="head"):
        publisher.advance(pr)
    assert not reviews


def test_active_work_blocks_new_generation(runner):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)
    run.dispatcher.review_snapshot = lambda cid: ("running", "")
    assert publisher.advance(pr, "request:2", start=True)["disposition"] == "in_progress"
    assert len(starts) == 1


def test_generation_replay_does_not_republish(runner):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    for generation in ("request:1", "request:2"):
        publisher.advance(pr, generation, start=True)
        publisher.advance(pr)
    assert publisher.advance(pr, "request:1", start=True)["disposition"] == "deduplicated"
    assert len(reviews) == len(starts) == 2


def test_untracked_scan_does_not_create_state(runner, kv):
    run, pr, _, _ = runner
    publication.StructuredReviews(run).advance(pr)
    assert not kv["values"]


def test_self_authored_pr_is_rejected_before_starting_or_publication(runner, kv):
    run, pr, reviews, starts = runner
    pr["user"]["login"] = run.github_login
    publisher = publication.StructuredReviews(run)

    with pytest.raises(ValueError, match="different GitHub user"):
        publisher.advance(pr, start=True)

    assert not starts
    assert not reviews
    assert not kv["values"]


@pytest.mark.parametrize("event", [None, {"repository": {"full_name": "elsewhere/repo"}}])
def test_worker_reconciles_only_for_a_matching_event_or_scheduled_scan(runner, tmp_path, monkeypatch, event):
    from github_automation_helpers import worker

    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    actual = object.__new__(module.PullRequestReviewer)
    actual.config = {}
    actual.repository = run.repository
    actual.github_login = run.github_login
    actual.structured_reviews = publisher
    actual.gh = lambda method, path: {"id": 1}
    actual.gh_pages = lambda path: [pr] if path == "/pulls?state=open" else []
    actual._event_payload = lambda: event
    actual.run()
    assert len(reviews) == (1 if event is None else 0)


def test_same_pr_head_in_two_automation_instances_have_distinct_identity(runner):
    import copy

    run, pr, _reviews, _starts = runner

    class Store:
        def __init__(self, automation_id):
            self.automation_id = automation_id
            self.subjects = []

        def claim(self, subject, *, existing_only=False):
            self.subjects.append(subject)

            class Lease:
                value = {}

                def save(self, **changes):
                    self.value.update(changes)

                def release(self):
                    pass

            return Lease()

    first_store = Store("11111111-1111-4111-8111-111111111111")
    second_store = Store("22222222-2222-4222-8222-222222222222")
    publisher = publication.StructuredReviews(run)
    publisher.store = first_store
    first = publisher.advance(pr, start=True)
    publisher.store = second_store
    second = publisher.advance(pr, start=True)
    assert first_store.subjects[0] != second_store.subjects[0]
    assert first["conversation_id"] != second["conversation_id"]


def test_same_pr_and_head_in_two_repositories_publish_independently(runner, kv):
    import copy

    run, pr, reviews, starts = runner
    first = publication.StructuredReviews(run)
    other = copy.copy(run)
    other.repository = "Owner/Another"
    second = publication.StructuredReviews(other)
    assert first.advance(pr, start=True)["disposition"] == "created"
    assert second.advance(pr, start=True)["disposition"] == "created"
    assert starts[0][0] != starts[1][0]
    assert first.advance(pr)["disposition"] == "published"
    assert second.advance(pr)["disposition"] == "published"
    for _ in range(2):
        assert first.advance(pr, start=True)["disposition"] == "deduplicated"
        assert second.advance(pr, start=True)["disposition"] == "deduplicated"
    assert len(reviews) == len(starts) == 2
    markers = [
        review["body"].split("<!-- openhands-review-run: ")[1].split(" -->")[0]
        for review in reviews
    ]
    assert markers == [starts[0][0][0], starts[1][0][0]]
    assert all(
        review["body"].count("<!-- openhands-review-run: ") == 1
        and "<!-- openhands-review-work:" not in review["body"]
        for review in reviews
    )


def test_final_response_transport(monkeypatch):
    from agent_conversation import AgentConversationDispatcher
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(self.path)
            body = {"response": artifact()} if self.path.endswith("/agent_final_response") else {"execution_status": "finished"}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        dispatcher = object.__new__(AgentConversationDispatcher)
        dispatcher._cloud = None
        dispatcher.agent_url = f"http://127.0.0.1:{server.server_port}"
        dispatcher.api_key = "test-only"
        assert dispatcher.review_snapshot("id") == ("finished", artifact())
        assert calls == ["/api/conversations/id", "/api/conversations/id/agent_final_response"]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_explicit_draft_is_publishable(runner):
    run, pr, reviews, starts = runner
    pr["draft"] = True
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True, explicit=True)
    assert publisher.advance(pr)["disposition"] == "published"
    assert len(reviews) == 1


def test_crash_after_acceptance_before_receipt(runner, monkeypatch):
    from agent_conversation import ReviewLease
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)
    save = ReviewLease.save
    def crash(self, **changes):
        if changes.get("status") == "published":
            raise RuntimeError("receipt persistence crashed")
        return save(self, **changes)
    with monkeypatch.context() as patch:
        patch.setattr(ReviewLease, "save", crash)
        with pytest.raises(RuntimeError, match="persistence"):
            publisher.advance(pr)
    assert publisher.advance(pr)["disposition"] == "deduplicated"
    assert len(reviews) == 1


@pytest.mark.parametrize("raw", ["```json\n{}\n```", "not json", "{}", "[]"])
def test_invalid_final_output_quarantined(runner, raw):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)
    run.dispatcher.review_snapshot = lambda cid: ("finished", raw)
    with pytest.raises(ValueError):
        publisher.advance(pr)
    assert publisher.advance(pr, start=True)["disposition"] == "deduplicated"
    assert not reviews


def test_new_request_is_not_consumed_by_old_result(runner):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, "request:1", start=True)
    assert publisher.advance(pr, "request:2", start=True)["disposition"] == "published"
    assert publisher.advance(pr, "request:2", start=True)["disposition"] == "created"
    assert len(starts) == 2


def test_completion_uses_claimed_trigger_not_new_request(runner):
    run, pr, reviews, starts = runner
    completions = []
    run._finish_completed_review = lambda *args: completions.append(args)
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, "request:1", start=True, trigger={"id": 1}, label="review")
    publisher.advance(pr, "request:2", start=True, trigger={"id": 2})
    assert completions[0][1:] == ({"id": 1}, "review")
    publisher.advance(pr)
    assert len(completions) == 1


def test_structured_publication_persists_the_claimed_conversation_provenance(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from github_automation_helpers import worker

    worker("github-pr-reviewer", tmp_path, monkeypatch)
    starts, reviews = [], []

    class Lease:
        def __init__(self):
            self.value = {}

        def save(self, **changes):
            self.value.update(changes)

        def release(self):
            pass

    lease = Lease()

    class Store:
        def claim(self, subject, *, existing_only=False):
            return lease

    run = SimpleNamespace(
        repository="Owner/Repo",
        github_login="bot",
        token_name="WRITE_TOKEN",
        checkout_dir="repo",
        config={},
        prepare_review_workspace=lambda pr, work: "repo",
        dispatcher=SimpleNamespace(
            _selected_llm_profile_ref="one-off-review",
            start_review_work=lambda *args, **kwargs: starts.append((args, kwargs)),
            review_snapshot=lambda cid: ("finished", artifact()),
            llm_provenance=Mock(
                return_value=("review-profile", "openai/review-model")
            ),
            verify_reviewer_runtime=lambda: None,
        ),
        _trusted_head=lambda pr: True,
        _finish_completed_review=lambda *args: True,
        gh_pages=lambda path: reviews,
    )
    pr = {
        "number": 3,
        "head": {"sha": "abc"},
        "user": {"login": "human"},
        "state": "open",
    }

    def gh(method, path, body=None):
        if method == "GET":
            return pr
        review = {
            **body,
            "id": len(reviews) + 1,
            "state": "APPROVED",
            "user": {"login": "bot"},
        }
        reviews.append(review)
        return review

    run.gh = gh
    monkeypatch.setattr(publication, "ReviewCoordination", Store)
    publisher = publication.StructuredReviews(run)
    started = publisher.advance(pr, start=True)

    assert publisher.advance(pr)["disposition"] == "published"

    run.dispatcher.llm_provenance.assert_called_once_with(
        started["conversation_id"],
        selected_llm_profile_ref="one-off-review",
    )
    [review] = reviews
    record = lease.value
    assert review["body"].endswith(
        "✅ APPROVED\n\nLLM profile: `review-profile` · Model: `openai/review-model`"
    )
    assert record["payload"]["body"] == review["body"]
    assert record["conversation_id"] == started["conversation_id"]
    assert record["selected_llm_profile_ref"] == "one-off-review"
    assert record["completion"] == "done"


def test_standard_review_records_selected_profile_provenance(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock
    from github_automation_helpers import worker

    worker_module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    conversation_id = "22222222-2222-4222-8222-222222222222"
    values = {}

    def kv_request(key, method, value=None):
        key = key.removesuffix("?nx=true")
        if method == "GET":
            return values.get(key)
        values[key] = value
        return value

    monkeypatch.setattr(worker_module.agent_conversation, "_kv_request", kv_request)
    dispatcher = SimpleNamespace(
        llm_provenance=Mock(
            return_value=("one-off-review", "openai/review-model")
        )
    )
    reviewer = object.__new__(worker_module.PullRequestReviewer)
    reviewer.dispatcher = dispatcher

    provenance = reviewer._recorded_review_provenance(
        conversation_id, 17, selected_profile_ref="one-off-review"
    )

    assert provenance == ("one-off-review", "openai/review-model")
    dispatcher.llm_provenance.assert_called_once_with(
        conversation_id, selected_llm_profile_ref="one-off-review"
    )
    [record] = values.values()
    assert record == {
        "conversation_id": conversation_id,
        "profile": "one-off-review",
        "model": "openai/review-model",
    }


def test_structured_receipt_recovery_keeps_provenance_after_profile_edit(
    runner, kv, tmp_path, monkeypatch
):
    from unittest.mock import Mock
    from github_automation_helpers import worker

    worker("github-pr-reviewer", tmp_path, monkeypatch)
    run, pr, reviews, starts = runner
    run.dispatcher.llm_provenance = Mock(return_value=("original-profile", "original-model"))
    publisher = publication.StructuredReviews(run)
    started = publisher.advance(pr, start=True)
    original = run.gh

    def uncertain(method, path, body=None):
        result = original(method, path, body)
        if method == "POST":
            raise TimeoutError("receipt lost")
        return result

    run.gh = uncertain
    with pytest.raises(TimeoutError):
        publisher.advance(pr)
    run.dispatcher.llm_provenance.return_value = ("edited-profile", "edited-model")

    assert publisher.advance(pr)["disposition"] == "deduplicated"

    run.dispatcher.llm_provenance.assert_called_once_with(started["conversation_id"])
    [review] = reviews
    [record] = kv["values"].values()
    assert review["body"].endswith("LLM profile: `original-profile` · Model: `original-model`")
    assert record["payload"]["body"] == review["body"]
    assert record["receipt"]["id"] == review["id"]
    assert record["completion"] == "done"


@pytest.mark.parametrize("unavailable", [None, RuntimeError("metadata unavailable")])
def test_structured_provenance_failure_preserves_publication_and_completion(
    runner, unavailable
):
    from unittest.mock import Mock

    run, pr, reviews, starts = runner
    run.dispatcher.llm_provenance = Mock(return_value=None)
    if unavailable is not None:
        run.dispatcher.llm_provenance.side_effect = unavailable
    run._finish_completed_review = Mock(return_value=True)
    publisher = publication.StructuredReviews(run)
    publisher.advance(pr, start=True)

    assert publisher.advance(pr)["disposition"] == "published"

    assert len(reviews) == 1
    assert reviews[0]["body"].endswith("✅ APPROVED")
    run._finish_completed_review.assert_called_once()

def test_interrupted_active_review_retries_with_a_fresh_conversation(runner, kv):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    first = publisher.advance(pr, start=True)
    assert first["disposition"] == "created"
    run.dispatcher.review_snapshot = lambda cid: ("error", "")
    with pytest.raises(RuntimeError, match="ended in 'error'"):
        publisher.advance(pr)
    assert not reviews
    assert next(iter(kv["values"].values()))["status"] == "retry"

    run.dispatcher.review_snapshot = lambda cid: ("finished", artifact())
    second = publisher.advance(pr)
    assert second["disposition"] == "created"
    assert second["conversation_id"] != first["conversation_id"]
    assert len(starts) == 2
    assert publisher.advance(pr)["disposition"] == "published"
    assert len(reviews) == 1


def test_failed_start_is_retried_and_can_publish(runner, kv):
    run, pr, reviews, starts = runner
    calls = []
    original = run.dispatcher.start_review_work

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("temporary start failure")
        return original(*args, **kwargs)

    run.dispatcher.start_review_work = flaky
    publisher = publication.StructuredReviews(run)
    with pytest.raises(RuntimeError, match="temporary start failure"):
        publisher.advance(pr, start=True)
    assert next(iter(kv["values"].values()))["status"] == "retry"
    retried = publisher.advance(pr, start=True)
    assert retried["disposition"] == "created"
    assert len(calls) == 2
    assert publisher.advance(pr)["disposition"] == "published"
    assert len(reviews) == 1


def test_missing_conversation_recovers_after_start_grace(runner, kv, monkeypatch):
    run, pr, reviews, starts = runner
    publisher = publication.StructuredReviews(run)
    first = publisher.advance(pr, start=True)
    run.dispatcher.review_snapshot = lambda cid: ("missing", "")
    # Within the grace window the original start may still be appearing.
    assert publisher.advance(pr, start=True)["disposition"] == "in_progress"
    record = next(iter(kv["values"].values()))
    record["started_at"] = 0
    kv["version"] += 1
    recovered = publisher.advance(pr)
    assert recovered["disposition"] == "created"
    assert recovered["conversation_id"] != first["conversation_id"]
    run.dispatcher.review_snapshot = lambda cid: ("finished", artifact())
    assert publisher.advance(pr)["disposition"] == "published"
    assert len(reviews) == 1
