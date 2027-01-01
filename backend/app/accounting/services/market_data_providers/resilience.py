"""PostgreSQL-coordinated rate limiter, circuit breaker, and bounded retry coordinator."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TypeVar
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.accounting.services.market_data_providers.errors import (
    ProviderCircuitOpenError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTransientError,
)
from app.db.models.accounting import MarketDataProbeReservation
from app.db.models.connections import DataProvider

T = TypeVar("T")

_PROBE_TTL_SECONDS = 30
_COOLDOWN_SECONDS = 60
_FAILURE_THRESHOLD = 3


@dataclass(frozen=True)
class DispatchPermit:
    """Short-lived permit granted before an outbound provider HTTP call."""

    provider_id: UUID
    circuit_state: str
    reservation_token: UUID | None = None


class ProviderResilienceCoordinator:
    """Coordinates provider rate limits, circuit state, and half-open probe leases in PostgreSQL.

    Every DB lock is acquired, evaluated, and committed/released *before* any outbound HTTP I/O.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        probe_ttl_seconds: int = _PROBE_TTL_SECONDS,
        cooldown_seconds: int = _COOLDOWN_SECONDS,
        failure_threshold: int = _FAILURE_THRESHOLD,
    ) -> None:
        self._session_factory = session_factory
        self._probe_ttl_seconds = probe_ttl_seconds
        self._cooldown_seconds = cooldown_seconds
        self._failure_threshold = failure_threshold

    async def acquire_dispatch_permit(
        self,
        *,
        provider_id: UUID,
        now_utc: datetime | None = None,
    ) -> DispatchPermit:
        """Atomically reserve a rate-limit slot and (if half_open) a probe lease, then release lock."""
        now = now_utc or datetime.now(timezone.utc)
        async with self._session_factory() as db:
            async with db.begin():
                prov = (
                    await db.execute(
                        select(DataProvider)
                        .where(DataProvider.id == provider_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if prov is None or not prov.is_enabled:
                    raise ProviderCircuitOpenError("Provider not found or disabled.")

                # 1. Reclaim expired half-open probe leases so crashed workers never deadlock.
                await db.execute(
                    update(MarketDataProbeReservation)
                    .where(
                        MarketDataProbeReservation.provider_id == prov.id,
                        MarketDataProbeReservation.released_at.is_(None),
                        MarketDataProbeReservation.expires_at <= now,
                    )
                    .values(released_at=now)
                )

                # 2. Evaluate circuit-breaker state.
                if prov.circuit_state == "open":
                    if prov.cooldown_until is not None and now < prov.cooldown_until:
                        raise ProviderCircuitOpenError(
                            f"Circuit is open for provider {prov.code!r} until {prov.cooldown_until.isoformat()}."
                        )
                    prov.circuit_state = "half_open"

                reservation_token: UUID | None = None
                if prov.circuit_state == "half_open":
                    active_probes = list(
                        (
                            await db.execute(
                                select(MarketDataProbeReservation.id).where(
                                    MarketDataProbeReservation.provider_id == prov.id,
                                    MarketDataProbeReservation.released_at.is_(None),
                                    MarketDataProbeReservation.expires_at > now,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if len(active_probes) >= prov.max_half_open_probes:
                        raise ProviderCircuitOpenError(
                            f"Half-open probe capacity exhausted for provider {prov.code!r}."
                        )
                    reservation_token = uuid4()
                    db.add(
                        MarketDataProbeReservation(
                            provider_id=prov.id,
                            reservation_token=reservation_token,
                            reserved_at=now,
                            expires_at=now + timedelta(seconds=self._probe_ttl_seconds),
                        )
                    )

                # 3. Fixed 60s UTC window rate limiter (rate_limit_rpm == 0 -> disabled).
                if prov.rate_limit_rpm == 0:
                    raise ProviderRateLimitError(
                        f"Provider {prov.code!r} rate_limit_rpm=0 (requests disabled)."
                    )
                if (
                    prov.rate_window_started_at is None
                    or (now - prov.rate_window_started_at) >= timedelta(seconds=60)
                ):
                    prov.rate_window_started_at = now
                    prov.rate_window_count = 1
                elif prov.rate_window_count >= prov.rate_limit_rpm:
                    retry_after = max(
                        1.0,
                        60.0 - (now - prov.rate_window_started_at).total_seconds(),
                    )
                    raise ProviderRateLimitError(
                        f"Shared RPM limit ({prov.rate_limit_rpm}/min) reached for {prov.code!r}.",
                        retry_after_seconds=retry_after,
                        is_remote_429=False,
                    )
                else:
                    prov.rate_window_count += 1

                return DispatchPermit(
                    provider_id=prov.id,
                    circuit_state=prov.circuit_state,
                    reservation_token=reservation_token,
                )

    async def record_success(
        self,
        *,
        permit: DispatchPermit,
        now_utc: datetime | None = None,
    ) -> None:
        """Record successful provider response and release any half-open probe lease."""
        now = now_utc or datetime.now(timezone.utc)
        async with self._session_factory() as db:
            async with db.begin():
                prov = (
                    await db.execute(
                        select(DataProvider)
                        .where(DataProvider.id == permit.provider_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if prov is not None:
                    # Only close an open/half-open circuit if this permit was an active half-open probe.
                    # A stale closed-state permit must never close a circuit that has since tripped open.
                    if prov.circuit_state == "closed":
                        prov.consecutive_failures = 0
                        prov.last_success_at = now
                    elif prov.circuit_state == "half_open" and permit.circuit_state == "half_open":
                        prov.circuit_state = "closed"
                        prov.consecutive_failures = 0
                        prov.cooldown_until = None
                        prov.last_success_at = now
                if permit.reservation_token is not None:
                    await db.execute(
                        update(MarketDataProbeReservation)
                        .where(
                            MarketDataProbeReservation.reservation_token
                            == permit.reservation_token,
                            MarketDataProbeReservation.released_at.is_(None),
                        )
                        .values(released_at=now)
                    )

    async def record_failure(
        self,
        *,
        permit: DispatchPermit,
        error: ProviderError,
        now_utc: datetime | None = None,
    ) -> None:
        """Record provider error; only transient availability failures trip the circuit."""
        now = now_utc or datetime.now(timezone.utc)
        async with self._session_factory() as db:
            async with db.begin():
                prov = (
                    await db.execute(
                        select(DataProvider)
                        .where(DataProvider.id == permit.provider_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if prov is not None and error.trips_circuit:
                    prov.last_failure_at = now
                    prov.consecutive_failures += 1
                    # Fail-closed half-open policy:
                    # - If still half_open, a probe failure immediately re-opens the circuit.
                    # - If another concurrent probe already closed it, treat as a normal closed failure.
                    if (
                        (
                            prov.circuit_state == "half_open"
                            and permit.circuit_state == "half_open"
                        )
                        or prov.consecutive_failures >= self._failure_threshold
                    ):
                        prov.circuit_state = "open"
                        prov.cooldown_until = now + timedelta(seconds=self._cooldown_seconds)
                if permit.reservation_token is not None:
                    await db.execute(
                        update(MarketDataProbeReservation)
                        .where(
                            MarketDataProbeReservation.reservation_token
                            == permit.reservation_token,
                            MarketDataProbeReservation.released_at.is_(None),
                        )
                        .values(released_at=now)
                    )

    async def release_probe(
        self,
        *,
        permit: DispatchPermit,
        now_utc: datetime | None = None,
    ) -> None:
        """Release a half-open probe reservation without mutating circuit counters (e.g. cancel)."""
        if permit.reservation_token is None:
            return
        now = now_utc or datetime.now(timezone.utc)
        async with self._session_factory() as db:
            async with db.begin():
                await db.execute(
                    update(MarketDataProbeReservation)
                    .where(
                        MarketDataProbeReservation.reservation_token == permit.reservation_token,
                        MarketDataProbeReservation.released_at.is_(None),
                    )
                    .values(released_at=now)
                )

    async def execute_with_retry(
        self,
        *,
        provider_id: UUID,
        operation: Callable[[], Awaitable[T]],
        max_attempts: int = 3,
        base_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 4.0,
        total_budget_seconds: float = 15.0,
    ) -> T:
        """Execute operation with shared rate-limit consumption per attempt and strict total deadline."""
        deadline = time.monotonic() + total_budget_seconds
        attempt = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderTransientError(
                    "Provider retry budget exhausted before attempt.",
                    failure_category="RETRY_BUDGET_EXCEEDED",
                )
            attempt += 1
            try:
                permit = await asyncio.wait_for(
                    self.acquire_dispatch_permit(provider_id=provider_id),
                    timeout=remaining,
                )
            except TimeoutError as exc:
                raise ProviderTransientError(
                    "Provider permit acquisition exceeded total retry budget.",
                    failure_category="RETRY_BUDGET_EXCEEDED",
                ) from exc

            op_remaining = deadline - time.monotonic()
            if op_remaining <= 0:
                await self.release_probe(permit=permit)
                raise ProviderTransientError(
                    "Provider retry budget exhausted after permit acquisition.",
                    failure_category="RETRY_BUDGET_EXCEEDED",
                )

            class _OpTimeout(Exception):
                pass

            async def _run_op() -> T:
                try:
                    return await operation()
                except TimeoutError as exc:
                    raise _OpTimeout() from exc

            try:
                result = await asyncio.wait_for(_run_op(), timeout=op_remaining)
            except asyncio.CancelledError:
                await self.release_probe(permit=permit)
                raise
            except _OpTimeout as exc:
                op_err = ProviderTransientError(
                    "Provider operation timed out.",
                    failure_category="OPERATION_TIMEOUT",
                )
                await self.record_failure(permit=permit, error=op_err)
                if attempt >= max_attempts:
                    raise op_err from exc
                rem_after = deadline - time.monotonic()
                if rem_after <= 0:
                    raise op_err from exc
                cap = min(max_backoff_seconds, base_backoff_seconds * (2 ** (attempt - 1)))
                delay = random.uniform(0.0, cap)
                if delay > rem_after:
                    raise op_err from exc
                await asyncio.sleep(delay)
            except TimeoutError as exc:
                err = ProviderTransientError(
                    "Provider operation exceeded total retry budget.",
                    failure_category="RETRY_BUDGET_EXCEEDED",
                )
                await self.record_failure(permit=permit, error=err)
                raise err from exc
            except ProviderError as exc:
                await self.record_failure(permit=permit, error=exc)
                if not exc.is_transient or attempt >= max_attempts:
                    raise

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise

                if isinstance(exc, ProviderRateLimitError) and exc.retry_after_seconds is not None:
                    delay = exc.retry_after_seconds
                    if delay > remaining:
                        raise
                else:
                    cap = min(max_backoff_seconds, base_backoff_seconds * (2 ** (attempt - 1)))
                    delay = random.uniform(0.0, cap)
                    if delay > remaining:
                        raise
                await asyncio.sleep(delay)
            else:
                await self.record_success(permit=permit)
                return result
