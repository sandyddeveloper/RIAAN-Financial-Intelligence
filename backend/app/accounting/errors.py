"""Domain exceptions for the Portfolio Accounting Engine."""

from __future__ import annotations

from fastapi import status

from app.core.exceptions import ConflictError, RiaanError, ValidationDomainError


class AccountingError(RiaanError):
    """Base error for accounting domain invariant violations."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    error_code = "ACCOUNTING_ERROR"


class InvalidFinancialValueError(ValidationDomainError):
    error_code = "INVALID_FINANCIAL_VALUE"


class CurrencyMismatchError(AccountingError):
    error_code = "CURRENCY_MISMATCH"


class UnbalancedJournalError(AccountingError):
    error_code = "UNBALANCED_JOURNAL"


class DuplicateTransactionError(ConflictError):
    error_code = "DUPLICATE_TRANSACTION"


class InsufficientPositionError(AccountingError):
    error_code = "INSUFFICIENT_POSITION"


class ImmutableRecordError(ConflictError):
    error_code = "IMMUTABLE_LEDGER_RECORD"


class StaleCorporateActionPreviewError(ConflictError):
    error_code = "STALE_CORPORATE_ACTION_PREVIEW"


class MissingPositionSnapshotError(AccountingError):
    error_code = "MISSING_POSITION_SNAPSHOT"


class FeeJournalMismatchError(AccountingError):
    error_code = "FEE_JOURNAL_MISMATCH"


class SettlementDateUnconfirmedError(AccountingError):
    error_code = "SETTLEMENT_DATE_UNCONFIRMED"


class MissingPriceError(AccountingError):
    error_code = "MISSING_PRICE"


class PriceTypeConflictError(InvalidFinancialValueError):
    error_code = "PRICE_TYPE_CONFLICT"


class QuoteTieBreakConflictError(ConflictError):
    error_code = "QUOTE_TIE_BREAK_CONFLICT"


class PdfPasswordError(InvalidFinancialValueError):
    error_code = "PDF_PASSWORD_ERROR"


class ParquetIntegrityError(InvalidFinancialValueError):
    """Base error for Parquet generation integrity failures."""

    error_code = "PARQUET_INTEGRITY_ERROR"
    integrity_status = "INTEGRITY_ERROR"


class ParquetMissingFileError(ParquetIntegrityError):
    error_code = "PARQUET_MISSING_FILE"
    integrity_status = "MISSING_FILE"


class ParquetChecksumMismatchError(ParquetIntegrityError):
    error_code = "PARQUET_CHECKSUM_MISMATCH"
    integrity_status = "CHECKSUM_MISMATCH"


class ParquetSchemaMismatchError(ParquetIntegrityError):
    error_code = "PARQUET_SCHEMA_MISMATCH"
    integrity_status = "SCHEMA_MISMATCH"


class ParquetRowCountMismatchError(ParquetIntegrityError):
    error_code = "PARQUET_ROW_COUNT_MISMATCH"
    integrity_status = "ROW_COUNT_MISMATCH"


class ParquetIdentityMismatchError(ParquetIntegrityError):
    error_code = "PARQUET_IDENTITY_MISMATCH"
    integrity_status = "IDENTITY_MISMATCH"
