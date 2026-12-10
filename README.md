# Zenalyst Mini MIS Dashboard & Reconciliation Engine

An end-to-end, idempotent financial reconciliation, MIS reporting, and AI-assisted rule standardization system built with **Python** and **SQLite**.

## How to Run

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Run the reconciliation & MIS pipeline (one command)
```bash
./run --input <folder_with_csvs> --output <output_folder>
```
This ingests `sap_invoices.csv`, `tally_vouchers.csv`, `bank_statement.csv`, and `opening_balances.json` into SQLite (`<output_folder>/mis_reconciliation.db`), runs multi-pass reconciliation, flags exceptions, and writes:
- `matches.csv`
- `exceptions.csv`
- `mis_summary.json`

### 3. Run with the Bonus AI Rule Engine
```bash
export GEMINI_API_KEY="your-key"   # or OPENAI_API_KEY
./run --input <folder_with_csvs> --output <output_folder> --rules <rules_file.md>
```
This compiles the plain-English rules **once** into a deterministic JSON AST (cached in SQLite by SHA-256 hash), flags any ambiguous/contradictory rules, applies them uniformly without per-row LLM calls, and outputs `standard_records.csv`.

### 4. Launch the Dashboard
```bash
streamlit run dashboard/app.py
```

---

## Architecture & SOLID Design
- **Domain Models (`src/models.py`)**: Immutable dataclasses for `SapInvoice`, `TallyVoucher`, `BankTransaction`, `ReconciliationLink`, `ExceptionRecord`, and `StandardRecord`.
- **Normalization (`src/parsers.py`)**: Normalizes 3 date formats (`DD.MM.YYYY`, `D-Mon-YY`, `DD/MM/YYYY`) to ISO `YYYY-MM-DD`, parses Indian-grouped amounts (`16,11,944.26`), strips legal suffixes, and extracts invoice/bill references.
- **Database (`src/db.py`)**: SQLite schema with `PRIMARY KEY` / `UNIQUE` constraints and `ON CONFLICT DO UPDATE` upserts so re-running never creates duplicates.
- **Party Resolution (`src/party_resolver.py`)**: Maps noisy Tally ledgers and Bank descriptions to canonical SAP `party_id`s using abbreviation expansion (`RMC`, `Edu`, `Dev`, `Comm`) and token-set fuzzy matching.
- **Reconciliation Engine (`src/reconcile.py`)**: Uses the **Strategy pattern** (`MatchingPass` subclasses) executed from highest-confidence to fuzziest:
  1. `DuplicateTallyPass`: Flags duplicate Tally vouchers before matching.
  2. `TallyBankExactPass`: 1-to-1 exact amount, direction, party/non-SAP ledger, and `[-5, +7]` day window.
  3. `TallyBankManyToOnePass`: Multiple Tally vouchers summing to one Bank line.
  4. `TallyBankJournalPass`: Monthly Journal vouchers (bank charges / FD interest) matched to corresponding bank lines.
  5. `TallyBankFeeMismatchPass`: Same party/direction/date window with small bank fee differences (≤ ₹100) → linked + flagged as `amount_mismatch`.
  6. `SapTallyReferencePass`: Explicit invoice references in Tally narration, accounting for Indian TDS rates (`0%`, `0.1%`, `1%`, `2%`, `5%`, `10%` on `net_amount`) and part payments.
  7. `SapTallyFuzzyPass`: Party + TDS-adjusted amount + posting date ordering, with reference-similarity tie-breaking.
  8. `SapTallyCombinedAndPartPass`: Combined vouchers (1-to-many) and unreferenced part payments (many-to-1).
- **Exceptions (`src/exceptions.py`)**: Enforces at most one exception per record, prioritizing `duplicate` and `amount_mismatch` over `unmatched` and `needs_review`. Unpaid SAP invoices are never flagged as exceptions.
- **MIS & BRS (`src/mis.py`)**: Computes all 9 monthly CFO metrics and a Bank Reconciliation Statement (BRS) from `opening_balances.json`.

---

## Assumptions
1. **Tally ↔ Bank Date Window**: Customer receipts can appear on the bank statement up to 5 days before Tally booking, and vendor payments can clear up to 7 days after Tally booking (`[-5, +7]` days).
2. **TDS Rates**: Standard rates `{0%, 0.1%, 1%, 2%, 5%, 10%}` applied to SAP `net_amount` (rounded to nearest rupee).
3. **Bank Fee Tolerance**: Differences up to ₹100 on matched Tally–Bank pairs are treated as bank charges (`amount_mismatch`) rather than unrelated transactions.
4. **AI Rule Engine**: If no LLM API key is set in the environment, `AIRuleCompiler` falls back to a deterministic structural parser for offline testing.
