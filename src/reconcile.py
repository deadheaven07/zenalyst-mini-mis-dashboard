"""Multi-pass reconciliation engine using the Strategy pattern."""

from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import Optional

from .db import DatabaseManager
from .models import (
    BankTransaction,
    ExceptionRecord,
    ReconciliationLink,
    SapInvoice,
    TallyVoucher,
)
from .parsers import DateNormalizer, PartyNameNormalizer, ReferenceExtractor


# Standard Indian TDS rates applied to invoice net_amount (rounded to nearest rupee).
TDS_RATES = (0.0, 0.001, 0.01, 0.02, 0.05, 0.10)


def expected_amounts_with_tds(inv: SapInvoice) -> list[tuple[float, float]]:
    """Returns candidate (payable_amount, tds_rate) pairs for an invoice."""
    out: list[tuple[float, float]] = []
    seen: set[float] = set()
    for rate in TDS_RATES:
        tds = round(inv.net_amount * rate)
        payable = round(inv.gross_amount - tds, 2)
        if payable not in seen:
            seen.add(payable)
            out.append((payable, rate))
    return out


def amount_matches_with_tds(amount: float, inv: SapInvoice, tol: float = 1.0) -> Optional[float]:
    """If amount matches invoice gross minus a standard TDS rate, returns that rate."""
    for payable, rate in expected_amounts_with_tds(inv):
        if abs(amount - payable) <= tol:
            return rate
    return None


@dataclass
class ReconciliationContext:
    """Shared mutable state passed across reconciliation passes."""

    sap_by_id: dict[str, SapInvoice]
    tally_by_id: dict[str, TallyVoucher]
    bank_by_id: dict[str, BankTransaction]

    unmatched_tally_bank: set[str] = field(default_factory=set)
    unmatched_bank: set[str] = field(default_factory=set)
    unmatched_tally_sap: set[str] = field(default_factory=set)
    duplicate_tally_ids: set[str] = field(default_factory=set)

    # Track how much of each SAP invoice has been covered by Tally vouchers
    sap_covered_amount: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    sap_inferred_tds_rate: dict[str, float] = field(default_factory=dict)

    links: list[ReconciliationLink] = field(default_factory=list)
    pre_exceptions: dict[tuple[str, str], ExceptionRecord] = field(default_factory=dict)

    _match_seq: int = 0
    _voucher_match_id: dict[str, str] = field(default_factory=dict)

    def next_match_id(self) -> str:
        self._match_seq += 1
        return f"M{self._match_seq:05d}"

    def match_id_for_voucher(self, voucher_no: str) -> str:
        if voucher_no not in self._voucher_match_id:
            self._voucher_match_id[voucher_no] = self.next_match_id()
        return self._voucher_match_id[voucher_no]

    def add_link(
        self,
        left_source: str,
        left_id: str,
        right_source: str,
        right_id: str,
        match_type: str,
        confidence: float,
        reason: str,
        match_id: Optional[str] = None,
    ) -> None:
        if match_id is None:
            voucher_id = right_id if right_source == "tally" else left_id
            match_id = self.match_id_for_voucher(voucher_id)
        self.links.append(
            ReconciliationLink(
                match_id=match_id,
                left_source=left_source,
                left_id=left_id,
                right_source=right_source,
                right_id=right_id,
                match_type=match_type,
                confidence=confidence,
                reason=reason,
            )
        )


class MatchingPass(ABC):
    """Abstract strategy for a single reconciliation pass."""

    @abstractmethod
    def run(self, ctx: ReconciliationContext) -> None:
        """Executes this matching pass and updates ctx in place."""


