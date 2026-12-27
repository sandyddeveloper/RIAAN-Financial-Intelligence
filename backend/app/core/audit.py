"""Append-only, hash-chained audit logging service backed by PostgreSQL."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import redact_data
from app.db.models.audit import AuditEvent

GENESIS_PREV_HASH = "0" * 64
# Fixed 64-bit key for PostgreSQL transactional advisory lock serializing audit appends.
_AUDIT_LOCK_KEY = 724910202602


def compute_event_hash(
    *,
    seq: int,
    event_id: str,
    event_type: str,
    actor_type: str,
    actor_id: str | None,
    resource_type: str | None,
    resource_id: str | None,
    timestamp_iso: str,
    action_metadata: dict[str, Any],
    prev_event_hash: str,
) -> str:
    """Compute canonical SHA-256 hash chaining this event to its predecessor."""
    canonical_payload = {
        "seq": seq,
        "event_id": event_id,
        "event_type": event_type,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "timestamp": timestamp_iso,
        "action_metadata": action_metadata,
        "prev_event_hash": prev_event_hash,
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class AuditVerificationResult:
    """Result of verifying the full audit hash chain."""

    valid: bool
    total_events: int
    last_seq: int
    last_event_hash: str | None
    broken_seq: int | None = None
    reason: str | None = None


async def append_audit_event(
    db: AsyncSession,
    *,
    event_type: str,
    actor_type: str = "system",
    actor_id: UUID | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    action_metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append a redacted, hash-chained event inside the caller's DB transaction.

    Uses a PostgreSQL transaction-scoped advisory lock so concurrent requests never fork
    ``seq`` or ``prev_event_hash``. Only reads the latest row (O(1) append).
    """
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _AUDIT_LOCK_KEY})

    latest_stmt = select(AuditEvent.seq, AuditEvent.event_hash).order_by(AuditEvent.seq.desc()).limit(1)
    latest = (await db.execute(latest_stmt)).first()

    next_seq = 1 if latest is None else int(latest[0]) + 1
    prev_hash = GENESIS_PREV_HASH if latest is None else str(latest[1])
    event_id = uuid4()
    # Store UTC timestamp normalized to microseconds for deterministic JSON round-trip.
    ts = datetime.now(timezone.utc)
    ts_iso = ts.isoformat()
    sanitized_meta = redact_data(action_metadata or {})
    if not isinstance(sanitized_meta, dict):
        sanitized_meta = {"value": sanitized_meta}

    actor_id_str = str(actor_id) if actor_id is not None else None
    event_hash = compute_event_hash(
        seq=next_seq,
        event_id=str(event_id),
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id_str,
        resource_type=resource_type,
        resource_id=resource_id,
        timestamp_iso=ts_iso,
        action_metadata=sanitized_meta,
        prev_event_hash=prev_hash,
    )

    event = AuditEvent(
        id=event_id,
        seq=next_seq,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        resource_type=resource_type,
        resource_id=resource_id,
        action_metadata=sanitized_meta,
        prev_event_hash=prev_hash,
        event_hash=event_hash,
        created_at=ts,
    )
    db.add(event)
    await db.flush()
    return event


async def verify_audit_chain(db: AsyncSession) -> AuditVerificationResult:
    """Verify sequence continuity, prev-hash linkage, and payload hash across all events."""
    stmt = select(AuditEvent).order_by(AuditEvent.seq.asc())
    result = await db.execute(stmt)
    events = result.scalars().all()

    if not events:
        return AuditVerificationResult(
            valid=True,
            total_events=0,
            last_seq=0,
            last_event_hash=None,
        )

    expected_seq = 1
    expected_prev_hash = GENESIS_PREV_HASH
    last_hash: str | None = None

    for ev in events:
        if ev.seq != expected_seq:
            return AuditVerificationResult(
                valid=False,
                total_events=len(events),
                last_seq=expected_seq - 1,
                last_event_hash=last_hash,
                broken_seq=ev.seq,
                reason=f"Sequence gap or mismatch: expected {expected_seq}, found {ev.seq}.",
            )
        if ev.prev_event_hash != expected_prev_hash:
            return AuditVerificationResult(
                valid=False,
                total_events=len(events),
                last_seq=ev.seq - 1,
                last_event_hash=last_hash,
                broken_seq=ev.seq,
                reason="Previous event hash does not match predecessor's event hash.",
            )
        ts_utc = ev.created_at.astimezone(timezone.utc) if ev.created_at.tzinfo else ev.created_at.replace(tzinfo=timezone.utc)
        recomputed = compute_event_hash(
            seq=ev.seq,
            event_id=str(ev.id),
            event_type=ev.event_type,
            actor_type=ev.actor_type,
            actor_id=str(ev.actor_id) if ev.actor_id is not None else None,
            resource_type=ev.resource_type,
            resource_id=ev.resource_id,
            timestamp_iso=ts_utc.isoformat(),
            action_metadata=ev.action_metadata or {},
            prev_event_hash=ev.prev_event_hash,
        )
        if recomputed != ev.event_hash:
            return AuditVerificationResult(
                valid=False,
                total_events=len(events),
                last_seq=ev.seq - 1,
                last_event_hash=last_hash,
                broken_seq=ev.seq,
                reason="Stored event hash does not match recomputed payload hash.",
            )
        expected_prev_hash = ev.event_hash
        last_hash = ev.event_hash
        expected_seq += 1

    return AuditVerificationResult(
        valid=True,
        total_events=len(events),
        last_seq=expected_seq - 1,
        last_event_hash=last_hash,
    )
