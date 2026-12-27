"""Authentication and session management endpoints."""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedContext, get_app_settings, get_auth_context
from app.config.settings import Settings
from app.core.exceptions import AuthenticationError
from app.core.responses import ApiResponse, ok
from app.db.session import get_db_session
from app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class _EmailInput(BaseModel):
    email: str = Field(min_length=5, max_length=255)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _EMAIL_RE.match(normalized):
            raise ValueError("Invalid email address format.")
        return normalized


class BootstrapRequest(_EmailInput):
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=10, max_length=128)
    client_label: str | None = Field(default="desktop", max_length=120)


class LoginRequest(_EmailInput):
    password: str = Field(min_length=1, max_length=128)
    client_label: str | None = Field(default="desktop", max_length=120)


class NativeRefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=256)


class UserSummary(BaseModel):
    id: UUID
    email: str
    display_name: str
    role: str
    is_active: bool
    last_login_at: datetime | None


class CookieAuthTokenOutput(BaseModel):
    """Response for cookie-based auth flows — NEVER exposes refresh_token in JSON."""

    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    session_id: UUID
    user: UserSummary


class NativeAuthTokenOutput(BaseModel):
    """Response for native desktop/mobile clients using OS-protected secure storage.

    Clients MUST store ``refresh_token`` in OS-backed secure storage
    (Keychain / Credential Manager / Secret Service / Android Keystore) — never plaintext.
    """

    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    refresh_token: str = Field(
        description="Single-use rotated refresh token; store exclusively in OS-protected secure storage."
    )
    refresh_expires_at: datetime
    token_storage_requirement: str = "os_secure_storage"
    session_id: UUID
    user: UserSummary


class SessionSummary(BaseModel):
    id: UUID
    client_label: str | None
    ip_address: str | None
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    is_current: bool


def _cookie_security_params(settings: Settings) -> tuple[bool, str]:
    """Return validated (secure, samesite) attributes, failing closed in production."""
    if settings.env == "production":
        if settings.cookie_secure is not True or settings.cookie_samesite != "strict":
            raise RuntimeError(
                "Insecure cookie configuration refused in production: "
                "require Secure=True, HttpOnly=True, SameSite=Strict."
            )
    return settings.cookie_secure, settings.cookie_samesite