class DuplicateTallyPass(MatchingPass):
    """Flags duplicate Tally vouchers before matching so duplicates don't steal links."""

    def run(self, ctx: ReconciliationContext) -> None:
        groups: dict[tuple[str, str, float], list[TallyVoucher]] = defaultdict(list)
        for v in ctx.tally_by_id.values():
            if v.voucher_type == "Journal":
                continue
            party_key = v.party_id or PartyNameNormalizer.normalize(v.party_ledger)
            groups[(party_key, v.direction, round(v.amount, 2))].append(v)

        for _, vouchers in groups.items():
            if len(vouchers) < 2:
                continue
            vouchers.sort(key=lambda x: (x.voucher_date, x.voucher_no))
            # Count how many bank lines exist with the same direction and amount in the window
            for i in range(len(vouchers)):
                for j in range(i + 1, len(vouchers)):
                    earlier, later = vouchers[i], vouchers[j]
                    if later.voucher_no in ctx.duplicate_tally_ids:
                        continue
                    day_diff = abs(DateNormalizer.days_between(earlier.voucher_date, later.voucher_date))
                    if day_diff > 3:
                        continue
                    # Check if there are fewer matching bank lines than vouchers
                    matching_bank = [
                        b for b in ctx.bank_by_id.values()
                        if b.direction == earlier.direction
                        and abs(b.amount - earlier.amount) <= 0.01
                        and -1 <= DateNormalizer.days_between(earlier.voucher_date, b.txn_date) <= 7
                    ]
                    if len(matching_bank) < len(vouchers):
                        ctx.duplicate_tally_ids.add(later.voucher_no)
                        ctx.unmatched_tally_bank.discard(later.voucher_no)
                        ctx.unmatched_tally_sap.discard(later.voucher_no)
                        ctx.pre_exceptions[("tally", later.voucher_no)] = ExceptionRecord(
                            source="tally",
                            record_id=later.voucher_no,
                            exception_type="duplicate",
                            note=f"Same {later.voucher_type.lower()} entered twice (see {earlier.voucher_no})",
                        )


def _non_sap_ledger_matches_bank(v: TallyVoucher, b: BankTransaction) -> bool:
    """Checks if a non-SAP Tally voucher (salary, rent, tax, EMI, FD) matches a bank description."""
    if v.party_id is not None:
        return False
    desc_l = b.description.lower()
    ledger_tokens = PartyNameNormalizer.token_set(v.party_ledger)
    # Remove overly generic tokens
    ledger_tokens -= {"payable", "ledger", "cash", "electronic", "bank", "office"}
    if ledger_tokens and any(tok in desc_l for tok in ledger_tokens if len(tok) >= 3):
        return True
    narr_tokens = PartyNameNormalizer.token_set(v.narration)
    if "salary" in desc_l and "salaries" in v.party_ledger.lower():
        return True
    if "gst" in desc_l and "gst" in v.party_ledger.lower():
        return True
    if "tds" in v.party_ledger.lower() and any(k in desc_l for k in ("tds", "tax", "cbdt", "itns281")):
        return True
    if ("pf" in desc_l or "epfo" in desc_l) and "pf" in v.party_ledger.lower():
        return True
    if "emi" in desc_l and "loan" in v.party_ledger.lower():
        return True
    if "interest" in desc_l and "interest" in v.party_ledger.lower():
        return True
    return bool(narr_tokens & PartyNameNormalizer.token_set(b.description))


def _bank_party_matches(v: TallyVoucher, b: BankTransaction, resolver_pid: Optional[str]) -> bool:
    if v.party_id and resolver_pid:
        return v.party_id == resolver_pid
    if v.party_id is None:
        return _non_sap_ledger_matches_bank(v, b)
    # Fallback token overlap
    vt = PartyNameNormalizer.token_set(v.party_ledger)
    bt = PartyNameNormalizer.token_set(PartyNameNormalizer.extract_bank_counterparty(b.description))
    return len(vt & bt) >= 1


class TallyBankExactPass(MatchingPass):
    """Pass 1: Exact 1-to-1 Tally <-> Bank match on direction, amount, party, and date window."""

    def __init__(self, bank_party_map: dict[str, Optional[str]]) -> None:
        self.bank_party_map = bank_party_map

    def run(self, ctx: ReconciliationContext) -> None:
        for v_no in sorted(ctx.unmatched_tally_bank):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal":
                continue

            candidates: list[tuple[int, BankTransaction]] = []
            for b_id in ctx.unmatched_bank:
                b = ctx.bank_by_id[b_id]
                if b.direction != v.direction:
                    continue
                if abs(b.amount - v.amount) > 0.01:
                    continue
                days = DateNormalizer.days_between(v.voucher_date, b.txn_date)
                if not (-5 <= days <= 7):
                    continue
                if _bank_party_matches(v, b, self.bank_party_map.get(b_id)):
                    candidates.append((abs(days), b))

            if len(candidates) == 1:
                _, b = candidates[0]
                ctx.add_link(
                    "tally", v.voucher_no, "bank", b.txn_id,
                    "exact", 1.0, "Same amount, party and date window",
                )
                ctx.unmatched_tally_bank.discard(v.voucher_no)
                ctx.unmatched_bank.discard(b.txn_id)
            elif len(candidates) > 1:
                candidates.sort(key=lambda x: x[0])
                # If one is clearly closest in date and/or shares a reference, pick it
                v_refs = set(ReferenceExtractor.extract_all(v.narration))
                ref_hits = [
                    (d, b) for d, b in candidates
                    if v_refs and (v_refs & set(ReferenceExtractor.extract_all(b.description)))
                ]
                chosen = ref_hits[0][1] if len(ref_hits) == 1 else (
                    candidates[0][1] if candidates[0][0] < candidates[1][0] else None
                )
                if chosen is not None:
                    ctx.add_link(
                        "tally", v.voucher_no, "bank", chosen.txn_id,
                        "exact", 1.0, "Same amount, party and date window",
                    )
                    ctx.unmatched_tally_bank.discard(v.voucher_no)
                    ctx.unmatched_bank.discard(chosen.txn_id)


