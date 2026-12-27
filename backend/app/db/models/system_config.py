"""System configuration key-value store with optional encrypted secret storage."""

from __future__ import annotations

from sqlalchemy import Boolean, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UtcTimestampMixin


class SystemConfig(Base, UtcTimestampMixin):
    """Application-level settings stored in PostgreSQL.

    When ``is_secret`` is True, ``value_text`` stores Fernet ciphertext only — never plaintext.
    """

    __tablename__ = "system_config"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value_text: Mapped[str] = mapped_column(Text, nullable=False)
    is_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
