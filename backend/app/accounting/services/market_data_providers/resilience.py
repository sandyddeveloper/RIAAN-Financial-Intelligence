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
                    if (
                        permit.circuit_state == "half_open"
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
        """Execute operation with shared rate-limit consumption per attempt and bounded retries."""
        deadline = time.monotonic() + total_budget_seconds
        attempt = 0
        while True:
            attempt += 1
            permit = await self.acquire_dispatch_permit(provider_id=provider_id)
            try:
                result = await operation()
            except asyncio.CancelledError:
                await self.release_probe(permit=permit)
                raise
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