class TallyBankManyToOnePass(MatchingPass):
    """Pass 2: Multiple Tally vouchers summing to one Bank line (same party & date window)."""

    def __init__(self, bank_party_map: dict[str, Optional[str]]) -> None:
        self.bank_party_map = bank_party_map

    def run(self, ctx: ReconciliationContext) -> None:
        for b_id in sorted(list(ctx.unmatched_bank)):
            b = ctx.bank_by_id[b_id]
            b_pid = self.bank_party_map.get(b_id)

            pool = [
                ctx.tally_by_id[v_no]
                for v_no in sorted(ctx.unmatched_tally_bank)
                if ctx.tally_by_id[v_no].voucher_type != "Journal"
                and ctx.tally_by_id[v_no].direction == b.direction
                and -5 <= DateNormalizer.days_between(ctx.tally_by_id[v_no].voucher_date, b.txn_date) <= 7
                and _bank_party_matches(ctx.tally_by_id[v_no], b, b_pid)
            ]
            if len(pool) < 2:
                continue

            matched_combo: Optional[tuple[TallyVoucher, ...]] = None
            diff_amt = 0.0
            # First pass: exact sum (within 0.05)
            for k in range(2, min(len(pool), 5) + 1):
                for combo in combinations(pool, k):
                    if abs(sum(v.amount for v in combo) - b.amount) <= 0.05:
                        matched_combo = combo
                        break
                if matched_combo is not None:
                    break

            # Second pass: combined vouchers where bank deducted a small fee (<= Rs 100)
            if matched_combo is None:
                for k in range(2, min(len(pool), 5) + 1):
                    for combo in combinations(pool, k):
                        d = round(sum(v.amount for v in combo) - b.amount, 2)
                        if 0.05 < abs(d) <= 100.0:
                            matched_combo = combo
                            diff_amt = d
                            break
                    if matched_combo is not None:
                        break

            if matched_combo is not None:
                reason = (
                    "One bank line for several vouchers"
                    if abs(diff_amt) <= 0.05
                    else "One bank line for several vouchers (bank charges deducted; see exceptions)"
                )
                for v in matched_combo:
                    ctx.add_link(
                        "tally", v.voucher_no, "bank", b.txn_id,
                        "fuzzy", 0.8, reason,
                    )
                    ctx.unmatched_tally_bank.discard(v.voucher_no)
                ctx.unmatched_bank.discard(b.txn_id)
                if abs(diff_amt) > 0.05:
                    # Report bank-charge difference on the last voucher in the group
                    v_last = matched_combo[-1]
                    ctx.pre_exceptions[("tally", v_last.voucher_no)] = ExceptionRecord(
                        source="tally",
                        record_id=v_last.voucher_no,
                        exception_type="amount_mismatch",
                        note=(
                            f"Combined vouchers total {sum(v.amount for v in matched_combo):.2f}, "
                            f"bank settled {b.amount:.2f} (diff Rs {abs(diff_amt):.2f})"
                        ),
                    )


