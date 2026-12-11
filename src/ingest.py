"""Idempotent CSV and JSON ingestion into SQLite."""

import csv
import json
from pathlib import Path

from .db import DatabaseManager
from .models import BankTransaction, SapInvoice, TallyVoucher
from .parsers import AmountParser, DateNormalizer, PartyNameNormalizer
from .party_resolver import PartyResolver


class DataIngestor:
    """Loads SAP, Tally, Bank CSVs and opening balances into SQLite."""

    REQUIRED_SAP_COLS = {
        "Posting Date", "Document No", "Document Type",
        "Customer/Vendor ID", "Customer/Vendor Name", "Reference",
        "Net Amount", "GST Amount", "Gross Amount",
    }
    REQUIRED_TALLY_COLS = {
        "Date", "Voucher Type", "Voucher No", "Party Ledger", "Narration", "Debit", "Credit",
    }
    REQUIRED_BANK_COLS = {
        "Txn Date", "Description", "Debit", "Credit", "Balance", "Txn ID",
    }

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    @staticmethod
    def _validate_headers(reader: csv.DictReader, required: set[str], path: Path) -> None:
        fields = set(reader.fieldnames or [])
        missing = sorted(required - fields)
        if missing:
            raise ValueError(f"Missing required column(s) in {path.name}: {missing}")

    def ingest_folder(self, input_dir: str | Path) -> PartyResolver:
        folder = Path(input_dir)
        sap_path = folder / "sap_invoices.csv"
        tally_path = folder / "tally_vouchers.csv"
        bank_path = folder / "bank_statement.csv"
        opening_path = folder / "opening_balances.json"

        for p in (sap_path, tally_path, bank_path):
            if not p.exists():
                raise FileNotFoundError(f"Required input file not found: {p}")

        sap_invoices, sap_parties, party_types = self._load_sap(sap_path)
        self.db.upsert_parties(
            [
                (pid, cname, PartyNameNormalizer.normalize(cname), party_types[pid])
                for pid, cname in sap_parties.items()
            ]
        )
        self.db.upsert_sap_invoices(sap_invoices)

        resolver = PartyResolver(sap_parties)
        tally_vouchers, aliases = self._load_tally(tally_path, resolver)
        self.db.upsert_tally_vouchers(tally_vouchers)

        bank_txns, bank_aliases = self._load_bank(bank_path, resolver)
        self.db.upsert_bank_transactions(bank_txns)

        aliases.update(bank_aliases)
        self.db.upsert_party_aliases(
            [(alias, pid, src, score) for alias, (pid, src, score) in aliases.items()]
        )

        if opening_path.exists():
            with open(opening_path, encoding="utf-8") as f:
                ob = json.load(f)
            self.db.upsert_opening_balance(
                ob.get("as_of", "2026-07-01"),
                float(ob.get("tally_bank_ledger_opening_balance", 0.0)),
                float(ob.get("bank_statement_opening_balance", 0.0)),
                ob.get("note", ""),
            )

        return resolver

    def _load_sap(
        self, path: Path
    ) -> tuple[list[SapInvoice], dict[str, str], dict[str, str]]:
        invoices: list[SapInvoice] = []
        parties: dict[str, str] = {}
        party_types: dict[str, str] = {}

        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            self._validate_headers(reader, self.REQUIRED_SAP_COLS, path)
            for row in reader:
                pid = row["Customer/Vendor ID"].strip()
                cname = row["Customer/Vendor Name"].strip()
                doc_type = row["Document Type"].strip()
                parties[pid] = cname
                party_types[pid] = "Customer" if doc_type == "Sales" else "Vendor"

                invoices.append(
                    SapInvoice(
                        document_no=row["Document No"].strip(),
                        posting_date=DateNormalizer.to_iso(row["Posting Date"]),
                        due_date=DateNormalizer.to_iso(row.get("Due Date", "")) or None,
                        document_type=doc_type,
                        party_id=pid,
                        party_name=cname,
                        reference=row["Reference"].strip(),
                        net_amount=AmountParser.parse(row["Net Amount"]),
                        gst_amount=AmountParser.parse(row["GST Amount"]),
                        gross_amount=AmountParser.parse(row["Gross Amount"]),
                    )
                )
        return invoices, parties, party_types

    def _load_tally(
        self, path: Path, resolver: PartyResolver
    ) -> tuple[list[TallyVoucher], dict[str, tuple[str, str, float]]]:
        vouchers: list[TallyVoucher] = []
        aliases: dict[str, tuple[str, str, float]] = {}

        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            self._validate_headers(reader, self.REQUIRED_TALLY_COLS, path)
            for row in reader:
                ledger = row["Party Ledger"].strip()
                pid, score = resolver.resolve(ledger, is_bank_description=False)
                if pid is not None:
                    aliases[ledger] = (pid, "tally", score)

                debit = AmountParser.parse(row.get("Debit"))
                credit = AmountParser.parse(row.get("Credit"))
                # In Tally bank book: Debit = money in, Credit = money out
                direction = "in" if debit > 0 else "out"
                amount = debit if debit > 0 else credit

                vouchers.append(
                    TallyVoucher(
                        voucher_no=row["Voucher No"].strip(),
                        voucher_date=DateNormalizer.to_iso(row["Date"]),
                        voucher_type=row["Voucher Type"].strip(),
                        party_ledger=ledger,
                        party_id=pid,
                        narration=row.get("Narration", "").strip(),
                        debit=debit,
                        credit=credit,
                        direction=direction,
                        amount=amount,
                    )
                )
        return vouchers, aliases

    def _load_bank(
        self, path: Path, resolver: PartyResolver
    ) -> tuple[list[BankTransaction], dict[str, tuple[str, str, float]]]:
        txns: list[BankTransaction] = []
        aliases: dict[str, tuple[str, str, float]] = {}

        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            self._validate_headers(reader, self.REQUIRED_BANK_COLS, path)
            for idx, row in enumerate(reader, start=1):
                desc = row.get("Description", "").strip()
                pid, score = resolver.resolve(desc, is_bank_description=True)
                if pid is not None:
                    aliases[desc] = (pid, "bank", score)

                debit = AmountParser.parse(row.get("Debit"))
                credit = AmountParser.parse(row.get("Credit"))
                # On bank statement: Credit = money in, Debit = money out
                direction = "in" if credit > 0 else "out"
                amount = credit if credit > 0 else debit

                txns.append(
                    BankTransaction(
                        txn_id=row["Txn ID"].strip(),
                        txn_date=DateNormalizer.to_iso(row["Txn Date"]),
                        value_date=DateNormalizer.to_iso(row.get("Value Date", "")) or None,
                        description=desc,
                        ref_cheque_no=row.get("Ref / Cheque No", "").strip(),
                        debit=debit,
                        credit=credit,
                        direction=direction,
                        amount=amount,
                        balance=AmountParser.parse(row.get("Balance")),
                        row_order=idx,
                    )
                )
        return txns, aliases
