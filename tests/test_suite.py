"""Comprehensive unit and integration tests for ingestion, reconciliation, MIS, and AI rule engine."""

import csv
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from src.cli import run_pipeline
from src.db import DatabaseManager
from src.exceptions import ExceptionDetector
from src.mis import MISCalculator
from src.models import BankTransaction, SapInvoice, TallyVoucher
from src.parsers import AmountParser, DateNormalizer, PartyNameNormalizer, ReferenceExtractor
from src.reconcile import ReconciliationEngine
from src.rule_compiler import AIRuleCompiler, LLMClient
from src.rule_engine import RuleExecutor


ROOT = Path(__file__).resolve().parent.parent


class TestParsers(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(DateNormalizer.to_iso("21.05.2026"), "2026-05-21")
        self.assertEqual(DateNormalizer.to_iso("4-Jul-26"), "2026-07-04")
        self.assertEqual(DateNormalizer.to_iso("04/07/2026"), "2026-07-04")

    def test_amounts(self):
        self.assertEqual(AmountParser.parse("16,11,944.26"), 1611944.26)
        self.assertEqual(AmountParser.parse(""), 0.0)

    def test_references(self):
        self.assertEqual(
            ReferenceExtractor.extract_all("Recd against Inv 2133, 2168, TDS deducted"),
            ["INV-2133", "INV-2168"],
        )
        self.assertEqual(
            ReferenceExtractor.extract_all("Being payment against bill no SBC/897/26-27"),
            ["SBC/897/26-27"],
        )

    def test_bank_counterparty(self):
        self.assertEqual(
            PartyNameNormalizer.extract_bank_counterparty(
                "RTGS DR-KKBK0285356-GANESH PLUMBING SUPPLI 636"
            ),
            "GANESH PLUMBING SUPPLI 636",
        )


class TestEndToEndAndIdempotency(unittest.TestCase):
    def test_idempotent_pipeline_and_rule_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            rules_path = ROOT / "tests" / "rules_sample.md"

            # Run 1
            run_pipeline(ROOT, out_dir, rules_file=rules_path)
            db_path = out_dir / "mis_reconciliation.db"
            conn = sqlite3.connect(db_path)
            counts_1 = {
                t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("sap_invoices", "tally_vouchers", "bank_transactions", "reconciliation_links", "exceptions", "standard_records")
            }
            conn.close()

            # Run 2 (must not create duplicates)
            run_pipeline(ROOT, out_dir, rules_file=rules_path)
            conn = sqlite3.connect(db_path)
            counts_2 = {
                t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("sap_invoices", "tally_vouchers", "bank_transactions", "reconciliation_links", "exceptions", "standard_records")
            }
            conn.close()
            self.assertEqual(counts_1, counts_2)

            # Verify all required output files exist
            for fn in ("matches.csv", "exceptions.csv", "mis_summary.json", "standard_records.csv"):
                self.assertTrue((out_dir / fn).exists(), f"Missing {fn}")

            # Verify 3 months in mis_summary.json
            mis = json.loads((out_dir / "mis_summary.json").read_text())
            self.assertEqual(sorted(mis.keys()), ["2026-07", "2026-08", "2026-09"])

            # Verify PDF page 6 bank line example in standard_records.csv
            with open(out_dir / "standard_records.csv", encoding="utf-8") as f:
                rows = {
                    (r["source"], r["source_id"]): r
                    for r in csv.DictReader(f)
                }
            ex = rows[("bank", "T26070300014")]
            self.assertEqual(ex["txn_date"], "2026-07-03")
            self.assertEqual(ex["party_id"], "V20129")
            self.assertEqual(ex["direction"], "out")
            self.assertEqual(ex["amount"], "810245.75")
            self.assertEqual(ex["category"], "Materials")
            self.assertEqual(ex["reference"], "GPS/636/26-27")
            self.assertEqual(ex["flags"], "HIGH_VALUE")

    def test_rule_change_reprocesses_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "test.db")
            compiler = AIRuleCompiler(db, llm_client=None)
            h1, c1, _ = compiler.compile("- Category: Alpha -> foo\n- Flag BIG when amount > 100")
            h2, c2, _ = compiler.compile("- Category: Beta -> foo\n- Flag HUGE when amount > 50")
            self.assertNotEqual(h1, h2)
            self.assertEqual(c1["categories"][0]["category"], "Alpha")
            self.assertEqual(c2["categories"][0]["category"], "Beta")
            db.close()

    def test_llm_compiler_path_and_ast_normalization(self):
        class _FakeLLM(LLMClient):
            def __init__(self):
                self.calls = 0

            def complete_json(self, system_prompt: str, user_prompt: str) -> str:
                self.calls += 1
                return json.dumps({
                    "categories": [{"name": "Revenue", "doc_type": "Sales", "sources": ["sap"]}],
                    "flag_rules": [{"flag_name": "high_value", "field": "amount", "op": ">=", "value": 1000000}],
                    "ambiguities": [{"rule": "Example", "issue": "Ambiguous threshold"}],
                })

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "llm.db")
            fake = _FakeLLM()
            compiler = AIRuleCompiler(db, llm_client=fake)
            h1, ast1, amb1 = compiler.compile("Sales invoices are Revenue. Flag high_value >= 1000000.")
            h2, ast2, amb2 = compiler.compile("Sales invoices are Revenue. Flag high_value >= 1000000.")
            self.assertEqual(fake.calls, 1)  # Cached on second compile
            self.assertEqual(h1, h2)
            self.assertEqual(ast1["categories"][0]["category"], "Revenue")
            self.assertEqual(ast1["categories"][0]["doc_types"], ["Sales"])
            self.assertEqual(ast1["flag_rules"][0]["flag"], "high_value")
            self.assertEqual(len(amb1), 1)
            self.assertEqual(amb1, amb2)
            db.close()