class TallyBankJournalPass(MatchingPass):
    """Pass 3: Monthly Journal vouchers (e.g. Bank Charges, Interest) -> Bank lines."""

    def run(self, ctx: ReconciliationContext) -> None:
        journals = [
            ctx.tally_by_id[v_no]
            for v_no in sorted(ctx.unmatched_tally_bank)
            if ctx.tally_by_id[v_no].voucher_type == "Journal"
        ]
        for j in journals:
            j_month = j.voucher_date[:7]
            is_charge = "charge" in j.party_ledger.lower() or "charge" in j.narration.lower()
            is_interest = "interest" in j.party_ledger.lower() or "interest" in j.narration.lower()

            candidates = [
                ctx.bank_by_id[b_id]
                for b_id in sorted(ctx.unmatched_bank)
                if ctx.bank_by_id[b_id].direction == j.direction
                and ctx.bank_by_id[b_id].txn_date[:7] == j_month
                and (
                    (
                        is_charge
                        and any(
                            k in ctx.bank_by_id[b_id].description.lower()
                            for k in ("charge", "chg", "fee", "sms")
                        )
                    )
                    or (
                        is_interest
                        and any(
                            k in ctx.bank_by_id[b_id].description.lower()
                            for k in ("interest", " int ")
                        )
                    )
                )
            ]
            if not candidates:
                continue

            # Exact subset or full-month sum match
            total = round(sum(b.amount for b in candidates), 2)
            chosen: list[BankTransaction] = []
            if abs(total - j.amount) <= 0.05:
                chosen = candidates
            else:
                # Try excluding the last/largest unbooked charge (e.g. unbooked charge exception)
                for idx in range(len(candidates)):
                    sub = [b for k, b in enumerate(candidates) if k != idx]
                    if sub and abs(round(sum(b.amount for b in sub), 2) - j.amount) <= 0.05:
                        chosen = sub
                        break

            if chosen:
                mid = ctx.match_id_for_voucher(j.voucher_no)
                reason = (
                    "Monthly journal books this bank charge"
                    if is_charge
                    else "Monthly journal books bank interest"
                )
                for b in chosen:
                    ctx.add_link(
                        "tally", j.voucher_no, "bank", b.txn_id,
                        "fuzzy", 0.9, reason, match_id=mid,
                    )
                    ctx.unmatched_bank.discard(b.txn_id)
                ctx.unmatched_tally_bank.discard(j.voucher_no)


class TallyBankFeeMismatchPass(MatchingPass):
    """Pass 4: Same party + direction + date window, small bank charge difference (<= Rs 100)."""

    def __init__(self, bank_party_map: dict[str, Optional[str]]) -> None:
        self.bank_party_map = bank_party_map

    def run(self, ctx: ReconciliationContext) -> None:
        for v_no in sorted(list(ctx.unmatched_tally_bank)):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal":
                continue

            candidates: list[tuple[float, BankTransaction]] = []
            for b_id in ctx.unmatched_bank:
                b = ctx.bank_by_id[b_id]
                if b.direction != v.direction:
                    continue
                diff = abs(v.amount - b.amount)
                if not (0.01 < diff <= 100.0):
                    continue
                days = DateNormalizer.days_between(v.voucher_date, b.txn_date)
                if not (-5 <= days <= 7):
                    continue
                if _bank_party_matches(v, b, self.bank_party_map.get(b_id)):
                    candidates.append((diff, b))

            if len(candidates) == 1:
                diff, b = candidates[0]
                ctx.add_link(
                    "tally", v.voucher_no, "bank", b.txn_id,
                    "fuzzy", 0.85, "Same transaction, amounts differ (see exceptions)",
                )
                ctx.unmatched_tally_bank.discard(v.voucher_no)
                ctx.unmatched_bank.discard(b.txn_id)

                if v.direction == "in":
                    note = (
                        f"Bank credit is Rs {diff:.2f} less than the voucher: "
                        "customer's bank deducted charges"
                        if b.amount < v.amount
                        else f"Voucher says {v.amount:.2f}, bank credited {b.amount:.2f}"
                    )
                else:
                    note = f"Voucher says {v.amount:.2f}, bank paid {b.amount:.2f}"

                ctx.pre_exceptions[("tally", v.voucher_no)] = ExceptionRecord(
                    source="tally",
                    record_id=v.voucher_no,
                    exception_type="amount_mismatch",
                    note=note,
                )


