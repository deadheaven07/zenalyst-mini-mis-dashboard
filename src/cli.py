"""Single-command CLI entrypoint for ingestion, reconciliation, MIS, and AI rule engine."""

import argparse
import csv
import json
from pathlib import Path
import sys

from .db import DatabaseManager
from .exceptions import ExceptionDetector
from .ingest import DataIngestor
from .mis import MISCalculator
from .reconcile import ReconciliationEngine
from .rule_compiler import AIRuleCompiler
from .rule_engine import RuleExecutor


def run_pipeline(
    input_dir: str | Path,
    output_dir: str | Path,
    rules_file: str | Path | None = None,
    db_path: str | Path | None = None,
) -> dict:
    in_path = Path(input_dir)
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    resolved_db = Path(db_path) if db_path else out_path / "mis_reconciliation.db"
    db = DatabaseManager(resolved_db)

    try:
        # 1. Ingest & resolve parties
        ingestor = DataIngestor(db)
        resolver = ingestor.ingest_folder(in_path)

        bank_rows = db.conn.execute("SELECT txn_id, description FROM bank_transactions").fetchall()
        bank_party_map = {
            r["txn_id"]: resolver.resolve(r["description"], is_bank_description=True)[0]
            for r in bank_rows
        }

        # 2. Reconcile
        engine = ReconciliationEngine(db, bank_party_map)
        ctx = engine.run()

        # 3. Detect exceptions
        detector = ExceptionDetector(db)
        exceptions = detector.detect(ctx)

        # 4. Compute MIS
        mis_calc = MISCalculator(db)
        mis_summary = mis_calc.compute_all_months()

        # 5. Export core output files
        _write_matches_csv(out_path / "matches.csv", ctx.links)
        _write_exceptions_csv(out_path / "exceptions.csv", exceptions)
        with open(out_path / "mis_summary.json", "w", encoding="utf-8") as f:
            json.dump(mis_summary, f, indent=2)

        # 6. Bonus: AI Rule Engine if --rules is provided
        if rules_file:
            rules_text = Path(rules_file).read_text(encoding="utf-8")
            compiler = AIRuleCompiler(db)
            rule_hash, compiled, ambiguities = compiler.compile(rules_text)
            with open(out_path / "compiled_rules.json", "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "rule_hash": rule_hash,
                        "ambiguities": ambiguities,
                        "compiled_rules": compiled,
                    },
                    f,
                    indent=2,
                )
            if ambiguities:
                print(
                    f"[Rule Engine] Flagged {len(ambiguities)} ambiguous rule(s) in rules file.",
                    file=sys.stderr,
                )
            executor = RuleExecutor(db)
            executor.execute(rule_hash, compiled, out_path / "standard_records.csv")

        return mis_summary
    finally:
        db.close()


def _write_matches_csv(path: Path, links: list) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["match_id", "left_source", "left_id", "right_source", "right_id", "match_type", "confidence", "reason"]
        )
        for lk in links:
            writer.writerow(
                [
                    lk.match_id,
                    lk.left_source,
                    lk.left_id,
                    lk.right_source,
                    lk.right_id,
                    lk.match_type,
                    lk.confidence,
                    lk.reason,
                ]
            )


def _write_exceptions_csv(path: Path, exceptions: list) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["source", "record_id", "exception_type", "note"])
        for ex in exceptions:
            writer.writerow([ex.source, ex.record_id, ex.exception_type, ex.note])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="run",
        description="Zenalyst Mini MIS & Reconciliation Pipeline",
    )
    parser.add_argument("--input", required=True, help="Folder containing SAP, Tally, and Bank CSVs")
    parser.add_argument("--output", required=True, help="Folder where output files will be written")
    parser.add_argument("--rules", required=False, help="Optional plain-English rules file for AI Rule Engine")
    parser.add_argument("--db", required=False, help="Optional SQLite DB path (defaults to <output>/mis_reconciliation.db)")
    args = parser.parse_args(argv)

    run_pipeline(
        input_dir=args.input,
        output_dir=args.output,
        rules_file=args.rules,
        db_path=args.db,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