class TestReconciliationAndMISUnit(unittest.TestCase):
    def test_duplicate_combined_fee_and_direction_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "recon.db")
            db.upsert_parties([("V1", "Alpha Cements Pvt Ltd", "alpha cements", "Vendor")])
            db.upsert_parties([("C1", "Beta Builders Ltd", "beta builders", "Customer")])

            # 1. Duplicate Tally payment (PMT-002 should be flagged duplicate of PMT-001)
            # 2. Combined receipts RCT-001 + RCT-002 -> B2 with Rs 11.80 bank charge
            # 3. Direction-inverted voucher RCT-003 ('in') vs B3 ('out')
            db.upsert_tally_vouchers([
                TallyVoucher("PMT-001", "2026-07-02", "Payment", "Alpha Cements", "V1", "Pay 1", 0.0, 10000.0, "out", 10000.0),
                TallyVoucher("PMT-002", "2026-07-02", "Payment", "Alpha Cements", "V1", "Pay 1 dup", 0.0, 10000.0, "out", 10000.0),
                TallyVoucher("RCT-001", "2026-07-05", "Receipt", "Beta Builders", "C1", "Part 1", 20000.0, 0.0, "in", 20000.0),
                TallyVoucher("RCT-002", "2026-07-05", "Receipt", "Beta Builders", "C1", "Part 2", 30000.0, 0.0, "in", 30000.0),
                TallyVoucher("RCT-003", "2026-07-08", "Receipt", "Alpha Cements", "V1", "Being payment to Alpha", 5000.0, 0.0, "in", 5000.0),
            ])
            db.upsert_bank_transactions([
                BankTransaction("B1", "2026-07-03", "2026-07-03", "RTGS DR-HDFC-ALPHA CEMENTS", "R1", 10000.0, 0.0, "out", 10000.0, 90000.0, 1),
                BankTransaction("B2", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R2", 0.0, 49988.20, "in", 49988.20, 139988.20, 2),
                BankTransaction("B3", "2026-07-08", "2026-07-08", "NEFT DR-HDFC-ALPHA CEMENTS", "R3", 5000.0, 0.0, "out", 5000.0, 134988.20, 3),
            ])

            engine = ReconciliationEngine(db, {"B1": "V1", "B2": "C1", "B3": "V1"})
            ctx = engine.run()
            excs = {(e.source, e.record_id): e.exception_type for e in ExceptionDetector(db).detect(ctx)}

            self.assertEqual(excs[("tally", "PMT-002")], "duplicate")
            self.assertEqual(excs[("tally", "RCT-002")], "amount_mismatch")
            self.assertEqual(excs[("tally", "RCT-003")], "needs_review")
            self.assertEqual(excs[("bank", "B3")], "needs_review")
            db.close()

    def test_sales_partial_payment_not_marked_settled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "mis.db")
            db.upsert_parties([("C1", "Beta Builders Ltd", "beta builders", "Customer")])
            # Net 100,000 + GST 18,000 = Gross 118,000. 2% TDS = 2,000 -> full net-of-TDS = 116,000.
            # 91% payment (107,380) must NOT be treated as settled even though it's within 10% of gross.
            db.upsert_sap_invoices([
                SapInvoice("9001", "2026-07-01", "2026-07-31", "Sales", "C1", "Beta Builders Ltd", "INV-9001", 100000.0, 18000.0, 118000.0),
            ])
            db.upsert_tally_vouchers([
                TallyVoucher("RCT-9001", "2026-07-10", "Receipt", "Beta Builders", "C1", "against Inv 9001 part", 107380.0, 0.0, "in", 107380.0),
            ])
            ctx = ReconciliationEngine(db, {}).run()
            mis = MISCalculator(db).compute_month("2026-07")
            self.assertEqual(mis["receivables_outstanding"], 118000.0)
            db.close()

    def test_missing_csv_header_raises_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "sap_invoices.csv").write_text("Posting Date,Document No\n01.07.2026,1\n", encoding="utf-8")
            (p / "tally_vouchers.csv").write_text("Date,Voucher Type,Voucher No,Party Ledger,Narration,Debit,Credit\n", encoding="utf-8")
            (p / "bank_statement.csv").write_text("Txn Date,Description,Debit,Credit,Balance,Txn ID\n", encoding="utf-8")
            with self.assertRaises(ValueError) as cm:
                run_pipeline(p, p / "out")
            self.assertIn("Missing required column", str(cm.exception))

    def test_ambiguous_same_day_same_amount_sap_tie_marks_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "tie.db")
            db.upsert_parties([("V1", "Alpha Cements Pvt Ltd", "alpha cements", "Vendor")])
            db.upsert_sap_invoices([
                SapInvoice("5001", "2026-07-01", "2026-07-31", "Purchase", "V1", "Alpha Cements Pvt Ltd", "AC/1/26-27", 10000.0, 1800.0, 11800.0),
                SapInvoice("5002", "2026-07-01", "2026-07-31", "Purchase", "V1", "Alpha Cements Pvt Ltd", "AC/2/26-27", 10000.0, 1800.0, 11800.0),
            ])
            db.upsert_tally_vouchers([
                TallyVoucher("PMT-99", "2026-07-05", "Payment", "Alpha Cements", "V1", "Payment on account", 0.0, 11800.0, "out", 11800.0),
            ])
            db.upsert_bank_transactions([
                BankTransaction("B1", "2026-07-06", "2026-07-06", "RTGS DR-HDFC-ALPHA CEMENTS", "R1", 11800.0, 0.0, "out", 11800.0, 88200.0, 1),
            ])
            ctx = ReconciliationEngine(db, {"B1": "V1"}).run()
            sap_links = [l for l in ctx.links if l.left_source == "sap"]
            self.assertEqual(len(sap_links), 1)
            self.assertEqual(sap_links[0].match_type, "review")
            excs = {(e.source, e.record_id): e.exception_type for e in ExceptionDetector(db).detect(ctx)}
            self.assertEqual(excs[("tally", "PMT-99")], "needs_review")
            db.close()

    def test_one_tally_voucher_to_multiple_bank_lines_and_fee(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "one_to_many.db")
            db.upsert_parties([("V1", "Alpha Cements Pvt Ltd", "alpha cements", "Vendor")])
            # 1 Payment voucher PMT-100 (50,000) settled across 2 bank debits (30,000 + 19,988.20 = 49,988.20, Rs 11.80 fee)
            db.upsert_tally_vouchers([
                TallyVoucher("PMT-100", "2026-07-05", "Payment", "Alpha Cements", "V1", "Split payment", 0.0, 50000.0, "out", 50000.0),
            ])
            db.upsert_bank_transactions([
                BankTransaction("B10", "2026-07-06", "2026-07-06", "RTGS DR-HDFC-ALPHA CEMENTS", "R10", 30000.0, 0.0, "out", 30000.0, 70000.0, 1),
                BankTransaction("B11", "2026-07-06", "2026-07-06", "RTGS DR-HDFC-ALPHA CEMENTS", "R11", 19988.20, 0.0, "out", 19988.20, 50011.80, 2),
            ])
            ctx = ReconciliationEngine(db, {"B10": "V1", "B11": "V1"}).run()
            tb_links = [(l.left_id, l.right_id, l.match_type) for l in ctx.links if l.left_source == "tally"]
            self.assertEqual(sorted(tb_links), [("PMT-100", "B10", "fuzzy"), ("PMT-100", "B11", "fuzzy")])
            excs = {(e.source, e.record_id): e.exception_type for e in ExceptionDetector(db).detect(ctx)}
            self.assertEqual(excs[("tally", "PMT-100")], "amount_mismatch")
            db.close()

    def test_one_to_many_bank_ambiguity_routes_to_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "ambig_1m.db")
            db.upsert_parties([("C1", "Beta Builders Ltd", "beta builders", "Customer")])
            # 1 Receipt (30,000) and 3 bank credits (10k, 20k, 30k? No: 10k, 20k, 10k, 20k -> 10k+20k twice)
            # Use 10k, 20k, 15k, 15k -> two distinct pairs sum to 30,000!
            db.upsert_tally_vouchers([
                TallyVoucher("RCT-200", "2026-07-05", "Receipt", "Beta Builders", "C1", "Ambiguous split", 30000.0, 0.0, "in", 30000.0),
            ])
            db.upsert_bank_transactions([
                BankTransaction("B20", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R20", 0.0, 10000.0, "in", 10000.0, 10000.0, 1),
                BankTransaction("B21", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R21", 0.0, 20000.0, "in", 20000.0, 30000.0, 2),
                BankTransaction("B22", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R22", 0.0, 15000.0, "in", 15000.0, 45000.0, 3),
                BankTransaction("B23", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R23", 0.0, 15000.0, "in", 15000.0, 60000.0, 4),
            ])
            ctx = ReconciliationEngine(db, {"B20": "C1", "B21": "C1", "B22": "C1", "B23": "C1"}).run()
            self.assertTrue(any(l.match_type == "review" for l in ctx.links))
            excs = {(e.source, e.record_id): e.exception_type for e in ExceptionDetector(db).detect(ctx)}
            self.assertEqual(excs[("tally", "RCT-200")], "needs_review")
            # All 4 candidate bank lines must be marked review and not left unmatched
            for b_id in ("B20", "B21", "B22", "B23"):
                self.assertEqual(excs[("bank", b_id)], "needs_review")
                self.assertNotIn(b_id, ctx.unmatched_bank)
            db.close()

    def test_one_to_many_overlapping_ambiguous_candidates_not_stolen_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "overlap_ambig.db")
            db.upsert_parties([("C1", "Beta Builders Ltd", "beta builders", "Customer")])
            # RCT-300 (30,000) has two overlapping subsets: (B30+B31) and (B30+B32)
            # PMT-301 is a direction-inverted voucher of 20,000 that must NOT silently steal B32
            db.upsert_tally_vouchers([
                TallyVoucher("RCT-300", "2026-07-05", "Receipt", "Beta Builders", "C1", "Split", 30000.0, 0.0, "in", 30000.0),
                TallyVoucher("PMT-301", "2026-07-06", "Payment", "Beta Builders", "C1", "Inverted", 0.0, 20000.0, "out", 20000.0),
            ])
            db.upsert_bank_transactions([
                BankTransaction("B30", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R30", 0.0, 10000.0, "in", 10000.0, 10000.0, 1),
                BankTransaction("B31", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R31", 0.0, 20000.0, "in", 20000.0, 30000.0, 2),
                BankTransaction("B32", "2026-07-05", "2026-07-05", "RTGS CR-ICIC-BETA BUILDERS", "R32", 0.0, 20000.0, "in", 20000.0, 50000.0, 3),
            ])
            ctx = ReconciliationEngine(db, {"B30": "C1", "B31": "C1", "B32": "C1"}).run()
            review_bank_ids = {l.right_id for l in ctx.links if l.left_id == "RCT-300" and l.match_type == "review"}
            self.assertEqual(review_bank_ids, {"B30", "B31", "B32"})
            pmt_links = [l for l in ctx.links if l.left_id == "PMT-301"]
            self.assertEqual(pmt_links, [])
            db.close()


if __name__ == "__main__":
    unittest.main()
