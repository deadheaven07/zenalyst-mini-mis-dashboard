"""Exception detection with most-specific-type-wins deduplication."""

from .db import DatabaseManager
from .models import ExceptionRecord
from .reconcile import ReconciliationContext


class ExceptionDetector:
    """Produces at most one actionable exception per flagged record."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def detect(self, ctx: ReconciliationContext) -> list[ExceptionRecord]:
        # Start with high-specificity exceptions (duplicate, amount_mismatch)
        records: dict[tuple[str, str], ExceptionRecord] = dict(ctx.pre_exceptions)

        # 1. Unmatched bank lines (e.g. unbooked bank charges or interest)
        for b_id in sorted(ctx.unmatched_bank):
            key = ("bank", b_id)
            if key in records:
                continue
            b = ctx.bank_by_id[b_id]
            desc_l = b.description.lower()
            if "charge" in desc_l or "fee" in desc_l or "sms" in desc_l:
                note = "Bank charge not booked in Tally"
            elif "interest" in desc_l:
                note = "Bank interest not booked in Tally"
            else:
                note = "Bank transaction not matched to any Tally voucher"
            records[key] = ExceptionRecord(
                source="bank",
                record_id=b_id,
                exception_type="unmatched",
                note=note,
            )

        # 2. Unmatched Tally vouchers (excluding duplicates already flagged)
        for v_no in sorted(ctx.unmatched_tally_bank):
            key = ("tally", v_no)
            if key in records or v_no in ctx.duplicate_tally_ids:
                continue
            v = ctx.tally_by_id[v_no]
            records[key] = ExceptionRecord(
                source="tally",
                record_id=v_no,
                exception_type="unmatched",
                note=f"{v.voucher_type} voucher not matched to any bank statement line",
            )

        # 3. Ambiguous links marked 'review' -> flag if not already flagged
        for lk in ctx.links:
            if lk.match_type != "review":
                continue
            for src, rid in ((lk.left_source, lk.left_id), (lk.right_source, lk.right_id)):
                if src == "sap":
                    continue  # Never flag SAP invoices as exceptions
                key = (src, rid)
                if key not in records:
                    records[key] = ExceptionRecord(
                        source=src,
                        record_id=rid,
                        exception_type="needs_review",
                        note=lk.reason,
                    )

        result = sorted(records.values(), key=lambda e: (e.source, e.record_id))
        self.db.replace_exceptions(result)
        return result
