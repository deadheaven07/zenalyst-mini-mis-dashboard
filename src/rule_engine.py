"""Deterministic rule executor: applies compiled rules to produce standard_records.csv."""

import csv
from pathlib import Path
import re
from typing import Any

from .db import DatabaseManager
from .models import StandardRecord
from .parsers import ReferenceExtractor


class RuleExecutor:
    """Applies a compiled rule AST deterministically without per-row LLM calls."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def execute(
        self, rule_hash: str, compiled: dict[str, Any], output_csv: str | Path
    ) -> list[StandardRecord]:
        sap_rows = self.db.conn.execute("SELECT * FROM sap_invoices").fetchall()
        tally_rows = self.db.conn.execute("SELECT * FROM tally_vouchers").fetchall()
        bank_rows = self.db.conn.execute("SELECT * FROM bank_transactions ORDER BY row_order").fetchall()
        alias_rows = self.db.conn.execute("SELECT alias_name, party_id FROM party_aliases").fetchall()
        party_rows = self.db.conn.execute("SELECT party_id, canonical_name, party_type FROM parties").fetchall()
        link_rows = self.db.conn.execute(
            """
            SELECT l.right_id AS txn_id, t.party_id AS t_pid, t.party_ledger AS t_ledger
            FROM reconciliation_links l
            JOIN tally_vouchers t ON t.voucher_no = l.left_id
            WHERE l.left_source = 'tally' AND l.right_source = 'bank'
            """
        ).fetchall()
        bank_to_tally_ctx: dict[str, tuple[str, str]] = {}
        for lr in link_rows:
            if lr["txn_id"] not in bank_to_tally_ctx:
                bank_to_tally_ctx[lr["txn_id"]] = (lr["t_pid"] or "", lr["t_ledger"] or "")

        alias_to_pid = {r["alias_name"]: r["party_id"] for r in alias_rows}
        party_names = {r["party_id"]: r["canonical_name"] for r in party_rows}
        party_types = {r["party_id"]: r["party_type"] for r in party_rows}

        party_refs: dict[str, list[str]] = {}
        party_ref_sets: dict[str, set[str]] = {}
        for r in sap_rows:
            pid = r["party_id"]
            party_refs.setdefault(pid, [])
            party_ref_sets.setdefault(pid, set())
            ref = (r["reference"] or "").strip()
            if ref and ref.upper() not in party_ref_sets[pid]:
                party_refs[pid].append(ref)
                party_ref_sets[pid].add(ref.upper())

        existing_same_hash = {
            (r["source"], r["source_id"])
            for r in self.db.conn.execute(
                "SELECT source, source_id FROM standard_records WHERE rule_hash = ?",
                (rule_hash,),
            ).fetchall()
        }

        to_upsert: list[StandardRecord] = []

        # 1. Process SAP invoices
        for r in sap_rows:
            if ("sap", r["document_no"]) in existing_same_hash:
                continue
            pid = r["party_id"]
            direction = "in" if r["document_type"] == "Sales" else "out"
            to_upsert.append(
                self._apply_rules(
                    source="sap",
                    source_id=r["document_no"],
                    txn_date=r["posting_date"],
                    party_id=pid,
                    party_type=party_types.get(pid, ""),
                    direction=direction,
                    amount=float(r["gross_amount"]),
                    raw_text=f"{r['party_name']} {r['reference']} {r['document_type']}",
                    ref_cheque_no="",
                    explicit_ref=r["reference"] or "",
                    doc_type=r["document_type"],
                    voucher_type="",
                    compiled=compiled,
                    party_refs=party_refs,
                    party_ref_sets=party_ref_sets,
                )
            )

        # 2. Process Tally vouchers
        for r in tally_rows:
            if ("tally", r["voucher_no"]) in existing_same_hash:
                continue
            pid = r["party_id"] or alias_to_pid.get(r["party_ledger"], "") or ""
            pname = party_names.get(pid, r["party_ledger"] or "")
            to_upsert.append(
                self._apply_rules(
                    source="tally",
                    source_id=r["voucher_no"],
                    txn_date=r["voucher_date"],
                    party_id=pid,
                    party_type=party_types.get(pid, ""),
                    direction=r["direction"],
                    amount=float(r["amount"]),
                    raw_text=f"{r['party_ledger']} {pname} {r['narration']}",
                    ref_cheque_no="",
                    explicit_ref="",
                    doc_type="",
                    voucher_type=r["voucher_type"],
                    compiled=compiled,
                    party_refs=party_refs,
                    party_ref_sets=party_ref_sets,
                )
            )

        # 3. Process Bank transactions
        for r in bank_rows:
            if ("bank", r["txn_id"]) in existing_same_hash:
                continue
            t_pid, t_ledger = bank_to_tally_ctx.get(r["txn_id"], ("", ""))
            pid = alias_to_pid.get(r["description"], "") or t_pid or ""
            pname = party_names.get(pid, "")
            rec = self._apply_rules(
                source="bank",
                source_id=r["txn_id"],
                txn_date=r["txn_date"],
                party_id=pid,
                party_type=party_types.get(pid, ""),
                direction=r["direction"],
                amount=float(r["amount"]),
                raw_text=f"{pname} {r['description']} {r['ref_cheque_no']}",
                ref_cheque_no=r["ref_cheque_no"] or "",
                explicit_ref="",
                doc_type="",
                voucher_type="",
                compiled=compiled,
                party_refs=party_refs,
                party_ref_sets=party_ref_sets,
            )
            # If bank description alone left category Uncategorized, fall back to linked Tally ledger
            if rec.category == compiled.get("default_category", "Uncategorized") and t_ledger:
                rec = self._apply_rules(
                    source="bank",
                    source_id=r["txn_id"],
                    txn_date=r["txn_date"],
                    party_id=pid,
                    party_type=party_types.get(pid, ""),
                    direction=r["direction"],
                    amount=float(r["amount"]),
                    raw_text=f"{pname} {r['description']} {r['ref_cheque_no']}",
                    ref_cheque_no=r["ref_cheque_no"] or "",
                    explicit_ref="",
                    doc_type="",
                    voucher_type="",
                    compiled=compiled,
                    party_refs=party_refs,
                    party_ref_sets=party_ref_sets,
                    category_fallback_text=t_ledger,
                )
            to_upsert.append(rec)

        if to_upsert:
            self.db.upsert_standard_records(to_upsert, rule_hash)

        all_rows = self.db.conn.execute(
            """
            SELECT source, source_id, txn_date, party_id, direction, amount, category, reference, flags
            FROM standard_records
            ORDER BY txn_date, source, source_id
            """
        ).fetchall()

        out_path = Path(output_csv)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["source", "source_id", "txn_date", "party_id", "direction", "amount", "category", "reference", "flags"]
            )
            for row in all_rows:
                writer.writerow(
                    [
                        row["source"],
                        row["source_id"],
                        row["txn_date"],
                        row["party_id"],
                        row["direction"],
                        f"{float(row['amount']):.2f}",
                        row["category"],
                        row["reference"],
                        row["flags"],
                    ]
                )

        return to_upsert

    def _apply_rules(
        self,
        source: str,
        source_id: str,
        txn_date: str,
        party_id: str,
        party_type: str,
        direction: str,
        amount: float,
        raw_text: str,
        ref_cheque_no: str,
        explicit_ref: str,
        doc_type: str,
        voucher_type: str,
        compiled: dict[str, Any],
        party_refs: dict[str, list[str]],
        party_ref_sets: dict[str, set[str]],
        category_fallback_text: str = "",
    ) -> StandardRecord:
        trace: dict[str, str] = {}
        ref_cfg = compiled.get("reference_rules") or {}
        if isinstance(ref_cfg, list):
            ref_cfg = ref_cfg[0] if ref_cfg else {}
        validate_party = bool(ref_cfg.get("validate_against_party_sap", False))

        # 1. Resolve reference(s)
        resolved_refs: list[str] = []
        if explicit_ref:
            resolved_refs.append(explicit_ref)
            trace["reference"] = "SAP_EXPLICIT"
        else:
            extracted = ReferenceExtractor.extract_all(raw_text)
            if validate_party:
                if party_id and party_id in party_ref_sets:
                    for r in extracted:
                        if r.upper() in party_ref_sets[party_id]:
                            resolved_refs.append(r.upper())
                    # Also resolve standalone/embedded bill numbers (e.g. '636', '2112', 'RKLC795')
                    # unless an explicit full slash-reference (e.g. 'MSW/719/62-27') already failed validation
                    has_unmatched_slash_ref = bool(re.search(r"\b[A-Z]{2,6}/\d{1,5}/\d{2}-\d{2}\b", raw_text, re.I)) and not resolved_refs
                    if not has_unmatched_slash_ref:
                        for num in re.findall(r"(?:[A-Z]{2,6}|^|\b)(\d{3,5})\b", raw_text, re.I):
                            for pr in party_refs[party_id]:
                                if f"/{num}/" in pr or pr.upper() == f"INV-{num}":
                                    if pr not in resolved_refs:
                                        resolved_refs.append(pr)
                    if resolved_refs:
                        trace["reference"] = ref_cfg.get("id", "REF_PARTY_SAP")
            else:
                if extracted:
                    resolved_refs.extend(extracted)
                    trace["reference"] = "REF_REGEX"
                elif party_id and party_id in party_refs:
                    for num in ReferenceExtractor.extract_numbers(raw_text):
                        hits = [pr for pr in party_refs[party_id] if f"/{num}/" in pr or pr.endswith(f"-{num}")]
                        if hits:
                            resolved_refs.append(hits[0])
                            trace["reference"] = "REF_PARTY_BILL_LOOKUP"
                            break

        ref = ";".join(sorted(set(resolved_refs)))

        # 2. Resolve category
        category = compiled.get("default_category", "Uncategorized")
        trace["category"] = "DEFAULT"
        text_l = f"{raw_text} {category_fallback_text}".lower()
        for cat_rule in compiled.get("categories", []):
            sources = cat_rule.get("sources") or ["sap", "tally", "bank"]
            if source not in sources:
                continue
            dts = cat_rule.get("doc_types") or []
            if dts and doc_type not in dts:
                continue
            vts = cat_rule.get("voucher_types") or []
            if vts and voucher_type not in vts:
                continue
            pts = cat_rule.get("party_types") or []
            if pts and party_type not in pts:
                continue
            kws = [k.lower() for k in cat_rule.get("keywords", []) if k]
            if kws and not any(re.search(rf"\b{re.escape(kw)}s?\b", text_l) for kw in kws):
                continue
            category = cat_rule["category"]
            trace["category"] = cat_rule.get("id", "CAT_RULE")
            break

        # 3. Evaluate flags
        flags: list[str] = []
        flag_trace: list[str] = []
        field_values = {
            "amount": amount,
            "txn_date": txn_date,
            "party_id": party_id,
            "party_type": party_type,
            "reference": ref,
            "category": category,
            "direction": direction,
            "source": source,
            "voucher_type": voucher_type,
            "doc_type": doc_type,
            "description": raw_text,
            "ref_cheque_no": ref_cheque_no,
        }
        for f_rule in compiled.get("flag_rules", []):
            sources = f_rule.get("sources") or ["sap", "tally", "bank"]
            if source not in sources:
                continue
            matched = False
            if "all_of" in f_rule:
                matched = all(
                    self._eval_condition(field_values.get(c.get("field", "")), c.get("op", ""), c.get("value"))
                    for c in f_rule["all_of"]
                )
            elif "any_of" in f_rule:
                matched = any(
                    self._eval_condition(field_values.get(c.get("field", "")), c.get("op", ""), c.get("value"))
                    for c in f_rule["any_of"]
                )
            elif "field" in f_rule:
                matched = self._eval_condition(
                    field_values.get(f_rule.get("field", "")), f_rule.get("op", ""), f_rule.get("value")
                )
            if matched:
                flags.append(str(f_rule["flag"]))
                flag_trace.append(f_rule.get("id", "FLAG_RULE"))

        if flag_trace:
            trace["flags"] = ",".join(flag_trace)

        return StandardRecord(
            source=source,
            source_id=source_id,
            txn_date=txn_date,
            party_id=party_id,
            direction=direction,
            amount=round(amount, 2),
            category=category,
            reference=ref,
            flags=tuple(sorted(set(flags))),
            rule_trace=trace,
        )

    @staticmethod
    def _eval_condition(val: Any, op: str, target: Any) -> bool:
        if op == "is_empty":
            return not str(val or "").strip()
        if op == "is_not_empty":
            return bool(str(val or "").strip())
        if op == "is_weekend":
            from datetime import datetime as _dt

            try:
                return _dt.strptime(str(val), "%Y-%m-%d").weekday() >= 5
            except ValueError:
                return False
        if op == "is_month_end":
            from calendar import monthrange as _mr
            from datetime import datetime as _dt

            try:
                d = _dt.strptime(str(val), "%Y-%m-%d")
                return d.day == _mr(d.year, d.month)[1]
            except ValueError:
                return False
        if op == "in":
            return str(val) in [str(t) for t in (target or [])]
        if op == "not_in":
            return str(val) not in [str(t) for t in (target or [])]
        if op == "contains":
            return str(target or "").lower() in str(val or "").lower()
        if op == "contains_any":
            s = str(val or "").lower()
            return any(str(t).lower() in s for t in (target or []))
        if op == "regex":
            return bool(re.search(str(target or ""), str(val or ""), re.IGNORECASE))
        if op == "==":
            return str(val) == str(target)
        if op == "!=":
            return str(val) != str(target)
        try:
            num_val = float(val)
            num_tgt = float(target)
        except (TypeError, ValueError):
            return False
        if op == ">":
            return num_val > num_tgt
        if op == ">=":
            return num_val >= num_tgt
        if op == "<":
            return num_val < num_tgt
        if op == "<=":
            return num_val <= num_tgt
        return False
