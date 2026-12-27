"""Authentication and server-side session service (Argon2id + rotated refresh tokens)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Settings
from app.core.audit import append_audit_event
from app.core.exceptions import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.security import (
    create_access_token,
    generate_refresh_token,
    hash_password,
    hash_token,
    needs_password_rehash,
    verify_password,
)
from app.db.models.user import AuthSession, User, UserSettings

# Fixed 64-bit key for PostgreSQL transactional advisory lock serializing initial-owner bootstrap.
# Distinct from _AUDIT_LOCK_KEY (724910202602); always acquired BEFORE audit appends to avoid deadlock.
_BOOTSTRAP_LOCK_KEY = 724910202601


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    access_expires_at: datetime
    refresh_token: str
    refresh_expires_at: datetime
    session_id: UUID
    user: User


async def bootstrap_owner(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    display_name: str,
    password: str,
    client_label: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    """Create the single initial owner account (disabled once any user exists).

    Acquires a PostgreSQL transaction-level advisory lock before checking the user
    count so concurrent bootstrap requests cannot race and create multiple owners.
    """
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _BOOTSTRAP_LOCK_KEY})

    normalized_email = email.strip().lower()
    user_count = (await db.execute(select(func.count(User.id)))).scalar_one()
    if user_count > 0:
        await append_audit_event(
            db,
            event_type="auth.bootstrap_rejected",
            actor_type="security",
            action_metadata={"reason": "owner_already_exists"},
        )
        raise ConflictError("Initial owner account has already been bootstrapped.")

    try:
        pw_hash = hash_password(password)
    except ValueError as exc:
        raise ValidationDomainError(str(exc)) from exc

    user = User(
        email=normalized_email,
        display_name=display_name.strip(),
        password_hash=pw_hash,
        role="owner",
        is_active=True,
        last_login_at=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()

    db.add(UserSettings(user_id=user.id))
    pair = await _issue_session_tokens(
        db,
        settings,
        user=user,
        client_label=client_label or "bootstrap",
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await append_audit_event(
        db,
        event_type="auth.owner_bootstrapped",
        actor_type="user",
        actor_id=user.id,
        resource_type="user",
        resource_id=str(user.id),
        action_metadata={"role": user.role, "session_id": str(pair.session_id)},
    )
    return pair


async def authenticate_user(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    client_label: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> TokenPair:
    """Authenticate an existing active user and mint a new session token pair."""
    normalized_email = email.strip().lower()
    user = (await db.execute(select(User).where(User.email == normalized_email))).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        await append_audit_event(
            db,
            event_type="auth.login_failed",
            actor_type="security",
            actor_id=user.id if user is not None else None,
            action_metadata={"ip_address": ip_address},
        )
        raise AuthenticationError("Invalid email or password.")

    if needs_password_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = datetime.now(timezone.utc)

    pair = await _issue_session_tokens(
        db,
        settings,
        user=user,
        client_label=client_label,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await append_audit_event(
        db,
        event_type="auth.login_succeeded",
        actor_type="user",
        actor_id=user.id,
        resource_type="auth_session",
        resource_id=str(pair.session_id),
        action_metadata={"ip_address": ip_address, "client_label": client_label},
    )
    return pair


async def refresh_session(
    db: AsyncSession,
    settings: Settings,
    *,
    raw_refresh_token: str,
    ip_address: str | None = None,
) -> TokenPair:
    """Rotate refresh token strictly once; revoked/expired tokens fail closed."""
    token_hash = hash_token(raw_refresh_token)
    session = (
        await db.execute(
            select(AuthSession)
            .where(AuthSession.refresh_token_hash == token_hash)
            .with_for_update()
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)

    if session is None:
        await append_audit_event(
            db,
            event_type="auth.refresh_invalid",
            actor_type="security",
            action_metadata={"ip_address": ip_address},
        )
        raise AuthenticationError("Invalid refresh token.")

    if session.revoked_at is not None or session.expires_at <= now:
        await append_audit_event(
            db,
            event_type="auth.refresh_rejected",
            actor_type="security",
            actor_id=session.user_id,
            resource_type="auth_session",
            resource_id=str(session.id),
            action_metadata={"reason": "revoked_or_expired", "ip_address": ip_address},
        )
        raise AuthenticationError("Session has expired or been revoked.")

    user = (await db.execute(select(User).where(User.id == session.user_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        session.revoked_at = now
        session.revoke_reason = "user_inactive"
        raise AuthenticationError("User account is inactive.")

    # Rotate refresh token in-place so old refresh token cannot be replayed.
    new_raw_refresh, new_refresh_hash = generate_refresh_token()
    new_refresh_exp = now + timedelta(days=settings.refresh_token_expire_days)
    session.refresh_token_hash = new_refresh_hash
    session.last_used_at = now
    session.expires_at = new_refresh_exp

    access_token, access_exp = create_access_token(
        user_id=user.id,
        session_id=session.id,
        role=user.role,
        secret_key=settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm,
        expire_minutes=settings.access_token_expire_minutes,
    )
    await append_audit_event(
        db,
        event_type="auth.token_refreshed",
        actor_type="user",
        actor_id=user.id,
        resource_type="auth_session",
        resource_id=str(session.id),
        action_metadata={"ip_address": ip_address},
    )
    return TokenPair(
        access_token=access_token,
        access_expires_at=access_exp,
        refresh_token=new_raw_refresh,
        refresh_expires_at=new_refresh_exp,
        session_id=session.id,
        user=user,
    )


async def revoke_session(
    db: AsyncSession,
    *,
    user_id: UUID,
    session_id: UUID,
    reason: str = "user_logout",
) -> None:
    """Revoke an active session belonging to ``user_id``."""
    session = (
        await db.execute(
            select(AuthSession).where(AuthSession.id == session_id, AuthSession.user_id == user_id)
        )
    ).scalar_one_or_none()
    if session is None:
        raise NotFoundError("Session not found.")
    if session.revoked_at is None:
        session.revoked_at = datetime.now(timezone.utc)
        session.revoke_reason = reason
        await append_audit_event(
            db,
            event_type="auth.session_revoked",
            actor_type="user",
            actor_id=user_id,
            resource_type="auth_session",
            resource_id=str(session_id),
            action_metadata={"reason": reason},
        )


async def list_user_sessions(db: AsyncSession, *, user_id: UUID) -> list[AuthSession]:
    """Return sessions for ``user_id`` ordered newest first."""
    stmt = (
        select(AuthSession)
        .where(AuthSession.user_id == user_id)
        .order_by(AuthSession.created_at.desc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def _issue_session_tokens(
    db: AsyncSession,
    settings: Settings,
    *,
    user: User,
    client_label: str | None,
    ip_address: str | None,
    user_agent: str | None,
) -> TokenPair:
    now = datetime.now(timezone.utc)
    raw_refresh, refresh_hash = generate_refresh_token()
    refresh_exp = now + timedelta(days=settings.refresh_token_expire_days)
    session = AuthSession(
        user_id=user.id,
        refresh_token_hash=refresh_hash,
        client_label=client_label[:120] if client_label else None,
        ip_address=ip_address[:64] if ip_address else None,
        user_agent=user_agent[:255] if user_agent else None,
        created_at=now,
        last_used_at=now,
        expires_at=refresh_exp,
    )
    db.add(session)
    await db.flush()

    access_token, access_exp = create_access_token(
        user_id=user.id,
        session_id=session.id,
        role=user.role,
        secret_key=settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm,
        expire_minutes=settings.access_token_expire_minutes,
    )
    return TokenPair(
        access_token=access_token,
        access_expires_at=access_exp,
        refresh_token=raw_refresh,
        refresh_expires_at=refresh_exp,
        session_id=session.id,
        user=user,
    )
