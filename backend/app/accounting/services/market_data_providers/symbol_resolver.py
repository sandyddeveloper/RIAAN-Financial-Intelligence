"""Effective-date-aware InstrumentIdentifier resolution (Phase A2.3)."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounting.services.market_data_providers.errors import (
    ProviderDataValidationError,
    ProviderSymbolNotFoundError,
)
from app.db.models.accounting import InstrumentIdentifier
from app.db.models.connections import ProviderInstrumentMapping


class AmbiguousIdentifierError(ProviderDataValidationError):
    """Multiple active identifiers or instruments matched on the target effective date."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.failure_category = "AMBIGUOUS_IDENTIFIER"


class InstrumentSymbolResolver:
    """Resolves InstrumentIdentifier.id_type mappings with effective-date and ambiguity guards."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def resolve_external_symbols(
        self,
        *,
        instrument_ids: list[UUID],
        preferred_id_types: tuple[str, ...],
        as_of_date: date,
        provider_id: UUID | None = None,
    ) -> dict[UUID, str]:
        """Resolve each instrument_id to an external symbol."""
        resolved, _ = await self.resolve_external_symbols_with_sources(
            instrument_ids=instrument_ids,
            preferred_id_types=preferred_id_types,
            as_of_date=as_of_date,
            provider_id=provider_id,
        )
        return resolved

    async def resolve_external_symbols_with_sources(
        self,
        *,
        instrument_ids: list[UUID],
        preferred_id_types: tuple[str, ...],
        as_of_date: date,
        provider_id: UUID | None = None,
    ) -> tuple[dict[UUID, str], dict[UUID, str]]:
        """Resolve each instrument_id to ``(symbol, source)`` where source is ``'provider_mapping'`` or ``id_type``."""
        if not instrument_ids:
            return {}, {}
        if not preferred_id_types and provider_id is None:
            raise ProviderDataValidationError("preferred_id_types must be non-empty.")

        resolved: dict[UUID, str] = {}
        sources: dict[UUID, str] = {}
        remaining_ids = list(instrument_ids)

        if provider_id is not None:
            pm_stmt = select(ProviderInstrumentMapping).where(
                ProviderInstrumentMapping.provider_id == provider_id,
                ProviderInstrumentMapping.instrument_id.in_(instrument_ids),
                ProviderInstrumentMapping.is_active.is_(True),
                ProviderInstrumentMapping.effective_from <= as_of_date,
                or_(
                    ProviderInstrumentMapping.effective_to.is_(None),
                    ProviderInstrumentMapping.effective_to >= as_of_date,
                ),
            )
            pm_rows = list((await self._db.execute(pm_stmt)).scalars().all())
            pm_by_inst: dict[UUID, list[ProviderInstrumentMapping]] = {}
            for pm in pm_rows:
                pm_by_inst.setdefault(pm.instrument_id, []).append(pm)

            remaining_ids = []
            for inst_id in instrument_ids:
                pm_matches = pm_by_inst.get(inst_id, [])
                if len(pm_matches) > 1:
                    raise AmbiguousIdentifierError(
                        f"Overlapping active provider mappings for provider {provider_id} "
                        f"and instrument {inst_id} on {as_of_date}."
                    )
                if len(pm_matches) == 1:
                    resolved[inst_id] = pm_matches[0].provider_symbol.strip()
                    sources[inst_id] = "provider_mapping"
                else:
                    remaining_ids.append(inst_id)

        if remaining_ids:
            if not preferred_id_types:
                raise ProviderSymbolNotFoundError(
                    f"No active provider mapping for instrument {remaining_ids[0]} on {as_of_date}."
                )
            stmt = select(InstrumentIdentifier).where(
                InstrumentIdentifier.instrument_id.in_(remaining_ids),
                InstrumentIdentifier.id_type.in_(preferred_id_types),
                InstrumentIdentifier.effective_from <= as_of_date,
                or_(
                    InstrumentIdentifier.effective_to.is_(None),
                    InstrumentIdentifier.effective_to >= as_of_date,
                ),
            )
            rows = list((await self._db.execute(stmt)).scalars().all())

            by_inst_type: dict[tuple[UUID, str], list[InstrumentIdentifier]] = {}
            for row in rows:
                by_inst_type.setdefault((row.instrument_id, row.id_type), []).append(row)

            for inst_id in remaining_ids:
                chosen_symbol: str | None = None
                chosen_type: str | None = None
                for id_type in preferred_id_types:
                    matches = by_inst_type.get((inst_id, id_type), [])
                    if len(matches) > 1:
                        raise AmbiguousIdentifierError(
                            f"Overlapping active {id_type!r} identifiers for instrument {inst_id} on {as_of_date}."
                        )
                    if len(matches) == 1:
                        chosen_symbol = matches[0].id_value.strip()
                        chosen_type = id_type
                        break
                if not chosen_symbol or chosen_type is None:
                    raise ProviderSymbolNotFoundError(
                        f"No active identifier in {list(preferred_id_types)} for instrument {inst_id} on {as_of_date}."
                    )
                resolved[inst_id] = chosen_symbol
                sources[inst_id] = chosen_type

        # Also ensure two requested instruments did not resolve to the exact same external symbol.
        seen_symbols: dict[str, UUID] = {}
        for inst_id, sym in resolved.items():
            if sym in seen_symbols and seen_symbols[sym] != inst_id:
                raise AmbiguousIdentifierError(
                    f"External symbol {sym!r} maps to multiple instruments ({seen_symbols[sym]}, {inst_id})."
                )
            seen_symbols[sym] = inst_id

        return resolved, sources

    async def resolve_instrument_id(
        self,
        *,
        id_type: str,
        id_value: str,
        as_of_date: date,
    ) -> UUID:
        """Reverse-resolve (id_type, id_value) to a unique instrument_id on as_of_date."""
        stmt = select(InstrumentIdentifier).where(
            InstrumentIdentifier.id_type == id_type,
            InstrumentIdentifier.id_value == id_value.strip(),
            InstrumentIdentifier.effective_from <= as_of_date,
            or_(
                InstrumentIdentifier.effective_to.is_(None),
                InstrumentIdentifier.effective_to >= as_of_date,
            ),
        )
        rows = list((await self._db.execute(stmt)).scalars().all())
        distinct_inst_ids = {r.instrument_id for r in rows}
        if not distinct_inst_ids:
            raise ProviderSymbolNotFoundError(
                f"No active instrument for {id_type}={id_value!r} on {as_of_date}."
            )
        if len(distinct_inst_ids) > 1:
            raise AmbiguousIdentifierError(
                f"Ambiguous {id_type}={id_value!r} on {as_of_date}: matched {len(distinct_inst_ids)} instruments."
            )
        return next(iter(distinct_inst_ids))
