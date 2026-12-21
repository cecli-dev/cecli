"""In-memory exclusive control lease for computer-use sessions."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, replace
from typing import Callable, Optional, Union


class ControlBusy(RuntimeError):
    """Raised when the control lease is held by another owner or is inactive."""


@dataclass(frozen=True)
class LeaseInfo:
    """A snapshot of an active control lease."""

    lease_id: str
    owner: str
    task_id: str
    acquired_at: float
    expires_at: float
    ttl_ms: int

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable representation."""

        return {
            "lease_id": self.lease_id,
            "owner": self.owner,
            "task_id": self.task_id,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "ttl_ms": self.ttl_ms,
        }


class InMemoryControlLease:
    """Exclusive owner lease with expiry, renewal, and release."""

    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        self._clock = clock or time.monotonic
        self._lease: Optional[LeaseInfo] = None

    def acquire(self, owner: str, task_id: str, ttl_ms: int) -> LeaseInfo:
        """Acquire the lease for ``owner`` or raise ``ControlBusy``."""

        if not owner:
            raise ValueError("owner is required")

        if ttl_ms <= 0:
            raise ValueError("ttl_ms must be positive")

        self._expire()

        if self._lease is not None:
            raise ControlBusy(
                f"control busy: owned by {self._lease.owner} "
                f"for task {self._lease.task_id}"
            )

        now = self._clock()
        lease = LeaseInfo(
            lease_id=secrets.token_hex(8),
            owner=owner,
            task_id=task_id,
            acquired_at=now,
            expires_at=now + ttl_ms / 1000.0,
            ttl_ms=ttl_ms,
        )
        self._lease = lease

        return lease

    def renew(
        self, lease_id: Union[str, LeaseInfo], ttl_ms: Optional[int] = None
    ) -> LeaseInfo:
        """Extend an active lease, raising ``ControlBusy`` if it is not held."""

        key = _lease_key(lease_id)
        self._expire()

        if self._lease is None or self._lease.lease_id != key:
            raise ControlBusy(f"control lease {key} is not active")

        ttl = ttl_ms if ttl_ms is not None else self._lease.ttl_ms

        if ttl <= 0:
            raise ValueError("ttl_ms must be positive")

        now = self._clock()
        self._lease = replace(
            self._lease,
            ttl_ms=ttl,
            expires_at=now + ttl / 1000.0,
        )

        return self._lease

    def release(self, lease_id: Union[str, LeaseInfo]) -> bool:
        """Release the lease if ``lease_id`` matches; return whether released."""

        key = _lease_key(lease_id)
        self._expire()

        if self._lease is None or self._lease.lease_id != key:
            return False

        self._lease = None

        return True

    @property
    def current(self) -> Optional[LeaseInfo]:
        """Return the active lease after expiring stale entries."""

        self._expire()

        return self._lease

    def _expire(self) -> None:
        if self._lease is not None and self._clock() >= self._lease.expires_at:
            self._lease = None


def _lease_key(lease_id: Union[str, LeaseInfo]) -> str:
    if isinstance(lease_id, LeaseInfo):
        return lease_id.lease_id

    return lease_id
