"""Tests for durable PR review lifecycle records."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/github-pr-reviewer/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import review_lifecycle as rl  # noqa: E402


class FakeKV:
    def __init__(self):
        self.values = {}
        self.versions = {}

    def request(self, key, method="GET", value=None, condition=""):
        if method == "GET":
            if key not in self.values:
                return None
            return {
                "key": key,
                "value": json.loads(json.dumps(self.values[key])),
                "version": self.versions[key],
            }
        if method == "PUT":
            if condition == "nx=true":
                if key in self.values:
                    raise HTTPError("kv", 409, "exists", None, io.BytesIO(b"{}"))
            elif condition.startswith("if_version="):
                expected = int(condition.split("=", 1)[1])
                if self.versions.get(key) != expected:
                    raise HTTPError("kv", 409, "conflict", None, io.BytesIO(b"{}"))
            else:
                raise AssertionError(condition)
            self.values[key] = json.loads(json.dumps(value))
            self.versions[key] = self.versions.get(key, 0) + 1
            return self.values[key]
        raise AssertionError(method)


def _store():
    now = [1000.0]
    return rl.ReviewLifecycleStore(FakeKV(), now=lambda: now[0]), now


def test_review_lifecycle_claim_lease_terminal_completion_and_stale_head():
    store, now = _store()
    lease = store.claim_start("Example/App", 7, "sha-1", owner="worker-1")
    assert lease is not None
    state = store.get("example/app", 7)
    assert state.status is rl.ReviewLifecycleStatus.ACTIVE
    assert state.generation == 0
    assert store.claim_start("Example/App", 7, "sha-1") is None

    lease.save(
        conversation_id="conv-1",
        lease_owner=None,
        lease_until=None,
    )
    lease.closed = True
    completed = store.mark_completed(
        "example/app",
        7,
        "sha-1",
        completed_at="2026-12-18T10:00:00Z",
        review_url="https://github.com/example/app/pull/7#review-1",
        conversation_id="conv-1",
    )
    assert completed.status is rl.ReviewLifecycleStatus.COMPLETED
    assert completed.completed_at == "2026-12-18T10:00:00Z"

    next_lease = store.claim_start("example/app", 7, "sha-2")
    assert next_lease is not None
    moved = store.get("example/app", 7)
    assert moved.status is rl.ReviewLifecycleStatus.ACTIVE
    assert moved.generation == 1
    assert moved.completed_at is None

    stale = store.mark_stale(
        "example/app", 7, "sha-2", reason="head changed from sha-2 to sha-3"
    )
    assert stale.status is rl.ReviewLifecycleStatus.STALE


def test_review_lifecycle_expired_lease_requeue_and_validation():
    store, now = _store()
    lease = store.claim_start("example/app", 8, "sha-a", lease_seconds=10)
    assert lease is not None
    now[0] += 11
    assert store.claim_start("example/app", 8, "sha-a") is not None
    with pytest.raises(rl.ReviewLifecycleLeaseLost):
        lease.save(conversation_id="late")

    store2, now2 = _store()
    assert store2.claim_start("example/app", 9, "sha-b") is not None
    store2.mark_completed("example/app", 9, "sha-b", completed_at="2026-12-18T11:00:00Z")
    requeued = store2.requeue("example/app", 9, "sha-b")
    assert requeued.generation == 1
    assert requeued.status is rl.ReviewLifecycleStatus.ACTIVE
    assert requeued.completed_at is None

    assert rl.review_lifecycle_key("Example/App", 5) == rl.review_lifecycle_key(
        "example/app", 5
    )
    state = rl.ReviewLifecycleState("example/app", 5, "sha")
    assert rl.ReviewLifecycleState.from_dict(state.to_dict()) == state
    with pytest.raises(ValueError):
        rl.ReviewLifecycleState("example/app", 5, "sha", lease_owner="x")
    with pytest.raises(ValueError):
        rl.ReviewLifecycleState.from_dict({**state.to_dict(), "extra": True})