def _set_refresh_cookie(response: Response, settings: Settings, pair: auth_service.TokenPair) -> None:
    secure, samesite = _cookie_security_params(settings)
    response.set_cookie(
        key=settings.refresh_cookie_name,
        value=pair.refresh_token,
        httponly=True,
        secure=secure,
        samesite=samesite,
        max_age=settings.refresh_token_expire_days * 86400,
        path=f"{settings.api_prefix}/auth",
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    secure, samesite = _cookie_security_params(settings)
    response.delete_cookie(
        key=settings.refresh_cookie_name,
        path=f"{settings.api_prefix}/auth",
        httponly=True,
        secure=secure,
        samesite=samesite,
    )


def _user_summary(user) -> UserSummary:
    return UserSummary(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        is_active=user.is_active,
        last_login_at=user.last_login_at,
    )


def _pair_to_cookie_output(pair: auth_service.TokenPair) -> CookieAuthTokenOutput:
    return CookieAuthTokenOutput(
        access_token=pair.access_token,
        expires_at=pair.access_expires_at,
        session_id=pair.session_id,
        user=_user_summary(pair.user),
    )


def _pair_to_native_output(pair: auth_service.TokenPair) -> NativeAuthTokenOutput:
    return NativeAuthTokenOutput(
        access_token=pair.access_token,
        expires_at=pair.access_expires_at,
        refresh_token=pair.refresh_token,
        refresh_expires_at=pair.refresh_expires_at,
        session_id=pair.session_id,
        user=_user_summary(pair.user),
    )


# ---------------------------------------------------------------------------
# Cookie-based authentication flow (HttpOnly cookie ONLY; refresh_token never in JSON)
# ---------------------------------------------------------------------------


@router.post("/bootstrap", response_model=ApiResponse[CookieAuthTokenOutput], status_code=status.HTTP_201_CREATED)
async def bootstrap(
    payload: BootstrapRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[CookieAuthTokenOutput]:
    """Create initial owner account and issue refresh token exclusively via HttpOnly cookie."""
    pair = await auth_service.bootstrap_owner(
        db,
        settings,
        email=payload.email,
        display_name=payload.display_name,
        password=payload.password,
        client_label=payload.client_label,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    _set_refresh_cookie(response, settings, pair)
    return ok(_pair_to_cookie_output(pair))


@router.post("/login", response_model=ApiResponse[CookieAuthTokenOutput])
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[CookieAuthTokenOutput]:
    """Authenticate and issue refresh token exclusively via HttpOnly cookie."""
    pair = await auth_service.authenticate_user(
        db,
        settings,
        email=payload.email,
        password=payload.password,
        client_label=payload.client_label,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    _set_refresh_cookie(response, settings, pair)
    return ok(_pair_to_cookie_output(pair))


@router.post("/refresh", response_model=ApiResponse[CookieAuthTokenOutput])
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[CookieAuthTokenOutput]:
    """Rotate refresh token strictly from the HttpOnly cookie (never accepts or returns JSON refresh token)."""
    raw_token = request.cookies.get(settings.refresh_cookie_name)
    if not raw_token:
        raise AuthenticationError("Refresh cookie is required.")
    pair = await auth_service.refresh_session(
        db,
        settings,
        raw_refresh_token=raw_token,
        ip_address=request.client.host if request.client else None,
    )
    _set_refresh_cookie(response, settings, pair)
    return ok(_pair_to_cookie_output(pair))


@router.post("/logout", response_model=ApiResponse[dict])
async def logout(
    response: Response,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[dict]:
    """Revoke current session and clear the HttpOnly refresh cookie."""
    await auth_service.revoke_session(db, user_id=ctx.user.id, session_id=ctx.session.id, reason="user_logout")
    _clear_refresh_cookie(response, settings)
    return ok({"revoked": True, "session_id": str(ctx.session.id)})


# ---------------------------------------------------------------------------
# Native desktop / mobile authentication flow (JSON tokens ONLY; ZERO cookies set)
# ---------------------------------------------------------------------------


@router.post(
    "/native/bootstrap",
    response_model=ApiResponse[NativeAuthTokenOutput],
    status_code=status.HTTP_201_CREATED,
)
async def native_bootstrap(
    payload: BootstrapRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[NativeAuthTokenOutput]:
    """Create initial owner account for native desktop/mobile client (no cookies set)."""
    pair = await auth_service.bootstrap_owner(
        db,
        settings,
        email=payload.email,
        display_name=payload.display_name,
        password=payload.password,
        client_label=payload.client_label,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return ok(_pair_to_native_output(pair))


@router.post("/native/login", response_model=ApiResponse[NativeAuthTokenOutput])
async def native_login(
    payload: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[NativeAuthTokenOutput]:
    """Authenticate a native desktop/mobile client (store refresh_token in OS secure storage)."""
    pair = await auth_service.authenticate_user(
        db,
        settings,
        email=payload.email,
        password=payload.password,
        client_label=payload.client_label,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return ok(_pair_to_native_output(pair))


@router.post("/native/refresh", response_model=ApiResponse[NativeAuthTokenOutput])
async def native_refresh(
    payload: NativeRefreshRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> ApiResponse[NativeAuthTokenOutput]:
    """Rotate single-use refresh token supplied in JSON body (cookies are strictly ignored)."""
    pair = await auth_service.refresh_session(
        db,
        settings,
        raw_refresh_token=payload.refresh_token,
        ip_address=request.client.host if request.client else None,
    )
    return ok(_pair_to_native_output(pair))


@router.post("/native/logout", response_model=ApiResponse[dict])
async def native_logout(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[dict]:
    """Revoke current native session server-side (client must erase token from OS secure storage)."""
    await auth_service.revoke_session(db, user_id=ctx.user.id, session_id=ctx.session.id, reason="user_logout")
    return ok({"revoked": True, "session_id": str(ctx.session.id)})


@router.get("/me", response_model=ApiResponse[UserSummary])
async def me(ctx: AuthenticatedContext = Depends(get_auth_context)) -> ApiResponse[UserSummary]:
    """Return currently authenticated user profile."""
    return ok(
        UserSummary(
            id=ctx.user.id,
            email=ctx.user.email,
            display_name=ctx.user.display_name,
            role=ctx.user.role,
            is_active=ctx.user.is_active,
            last_login_at=ctx.user.last_login_at,
        )
    )


@router.get("/sessions", response_model=ApiResponse[list[SessionSummary]])
async def sessions(
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[list[SessionSummary]]:
    """List server-side sessions for the authenticated user."""
    rows = await auth_service.list_user_sessions(db, user_id=ctx.user.id)
    return ok(
        [
            SessionSummary(
                id=row.id,
                client_label=row.client_label,
                ip_address=row.ip_address,
                created_at=row.created_at,
                last_used_at=row.last_used_at,
                expires_at=row.expires_at,
                revoked_at=row.revoked_at,
                is_current=row.id == ctx.session.id,
            )
            for row in rows
        ]
    )


@router.delete("/sessions/{session_id}", response_model=ApiResponse[dict])
async def revoke_specific_session(
    session_id: UUID,
    ctx: AuthenticatedContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db_session, scope="function"),
) -> ApiResponse[dict]:
    """Revoke a specific active session owned by the caller."""
    await auth_service.revoke_session(db, user_id=ctx.user.id, session_id=session_id, reason="manual_revoke")
    return ok({"revoked": True, "session_id": str(session_id)})