class TallyBankDirectionMismatchPass(MatchingPass):
    """Pass 5: Flags Tally <-> Bank pairs with same party, exact amount, and opposite direction."""

    def __init__(self, bank_party_map: dict[str, Optional[str]]) -> None:
        self.bank_party_map = bank_party_map

    def run(self, ctx: ReconciliationContext) -> None:
        for v_no in sorted(list(ctx.unmatched_tally_bank)):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal":
                continue

            candidates: list[BankTransaction] = []
            for b_id in ctx.unmatched_bank:
                b = ctx.bank_by_id[b_id]
                if b.direction == v.direction:
                    continue
                if abs(b.amount - v.amount) > 0.01:
                    continue
                days = DateNormalizer.days_between(v.voucher_date, b.txn_date)
                if not (-5 <= days <= 7):
                    continue
                if _bank_party_matches(v, b, self.bank_party_map.get(b_id)):
                    candidates.append(b)

            if len(candidates) == 1:
                b = candidates[0]
                ctx.add_link(
                    "tally", v.voucher_no, "bank", b.txn_id,
                    "review", 0.6,
                    f"Direction mismatch: Tally {v.voucher_type} ({v.direction}) vs Bank ({b.direction})",
                )
                ctx.unmatched_tally_bank.discard(v.voucher_no)
                ctx.unmatched_bank.discard(b.txn_id)


class TallyBankOneToManyPass(MatchingPass):
    """Pass 4b: One Tally voucher settled across 2-4 Bank lines (same party, direction, date window)."""

    def __init__(self, bank_party_map: dict[str, Optional[str]]) -> None:
        self.bank_party_map = bank_party_map

    def run(self, ctx: ReconciliationContext) -> None:
        for v_no in sorted(list(ctx.unmatched_tally_bank)):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal":
                continue

            pool = [
                ctx.bank_by_id[b_id]
                for b_id in sorted(ctx.unmatched_bank)
                if ctx.bank_by_id[b_id].direction == v.direction
                and -5 <= DateNormalizer.days_between(v.voucher_date, ctx.bank_by_id[b_id].txn_date) <= 7
                and _bank_party_matches(v, ctx.bank_by_id[b_id], self.bank_party_map.get(b_id))
            ]
            if len(pool) < 2:
                continue

            exact_combos: list[tuple[BankTransaction, ...]] = []
            fee_combos: list[tuple[tuple[BankTransaction, ...], float]] = []
            for k in range(2, min(len(pool), 4) + 1):
                for combo in combinations(pool, k):
                    diff = round(v.amount - sum(b.amount for b in combo), 2)
                    if abs(diff) <= 0.05:
                        exact_combos.append(combo)
                    elif 0.05 < abs(diff) <= 100.0:
                        fee_combos.append((combo, diff))

            def _mark_ambiguous(combos: list[tuple[BankTransaction, ...]]) -> None:
                seen_banks: dict[str, BankTransaction] = {}
                for combo in combos:
                    for b in combo:
                        seen_banks[b.txn_id] = b
                for b_id in sorted(seen_banks):
                    ctx.add_link(
                        "tally", v.voucher_no, "bank", b_id,
                        "review", 0.5, "Ambiguous: multiple bank-line subsets match voucher",
                    )
                    ctx.unmatched_bank.discard(b_id)
                ctx.unmatched_tally_bank.discard(v.voucher_no)

            if len(exact_combos) == 1:
                chosen = exact_combos[0]
                for b in chosen:
                    ctx.add_link(
                        "tally", v.voucher_no, "bank", b.txn_id,
                        "fuzzy", 0.8, "One voucher settled across several bank lines",
                    )
                    ctx.unmatched_bank.discard(b.txn_id)
                ctx.unmatched_tally_bank.discard(v.voucher_no)
            elif len(exact_combos) > 1:
                _mark_ambiguous(exact_combos)
            elif len(fee_combos) == 1:
                chosen, diff = fee_combos[0]
                for b in chosen:
                    ctx.add_link(
                        "tally", v.voucher_no, "bank", b.txn_id,
                        "fuzzy", 0.8, "One voucher settled across several bank lines (bank charges deducted; see exceptions)",
                    )
                    ctx.unmatched_bank.discard(b.txn_id)
                ctx.unmatched_tally_bank.discard(v.voucher_no)
                ctx.pre_exceptions[("tally", v.voucher_no)] = ExceptionRecord(
                    source="tally",
                    record_id=v.voucher_no,
                    exception_type="amount_mismatch",
                    note=(
                        f"Voucher says {v.amount:.2f}, bank lines total "
                        f"{sum(b.amount for b in chosen):.2f} (diff Rs {abs(diff):.2f})"
                    ),
                )
            elif len(fee_combos) > 1:
                _mark_ambiguous([combo for combo, _ in fee_combos])


