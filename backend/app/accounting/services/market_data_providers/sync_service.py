"""Market data sync orchestration service (Phase A2.3)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.accounting.errors import InvalidFinancialValueError
from app.accounting.schemas.market_data import IngestFxRateRequest, IngestPriceRequest
from app.accounting.services.market_data_providers.base import (
    MarketDataProviderAdapter,
    NormalizedFxQuote,
    NormalizedPriceQuote,
    PriceBatchResult,
    ProviderItemError,
    validate_provider_capabilities,
)
from app.accounting.services.market_data_providers.credentials import (
    KeyringSecretCipher,
    ProviderCredentialResolver,
)
from app.accounting.services.market_data_providers.errors import (
    ProviderDataValidationError,
    ProviderError,
    ProviderSsrfBlockedError,
)
from app.accounting.services.market_data_providers.resilience import (
    ProviderResilienceCoordinator,
)
from app.accounting.services.market_data_providers.sanitizer import (
    sanitize_provider_error_summary,
)
from app.accounting.services.market_data_providers.symbol_resolver import (
    InstrumentSymbolResolver,
)
from app.core.exceptions import ConflictError, NotFoundError
from app.db.models.accounting import MarketDataSyncRun
from app.db.models.connections import DataProvider

_STALE_RUN_MINUTES = 5
_IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def _compute_sync_request_sha256(
    *,
    run_type: str,
    instrument_ids: list[UUID],
    preferred_id_types: tuple[str, ...],
    fx_pairs: list[tuple[str, str]],
    from_date: date,
    to_date: date,
    fail_fast: bool,
) -> str:
    payload = {
        "run_type": run_type,
        "instrument_ids": sorted(str(i) for i in instrument_ids),
        "preferred_id_types": [t.strip().lower() for t in preferred_id_types],
        "fx_pairs": sorted([f"{b.upper()}/{q.upper()}" for b, q in fx_pairs]),
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "fail_fast": bool(fail_fast),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class SyncRunResult:
    sync_run_id: UUID
    provider_code: str
    run_type: str
    status: str
    requested_count: int
    ingested_count: int
    skipped_count: int
    error_count: int
    idempotent_replay: bool
    failure_category: str | None = None
    error_summary: str | None = None


class MarketDataSyncService:
    """Orchestrates bounded, lock-free provider syncs with durable audit & idempotency."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        keyring: KeyringSecretCipher,
        resilience: ProviderResilienceCoordinator | None = None,
        stale_run_seconds: float = _STALE_RUN_MINUTES * 60.0,
        heartbeat_interval_seconds: float = 30.0,
    ) -> None:
        self._session_factory = session_factory
        self._keyring = keyring
        self._resilience = resilience or ProviderResilienceCoordinator(session_factory)
        self._stale_run_seconds = stale_run_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds

    async def sync_prices(
        self,
        *,
        user_id: UUID,
        adapter: MarketDataProviderAdapter,
        instrument_ids: list[UUID],
        preferred_id_types: tuple[str, ...],
        from_date: date,
        to_date: date,
        idempotency_key: str | None = None,
        fail_fast: bool = False,
    ) -> SyncRunResult:
        """Execute a bounded price sync run using the supplied provider adapter."""
        return await self._execute_sync(
            user_id=user_id,
            adapter=adapter,
            run_type="PRICES",
            instrument_ids=instrument_ids,
            preferred_id_types=preferred_id_types,
            fx_pairs=[],
            from_date=from_date,
            to_date=to_date,
            idempotency_key=idempotency_key,
            fail_fast=fail_fast,
        )

    async def sync_fx_rates(
        self,
        *,
        user_id: UUID,
        adapter: MarketDataProviderAdapter,
        fx_pairs: list[tuple[str, str]],
        from_date: date,
        to_date: date,
        idempotency_key: str | None = None,
        fail_fast: bool = False,
    ) -> SyncRunResult:
        """Execute a bounded FX-rate sync run using the supplied provider adapter."""
        return await self._execute_sync(
            user_id=user_id,
            adapter=adapter,
            run_type="FX_RATES",
            instrument_ids=[],
            preferred_id_types=(),
            fx_pairs=fx_pairs,
            from_date=from_date,
            to_date=to_date,
            idempotency_key=idempotency_key,
            fail_fast=fail_fast,
        )

    async def _execute_sync(
        self,
        *,
        user_id: UUID,
        adapter: MarketDataProviderAdapter,
        run_type: Literal["PRICES", "FX_RATES"],
        instrument_ids: list[UUID],
        preferred_id_types: tuple[str, ...],
        fx_pairs: list[tuple[str, str]],
        from_date: date,
        to_date: date,
        idempotency_key: str | None,
        fail_fast: bool,
    ) -> SyncRunResult:
        if from_date > to_date:
            raise InvalidFinancialValueError("from_date must not be after to_date.")

        unique_insts = list(dict.fromkeys(instrument_ids))
        unique_pairs = list(dict.fromkeys((b.upper(), q.upper()) for b, q in fx_pairs))
        requested_count = len(unique_insts) if run_type == "PRICES" else len(unique_pairs)
        if requested_count == 0:
            raise InvalidFinancialValueError("Sync request must include at least one target.")

        req_sha = _compute_sync_request_sha256(
            run_type=run_type,
            instrument_ids=unique_insts,
            preferred_id_types=preferred_id_types,
            fx_pairs=unique_pairs,
            from_date=from_date,
            to_date=to_date,
            fail_fast=fail_fast,
        )

        # 1. Pre-flight DB transaction: validate provider/capabilities, recover stale runs,
        #    enforce idempotency, resolve credentials & symbols, and commit RUNNING audit row.
        now = datetime.now(timezone.utc)
        run_id: UUID | None = None
        provider_id: UUID
        provider_code = adapter.provider_code
        api_key: str | None = None
        symbol_map: dict[UUID, str] = {}

        async with self._session_factory() as db:
            prov = (
                await db.execute(
                    select(DataProvider).where(DataProvider.code == adapter.provider_code)
                )
            ).scalar_one_or_none()
            if prov is None or not prov.is_enabled:
                raise NotFoundError(f"Market data provider {adapter.provider_code!r} not found or disabled.")
            provider_id = prov.id

            caps = validate_provider_capabilities(prov.capabilities_json)
            if run_type == "PRICES" and not caps.supports_prices:
                raise InvalidFinancialValueError(
                    f"Provider {prov.code!r} does not support price ingestion."
                )
            if run_type == "FX_RATES" and not caps.supports_fx:
                raise InvalidFinancialValueError(
                    f"Provider {prov.code!r} does not support FX rate ingestion."
                )

            today_ist = datetime.now(_IST).date()
            preflight_cap_err: tuple[str, str] | None = None
            if to_date > today_ist:
                preflight_cap_err = (
                    "FUTURE_DATE_UNSUPPORTED",
                    f"Future to_date {to_date} is not supported (today IST: {today_ist}).",
                )
            elif requested_count > caps.max_batch_symbols:
                preflight_cap_err = (
                    "CAPABILITY_LIMIT_EXCEEDED",
                    f"Requested batch size {requested_count} exceeds max_batch_symbols={caps.max_batch_symbols}.",
                )
            elif (to_date - from_date).days + 1 > caps.max_lookback_days:
                preflight_cap_err = (
                    "CAPABILITY_LIMIT_EXCEEDED",
                    f"Requested date range exceeds max_lookback_days={caps.max_lookback_days}.",
                )
            elif run_type == "PRICES" and not caps.supports_historical_backfill:
                age_days = (today_ist - to_date).days
                if from_date != to_date or not (0 <= age_days <= 3):
                    preflight_cap_err = (
                        "UNSUPPORTED_HISTORICAL_BACKFILL",
                        f"Provider {prov.code!r} only supports latest-snapshot NAV syncs "
                        f"(from_date == to_date within 0..3 days of {today_ist}).",
                    )

            # Guarded stale-run recovery: only transitions runs whose heartbeat is stale.
            stale_cutoff = now - timedelta(seconds=self._stale_run_seconds)
            await db.execute(
                update(MarketDataSyncRun)
                .where(
                    MarketDataSyncRun.provider_id == provider_id,
                    MarketDataSyncRun.status == "RUNNING",
                    MarketDataSyncRun.heartbeat_at < stale_cutoff,
                )
                .values(
                    status="FAILED",
                    failure_category="INTERRUPTED_TIMEOUT",
                    error_summary="Sync run heartbeat expired and was recovered as FAILED.",
                    completed_at=now,
                )
            )

            # Idempotency check before inserting RUNNING row.
            if idempotency_key is not None:
                existing_run = (
                    await db.execute(
                        select(MarketDataSyncRun).where(
                            MarketDataSyncRun.user_id == user_id,
                            MarketDataSyncRun.provider_id == provider_id,
                            MarketDataSyncRun.idempotency_key == idempotency_key,
                        )
                    )
                ).scalar_one_or_none()
                if existing_run is not None:
                    if existing_run.request_sha256 != req_sha:
                        raise ConflictError(
                            "Idempotency-Key reused with different sync request parameters."
                        )
                    await db.commit()
                    return SyncRunResult(
                        sync_run_id=existing_run.id,
                        provider_code=provider_code,
                        run_type=existing_run.run_type,
                        status=existing_run.status,
                        requested_count=existing_run.requested_count,
                        ingested_count=existing_run.ingested_count,
                        skipped_count=existing_run.skipped_count,
                        error_count=existing_run.error_count,
                        idempotent_replay=True,
                        failure_category=existing_run.failure_category,
                        error_summary=existing_run.error_summary,
                    )

            run_row = MarketDataSyncRun(
                id=uuid4(),
                user_id=user_id,
                provider_id=provider_id,
                run_type=run_type,
                status="RUNNING",
                requested_count=requested_count,
                from_date=from_date,
                to_date=to_date,
                sanitized_params_json={
                    "run_type": run_type,
                    "instrument_count": len(unique_insts),
                    "preferred_id_types": [t.strip().lower() for t in preferred_id_types],
                    "fx_pair_count": len(unique_pairs),
                    "from_date": from_date.isoformat(),
                    "to_date": to_date.isoformat(),
                    "fail_fast": fail_fast,
                },
                request_sha256=req_sha,
                idempotency_key=idempotency_key,
                provider_version=adapter.provider_version,
                started_at=now,
                heartbeat_at=now,
            )
            db.add(run_row)
            try:
                await db.commit()
                run_id = run_row.id
            except IntegrityError as exc:
                await db.rollback()
                if idempotency_key is None:
                    raise
                winner = (
                    await db.execute(
                        select(MarketDataSyncRun).where(
                            MarketDataSyncRun.user_id == user_id,
                            MarketDataSyncRun.provider_id == provider_id,
                            MarketDataSyncRun.idempotency_key == idempotency_key,
                        )
                    )
                ).scalar_one_or_none()
                if winner is None:
                    raise ConflictError("Concurrent sync run conflict.") from exc
                if winner.request_sha256 != req_sha:
                    raise ConflictError(
                        "Idempotency-Key reused with different sync request parameters."
                    ) from exc
                return SyncRunResult(
                    sync_run_id=winner.id,
                    provider_code=provider_code,
                    run_type=winner.run_type,
                    status=winner.status,
                    requested_count=winner.requested_count,
                    ingested_count=winner.ingested_count,
                    skipped_count=winner.skipped_count,
                    error_count=winner.error_count,
                    idempotent_replay=True,
                    failure_category=winner.failure_category,
                    error_summary=winner.error_summary,
                )

            if preflight_cap_err is not None:
                cat, msg = preflight_cap_err
                await self._mark_run_failed(
                    run_id=run_id,
                    failure_category=cat,
                    error_summary=msg,
                )
                err = InvalidFinancialValueError(msg)
                setattr(err, "sync_run_id", run_id)
                setattr(err, "failure_category", cat)
                raise err

        # Start heartbeat immediately after RUNNING row is committed so preflight, fetch, and ingestion
        # are all covered by the lease.
        hb_stop = asyncio.Event()
        hb_lost = asyncio.Event()
        hb_error: list[BaseException] = []
        hb_task = asyncio.create_task(
            self._heartbeat_loop(
                run_id=run_id,
                stop_event=hb_stop,
                hb_lost=hb_lost,
                hb_error=hb_error,
            )
        )

        fetched_prices: list[NormalizedPriceQuote] = []
        fetched_item_errors: list[ProviderItemError] = []
        fetched_fx: list[NormalizedFxQuote] = []
        try:
            # Resolve credentials & symbols in a short preflight session (closed before network I/O).
            try:
                async with self._session_factory() as preflight_db:
                    preflight_prov = (
                        await preflight_db.execute(
                            select(DataProvider).where(DataProvider.id == provider_id)
                        )
                    ).scalar_one()
                    cred = await ProviderCredentialResolver(
                        preflight_db, self._keyring, session_factory=self._session_factory
                    ).resolve_for_provider(provider=preflight_prov, user_id=user_id)
                    api_key = cred.api_key
                    if run_type == "PRICES":
                        symbol_map = await InstrumentSymbolResolver(
                            preflight_db
                        ).resolve_external_symbols(
                            instrument_ids=unique_insts,
                            preferred_id_types=preferred_id_types,
                            as_of_date=to_date,
                            provider_id=provider_id,
                        )
            except Exception as exc:
                await self._mark_run_failed(
                    run_id=run_id,
                    failure_category=getattr(exc, "failure_category", "PREFLIGHT_ERROR"),
                    error_summary=str(exc),
                )
                setattr(exc, "sync_run_id", run_id)
                raise

            if hb_error:
                raise ConflictError(f"Heartbeat lease lost during preflight: {hb_error[0]}")

            # 2. Outbound provider fetch (strictly outside any DB transaction/lock),
            #    interrupted immediately if heartbeat lease is lost.
            async def _do_fetch() -> tuple[
                list[NormalizedPriceQuote], list[ProviderItemError], list[NormalizedFxQuote]
            ]:
                if run_type == "PRICES":
                    fetch_batch_fn = getattr(adapter, "fetch_prices_batch", None)
                    manages_own = bool(getattr(adapter, "manages_own_resilience", False))
                    if callable(fetch_batch_fn):
                        if manages_own:
                            batch_res: PriceBatchResult = await fetch_batch_fn(
                                provider_id=provider_id,
                                symbols=symbol_map,
                                from_date=from_date,
                                to_date=to_date,
                                api_key=api_key,
                                fail_fast=fail_fast,
                            )
                        else:
                            batch_res = await self._resilience.execute_with_retry(
                                provider_id=provider_id,
                                operation=lambda: fetch_batch_fn(
                                    provider_id=provider_id,
                                    symbols=symbol_map,
                                    from_date=from_date,
                                    to_date=to_date,
                                    api_key=api_key,
                                    fail_fast=fail_fast,
                                ),
                            )
                        return batch_res.quotes, batch_res.item_errors, []

                    prices = await self._resilience.execute_with_retry(
                        provider_id=provider_id,
                        operation=lambda: adapter.fetch_prices(
                            provider_id=provider_id,
                            symbols=symbol_map,
                            from_date=from_date,
                            to_date=to_date,
                            api_key=api_key,
                        ),
                    )
                    return prices, [], []
                fx_list = await self._resilience.execute_with_retry(
                    provider_id=provider_id,
                    operation=lambda: adapter.fetch_fx_rates(
                        provider_id=provider_id,
                        pairs=unique_pairs,
                        from_date=from_date,
                        to_date=to_date,
                        api_key=api_key,
                    ),
                )
                return [], [], fx_list

            fetch_task = asyncio.create_task(_do_fetch())
            hb_lost_task = asyncio.create_task(hb_lost.wait())
            try:
                done, _pending = await asyncio.wait(
                    {fetch_task, hb_lost_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if hb_lost_task in done and not fetch_task.done():
                    fetch_task.cancel()
                    try:
                        await fetch_task
                    except asyncio.CancelledError:
                        pass
                    err_msg = str(hb_error[0]) if hb_error else "heartbeat lost"
                    await self._mark_run_failed(
                        run_id=run_id,
                        failure_category="HEARTBEAT_LEASE_LOST",
                        error_summary=f"Heartbeat lease lost during provider fetch: {err_msg}",
                    )
                    err = ConflictError(
                        sanitize_provider_error_summary(
                            f"Heartbeat lease lost during provider fetch: {err_msg}"
                        )
                        or "Heartbeat lease lost."
                    )
                    setattr(err, "sync_run_id", run_id)
                    setattr(err, "failure_category", "HEARTBEAT_LEASE_LOST")
                    raise err
                fetched_prices, fetched_item_errors, fetched_fx = await fetch_task
            except ConflictError as exc:
                setattr(exc, "sync_run_id", run_id)
                raise
            except ProviderError as exc:
                await self._mark_run_failed(
                    run_id=run_id,
                    failure_category=exc.failure_category,
                    error_summary=str(exc),
                )
                setattr(exc, "sync_run_id", run_id)
                raise
            except Exception as exc:
                await self._mark_run_failed(
                    run_id=run_id,
                    failure_category="PROVIDER_FETCH_ERROR",
                    error_summary=f"{type(exc).__name__}: {exc}",
                )
                setattr(exc, "sync_run_id", run_id)
                raise
            finally:
                if not hb_lost_task.done():
                    hb_lost_task.cancel()
                    try:
                        await hb_lost_task
                    except asyncio.CancelledError:
                        pass

            if hb_error or hb_lost.is_set():
                raise ConflictError(
                    f"Heartbeat lease lost during provider fetch: {hb_error[0] if hb_error else 'lease lost'}"
                )

            # 2b. Validate response scope (instruments/pairs, UTC timestamp-date agreement,
            #     date range) & duplicate quote identities before touching the database.
            if run_type == "PRICES":
                requested_inst_set = set(unique_insts)
                seen_quote_keys: set[tuple[UUID, datetime, str, bool]] = set()
                for q in fetched_prices:
                    if q.instrument_id not in requested_inst_set:
                        raise ProviderDataValidationError(
                            f"Provider returned unrequested instrument {q.instrument_id}."
                        )
                    price_ts_utc = q.price_timestamp.astimezone(timezone.utc)
                    if price_ts_utc.date() != q.price_date:
                        raise ProviderDataValidationError(
                            f"Price timestamp date {price_ts_utc.date()} does not match "
                            f"declared price_date {q.price_date}."
                        )
                    if not (from_date <= q.price_date <= to_date):
                        raise ProviderDataValidationError(
                            f"Provider returned out-of-range price_date {q.price_date} "
                            f"(expected {from_date}..{to_date})."
                        )
                    q_key = (q.instrument_id, price_ts_utc, q.interval, q.is_adjusted)
                    if q_key in seen_quote_keys:
                        raise ProviderDataValidationError(
                            f"Provider returned duplicate quote identity {q_key}."
                        )
                    seen_quote_keys.add(q_key)
            else:
                requested_pair_set = set(unique_pairs)
                seen_fx_keys: set[tuple[str, str, date, str]] = set()
                for fx in fetched_fx:
                    pair = (fx.base_currency.upper(), fx.quote_currency.upper())
                    if pair not in requested_pair_set:
                        raise ProviderDataValidationError(
                            f"Provider returned unrequested FX pair {pair[0]}/{pair[1]}."
                        )
                    rate_ts_utc = fx.rate_timestamp.astimezone(timezone.utc)
                    if rate_ts_utc.date() != fx.rate_date:
                        raise ProviderDataValidationError(
                            f"FX rate_timestamp date {rate_ts_utc.date()} does not match "
                            f"declared rate_date {fx.rate_date}."
                        )
                    if not (from_date <= fx.rate_date <= to_date):
                        raise ProviderDataValidationError(
                            f"Provider returned out-of-range rate_date {fx.rate_date} "
                            f"(expected {from_date}..{to_date})."
                        )
                    fx_key = (pair[0], pair[1], fx.rate_date, fx.rate_type)
                    if fx_key in seen_fx_keys:
                        raise ProviderDataValidationError(
                            f"Provider returned duplicate FX quote identity {fx_key}."
                        )
                    seen_fx_keys.add(fx_key)

            # 3. Savepoint-protected ingestion into PriceHistory / CurrencyExchangeRate.
            ingested_count = 0
            skipped_count = 0
            error_count = len(fetched_item_errors)
            last_error: str | None = (
                sanitize_provider_error_summary(fetched_item_errors[-1].message)
                if fetched_item_errors
                else None
            )

            if fail_fast and fetched_item_errors:
                raise ProviderDataValidationError(
                    fetched_item_errors[0].message
                )

            from app.accounting.services.market_data_service import MarketDataService

            async with self._session_factory() as db:
                async with db.begin():
                    md_svc = MarketDataService(db)
                    if run_type == "PRICES":
                        for q in fetched_prices:
                            try:
                                async with db.begin_nested():
                                    _, op_status = await md_svc.ingest_price_with_status(
                                        req=IngestPriceRequest(
                                            instrument_id=q.instrument_id,
                                            provider_code=provider_code,
                                            price_date=q.price_date,
                                            price_timestamp=q.price_timestamp,
                                            interval=q.interval,
                                            price_type=q.price_type,
                                            is_adjusted=q.is_adjusted,
                                            open_price=q.open_price,
                                            high_price=q.high_price,
                                            low_price=q.low_price,
                                            close_price=q.close_price,
                                            volume=q.volume,
                                            currency=q.currency,
                                            fetched_at=q.fetched_at,
                                        )
                                    )
                                if op_status == "skipped":
                                    skipped_count += 1
                                else:
                                    ingested_count += 1
                            except Exception as exc:
                                if fail_fast:
                                    raise
                                error_count += 1
                                last_error = sanitize_provider_error_summary(exc)
                    else:
                        for fx in fetched_fx:
                            try:
                                async with db.begin_nested():
                                    _, created = await md_svc.ingest_fx_rate(
                                        req=IngestFxRateRequest(
                                            base_currency=fx.base_currency,
                                            quote_currency=fx.quote_currency,
                                            rate=fx.rate,
                                            rate_date=fx.rate_date,
                                            rate_timestamp=fx.rate_timestamp,
                                            rate_type=fx.rate_type,
                                            provider_code=provider_code,
                                            fetched_at=fx.fetched_at,
                                        )
                                    )
                                if created:
                                    ingested_count += 1
                                else:
                                    skipped_count += 1
                            except Exception as exc:
                                if fail_fast:
                                    raise
                                error_count += 1
                                last_error = sanitize_provider_error_summary(exc)

                    if hb_error:
                        raise ConflictError(
                            f"Heartbeat lease lost during ingestion: {hb_error[0]}"
                        )

                    # Quote-record level accounting: requested_count equals total fetched quote records
                    # so ingested_count + skipped_count + error_count == requested_count deterministically.
                    done_utc = datetime.now(timezone.utc)
                    final_status = (
                        "FAILED"
                        if ingested_count == 0 and skipped_count == 0 and error_count > 0
                        else ("PARTIAL" if error_count > 0 else "COMPLETED")
                    )
                    total_quotes = ingested_count + skipped_count + error_count
                    final_req_count = (
                        total_quotes
                        if final_status in ("COMPLETED", "PARTIAL")
                        else max(requested_count, total_quotes)
                    )
                    if final_status == "FAILED":
                        fail_cat = (
                            fetched_item_errors[0].failure_category
                            if fetched_item_errors
                            else "ALL_ITEMS_FAILED"
                        )
                    elif error_count > 0:
                        fail_cat = "PARTIAL_ITEM_ERRORS"
                    else:
                        fail_cat = None
                    upd_res = await db.execute(
                        update(MarketDataSyncRun)
                        .where(
                            MarketDataSyncRun.id == run_id,
                            MarketDataSyncRun.status == "RUNNING",
                        )
                        .values(
                            status=final_status,
                            requested_count=final_req_count,
                            ingested_count=ingested_count,
                            skipped_count=skipped_count,
                            error_count=error_count,
                            failure_category=fail_cat,
                            error_summary=last_error,
                            completed_at=done_utc,
                            heartbeat_at=done_utc,
                        )
                    )
                    if upd_res.rowcount != 1:
                        raise ConflictError(
                            f"Sync run {run_id} is no longer RUNNING; terminal transition aborted."
                        )
                    return SyncRunResult(
                        sync_run_id=run_id,
                        provider_code=provider_code,
                        run_type=run_type,
                        status=final_status,
                        requested_count=final_req_count,
                        ingested_count=ingested_count,
                        skipped_count=skipped_count,
                        error_count=error_count,
                        idempotent_replay=False,
                        failure_category=fail_cat,
                        error_summary=last_error,
                    )
        except Exception as exc:
            cat = (
                "SSRF_BLOCKED"
                if isinstance(exc, ProviderSsrfBlockedError)
                else getattr(exc, "failure_category", "INGESTION_FAILED")
            )
            await self._mark_run_failed(
                run_id=run_id,
                failure_category=cat,
                error_summary=f"{type(exc).__name__}: {exc}",
            )
            setattr(exc, "sync_run_id", run_id)
            raise
        finally:
            hb_stop.set()
            await hb_task

    async def _heartbeat_loop(
        self,
        *,
        run_id: UUID,
        stop_event: asyncio.Event,
        hb_lost: asyncio.Event,
        hb_error: list[BaseException],
    ) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self._heartbeat_interval_seconds
                )
                break
            except TimeoutError:
                pass
            try:
                async with self._session_factory() as hb_db:
                    async with hb_db.begin():
                        res = await hb_db.execute(
                            update(MarketDataSyncRun)
                            .where(
                                MarketDataSyncRun.id == run_id,
                                MarketDataSyncRun.status == "RUNNING",
                            )
                            .values(heartbeat_at=datetime.now(timezone.utc))
                        )
                        if res.rowcount != 1:
                            hb_error.append(
                                ConflictError(f"Sync run {run_id} lost RUNNING state during heartbeat.")
                            )
                            hb_lost.set()
                            break
            except Exception as exc:
                hb_error.append(exc)
                hb_lost.set()
                break

    async def _mark_run_failed(
        self,
        *,
        run_id: UUID,
        failure_category: str,
        error_summary: str,
    ) -> None:
        done_utc = datetime.now(timezone.utc)
        safe_summary = sanitize_provider_error_summary(error_summary, max_len=2000)
        async with self._session_factory() as err_db:
            async with err_db.begin():
                await err_db.execute(
                    update(MarketDataSyncRun)
                    .where(
                        MarketDataSyncRun.id == run_id,
                        MarketDataSyncRun.status == "RUNNING",
                    )
                    .values(
                        status="FAILED",
                        failure_category=failure_category[:64],
                        error_summary=safe_summary,
                        completed_at=done_utc,
                        heartbeat_at=done_utc,
                    )
                )
