"""Monthly MIS calculation and Bank Reconciliation Statement (BRS)."""

from calendar import monthrange
from collections import defaultdict
from datetime import datetime
from typing import Any

from .db import DatabaseManager
from .reconcile import amount_matches_with_tds


def _month_end(ym: str) -> str:
    year, month = map(int, ym.split("-"))
    last_day = monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last_day:02d}"


class MISCalculator:
    """Computes CFO MIS metrics and BRS directly from reconciled SQLite tables."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def active_months(self) -> list[str]:
        """Returns sorted YYYY-MM months present in bank_statement / Tally."""
        rows = self.db.conn.execute(
            """
            SELECT DISTINCT substr(txn_date, 1, 7) AS ym FROM bank_transactions
            UNION
            SELECT DISTINCT substr(voucher_date, 1, 7) AS ym FROM tally_vouchers
            ORDER BY ym
            """
        ).fetchall()
        return [r["ym"] for r in rows if r["ym"]]

    def compute_all_months(self) -> dict[str, dict[str, Any]]:
        return {ym: self.compute_month(ym) for ym in self.active_months()}

    def compute_month(self, ym: str) -> dict[str, Any]:
        month_start = f"{ym}-01"
        month_end = _month_end(ym)

        # 1. Revenue & Expenses (net amount of SAP invoices posted in month)
        rev_row = self.db.conn.execute(
            """
            SELECT COALESCE(SUM(net_amount), 0.0) AS total
            FROM sap_invoices
            WHERE document_type = 'Sales' AND posting_date BETWEEN ? AND ?
            """,
            (month_start, month_end),
        ).fetchone()
        exp_row = self.db.conn.execute(
            """
            SELECT COALESCE(SUM(net_amount), 0.0) AS total
            FROM sap_invoices
            WHERE document_type = 'Purchase' AND posting_date BETWEEN ? AND ?
            """,
            (month_start, month_end),
        ).fetchone()

        # 2. Net Cash Flow & Closing Bank Balance
        cf_row = self.db.conn.execute(
            """
            SELECT
                COALESCE(SUM(credit), 0.0) - COALESCE(SUM(debit), 0.0) AS net_cf
            FROM bank_transactions
            WHERE txn_date BETWEEN ? AND ?
            """,
            (month_start, month_end),
        ).fetchone()
        bal_row = self.db.conn.execute(
            """
            SELECT balance
            FROM bank_transactions
            WHERE txn_date BETWEEN ? AND ?
            ORDER BY txn_date DESC, row_order DESC
            LIMIT 1
            """,
            (month_start, month_end),
        ).fetchone()

        # 3. Receivables & Payables Outstanding at month end
        receivables_out, payables_out = self._compute_outstanding(month_end)

        # 4. Top 5 Vendors by net purchase amount in the month
        vendor_rows = self.db.conn.execute(
            """
            SELECT party_name AS vendor, ROUND(SUM(net_amount), 2) AS net_amount
            FROM sap_invoices
            WHERE document_type = 'Purchase' AND posting_date BETWEEN ? AND ?
            GROUP BY party_id, party_name
            ORDER BY net_amount DESC, party_name ASC
            LIMIT 5
            """,
            (month_start, month_end),
        ).fetchall()
        top_5 = [
            {"vendor": r["vendor"], "net_amount": round(float(r["net_amount"]), 2)}
            for r in vendor_rows
        ]

        # 5. Unreconciled bank lines by month end
        unrec_row = self.db.conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(ABS(b.amount)), 0.0) AS amt
            FROM bank_transactions b
            WHERE b.txn_date BETWEEN ? AND ?
              AND NOT EXISTS (
                  SELECT 1
                  FROM reconciliation_links l
                  JOIN tally_vouchers t ON t.voucher_no = l.left_id
                  WHERE l.right_source = 'bank'
                    AND l.right_id = b.txn_id
                    AND l.left_source = 'tally'
                    AND t.voucher_date <= ?
              )
            """,
            (month_start, month_end, month_end),
        ).fetchone()

        return {
            "revenue": round(float(rev_row["total"]), 2),
            "expenses": round(float(exp_row["total"]), 2),
            "net_cash_flow": round(float(cf_row["net_cf"]), 2),
            "closing_bank_balance": round(float(bal_row["balance"]), 2) if bal_row else 0.0,
            "receivables_outstanding": round(receivables_out, 2),
            "payables_outstanding": round(payables_out, 2),
            "top_5_vendors": top_5,
            "unreconciled_count": int(unrec_row["cnt"]),
            "unreconciled_amount": round(float(unrec_row["amt"]), 2),
        }

    def _compute_outstanding(self, month_end: str) -> tuple[float, float]:
        """
        Sums full gross_amount of invoices posted <= month_end that are NOT fully
        covered (net of TDS) by linked Tally vouchers dated <= month_end.
        """
        invoices = self.db.conn.execute(
            "SELECT * FROM sap_invoices WHERE posting_date <= ?", (month_end,)
        ).fetchall()

        # Sum linked Tally voucher amounts (dated <= month_end) per SAP invoice
        link_rows = self.db.conn.execute(
            """
            SELECT l.left_id AS doc_no, t.amount AS t_amt, l.reason AS reason
            FROM reconciliation_links l
            JOIN tally_vouchers t ON t.voucher_no = l.right_id
            WHERE l.left_source = 'sap'
              AND l.right_source = 'tally'
              AND t.voucher_date <= ?
            """,
            (month_end,),
        ).fetchall()

        covered_by_doc: dict[str, float] = defaultdict(float)
        combined_docs: set[str] = set()
        for r in link_rows:
            if "combined" in r["reason"].lower():
                combined_docs.add(r["doc_no"])
            covered_by_doc[r["doc_no"]] += float(r["t_amt"])

        from .models import SapInvoice

        rec_out = 0.0
        pay_out = 0.0
        for row in invoices:
            inv = SapInvoice(**dict(row))
            covered = covered_by_doc.get(inv.document_no, 0.0)
            is_settled = False
            if inv.document_no in combined_docs and covered > 0:
                is_settled = True
            elif covered > 0:
                # Fully settled if covered matches gross minus standard TDS
                # (Sales invoices max 2% TDS; Purchase invoices max 10% TDS)
                max_tds_rate = 0.02 if inv.document_type == "Sales" else 0.10
                if amount_matches_with_tds(covered, inv, tol=2.0) is not None:
                    is_settled = True
                elif covered >= inv.gross_amount - round(inv.net_amount * max_tds_rate) - 2.0:
                    is_settled = True

            if not is_settled:
                if inv.document_type == "Sales":
                    rec_out += inv.gross_amount
                else:
                    pay_out += inv.gross_amount

        return rec_out, pay_out

    def compute_brs(self, ym: str) -> dict[str, Any]:
        """Bank Reconciliation Statement (BRS) from Book Balance to Bank Balance at month end."""
        month_end = _month_end(ym)
        ob_row = self.db.conn.execute(
            "SELECT tally_opening, bank_opening FROM opening_balances ORDER BY as_of LIMIT 1"
        ).fetchone()
        tally_open = float(ob_row["tally_opening"]) if ob_row else 0.0

        # Tally book balance at month_end = opening + receipts/debits - payments/credits
        tally_flow = self.db.conn.execute(
            """
            SELECT
                COALESCE(SUM(debit), 0.0) - COALESCE(SUM(credit), 0.0) AS net_book
            FROM tally_vouchers
            WHERE voucher_date <= ?
            """,
            (month_end,),
        ).fetchone()
        book_balance = round(tally_open + float(tally_flow["net_book"]), 2)

        bal_row = self.db.conn.execute(
            """
            SELECT balance FROM bank_transactions
            WHERE txn_date <= ?
            ORDER BY txn_date DESC, row_order DESC LIMIT 1
            """,
            (month_end,),
        ).fetchone()
        bank_balance = round(float(bal_row["balance"]), 2) if bal_row else 0.0

        # Timing differences: Tally vouchers <= month_end not cleared in bank by month_end
        uncleared_tally = self.db.conn.execute(
            """
            SELECT t.voucher_no, t.voucher_date, t.party_ledger, t.direction, t.amount
            FROM tally_vouchers t
            WHERE t.voucher_date <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM reconciliation_links l
                  JOIN bank_transactions b ON b.txn_id = l.right_id
                  WHERE l.left_source = 'tally' AND l.left_id = t.voucher_no
                    AND l.right_source = 'bank' AND b.txn_date <= ?
              )
            """,
            (month_end, month_end),
        ).fetchall()

        # Bank lines <= month_end not booked in Tally by month_end
        unbooked_bank = self.db.conn.execute(
            """
            SELECT b.txn_id, b.txn_date, b.description, b.direction, b.amount
            FROM bank_transactions b
            WHERE b.txn_date <= ?
              AND NOT EXISTS (
                  SELECT 1 FROM reconciliation_links l
                  JOIN tally_vouchers t ON t.voucher_no = l.left_id
                  WHERE l.right_source = 'bank' AND l.right_id = b.txn_id
                    AND l.left_source = 'tally' AND t.voucher_date <= ?
              )
            """,
            (month_end, month_end),
        ).fetchall()

        return {
            "month": ym,
            "book_balance": book_balance,
            "bank_balance": bank_balance,
            "difference": round(bank_balance - book_balance, 2),
            "uncleared_tally": [dict(r) for r in uncleared_tally],
            "unbooked_bank": [dict(r) for r in unbooked_bank],
        }