class SapTallyReferencePass(MatchingPass):
    """Pass 1 (SAP<->Tally): Explicit invoice reference(s) in Tally narration."""

    def run(self, ctx: ReconciliationContext) -> None:
        ref_to_sap: dict[str, SapInvoice] = {
            inv.reference.upper(): inv for inv in ctx.sap_by_id.values() if inv.reference
        }

        for v_no in sorted(list(ctx.unmatched_tally_sap)):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal":
                continue

            refs = ReferenceExtractor.extract_all(v.narration)
            matched_invs = [ref_to_sap[r.upper()] for r in refs if r.upper() in ref_to_sap]
            if not matched_invs:
                continue

            expected_doc_type = "Sales" if v.direction == "in" else "Purchase"
            matched_invs = [
                inv
                for inv in matched_invs
                if inv.document_type == expected_doc_type
                and (v.party_id is None or inv.party_id == v.party_id)
            ]
            if not matched_invs:
                continue

            is_part = "part" in v.narration.lower()
            if len(matched_invs) == 1:
                inv = matched_invs[0]
                rate = amount_matches_with_tds(v.amount, inv, tol=1.5)
                if rate is not None and not is_part:
                    ctx.add_link(
                        "sap", inv.document_no, "tally", v.voucher_no,
                        "exact", 1.0, f"Reference {inv.reference} in narration",
                    )
                    ctx.sap_covered_amount[inv.document_no] += v.amount
                    ctx.sap_inferred_tds_rate[inv.document_no] = rate
                    ctx.unmatched_tally_sap.discard(v.voucher_no)
                elif ("tally", v.voucher_no) in ctx.pre_exceptions and amount_matches_with_tds(v.amount, inv, tol=100.0) is not None:
                    ctx.add_link(
                        "sap", inv.document_no, "tally", v.voucher_no,
                        "exact", 0.95, f"Reference {inv.reference} in narration",
                    )
                    ctx.sap_covered_amount[inv.document_no] += v.amount
                    ctx.unmatched_tally_sap.discard(v.voucher_no)
                elif is_part:
                    ctx.add_link(
                        "sap", inv.document_no, "tally", v.voucher_no,
                        "exact", 1.0, f"Reference {inv.reference} in narration; part payment",
                    )
                    ctx.sap_covered_amount[inv.document_no] += v.amount
                    ctx.unmatched_tally_sap.discard(v.voucher_no)
            else:
                # Combined voucher referencing multiple invoices explicitly
                for inv in matched_invs:
                    ctx.add_link(
                        "sap", inv.document_no, "tally", v.voucher_no,
                        "exact", 0.95, f"Reference {inv.reference} in narration; combined voucher",
                    )
                    ctx.sap_covered_amount[inv.document_no] += inv.gross_amount
                ctx.unmatched_tally_sap.discard(v.voucher_no)


class SapTallyFuzzyPass(MatchingPass):
    """Pass 2 (SAP<->Tally): Party + TDS-adjusted amount + posting_date <= voucher_date."""

    def run(self, ctx: ReconciliationContext) -> None:
        for v_no in sorted(list(ctx.unmatched_tally_sap)):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal" or v.party_id is None:
                continue

            expected_doc_type = "Sales" if v.direction == "in" else "Purchase"
            candidates: list[tuple[SapInvoice, float, int]] = []

            for inv in ctx.sap_by_id.values():
                if inv.party_id != v.party_id or inv.document_type != expected_doc_type:
                    continue
                if ctx.sap_covered_amount[inv.document_no] > 0.01:
                    continue
                days = DateNormalizer.days_between(inv.posting_date, v.voucher_date)
                if days < -1:
                    continue
                rate = amount_matches_with_tds(v.amount, inv, tol=1.5)
                if rate is not None:
                    candidates.append((inv, rate, days))

            if len(candidates) == 1:
                inv, rate, _ = candidates[0]
                ctx.add_link(
                    "sap", inv.document_no, "tally", v.voucher_no,
                    "fuzzy", 0.9, "Party, amount (net of TDS) and date",
                )
                ctx.sap_covered_amount[inv.document_no] += v.amount
                ctx.sap_inferred_tds_rate[inv.document_no] = rate
                ctx.unmatched_tally_sap.discard(v.voucher_no)
            elif len(candidates) > 1:
                from difflib import SequenceMatcher

                narr_refs = ReferenceExtractor.extract_all(v.narration)

                def _ref_sim(inv: SapInvoice) -> float:
                    if not (narr_refs and inv.reference):
                        return 0.0
                    return max(SequenceMatcher(None, r.upper(), inv.reference.upper()).ratio() for r in narr_refs)

                def _tie_key(item: tuple[SapInvoice, float, int]) -> tuple[float, bool, str, str]:
                    inv, _, d = item
                    return (-_ref_sim(inv), d < 0, inv.posting_date, inv.document_no)

                candidates.sort(key=_tie_key)
                top_inv, top_rate, _ = candidates[0]
                sec_inv, _, _ = candidates[1]
                # Break tie only when reference similarity or posting date distinguishes the top candidate
                if _ref_sim(top_inv) > _ref_sim(sec_inv) or top_inv.posting_date != sec_inv.posting_date:
                    ctx.add_link(
                        "sap", top_inv.document_no, "tally", v.voucher_no,
                        "fuzzy", 0.85, "Party, amount (net of TDS) and date",
                    )
                    ctx.sap_covered_amount[top_inv.document_no] += v.amount
                    ctx.sap_inferred_tds_rate[top_inv.document_no] = top_rate
                    ctx.unmatched_tally_sap.discard(v.voucher_no)
                else:
                    ctx.add_link(
                        "sap", top_inv.document_no, "tally", v.voucher_no,
                        "review", 0.5, "Ambiguous: multiple open invoices with same amount and date",
                    )
                    ctx.unmatched_tally_sap.discard(v.voucher_no)


