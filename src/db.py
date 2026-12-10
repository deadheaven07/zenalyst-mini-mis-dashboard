"""SQLite database manager: schema, indexes, and idempotent upserts."""

from pathlib import Path
import sqlite3
from typing import Iterable

from .models import (
    BankTransaction,
    ExceptionRecord,
    ReconciliationLink,
    SapInvoice,
    StandardRecord,
    TallyVoucher,
)


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS parties (
    party_id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    party_type TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS party_aliases (
    alias_name TEXT PRIMARY KEY,
    party_id TEXT NOT NULL REFERENCES parties(party_id),
    source TEXT NOT NULL,
    match_score REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sap_invoices (
    document_no TEXT PRIMARY KEY,
    posting_date TEXT NOT NULL,
    due_date TEXT,
    document_type TEXT NOT NULL,
    party_id TEXT NOT NULL REFERENCES parties(party_id),
    party_name TEXT NOT NULL,
    reference TEXT,
    net_amount REAL NOT NULL,
    gst_amount REAL NOT NULL,
    gross_amount REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tally_vouchers (
    voucher_no TEXT PRIMARY KEY,
    voucher_date TEXT NOT NULL,
    voucher_type TEXT NOT NULL,
    party_ledger TEXT,
    party_id TEXT REFERENCES parties(party_id),
    narration TEXT,
    debit REAL NOT NULL DEFAULT 0,
    credit REAL NOT NULL DEFAULT 0,
    direction TEXT NOT NULL,
    amount REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bank_transactions (
    txn_id TEXT PRIMARY KEY,
    txn_date TEXT NOT NULL,
    value_date TEXT,
    description TEXT,
    ref_cheque_no TEXT,
    debit REAL NOT NULL DEFAULT 0,
    credit REAL NOT NULL DEFAULT 0,
    direction TEXT NOT NULL,
    amount REAL NOT NULL,
    balance REAL NOT NULL,
    row_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS opening_balances (
    as_of TEXT PRIMARY KEY,
    tally_opening REAL NOT NULL,
    bank_opening REAL NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS reconciliation_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id TEXT NOT NULL,
    left_source TEXT NOT NULL,
    left_id TEXT NOT NULL,
    right_source TEXT NOT NULL,
    right_id TEXT NOT NULL,
    match_type TEXT NOT NULL,
    confidence REAL NOT NULL,
    reason TEXT NOT NULL,
    UNIQUE(left_source, left_id, right_source, right_id)
);

CREATE TABLE IF NOT EXISTS exceptions (
    source TEXT NOT NULL,
    record_id TEXT NOT NULL,
    exception_type TEXT NOT NULL,
    note TEXT NOT NULL,
    PRIMARY KEY (source, record_id)
);

CREATE TABLE IF NOT EXISTS rule_sets (
    rule_hash TEXT PRIMARY KEY,
    rules_text TEXT NOT NULL,
    compiled_json TEXT NOT NULL,
    ambiguities_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS standard_records (
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    txn_date TEXT NOT NULL,
    party_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    amount REAL NOT NULL,
    category TEXT NOT NULL,
    reference TEXT NOT NULL,
    flags TEXT NOT NULL,
    rule_hash TEXT NOT NULL REFERENCES rule_sets(rule_hash),
    rule_trace TEXT NOT NULL,
    PRIMARY KEY (source, source_id)
);

CREATE INDEX IF NOT EXISTS idx_sap_date_type ON sap_invoices(posting_date, document_type);
CREATE INDEX IF NOT EXISTS idx_sap_party ON sap_invoices(party_id);
CREATE INDEX IF NOT EXISTS idx_sap_ref ON sap_invoices(reference);

CREATE INDEX IF NOT EXISTS idx_tally_date_type ON tally_vouchers(voucher_date, voucher_type);
CREATE INDEX IF NOT EXISTS idx_tally_party_amt ON tally_vouchers(party_id, direction, amount);

CREATE INDEX IF NOT EXISTS idx_bank_date_amt ON bank_transactions(txn_date, direction, amount);
CREATE INDEX IF NOT EXISTS idx_links_left ON reconciliation_links(left_source, left_id);
CREATE INDEX IF NOT EXISTS idx_links_right ON reconciliation_links(right_source, right_id);
CREATE INDEX IF NOT EXISTS idx_std_rule ON standard_records(rule_hash, txn_date);
"""


class DatabaseManager:
    """Manages SQLite connection, schema initialization, and idempotent persistence."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def upsert_parties(self, rows: Iterable[tuple[str, str, str, str]]) -> None:
        self.conn.executemany(
            """
            INSERT INTO parties (party_id, canonical_name, normalized_name, party_type)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(party_id) DO UPDATE SET
                canonical_name = excluded.canonical_name,
                normalized_name = excluded.normalized_name,
                party_type = excluded.party_type
            """,
            rows,
        )
        self.conn.commit()

    def upsert_party_aliases(self, rows: Iterable[tuple[str, str, str, float]]) -> None:
        self.conn.executemany(
            """
            INSERT INTO party_aliases (alias_name, party_id, source, match_score)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(alias_name) DO UPDATE SET
                party_id = excluded.party_id,
                source = excluded.source,
                match_score = excluded.match_score
            """,
            rows,
        )
        self.conn.commit()

    def upsert_sap_invoices(self, invoices: Iterable[SapInvoice]) -> None:
        self.conn.executemany(
            """
            INSERT INTO sap_invoices (
                document_no, posting_date, due_date, document_type,
                party_id, party_name, reference, net_amount, gst_amount, gross_amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document_no) DO UPDATE SET
                posting_date = excluded.posting_date,
                due_date = excluded.due_date,
                document_type = excluded.document_type,
                party_id = excluded.party_id,
                party_name = excluded.party_name,
                reference = excluded.reference,
                net_amount = excluded.net_amount,
                gst_amount = excluded.gst_amount,
                gross_amount = excluded.gross_amount
            """,
            [
                (
                    inv.document_no, inv.posting_date, inv.due_date, inv.document_type,
                    inv.party_id, inv.party_name, inv.reference,
                    inv.net_amount, inv.gst_amount, inv.gross_amount,
                )
                for inv in invoices
            ],
        )
        self.conn.commit()

    def upsert_tally_vouchers(self, vouchers: Iterable[TallyVoucher]) -> None:
        self.conn.executemany(
            """
            INSERT INTO tally_vouchers (
                voucher_no, voucher_date, voucher_type, party_ledger, party_id,
                narration, debit, credit, direction, amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(voucher_no) DO UPDATE SET
                voucher_date = excluded.voucher_date,
                voucher_type = excluded.voucher_type,
                party_ledger = excluded.party_ledger,
                party_id = excluded.party_id,
                narration = excluded.narration,
                debit = excluded.debit,
                credit = excluded.credit,
                direction = excluded.direction,
                amount = excluded.amount
            """,
            [
                (
                    v.voucher_no, v.voucher_date, v.voucher_type, v.party_ledger, v.party_id,
                    v.narration, v.debit, v.credit, v.direction, v.amount,
                )
                for v in vouchers
            ],
        )
        self.conn.commit()

    def upsert_bank_transactions(self, txns: Iterable[BankTransaction]) -> None:
        self.conn.executemany(
            """
            INSERT INTO bank_transactions (
                txn_id, txn_date, value_date, description, ref_cheque_no,
                debit, credit, direction, amount, balance, row_order
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(txn_id) DO UPDATE SET
                txn_date = excluded.txn_date,
                value_date = excluded.value_date,
                description = excluded.description,
                ref_cheque_no = excluded.ref_cheque_no,
                debit = excluded.debit,
                credit = excluded.credit,
                direction = excluded.direction,
                amount = excluded.amount,
                balance = excluded.balance,
                row_order = excluded.row_order
            """,
            [
                (
                    t.txn_id, t.txn_date, t.value_date, t.description, t.ref_cheque_no,
                    t.debit, t.credit, t.direction, t.amount, t.balance, t.row_order,
                )
                for t in txns
            ],
        )
        self.conn.commit()

    def upsert_opening_balance(self, as_of: str, tally_open: float, bank_open: float, note: str) -> None:
        self.conn.execute(
            """
            INSERT INTO opening_balances (as_of, tally_opening, bank_opening, note)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(as_of) DO UPDATE SET
                tally_opening = excluded.tally_opening,
                bank_opening = excluded.bank_opening,
                note = excluded.note
            """,
            (as_of, tally_open, bank_open, note),
        )
        self.conn.commit()

    def replace_reconciliation_links(self, links: Iterable[ReconciliationLink]) -> None:
        """Rebuilds reconciliation_links cleanly for the current dataset."""
        self.conn.execute("DELETE FROM reconciliation_links")
        self.conn.executemany(
            """
            INSERT INTO reconciliation_links (
                match_id, left_source, left_id, right_source, right_id,
                match_type, confidence, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(left_source, left_id, right_source, right_id) DO UPDATE SET
                match_id = excluded.match_id,
                match_type = excluded.match_type,
                confidence = excluded.confidence,
                reason = excluded.reason
            """,
            [
                (
                    lk.match_id, lk.left_source, lk.left_id, lk.right_source, lk.right_id,
                    lk.match_type, lk.confidence, lk.reason,
                )
                for lk in links
            ],
        )
        self.conn.commit()

    def replace_exceptions(self, records: Iterable[ExceptionRecord]) -> None:
        self.conn.execute("DELETE FROM exceptions")
        self.conn.executemany(
            """
            INSERT INTO exceptions (source, record_id, exception_type, note)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source, record_id) DO UPDATE SET
                exception_type = excluded.exception_type,
                note = excluded.note
            """,
            [(e.source, e.record_id, e.exception_type, e.note) for e in records],
        )
        self.conn.commit()

    def get_compiled_ruleset(self, rule_hash: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM rule_sets WHERE rule_hash = ?", (rule_hash,)
        ).fetchone()

    def save_compiled_ruleset(
        self, rule_hash: str, rules_text: str, compiled_json: str, ambiguities_json: str
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO rule_sets (rule_hash, rules_text, compiled_json, ambiguities_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(rule_hash) DO NOTHING
            """,
            (rule_hash, rules_text, compiled_json, ambiguities_json),
        )
        self.conn.commit()

    def upsert_standard_records(
        self, records: Iterable[StandardRecord], rule_hash: str
    ) -> None:
        import json as _json

        self.conn.executemany(
            """
            INSERT INTO standard_records (
                source, source_id, txn_date, party_id, direction, amount,
                category, reference, flags, rule_hash, rule_trace
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, source_id) DO UPDATE SET
                txn_date = excluded.txn_date,
                party_id = excluded.party_id,
                direction = excluded.direction,
                amount = excluded.amount,
                category = excluded.category,
                reference = excluded.reference,
                flags = excluded.flags,
                rule_hash = excluded.rule_hash,
                rule_trace = excluded.rule_trace
            """,
            [
                (
                    r.source,
                    r.source_id,
                    r.txn_date,
                    r.party_id,
                    r.direction,
                    r.amount,
                    r.category,
                    r.reference,
                    ";".join(sorted(r.flags)),
                    rule_hash,
                    _json.dumps(r.rule_trace),
                )
                for r in records
            ],
        )
        self.conn.commit()
