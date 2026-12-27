"""Shared FastAPI dependencies for auth, authorization, DB session, and encryption."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Settings, get_settings
from app.core.crypto import SecretCipher
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.security import decode_access_token
from app.db.models.user import AuthSession, User
from app.db.session import get_db_session

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedContext:
    user: User
    session: AuthSession


def get_app_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def get_secret_cipher(settings: Settings = Depends(get_app_settings)) -> SecretCipher:
    return SecretCipher(settings.encryption_master_key.get_secret_value())


async def get_auth_context(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: AsyncSession = Depends(get_db_session, scope="function"),
    settings: Settings = Depends(get_app_settings),
) -> AuthenticatedContext:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AuthenticationError("Authentication required.")

    payload = decode_access_token(
        credentials.credentials,
        secret_key=settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )
    try:
        user_id = UUID(payload["sub"])
        session_id = UUID(payload["sid"])
    except (KeyError, ValueError) as exc:
        raise AuthenticationError("Malformed token identifiers.") from exc

    session = (
        await db.execute(
            select(AuthSession).where(AuthSession.id == session_id, AuthSession.user_id == user_id)
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if session is None or session.revoked_at is not None or session.expires_at <= now:
        raise AuthenticationError("Session is invalid or revoked.")

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("User account is inactive or missing.")

    return AuthenticatedContext(user=user, session=session)


async def require_owner(
    ctx: AuthenticatedContext = Depends(get_auth_context),
) -> AuthenticatedContext:
    if ctx.user.role != "owner":
        raise AuthorizationError("Owner privileges are required for this action.")
    return ctx
