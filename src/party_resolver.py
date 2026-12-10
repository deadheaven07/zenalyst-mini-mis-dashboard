"""Resolves Tally ledgers and Bank descriptions to canonical SAP party_ids."""

from difflib import SequenceMatcher
import re
from typing import Optional

from .parsers import PartyNameNormalizer


# Common shorthand abbreviations seen in Indian accounting ledgers & bank narrations.
_ABBREV_MAP = {
    "edu": "educational",
    "dev": "developers",
    "comm": "commercial",
    "soc": "society",
    "engr": "engineers",
    "eng": "engineering",
    "ind": "industries",
    "infra": "infrastructure",
    "const": "construction",
    "suppli": "supplies",
    "assoc": "association",
    "contr": "contractor",
    "equip": "equipment",
    "rmc": "ready mix concrete",
    "painters": "painting contractors",
}


def _expand_tokens(tokens: list[str]) -> list[str]:
    out: list[str] = []
    for t in tokens:
        expanded = _ABBREV_MAP.get(t, t)
        out.extend(expanded.split())
    return out


def _token_similarity(a: str, b: str) -> float:
    """Computes a 0..100 similarity score tolerant of word reordering and abbreviations."""
    ta = _expand_tokens(PartyNameNormalizer.normalize(a).split())
    tb = _expand_tokens(PartyNameNormalizer.normalize(b).split())
    if not ta or not tb:
        return 0.0
    na, nb = " ".join(ta), " ".join(tb)
    if na == nb:
        return 100.0
    if set(ta) == set(tb):
        return 99.0

    # Check if every token in the shorter name is a prefix of a token in the longer name
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if all(any(lt.startswith(st) or st.startswith(lt) for lt in long_) for st in short):
        # Reward higher coverage of the longer name
        coverage = len(short) / len(long_)
        return 84.0 + 14.0 * coverage

    # Pure-stdlib deterministic similarity (consistent whether rapidfuzz is installed or not)
    set_a, set_b = set(ta), set(tb)
    inter = sorted(set_a & set_b)
    if inter:
        jaccard = len(inter) / len(set_a | set_b)
        seq = SequenceMatcher(None, na, nb).ratio()
        return max(jaccard * 100.0, seq * 100.0)
    return SequenceMatcher(None, na, nb).ratio() * 100.0


class PartyResolver:
    """Maps noisy party names from Tally and Bank statements to SAP party_ids."""

    def __init__(self, sap_parties: dict[str, str], threshold: float = 82.0) -> None:
        """
        Args:
            sap_parties: mapping of {party_id: canonical_name}
            threshold: minimum similarity score (0-100) to accept a match
        """
        self.sap_parties = sap_parties
        self.threshold = threshold
        self._norm_index: dict[str, str] = {}
        for pid, cname in sap_parties.items():
            norm = PartyNameNormalizer.normalize(cname)
            self._norm_index[norm] = pid
        self._cache: dict[str, tuple[Optional[str], float]] = {}

    def resolve(self, raw_name: str, is_bank_description: bool = False) -> tuple[Optional[str], float]:
        """Returns (party_id, score) or (None, 0.0) if no confident SAP party matches."""
        key = f"{'B' if is_bank_description else 'T'}:{raw_name}"
        if key in self._cache:
            return self._cache[key]

        candidate = (
            PartyNameNormalizer.extract_bank_counterparty(raw_name)
            if is_bank_description
            else raw_name
        )
        # Strip invoice/bill references from bank counterparty (e.g. 'INV-2113', 'CFW/890/26-27', 'SBC-887', 'RKLC795', '636')
        candidate = re.sub(r"\b[A-Z]{2,6}/\d{1,5}/\d{2}-\d{2}\b", "", candidate, flags=re.IGNORECASE).strip()
        candidate = re.sub(r"\b[A-Z]{2,6}[-/\s]*\d{3,6}\b", "", candidate, flags=re.IGNORECASE).strip()
        candidate = re.sub(r"\b\d{3,5}\b", "", candidate).strip()
        candidate = re.sub(r"\bPART\b", "", candidate, flags=re.IGNORECASE).strip()

        norm = PartyNameNormalizer.normalize(candidate)
        if not norm:
            self._cache[key] = (None, 0.0)
            return None, 0.0

        if norm in self._norm_index:
            pid = self._norm_index[norm]
            self._cache[key] = (pid, 100.0)
            return pid, 100.0

        best_pid: Optional[str] = None
        best_score = 0.0
        for pid, cname in self.sap_parties.items():
            score = _token_similarity(candidate, cname)
            if score > best_score:
                best_score = score
                best_pid = pid

        if best_score >= self.threshold and best_pid is not None:
            self._cache[key] = (best_pid, round(best_score, 2))
            return best_pid, round(best_score, 2)

        self._cache[key] = (None, 0.0)
        return None, 0.0
