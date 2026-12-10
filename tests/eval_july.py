"""Evaluates our July output against answer_key_july/ using the assignment's scoring rubric."""

import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.parsers import DateNormalizer


def load_links(path: Path, filter_july: bool = False, tally_dates: dict[str, str] | None = None, bank_dates: dict[str, str] | None = None) -> set[tuple[str, str, str, str]]:
    links: set[tuple[str, str, str, str]] = set()
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["match_type"] == "review":
                continue
            ls, lid, rs, rid = r["left_source"], r["left_id"], r["right_source"], r["right_id"]
            # Normalize order: sap < tally < bank
            order = {"sap": 0, "tally": 1, "bank": 2}
            if order[ls] > order[rs]:
                ls, lid, rs, rid = rs, rid, ls, lid
            if filter_july and tally_dates and bank_dates:
                if ls == "sap" and rs == "tally":
                    if not tally_dates.get(rid, "").startswith("2026-07"):
                        continue
                elif ls == "tally" and rs == "bank":
                    t_in = tally_dates.get(lid, "").startswith("2026-07")
                    b_in = bank_dates.get(rid, "").startswith("2026-07")
                    if not (t_in or b_in):
                        continue
            links.add((ls, lid, rs, rid))
    return links


def f1_score(pred: set, gold: set) -> tuple[float, float, float]:
    tp = len(pred & gold)
    prec = tp / len(pred) if pred else 0.0
    rec = tp / len(gold) if gold else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    return prec, rec, f1


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("output")
    with open("tally_vouchers.csv", encoding="utf-8") as f:
        tally_dates = {r["Voucher No"]: DateNormalizer.to_iso(r["Date"]) for r in csv.DictReader(f)}
    with open("bank_statement.csv", encoding="utf-8") as f:
        bank_dates = {r["Txn ID"]: DateNormalizer.to_iso(r["Txn Date"]) for r in csv.DictReader(f)}

    gold_links = load_links(Path("answer_key_july/matches.csv"))
    pred_links = load_links(out_dir / "matches.csv", filter_july=True, tally_dates=tally_dates, bank_dates=bank_dates)

    p_l, r_l, f1_l = f1_score(pred_links, gold_links)
    print(f"Matches F1: {f1_l:.4f} (P={p_l:.4f}, R={r_l:.4f}, pred={len(pred_links)}, gold={len(gold_links)})")
    if gold_links - pred_links:
        print("  Sample missed links (up to 10):")
        for x in sorted(gold_links - pred_links)[:10]:
            print("   ", x)
    if pred_links - gold_links:
        print("  Sample extra links (up to 10):")
        for x in sorted(pred_links - gold_links)[:10]:
            print("   ", x)

    with open("answer_key_july/exceptions.csv", encoding="utf-8") as f:
        gold_exc = {(r["source"], r["record_id"], r["exception_type"]) for r in csv.DictReader(f)}
    with open(out_dir / "exceptions.csv", encoding="utf-8") as f:
        pred_exc = set()
        for r in csv.DictReader(f):
            src, rid = r["source"], r["record_id"]
            if src == "tally" and not tally_dates.get(rid, "").startswith("2026-07"):
                continue
            if src == "bank" and not bank_dates.get(rid, "").startswith("2026-07"):
                continue
            pred_exc.add((src, rid, r["exception_type"]))

    p_e, r_e, f1_e = f1_score(pred_exc, gold_exc)
    print(f"Exceptions F1: {f1_e:.4f} (P={p_e:.4f}, R={r_e:.4f}, pred={len(pred_exc)}, gold={len(gold_exc)})")
    print("  Gold exc:", sorted(gold_exc))
    print("  Pred exc:", sorted(pred_exc))

    with open("answer_key_july/mis_summary.json", encoding="utf-8") as f:
        gold_mis = json.load(f)["2026-07"]
    with open(out_dir / "mis_summary.json", encoding="utf-8") as f:
        pred_mis = json.load(f)["2026-07"]

    print("\nMIS comparison (2026-07):")
    hits = 0
    total = 0
    for k, gv in gold_mis.items():
        pv = pred_mis.get(k)
        total += 1
        if k == "top_5_vendors":
            g_names = [x["vendor"] for x in gv]
            p_names = [x["vendor"] for x in (pv or [])]
            ok = g_names == p_names
        else:
            ok = abs(float(gv) - float(pv)) <= 1.0
        hits += int(ok)
        print(f"  {k:25s}: {'OK' if ok else 'DIFF'} | pred={pv} | gold={gv}")

    score = f1_l * 40 + f1_e * 20 + (hits / total) * 30 + 10
    print(f"\nEstimated July Core Score: {score:.2f} / 100")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
