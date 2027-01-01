"""PostgreSQL 18 integration & security audit tests for Phase A2.4 Market Data Provider APIs."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.accounting.schemas.market_data_providers import ProviderCapabilities
from app.accounting.services.market_data_providers import (
    KeyringSecretCipher,
    NormalizedFxQuote,
    NormalizedPriceQuote,
    ProviderHealthReport,
    ProviderTransientError,
)
from app.core.security import create_access_token, hash_password
from app.db.models.accounting import (
    AssetCategory,
    FinancialInstrument,
    InstrumentIdentifier,
    MarketDataProviderCredential,
    MarketDataSyncRun,
)
from app.db.models.connections import DataProvider
from app.db.models.user import AuthSession, User
from app.main import create_app
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.conftest import TEST_JWT_SECRET, make_test_settings

pytestmark = pytest.mark.integration

_PREFIX = "/api/v1/market-data"


class _ApiFakeAdapter:
    def __init__(self, *, provider_code: str, secret_error: str | None = None) -> None:
        self._code = provider_code
        self._secret_error = secret_error
        self.seen_api_keys: list[str | None] = []

    @property
    def provider_code(self) -> str:
        return self._code

    @property
    def provider_version(self) -> str:
        return "2.4.0-test"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_prices=True,
            supports_fx=False,
            supported_asset_groups=["equity"],
            supported_intervals=["1D"],
            supported_price_types=["EOD_CLOSE"],
            max_batch_symbols=50,
            max_lookback_days=365,
        )

    async def fetch_prices(
        self,
        *,
        provider_id: UUID,
        symbols: dict[UUID, str],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedPriceQuote]:
        self.seen_api_keys.append(api_key)
        if self._secret_error is not None:
            raise ProviderTransientError(self._secret_error, status_code=502)
        ts = datetime(from_date.year, from_date.month, from_date.day, 10, 0, tzinfo=timezone.utc)
        fetched = datetime.now(timezone.utc)
        return [
            NormalizedPriceQuote(
                instrument_id=inst_id,
                provider_id=provider_id,
                price_date=from_date,
                price_timestamp=ts,
                interval="1D",
                price_type="EOD_CLOSE",
                is_adjusted=False,
                close_price=Decimal("1234.50"),
                currency="INR",
                fetched_at=fetched,
            )
            for inst_id in symbols
        ]

    async def fetch_fx_rates(
        self,
        *,
        provider_id: UUID,
        pairs: list[tuple[str, str]],
        from_date: date,
        to_date: date,
        api_key: str | None = None,
    ) -> list[NormalizedFxQuote]:
        return []

    async def health_check(self, *, api_key: str | None = None) -> ProviderHealthReport:
        return ProviderHealthReport(
            provider_code=self._code,
            is_available=True,
            circuit_state="closed",
            auth_status="valid",
            last_success_at=None,
            last_failure_at=None,
            checked_at=datetime.now(timezone.utc),
        )


async def _seed_a24_context(engine: AsyncEngine) -> dict[str, object]:
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    o1_id, v_id, o2_id = uuid4(), uuid4(), uuid4()
    o1_sess, v_sess, o2_sess = uuid4(), uuid4(), uuid4()
    auth_code = f"a24auth_{o1_id.hex[:6]}"
    pub_code = f"a24pub_{o1_id.hex[:6]}"
    dis_code = f"a24dis_{o1_id.hex[:6]}"

    async with factory() as s:
        pw = hash_password("A24ApiPass!9")
        s.add_all(
            [
                User(
                    id=o1_id,
                    email=f"a24-o1-{o1_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A24 Owner 1",
                    role="owner",
                    is_active=True,
                ),
                User(
                    id=v_id,
                    email=f"a24-v-{v_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A24 Viewer",
                    role="viewer",
                    is_active=True,
                ),
                User(
                    id=o2_id,
                    email=f"a24-o2-{o2_id.hex[:8]}@riaan.local",
                    password_hash=pw,
                    display_name="A24 Owner 2",
                    role="owner",
                    is_active=True,
                ),
            ]
        )
        await s.flush()
        exp = datetime(2030, 1, 1, tzinfo=timezone.utc)
        s.add_all(
            [
                AuthSession(
                    id=o1_sess, user_id=o1_id, refresh_token_hash=o1_id.hex * 2, expires_at=exp
                ),
                AuthSession(
                    id=v_sess, user_id=v_id, refresh_token_hash=v_id.hex * 2, expires_at=exp
                ),
                AuthSession(
                    id=o2_sess, user_id=o2_id, refresh_token_hash=o2_id.hex * 2, expires_at=exp
                ),
            ]
        )
        caps_prices = {
            "supports_prices": True,
            "supports_fx": False,
            "supports_historical_backfill": True,
            "supported_asset_groups": ["equity"],
            "supported_intervals": ["1D"],
            "supported_price_types": ["EOD_CLOSE"],
            "max_batch_symbols": 50,
            "max_lookback_days": 365,
        }
        p_auth = DataProvider(
            code=auth_code,
            name="A24 Auth Provider",
            category="free_trial",
            base_url="https://internal-secret-host.example.com",
            requires_auth=True,
            is_enabled=True,
            rate_limit_rpm=60,
            circuit_state="closed",
            capabilities_json=caps_prices,
            notes="internal operator notes",
        )
        p_pub = DataProvider(
            code=pub_code,
            name="A24 Public Provider",
            category="free",
            base_url="https://public.example.com",
            requires_auth=False,
            is_enabled=True,
            rate_limit_rpm=60,
            circuit_state="closed",
            capabilities_json=caps_prices,
        )
        p_dis = DataProvider(
            code=dis_code,
            name="A24 Disabled Provider",
            category="free",
            requires_auth=False,
            is_enabled=False,
            rate_limit_rpm=60,
            circuit_state="closed",
            capabilities_json=caps_prices,
        )
        cat = AssetCategory(
            code=f"IN_EQ_A24_{o1_id.hex[:6]}",
            name="Indian Equity A24",
            asset_group="equity",
            default_allows_fractional=False,
            default_quantity_scale=0,
            default_valuation_basis="market_close",
            default_stale_hours=24,
        )
        s.add_all([p_auth, p_pub, p_dis, cat])
        await s.flush()

        inst = FinancialInstrument(
            category_id=cat.id,
            canonical_symbol=f"RELIANCE_{o1_id.hex[:6]}",
            name="Reliance A24",
            exchange_code="NSE",
            currency="INR",
            country_code="IN",
            allows_fractional=False,
            quantity_scale=0,
            valuation_basis="market_close",
        )
        s.add(inst)
        await s.flush()
        s.add(
            InstrumentIdentifier(
                instrument_id=inst.id,
                id_type="nse_symbol",
                id_value=f"REL_{o1_id.hex[:6]}",
                effective_from=date(2020, 1, 1),
            )
        )
        await s.commit()

    def _hdr(uid: UUID, role: str, sid: UUID) -> dict[str, str]:
        tok, _ = create_access_token(
            user_id=uid, session_id=sid, role=role, secret_key=TEST_JWT_SECRET
        )
        return {"Authorization": f"Bearer {tok}"}

    return {
        "o1_hdr": _hdr(o1_id, "owner", o1_sess),
        "v_hdr": _hdr(v_id, "viewer", v_sess),
        "o2_hdr": _hdr(o2_id, "owner", o2_sess),
        "o1_id": o1_id,
        "o2_id": o2_id,
        "p_auth_id": p_auth.id,
        "auth_code": auth_code,
        "pub_code": pub_code,
        "dis_code": dis_code,
        "inst_id": inst.id,
    }


async def test_a24_startup_keyring_validation_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main_mod

    init_called = False
    orig_init_db = main_mod.init_db

    def _spy_init_db(cfg):
        nonlocal init_called
        init_called = True
        return orig_init_db(cfg)

    monkeypatch.setattr(main_mod, "init_db", _spy_init_db)

    raw_secret_json = json.dumps({"1": "not-a-valid-fernet-key"})
    bad_settings = make_test_settings()
    bad_settings.provider_keyring_keys_json = SecretStr(raw_secret_json)
    assert "not-a-valid-fernet-key" not in repr(bad_settings)
    assert "not-a-valid-fernet-key" not in str(bad_settings)

    bad_app = create_app(settings=bad_settings)
    with pytest.raises(ValueError):
        async with bad_app.router.lifespan_context(bad_app):
            pass
    assert init_called is False


async def test_a24_provider_rbac_concurrent_credential_rotation_and_fallback_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_a24_context(db_engine)
    o1_hdr = ctx["o1_hdr"]
    v_hdr = ctx["v_hdr"]
    o2_hdr = ctx["o2_hdr"]
    o1_id = ctx["o1_id"]
    p_auth_id = ctx["p_auth_id"]
    auth_code = str(ctx["auth_code"])
    pub_code = str(ctx["pub_code"])
    assert isinstance(o1_hdr, dict)
    assert isinstance(v_hdr, dict)
    assert isinstance(o2_hdr, dict)
    assert isinstance(o1_id, UUID)
    assert isinstance(p_auth_id, UUID)

    app = create_app(settings=make_test_settings())
    async with app.router.lifespan_context(app):
        # Seed a system credential for p_auth_id
        sys_key = "SYSTEM_FALLBACK_KEY_1234"
        keyring: KeyringSecretCipher = app.state.provider_keyring
        sys_ct, sys_ver = keyring.encrypt(sys_key)
        factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as s:
            s.add(
                MarketDataProviderCredential(
                    provider_id=p_auth_id,
                    scope_type="system",
                    user_id=None,
                    encrypted_secret=sys_ct,
                    credential_version=1,
                    encryption_key_version=sys_ver,
                )
            )
            await s.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Unauthenticated -> 401
            assert (await client.get(f"{_PREFIX}/providers")).status_code == 401
            assert (await client.get(f"{_PREFIX}/sync-runs")).status_code == 401

            # 2. Viewer RBAC & non-disclosure: viewer sees None for system_credential_status
            #    and effective_auth_state when requires_auth=True; base_url/notes/secrets omitted.
            r_v_auth = await client.get(f"{_PREFIX}/providers/{auth_code}", headers=v_hdr)
            assert r_v_auth.status_code == 200
            v_data = r_v_auth.json()["data"]
            assert v_data["system_credential_status"] is None
            assert v_data["effective_auth_state"] is None
            assert "base_url" not in v_data
            assert "notes" not in v_data

            r_v_pub = await client.get(f"{_PREFIX}/providers/{pub_code}", headers=v_hdr)
            assert r_v_pub.status_code == 200
            assert r_v_pub.json()["data"]["effective_auth_state"] == "not_required"

            # Viewer cannot rotate/delete credentials or trigger sync
            assert (
                await client.put(
                    f"{_PREFIX}/providers/{auth_code}/credentials",
                    headers=v_hdr,
                    json={"api_key": "VIEWER_TRY_KEY"},
                )
            ).status_code == 403
            assert (
                await client.delete(
                    f"{_PREFIX}/providers/{auth_code}/credentials", headers=v_hdr
                )
            ).status_code == 403

            # Owner sees system_fallback before adding BYOK
            r_o1 = await client.get(f"{_PREFIX}/providers/{auth_code}", headers=o1_hdr)
            assert r_o1.status_code == 200
            assert r_o1.json()["data"]["system_credential_status"] == "valid"
            assert r_o1.json()["data"]["effective_auth_state"] == "system_fallback"

            # Public provider rejects credential rotation
            assert (
                await client.put(
                    f"{_PREFIX}/providers/{pub_code}/credentials",
                    headers=o1_hdr,
                    json={"api_key": "NOT_NEEDED_KEY"},
                )
            ).status_code == 422

            # 3. Concurrent BYOK credential rotations serialize cleanly & never leak secrets
            r_rot1, r_rot2, r_rot3 = await asyncio.gather(
                client.put(
                    f"{_PREFIX}/providers/{auth_code}/credentials",
                    headers=o1_hdr,
                    json={"api_key": "BYOK_SECRET_ALPHA"},
                ),
                client.put(
                    f"{_PREFIX}/providers/{auth_code}/credentials",
                    headers=o1_hdr,
                    json={"api_key": "BYOK_SECRET_BETA"},
                ),
                client.put(
                    f"{_PREFIX}/providers/{auth_code}/credentials",
                    headers=o1_hdr,
                    json={"api_key": "BYOK_SECRET_GAMMA"},
                ),
            )
            assert {r_rot1.status_code, r_rot2.status_code, r_rot3.status_code} == {200}
            versions = sorted(
                [
                    r_rot1.json()["data"]["credential_version"],
                    r_rot2.json()["data"]["credential_version"],
                    r_rot3.json()["data"]["credential_version"],
                ]
            )
            assert versions == [1, 2, 3]
            for resp in (r_rot1, r_rot2, r_rot3):
                assert "BYOK_SECRET" not in resp.text

            # Owner 2 still sees system_fallback (Owner 1's BYOK is isolated)
            r_o2 = await client.get(f"{_PREFIX}/providers/{auth_code}", headers=o2_hdr)
            assert r_o2.json()["data"]["user_credential_status"] == "none"
            assert r_o2.json()["data"]["effective_auth_state"] == "system_fallback"

            # Mark Owner 1's active BYOK invalid -> blocks system fallback
            async with factory() as s:
                c = (
                    await s.execute(
                        select(MarketDataProviderCredential).where(
                            MarketDataProviderCredential.provider_id == p_auth_id,
                            MarketDataProviderCredential.user_id == o1_id,
                            MarketDataProviderCredential.is_active.is_(True),
                        )
                    )
                ).scalar_one()
                c.auth_status = "invalid"
                await s.commit()

            r_blk = await client.get(f"{_PREFIX}/providers/{auth_code}", headers=o1_hdr)
            assert r_blk.json()["data"]["user_credential_status"] == "invalid"
            assert r_blk.json()["data"]["effective_auth_state"] == "blocked_invalid_user_cred"

            # Rotate from invalid -> version 4 & valid user_byok
            r_fix = await client.put(
                f"{_PREFIX}/providers/{auth_code}/credentials",
                headers=o1_hdr,
                json={"api_key": "BYOK_SECRET_DELTA"},
            )
            assert r_fix.status_code == 200
            assert r_fix.json()["data"]["credential_version"] == 4

            # Deactivate BYOK -> restores system_fallback
            r_del = await client.delete(
                f"{_PREFIX}/providers/{auth_code}/credentials", headers=o1_hdr
            )
            assert r_del.status_code == 200
            r_after_del = await client.get(f"{_PREFIX}/providers/{auth_code}", headers=o1_hdr)
            assert r_after_del.json()["data"]["effective_auth_state"] == "system_fallback"


async def test_a24_sync_api_validation_redaction_idempotency_and_failed_run_discoverability_pg(
    db_engine: AsyncEngine,
) -> None:
    ctx = await _seed_a24_context(db_engine)
    o1_hdr = ctx["o1_hdr"]
    v_hdr = ctx["v_hdr"]
    o2_hdr = ctx["o2_hdr"]
    auth_code = str(ctx["auth_code"])
    pub_code = str(ctx["pub_code"])
    dis_code = str(ctx["dis_code"])
    inst_id = ctx["inst_id"]
    assert isinstance(o1_hdr, dict)
    assert isinstance(v_hdr, dict)
    assert isinstance(o2_hdr, dict)
    assert isinstance(inst_id, UUID)

    app = create_app(settings=make_test_settings())
    async with app.router.lifespan_context(app):
        adapter_ok = _ApiFakeAdapter(provider_code=pub_code)
        adapter_secret_err = _ApiFakeAdapter(
            provider_code=auth_code,
            secret_error=(
                "Upstream failed at https://api.vendor.com/v1/eod?api_key=RAW_SECRET_999 "
                "with Authorization: Bearer SUPER_BEARER_888"
            ),
        )
        app.state.market_data_adapter_registry.register(adapter_ok)
        app.state.market_data_adapter_registry.register(adapter_secret_err)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Validation matrix
            assert (
                await client.post(
                    f"{_PREFIX}/providers/{pub_code}/sync",
                    headers=v_hdr,
                    json={
                        "run_type": "PRICES",
                        "instrument_ids": [str(inst_id)],
                        "from_date": "2025-05-01",
                        "to_date": "2025-05-01",
                    },
                )
            ).status_code == 403

            # PRICES with fx_pairs -> 422; FX_RATES with instrument_ids -> 422; from > to -> 422
            for bad_payload in [
                {
                    "run_type": "PRICES",
                    "instrument_ids": [str(inst_id)],
                    "fx_pairs": [["USD", "INR"]],
                    "from_date": "2025-05-01",
                    "to_date": "2025-05-01",
                },
                {
                    "run_type": "FX_RATES",
                    "instrument_ids": [str(inst_id)],
                    "fx_pairs": [["USD", "INR"]],
                    "from_date": "2025-05-01",
                    "to_date": "2025-05-01",
                },
                {
                    "run_type": "PRICES",
                    "instrument_ids": [str(inst_id)],
                    "from_date": "2025-05-10",
                    "to_date": "2025-05-01",
                },
            ]:
                assert (
                    await client.post(
                        f"{_PREFIX}/providers/{pub_code}/sync",
                        headers=o1_hdr,
                        json=bad_payload,
                    )
                ).status_code == 422

            # Disabled provider & unregistered adapter -> 422; unknown provider -> 404
            assert (
                await client.post(
                    f"{_PREFIX}/providers/{dis_code}/sync",
                    headers=o1_hdr,
                    json={
                        "run_type": "PRICES",
                        "instrument_ids": [str(inst_id)],
                        "from_date": "2025-05-01",
                        "to_date": "2025-05-01",
                    },
                )
            ).status_code == 422
            assert (
                await client.post(
                    f"{_PREFIX}/providers/nonexistent_prov/sync",
                    headers=o1_hdr,
                    json={
                        "run_type": "PRICES",
                        "instrument_ids": [str(inst_id)],
                        "from_date": "2025-05-01",
                        "to_date": "2025-05-01",
                    },
                )
            ).status_code == 404

            # Unsupported FX_RATES capability -> 422
            assert (
                await client.post(
                    f"{_PREFIX}/providers/{pub_code}/sync",
                    headers=o1_hdr,
                    json={
                        "run_type": "FX_RATES",
                        "fx_pairs": [["USD", "INR"]],
                        "from_date": "2025-05-01",
                        "to_date": "2025-05-01",
                    },
                )
            ).status_code == 422

            # 2. Successful sync + Idempotency-Key replay (200) + mismatch (409)
            sync_body = {
                "run_type": "PRICES",
                "instrument_ids": [str(inst_id)],
                "from_date": "2025-05-01",
                "to_date": "2025-05-01",
            }
            r_sync = await client.post(
                f"{_PREFIX}/providers/{pub_code}/sync",
                headers={**o1_hdr, "Idempotency-Key": "a24-sync-1"},
                json=sync_body,
            )
            assert r_sync.status_code == 200
            run_data = r_sync.json()["data"]
            assert run_data["status"] == "COMPLETED"
            assert run_data["ingested_count"] == 1
            run_id = run_data["sync_run_id"]

            r_replay = await client.post(
                f"{_PREFIX}/providers/{pub_code}/sync",
                headers={**o1_hdr, "Idempotency-Key": "a24-sync-1"},
                json=sync_body,
            )
            assert r_replay.status_code == 200
            assert r_replay.json()["data"]["idempotent_replay"] is True
            assert r_replay.json()["data"]["sync_run_id"] == run_id

            r_conflict = await client.post(
                f"{_PREFIX}/providers/{pub_code}/sync",
                headers={**o1_hdr, "Idempotency-Key": "a24-sync-1"},
                json={**sync_body, "to_date": "2025-05-02"},
            )
            assert r_conflict.status_code == 409

            # 3. Failed transient sync returns HTTP 502, preserves sync_run_id in error.details,
            #    and redacts secrets in HTTP + DB
            await client.put(
                f"{_PREFIX}/providers/{auth_code}/credentials",
                headers=o1_hdr,
                json={"api_key": "BYOK_KEY_FOR_FAIL_TEST"},
            )
            r_fail = await client.post(
                f"{_PREFIX}/providers/{auth_code}/sync",
                headers=o1_hdr,
                json=sync_body,
            )
            assert r_fail.status_code == 502
            assert "RAW_SECRET_999" not in r_fail.text
            assert "SUPER_BEARER_888" not in r_fail.text
            assert "api.vendor.com" not in r_fail.text
            fail_details = r_fail.json()["error"]["details"]
            failed_run_id = fail_details["sync_run_id"]
            assert fail_details["status"] == "FAILED"

            # Client can discover the failed run via GET /sync-runs/{sync_run_id}
            r_fail_read = await client.get(
                f"{_PREFIX}/sync-runs/{failed_run_id}", headers=o1_hdr
            )
            assert r_fail_read.status_code == 200
            assert r_fail_read.json()["data"]["status"] == "FAILED"
            assert "RAW_SECRET_999" not in r_fail_read.text
            assert "SUPER_BEARER_888" not in r_fail_read.text
            assert "api.vendor.com" not in r_fail_read.text

            # 4. Ownership isolation on /sync-runs & deterministic filtering
            assert (
                await client.get(f"{_PREFIX}/sync-runs/{run_id}", headers=o2_hdr)
            ).status_code == 404
            r_o2_list = await client.get(f"{_PREFIX}/sync-runs", headers=o2_hdr)
            assert r_o2_list.status_code == 200
            assert r_o2_list.json()["data"] == []

            r_o1_list = await client.get(
                f"{_PREFIX}/sync-runs?provider_code={pub_code}&status=COMPLETED",
                headers=o1_hdr,
            )
            assert r_o1_list.status_code == 200
            assert len(r_o1_list.json()["data"]) == 1
            assert (
                await client.get(
                    f"{_PREFIX}/sync-runs?from_date=2025-12-31&to_date=2025-01-01",
                    headers=o1_hdr,
                )
            ).status_code == 422
            assert (
                await client.get(
                    f"{_PREFIX}/sync-runs?provider_code=unknown_code",
                    headers=o1_hdr,
                )
            ).status_code == 404

    # Confirm persisted DB error_summary is also sanitized
    factory = async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        db_fail = (
            await s.execute(select(MarketDataSyncRun).where(MarketDataSyncRun.id == UUID(failed_run_id)))
        ).scalar_one()
        assert db_fail.error_summary is not None
        assert "RAW_SECRET_999" not in db_fail.error_summary
        assert "SUPER_BEARER_888" not in db_fail.error_summary
        assert "api.vendor.com" not in db_fail.error_summary
