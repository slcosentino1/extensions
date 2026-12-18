"""Durable per-PR review lifecycle with CAS leases and terminal states."""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid4, uuid5


class ReviewLifecycleError(RuntimeError):
    """Raised when a review lifecycle record is missing or inconsistent."""


class ReviewLifecycleLeaseLost(ReviewLifecycleError):
    """Raised when a reviewer no longer owns the review dispatch lease."""


class ReviewLifecycleStatus(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    STALE = "stale"
    NEEDS_OPERATOR = "needs_operator"


def review_lifecycle_key(repository: str, pr_number: int) -> str:
    if not isinstance(repository, str) or not repository.strip():
        raise ValueError("repository must be non-empty")
    if type(pr_number) is not int or pr_number < 1:
        raise ValueError("pr_number must be a positive integer")
    return "review-lifecycle-" + str(
        uuid5(NAMESPACE_URL, f"{repository.casefold()}:pr:{pr_number}")
    )


@dataclass(frozen=True)
class ReviewLifecycleState:
    repository: str
    pr_number: int
    head_sha: str
    generation: int = 0
    state_version: int = 0
    status: ReviewLifecycleStatus = ReviewLifecycleStatus.ACTIVE
    conversation_id: str | None = None
    review_url: str | None = None
    completed_at: str | None = None
    lease_owner: str | None = None
    lease_until: float | None = None
    last_error: str | None = None
    schema_version: int = 1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("unsupported ReviewLifecycleState schema_version")
        if not isinstance(self.repository, str) or not self.repository.strip():
            raise ValueError("repository must be non-empty")
        if type(self.pr_number) is not int or self.pr_number < 1:
            raise ValueError("pr_number must be a positive integer")
        if not isinstance(self.head_sha, str) or not self.head_sha.strip():
            raise ValueError("head_sha must be non-empty")
        for field in ("generation", "state_version"):
            value = getattr(self, field)
            if type(value) is not int or value < 0:
                raise ValueError(f"{field} must be a non-negative integer")
        if not isinstance(self.status, ReviewLifecycleStatus):
            raise ValueError("status must be a ReviewLifecycleStatus")
        if (self.lease_owner is None) != (self.lease_until is None):
            raise ValueError("lease_owner and lease_until must be set together")
        if self.lease_owner is not None and (
            not isinstance(self.lease_owner, str)
            or not self.lease_owner.strip()
            or not isinstance(self.lease_until, (int, float))
            or isinstance(self.lease_until, bool)
            or not math.isfinite(self.lease_until)
        ):
            raise ValueError("invalid lease metadata")

    def has_active_lease(self, now: float) -> bool:
        return (
            self.lease_owner is not None
            and self.lease_until is not None
            and self.lease_until > now
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repository": self.repository,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "generation": self.generation,
            "state_version": self.state_version,
            "status": self.status.value,
            "conversation_id": self.conversation_id,
            "review_url": self.review_url,
            "completed_at": self.completed_at,
            "lease_owner": self.lease_owner,
            "lease_until": self.lease_until,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ReviewLifecycleState:
        required = {
            "schema_version",
            "repository",
            "pr_number",
            "head_sha",
            "generation",
            "state_version",
            "status",
            "conversation_id",
            "review_url",
            "completed_at",
            "lease_owner",
            "lease_until",
            "last_error",
        }
        if not isinstance(data, dict) or set(data) != required:
            raise ValueError("invalid review lifecycle state fields")
        try:
            status = ReviewLifecycleStatus(data["status"])
        except (TypeError, ValueError):
            raise ValueError("invalid review lifecycle status") from None
        return cls(
            repository=data["repository"],
            pr_number=data["pr_number"],
            head_sha=data["head_sha"],
            generation=data["generation"],
            state_version=data["state_version"],
            status=status,
            conversation_id=data["conversation_id"],
            review_url=data["review_url"],
            completed_at=data["completed_at"],
            lease_owner=data["lease_owner"],
            lease_until=data["lease_until"],
            last_error=data["last_error"],
            schema_version=data["schema_version"],
        )


class ReviewLifecycleStore:
    """CAS/leased lifecycle store over the Automation KV API."""

    def __init__(self, request: Any, *, now=time.time) -> None:
        if callable(request):
            self.request = request
        elif callable(getattr(request, "request", None)):
            self.request = request.request
        else:
            raise ValueError("request must be callable or expose request()")
        if not callable(now):
            raise ValueError("now must be callable")
        self._now = now

    def now(self) -> float:
        return float(self._now())

    def _meta(self, repository: str, pr_number: int):
        key = review_lifecycle_key(repository, pr_number)
        receipt = self.request(key, "GET", condition="meta=true")
        if receipt is None or receipt.get("value") is None:
            return None
        return ReviewLifecycleState.from_dict(receipt["value"]), int(receipt["version"]), key

    def get(self, repository: str, pr_number: int) -> ReviewLifecycleState | None:
        meta = self._meta(repository, pr_number)
        return meta[0] if meta else None

    @staticmethod
    def _conflict(exc: HTTPError) -> bool:
        return exc.code in {400, 409}

    def _write(self, key, state, condition):
        try:
            self.request(key, "PUT", state.to_dict(), condition)
            return True
        except HTTPError as exc:
            if self._conflict(exc):
                return False
            raise

    def claim_start(
        self,
        repository: str,
        pr_number: int,
        head_sha: str,
        *,
        generation: int | None = None,
        lease_seconds: int = 300,
        owner: str | None = None,
    ) -> ReviewLifecycleLease | None:
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        if not isinstance(head_sha, str) or not head_sha.strip():
            raise ValueError("head_sha must be non-empty")
        canonical = repository.casefold()
        owner = owner or str(uuid4())
        now = self.now()
        for _ in range(5):
            meta = self._meta(canonical, pr_number)
            if meta is None:
                initial = ReviewLifecycleState(
                    repository=canonical,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    generation=0 if generation is None else generation,
                    status=ReviewLifecycleStatus.ACTIVE,
                    lease_owner=owner,
                    lease_until=now + lease_seconds,
                )
                try:
                    self.request(
                        review_lifecycle_key(canonical, pr_number),
                        "PUT",
                        initial.to_dict(),
                        "nx=true",
                    )
                except HTTPError as exc:
                    if self._conflict(exc):
                        continue
                    raise
                return ReviewLifecycleLease(self, review_lifecycle_key(canonical, pr_number), initial, 1, owner)
            current, version, key = meta
            if current.has_active_lease(now):
                return None
            next_generation = current.generation
            if current.head_sha != head_sha:
                next_generation += 1
            elif generation is not None and generation > current.generation:
                next_generation = generation
            updated = replace(
                current,
                head_sha=head_sha,
                generation=next_generation,
                state_version=current.state_version + 1,
                status=ReviewLifecycleStatus.ACTIVE,
                conversation_id=(
                    current.conversation_id
                    if current.head_sha == head_sha
                    else None
                ),
                review_url=(
                    current.review_url if current.head_sha == head_sha else None
                ),
                completed_at=(
                    current.completed_at if current.head_sha == head_sha else None
                ),
                lease_owner=owner,
                lease_until=now + lease_seconds,
                last_error=None,
            )
            if self._write(key, updated, f"if_version={version}"):
                return ReviewLifecycleLease(self, key, updated, version + 1, owner)
        return None

    def mark_completed(
        self,
        repository: str,
        pr_number: int,
        head_sha: str,
        *,
        completed_at: str,
        review_url: str | None = None,
        conversation_id: str | None = None,
    ) -> ReviewLifecycleState:
        key = review_lifecycle_key(repository, pr_number)
        for _ in range(5):
            meta = self._meta(repository, pr_number)
            if meta is None:
                state = ReviewLifecycleState(
                    repository=repository.casefold(),
                    pr_number=pr_number,
                    head_sha=head_sha,
                    status=ReviewLifecycleStatus.COMPLETED,
                    completed_at=completed_at,
                    review_url=review_url,
                    conversation_id=conversation_id,
                )
                try:
                    self.request(key, "PUT", state.to_dict(), "nx=true")
                except HTTPError as exc:
                    if self._conflict(exc):
                        continue
                    raise
                return state
            current, version, _ = meta
            if current.head_sha != head_sha:
                continue
            updated = replace(
                current,
                state_version=current.state_version + 1,
                status=ReviewLifecycleStatus.COMPLETED,
                completed_at=completed_at,
                review_url=review_url or current.review_url,
                conversation_id=conversation_id or current.conversation_id,
                lease_owner=None,
                lease_until=None,
                last_error=None,
            )
            if self._write(key, updated, f"if_version={version}"):
                return updated
        raise ReviewLifecycleError("review lifecycle contention")

    def mark_stale(
        self, repository: str, pr_number: int, head_sha: str, *, reason: str
    ) -> ReviewLifecycleState | None:
        meta = self._meta(repository, pr_number)
        if meta is None:
            return None
        current, version, key = meta
        if current.head_sha != head_sha:
            return current
        updated = replace(
            current,
            state_version=current.state_version + 1,
            status=ReviewLifecycleStatus.STALE,
            lease_owner=None,
            lease_until=None,
            last_error=reason[:4000],
        )
        if not self._write(key, updated, f"if_version={version}"):
            raise ReviewLifecycleError("review lifecycle contention")
        return updated

    def requeue(
        self, repository: str, pr_number: int, head_sha: str
    ) -> ReviewLifecycleState:
        meta = self._meta(repository, pr_number)
        if meta is None:
            return self.mark_completed(
                repository,
                pr_number,
                head_sha,
                completed_at="",
            )
        current, version, key = meta
        if current.has_active_lease(self.now()):
            raise ReviewLifecycleLeaseLost("review lifecycle lease is active")
        updated = replace(
            current,
            head_sha=head_sha,
            generation=current.generation + 1,
            state_version=current.state_version + 1,
            status=ReviewLifecycleStatus.ACTIVE,
            completed_at=None,
            lease_owner=None,
            lease_until=None,
            last_error=None,
        )
        if not self._write(key, updated, f"if_version={version}"):
            raise ReviewLifecycleError("review lifecycle contention")
        return updated


class ReviewLifecycleLease:
    def __init__(self, store, key, state, kv_version, owner):
        self.store, self.key, self.state = store, key, state
        self.kv_version = kv_version
        self.owner = owner
        self.closed = False

    def save(self, **changes):
        if self.closed:
            raise ReviewLifecycleLeaseLost("review lifecycle lease is closed")
        meta = self.store._meta(self.state.repository, self.state.pr_number)
        if meta is None:
            raise ReviewLifecycleLeaseLost("review lifecycle record disappeared")
        current, version, key = meta
        if current.lease_owner != self.owner or not current.has_active_lease(
            self.store.now()
        ):
            raise ReviewLifecycleLeaseLost("review lifecycle lease was lost")
        updated = replace(
            current,
            state_version=current.state_version + 1,
            **{k: v for k, v in changes.items() if k != "state_version"},
        )
        if not self.store._write(key, updated, f"if_version={version}"):
            raise ReviewLifecycleLeaseLost("review lifecycle CAS conflict")
        self.state = updated
        self.kv_version = version + 1
        return updated

    def mark_active(self, *, conversation_id: str | None = None) -> ReviewLifecycleState:
        return self.save(
            status=ReviewLifecycleStatus.ACTIVE,
            conversation_id=conversation_id or self.state.conversation_id,
            lease_owner=None,
            lease_until=None,
        ) if not self.closed else self.state

    def release(self) -> None:
        if self.closed:
            return
        try:
            self.save(lease_owner=None, lease_until=None)
        except ReviewLifecycleLeaseLost:
            pass
        self.closed = True


class AutomationKVClient:
    """Minimal conditional KV client for the Reviewer runtime."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
    ) -> None:
        self.base = (base_url or os.environ.get("AUTOMATION_API_URL", "")).rstrip("/")
        self.token = token or os.environ.get("AUTOMATION_KV_TOKEN", "")
        if not self.base or not self.token:
            raise ReviewLifecycleError("Automation KV is not configured")

    def request(self, key, method="GET", value=None, condition=""):
        suffix = f"&{condition}" if condition else ""
        request = Request(
            f"{self.base}/v1/kv/{key}{'?' + suffix[1:] if suffix else ''}",
            data=None if value is None else json.dumps(value).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urlopen(request, timeout=60) as response:
                raw = response.read()
            return json.loads(raw) if raw.strip() else None
        except HTTPError as exc:
            if method == "GET" and exc.code == 404:
                return None
            raise