class SapTallyCombinedAndPartPass(MatchingPass):
    """Pass 3 (SAP<->Tally): Combined vouchers (1-to-many) and unreferenced part payments."""

    def run(self, ctx: ReconciliationContext) -> None:
        # 3a: Combined voucher (one Tally voucher paying 2-4 open invoices of same party)
        for v_no in sorted(list(ctx.unmatched_tally_sap)):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type == "Journal" or v.party_id is None:
                continue
            expected_doc_type = "Sales" if v.direction == "in" else "Purchase"
            open_invs = [
                inv for inv in ctx.sap_by_id.values()
                if inv.party_id == v.party_id
                and inv.document_type == expected_doc_type
                and ctx.sap_covered_amount[inv.document_no] < 0.01
                and DateNormalizer.days_between(inv.posting_date, v.voucher_date) >= -1
            ]
            if len(open_invs) < 2:
                continue

            open_invs.sort(key=lambda x: x.posting_date, reverse=True)
            # Try each uniform TDS rate across combinations of 2..4 invoices
            found_combo: Optional[tuple[list[SapInvoice], float]] = None
            for rate in TDS_RATES:
                payables = [
                    (inv, round(inv.gross_amount - round(inv.net_amount * rate), 2))
                    for inv in open_invs[:20]
                ]
                for k in range(2, min(len(payables), 4) + 1):
                    for combo in combinations(payables, k):
                        if abs(sum(p for _, p in combo) - v.amount) <= 2.0:
                            found_combo = ([inv for inv, _ in combo], rate)
                            break
                    if found_combo is not None:
                        break
                if found_combo is not None:
                    break

            if found_combo is not None:
                invs, rate = found_combo
                for inv in invs:
                    payable = round(inv.gross_amount - round(inv.net_amount * rate), 2)
                    ctx.add_link(
                        "sap", inv.document_no, "tally", v.voucher_no,
                        "fuzzy", 0.8, "Combined payment for multiple invoices",
                    )
                    ctx.sap_covered_amount[inv.document_no] += payable
                    ctx.sap_inferred_tds_rate[inv.document_no] = rate
                ctx.unmatched_tally_sap.discard(v.voucher_no)

        # 3b: Part payments (multiple unmatched Tally vouchers summing to one open SAP invoice)
        by_party_dir: dict[tuple[str, str], list[TallyVoucher]] = defaultdict(list)
        for v_no in sorted(ctx.unmatched_tally_sap):
            v = ctx.tally_by_id[v_no]
            if v.voucher_type != "Journal" and v.party_id is not None:
                by_party_dir[(v.party_id, v.direction)].append(v)

        for (pid, direction), vouchers in by_party_dir.items():
            expected_doc_type = "Sales" if direction == "in" else "Purchase"
            # First check invoices that already have a partial payment linked
            partial_invs = [
                inv for inv in ctx.sap_by_id.values()
                if inv.party_id == pid
                and inv.document_type == expected_doc_type
                and 0.01 < ctx.sap_covered_amount[inv.document_no] < inv.gross_amount
            ]
            for inv in partial_invs:
                already = ctx.sap_covered_amount[inv.document_no]
                for v in list(vouchers):
                    if v.voucher_no not in ctx.unmatched_tally_sap:
                        continue
                    rate = amount_matches_with_tds(already + v.amount, inv, tol=2.0)
                    if rate is not None:
                        ctx.add_link(
                            "sap", inv.document_no, "tally", v.voucher_no,
                            "fuzzy", 0.85, "Party, amount (net of TDS) and date; part payment",
                        )
                        ctx.sap_covered_amount[inv.document_no] += v.amount
                        ctx.sap_inferred_tds_rate[inv.document_no] = rate
                        ctx.unmatched_tally_sap.discard(v.voucher_no)
                        break

            # Next check pairs of remaining unmatched vouchers against completely open invoices
            rem_vouchers = [v for v in vouchers if v.voucher_no in ctx.unmatched_tally_sap]
            if len(rem_vouchers) < 2:
                continue
            open_invs = [
                inv for inv in ctx.sap_by_id.values()
                if inv.party_id == pid
                and inv.document_type == expected_doc_type
                and ctx.sap_covered_amount[inv.document_no] < 0.01
            ]
            for inv in open_invs:
                matched_pair: Optional[tuple[tuple[TallyVoucher, ...], float]] = None
                for k in range(2, min(len(rem_vouchers), 3) + 1):
                    for combo in combinations(rem_vouchers, k):
                        if any(c.voucher_no not in ctx.unmatched_tally_sap for c in combo):
                            continue
                        if any(DateNormalizer.days_between(inv.posting_date, c.voucher_date) < -1 for c in combo):
                            continue
                        rate = amount_matches_with_tds(sum(c.amount for c in combo), inv, tol=2.0)
                        if rate is not None:
                            matched_pair = (combo, rate)
                            break
                    if matched_pair is not None:
                        break
                if matched_pair is not None:
                    combo, rate = matched_pair
                    for c in combo:
                        ctx.add_link(
                            "sap", inv.document_no, "tally", c.voucher_no,
                            "fuzzy", 0.85, "Party, amount (net of TDS) and date; part payment",
                        )
                        ctx.sap_covered_amount[inv.document_no] += c.amount
                        ctx.unmatched_tally_sap.discard(c.voucher_no)
                    ctx.sap_inferred_tds_rate[inv.document_no] = rate


