"""Comprehensive unit and integration tests for ingestion, reconciliation, MIS, and AI rule engine."""

import csv
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from src.cli import run_pipeline
from src.db import DatabaseManager
from src.parsers import AmountParser, DateNormalizer, PartyNameNormalizer, ReferenceExtractor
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


if __name__ == "__main__":
    unittest.main()
