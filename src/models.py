"""Domain models for SAP invoices, Tally vouchers, bank lines, links, and MIS."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class SapInvoice:
    document_no: str
    posting_date: str       # ISO YYYY-MM-DD
    due_date: Optional[str] # ISO YYYY-MM-DD
    document_type: str      # 'Sales' or 'Purchase'
    party_id: str
    party_name: str
    reference: str
    net_amount: float
    gst_amount: float
    gross_amount: float


@dataclass(frozen=True)
class TallyVoucher:
    voucher_no: str
    voucher_date: str       # ISO YYYY-MM-DD
    voucher_type: str       # 'Receipt', 'Payment', or 'Journal'
    party_ledger: str
    party_id: Optional[str]
    narration: str
    debit: float
    credit: float
    direction: str          # 'in' (Debit) or 'out' (Credit)
    amount: float


@dataclass(frozen=True)
class BankTransaction:
    txn_id: str
    txn_date: str           # ISO YYYY-MM-DD
    value_date: Optional[str]
    description: str
    ref_cheque_no: str
    debit: float
    credit: float
    direction: str          # 'in' (Credit) or 'out' (Debit)
    amount: float
    balance: float
    row_order: int


@dataclass(frozen=True)
class ReconciliationLink:
    match_id: str
    left_source: str        # 'sap' or 'tally'
    left_id: str
    right_source: str       # 'tally' or 'bank'
    right_id: str
    match_type: str         # 'exact', 'fuzzy', or 'review'
    confidence: float
    reason: str


@dataclass(frozen=True)
class ExceptionRecord:
    source: str             # 'sap', 'tally', or 'bank'
    record_id: str
    exception_type: str     # 'unmatched', 'duplicate', 'amount_mismatch', 'needs_review'
    note: str


@dataclass(frozen=True)
class StandardRecord:
    source: str             # 'sap', 'tally', or 'bank'
    source_id: str
    txn_date: str           # YYYY-MM-DD
    party_id: str
    direction: str          # 'in' or 'out'
    amount: float
    category: str
    reference: str
    flags: tuple[str, ...] = field(default_factory=tuple)
    rule_trace: dict[str, str] = field(default_factory=dict)