class ReconciliationEngine:
    """Orchestrates all matching passes and persists links to SQLite."""

    def __init__(self, db: DatabaseManager, bank_party_map: dict[str, Optional[str]]) -> None:
        self.db = db
        self.bank_party_map = bank_party_map
        self.passes: list[MatchingPass] = [
            DuplicateTallyPass(),
            TallyBankExactPass(bank_party_map),
            TallyBankManyToOnePass(bank_party_map),
            TallyBankJournalPass(),
            TallyBankFeeMismatchPass(bank_party_map),
            TallyBankOneToManyPass(bank_party_map),
            TallyBankDirectionMismatchPass(bank_party_map),
            SapTallyReferencePass(),
            SapTallyFuzzyPass(),
            SapTallyCombinedAndPartPass(),
        ]

    def run(self) -> ReconciliationContext:
        sap_by_id = {
            r["document_no"]: SapInvoice(**dict(r))
            for r in self.db.conn.execute("SELECT * FROM sap_invoices").fetchall()
        }
        tally_by_id = {
            r["voucher_no"]: TallyVoucher(**dict(r))
            for r in self.db.conn.execute("SELECT * FROM tally_vouchers").fetchall()
        }
        bank_by_id = {
            r["txn_id"]: BankTransaction(**dict(r))
            for r in self.db.conn.execute("SELECT * FROM bank_transactions ORDER BY row_order").fetchall()
        }

        ctx = ReconciliationContext(
            sap_by_id=sap_by_id,
            tally_by_id=tally_by_id,
            bank_by_id=bank_by_id,
            unmatched_tally_bank=set(tally_by_id.keys()),
            unmatched_bank=set(bank_by_id.keys()),
            unmatched_tally_sap=set(tally_by_id.keys()),
        )

        for p in self.passes:
            p.run(ctx)

        self.db.replace_reconciliation_links(ctx.links)
        return ctx
