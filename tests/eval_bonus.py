"""Evaluates our July standard_records.csv against bonus/expected_july_standard_records.csv."""

import csv
from pathlib import Path
import sys


def main() -> int:
    pred_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("output/standard_records.csv")
    gold_path = Path("1_add_to_candidate_data_folder/bonus/expected_july_standard_records.csv")

    with open(gold_path, encoding="utf-8") as f:
        gold = {(r["source"], r["source_id"]): r for r in csv.DictReader(f)}
    with open(pred_path, encoding="utf-8") as f:
        pred = {
            (r["source"], r["source_id"]): r
            for r in csv.DictReader(f)
            if r["txn_date"].startswith("2026-07")
        }

    fields = ["txn_date", "party_id", "direction", "amount", "category", "reference", "flags"]
    exact_rows = 0
    field_hits = {k: 0 for k in fields}
    mismatches = []

    for key, gr in gold.items():
        pr = pred.get(key)
        if not pr:
            mismatches.append((key, "MISSING", gr, None))
            continue
        row_ok = True
        for k in fields:
            if pr[k] == gr[k]:
                field_hits[k] += 1
            else:
                row_ok = False
                if len(mismatches) < 15:
                    mismatches.append((key, k, gr[k], pr[k]))
        if row_ok:
            exact_rows += 1

    n = len(gold)
    print(f"July standard_records rows: pred={len(pred)}, gold={n}, exact_full_rows={exact_rows}/{n} ({exact_rows/n*100:.2f}%)")
    for k in fields:
        print(f"  {k:12s}: {field_hits[k]}/{n} ({field_hits[k]/n*100:.2f}%)")
    if mismatches:
        print("\nSample mismatches (up to 15):")
        for m in mismatches[:15]:
            print(" ", m)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
