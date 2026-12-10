"""Parsing and normalization utilities for heterogeneous finance exports."""

from datetime import datetime
import re
from typing import Optional


class DateNormalizer:
    """Converts SAP (DD.MM.YYYY), Tally (D-Mon-YY), and Bank (DD/MM/YYYY) dates to ISO."""

    _FORMATS = ("%d.%m.%Y", "%d-%b-%y", "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y")

    @classmethod
    def to_iso(cls, raw: str) -> str:
        text = (raw or "").strip()
        if not text:
            return ""
        for fmt in cls._FORMATS:
            try:
                return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        raise ValueError(f"Unrecognized date format: {raw!r}")

    @staticmethod
    def days_between(iso_a: str, iso_b: str) -> int:
        """Signed difference (iso_b - iso_a) in calendar days."""
        da = datetime.strptime(iso_a, "%Y-%m-%d")
        db = datetime.strptime(iso_b, "%Y-%m-%d")
        return (db - da).days


class AmountParser:
    """Parses Indian-grouped numbers like '16,11,944.26' into rounded floats."""

    @staticmethod
    def parse(raw: Optional[str]) -> float:
        text = (raw or "").strip().replace(",", "")
        if not text:
            return 0.0
        return round(float(text), 2)


class PartyNameNormalizer:
    """Strips legal suffixes and noise so party names compare cleanly across systems."""

    _NOISE_TOKENS = {
        "pvt", "ltd", "private", "limited", "llp", "co", "inc", "corp",
        "and", "the", "of", "m/s", "ms", "p", "oa"
    }

    @classmethod
    def normalize(cls, name: str) -> str:
        text = (name or "").lower()
        text = re.sub(r"[().&,/'\"-]", " ", text)
        tokens = [t for t in text.split() if t and t not in cls._NOISE_TOKENS]
        return " ".join(tokens)

    @classmethod
    def token_set(cls, name: str) -> set[str]:
        return set(cls.normalize(name).split())

    @classmethod
    def extract_bank_counterparty(cls, description: str) -> str:
        """
        Extracts the counterparty portion from bank narrations such as:
        'RTGS CR-KARB0700606-DECCAN LOGISTICS PARKS' -> 'DECCAN LOGISTICS PARKS'
        'NEFT DR-HDFC0123456-BALAJI CEMENTS INV 897' -> 'BALAJI CEMENTS INV 897'
        """
        desc = (description or "").strip()
        # Strip standard RTGS/NEFT/IMPS prefix + IFSC code
        m = re.match(
            r"^(?:RTGS|NEFT|IMPS|IFT|UPI)\s*(?:CR|DR)?\s*[-/]\s*[A-Z0-9]{6,15}\s*[-/]\s*(.+)$",
            desc,
            re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
        # Fallback: strip CHQ PAID/DEP/CLG/TRF prefixes
        m2 = re.match(
            r"^(?:CHQ\s*(?:PAID|DEP|DEPOSIT)?|CLG|TRF)\s*[-:/]\s*\d*\s*[-:/]?\s*(.+)$",
            desc,
            re.IGNORECASE,
        )
        if m2:
            return m2.group(1).strip()
        return desc


class ReferenceExtractor:
    """Extracts SAP-style invoice/bill references from narrations and bank descriptions."""

    # Matches patterns like INV-2113, Inv 2113, Inv 2133, 2168, SBC/897/26-27
    _SALES_RE = re.compile(r"\bINV[-/\s]*(\d{3,6})(?:\s*[,&]\s*(\d{3,6}))?\b", re.IGNORECASE)
    _PURCHASE_RE = re.compile(r"\b([A-Z]{2,6}/\d{1,5}/\d{2}-\d{2})\b", re.IGNORECASE)
    _TRAILING_NUM_RE = re.compile(r"\b(\d{3,5})\b")

    @classmethod
    def extract_all(cls, text: str) -> list[str]:
        """Returns normalized candidate references found in free text."""
        if not text:
            return []
        refs: list[str] = []
        for m in cls._PURCHASE_RE.finditer(text):
            ref = m.group(1).upper()
            if ref not in refs:
                refs.append(ref)
        for m in cls._SALES_RE.finditer(text):
            for grp in (m.group(1), m.group(2)):
                if grp:
                    ref = f"INV-{grp}"
                    if ref not in refs:
                        refs.append(ref)
        return refs

    @classmethod
    def extract_numbers(cls, text: str) -> list[str]:
        """Extracts standalone 3-5 digit bill/invoice numbers (e.g. '636' or '2103')."""
        if not text:
            return []
        return cls._TRAILING_NUM_RE.findall(text)
