"""Strict Pydantic schemas for the RIAAN accounting API layer."""

from app.accounting.schemas.accounts import (
    AccountOutput,
    CreateAccountRequest,
    InstrumentOutput,
)
from app.accounting.schemas.common import StrictDecimal, StrictRequestModel
from app.accounting.schemas.corporate_actions import (
    AmendCorporateActionRequest,
    ApplyCorporateActionRequest,
    ApproveCorporateActionRequest,
    CorporateActionApplicationOutput,
    CorporateActionOutput,
    CreateCorporateActionRequest,
    PreviewCorporateActionRequest,
    ReverseCorporateActionRequest,
    SupersedeCorporateActionRequest,
)
from app.accounting.schemas.portfolios import (
    CreatePortfolioRequest,
    PortfolioOutput,
    UpdatePortfolioRequest,
)
from app.accounting.schemas.projections import (
    CashBalanceOutput,
    ExternalImportOutput,
    PortfolioValuationOutput,
    PositionSnapshotOutput,
    ReconciliationRecordOutput,
)
from app.accounting.schemas.transactions import (
    FeeRequest,
    JournalLegRequest,
    PostTransactionRequest,
    PreviewLegOutput,
    ReverseTransactionRequest,
    TransactionDetailOutput,
    TransactionEntryOutput,
    TransactionFeeOutput,
    TransactionOutput,
    TransactionPreviewOutput,
)

__all__ = [
    "AccountOutput",
    "AmendCorporateActionRequest",
    "ApplyCorporateActionRequest",
    "ApproveCorporateActionRequest",
    "CashBalanceOutput",
    "CorporateActionApplicationOutput",
    "CorporateActionOutput",
    "CreateAccountRequest",
    "CreateCorporateActionRequest",
    "CreatePortfolioRequest",
    "ExternalImportOutput",
    "FeeRequest",
    "InstrumentOutput",
    "JournalLegRequest",
    "PortfolioOutput",
    "PortfolioValuationOutput",
    "PositionSnapshotOutput",
    "PostTransactionRequest",
    "PreviewCorporateActionRequest",
    "PreviewLegOutput",
    "ReconciliationRecordOutput",
    "ReverseCorporateActionRequest",
    "ReverseTransactionRequest",
    "StrictDecimal",
    "StrictRequestModel",
    "SupersedeCorporateActionRequest",
    "TransactionDetailOutput",
    "TransactionEntryOutput",
    "TransactionFeeOutput",
    "TransactionOutput",
    "TransactionPreviewOutput",
    "UpdatePortfolioRequest",
]
