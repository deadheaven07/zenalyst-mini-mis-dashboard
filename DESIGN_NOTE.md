# Database & Scaling Design Note

## 1. SQLite Schema & Design Choices
The database separates **normalized source entities**, **entity resolution mappings**, **reconciliation outputs**, and **rule-engine artifacts**:

- **Source Entities**: `sap_invoices` (`PK: document_no`), `tally_vouchers` (`PK: voucher_no`), `bank_transactions` (`PK: txn_id`, plus `row_order` to preserve statement ordering for closing balances), and `opening_balances` (`PK: as_of`).
- **Entity Resolution**: `parties` (`PK: party_id`) and `party_aliases` (`PK: alias_name`) cache noisy Tally/Bank-to-SAP party mappings so reconciliation passes join on integer/indexed `party_id` instead of recomputing string similarity.
- **Reconciliation & Exceptions**: `reconciliation_links` (`UNIQUE(left_source, left_id, right_source, right_id)`) stores every link with `match_id`, `match_type`, `confidence`, and `reason`. `exceptions` (`PK(source, record_id)`) enforces at most one exception per record.
- **AI Rule Engine**: `rule_sets` (`PK: rule_hash`) caches compiled JSON ASTs by SHA-256 hash; `standard_records` (`PK(source, source_id)`) stores standardized rows along with `rule_hash` and `rule_trace` for full auditability and incremental re-processing.

All ingestion tables use `INSERT ... ON CONFLICT DO UPDATE` upserts, making repeated runs strictly idempotent.

## 2. Indexes & Why
- `idx_sap_date_type (posting_date, document_type)`: Accelerates monthly `revenue`, `expenses`, and `top_5_vendors` aggregations.
- `idx_sap_party (party_id)` & `idx_sap_ref (reference)`: Speeds up `SapTallyReferencePass` and `SapTallyFuzzyPass` lookups.
- `idx_tally_party_amt (party_id, direction, amount)` & `idx_bank_date_amt (txn_date, direction, amount)`: Enables fast candidate filtering in `TallyBankExactPass` and `DuplicateTallyPass` without full-table scans.
- `idx_links_left (left_source, left_id)` & `idx_links_right (right_source, right_id)`: Optimizes `NOT EXISTS` queries for `unreconciled_count` and `receivables_outstanding` / `payables_outstanding`.
- `idx_std_rule (rule_hash, txn_date)`: Supports incremental rule execution when new data arrives or rules change.

## 3. Scaling to 50 Clients × 10 Lakh Transactions/Month Each
At 50 clients × 1M txns/month (~50M rows/month, ~600M rows/year), single-file SQLite would hit write-lock contention and single-node storage limits. To scale cleanly:

1. **Migrate to PostgreSQL with Declarative Partitioning**:
   - Add `client_id` to every table and composite-partition by `LIST (client_id)` → `RANGE (txn_date)` (monthly partitions). Each client-month partition (~1M rows) fits comfortably in memory and keeps B-tree indexes shallow.
2. **Batch & Async Ingestion**:
   - Stream CSVs via `COPY` into unlogged staging tables, normalize in bulk SQL/Polars, and upsert into partitioned tables via a worker queue (e.g. Celery/Temporal) per `client_id` so clients never block each other.
3. **Pre-Aggregated MIS Materialized Views**:
   - Maintain incremental monthly summary tables per `(client_id, month)` updated on reconciliation completion so CFO dashboard queries return in <10 ms.
4. **AI Rule Engine at Scale**:
   - Because rules are compiled **once per `rule_hash`** into deterministic predicates, evaluating 50M rows requires **zero LLM calls** and can be pushed down into vectorized Polars/SQL expressions.
