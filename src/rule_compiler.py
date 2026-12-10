"""LLM-backed rule compiler: translates plain-English rules into a deterministic JSON AST once."""

from abc import ABC, abstractmethod
import hashlib
import json
import os
import re
from typing import Any, Optional

from .db import DatabaseManager


COMPILER_SYSTEM_PROMPT = """You are a financial rule compiler.
Given plain-English accounting/MIS classification rules, compile them ONCE into a strict JSON specification.
Return ONLY valid JSON with these top-level keys:
{
  "categories": [
    {
      "id": "CAT_01",
      "category": "Revenue",
      "sources": ["sap"],
      "doc_types": ["Sales"],
      "voucher_types": [],
      "party_types": [],
      "keywords": []
    }
  ],
  "reference_rules": {
    "id": "REF_01",
    "validate_against_party_sap": true,
    "resolve_party_bill_numbers": true,
    "separator": ";",
    "sort": true
  },
  "flag_rules": [
    {
      "id": "FLAG_01",
      "flag": "high_value",
      "sources": ["sap", "tally", "bank"],
      "all_of": [
        {"field": "amount", "op": ">=", "value": 1000000}
      ]
    }
  ],
  "default_category": "Uncategorized",
  "ambiguities": [
    {"rule": "...", "issue": "Describe any contradictory or ambiguous rule here"}
  ]
}
Supported condition fields: "amount", "txn_date", "party_id", "party_type", "reference", "category", "direction", "source", "voucher_type", "doc_type", "description", "ref_cheque_no".
Supported ops: ">", ">=", "<", "<=", "==", "!=", "in", "not_in", "contains_any", "is_empty", "is_not_empty", "is_weekend", "is_month_end", "regex".
Use "all_of" (AND) or "any_of" (OR) inside each flag_rule.
If any rule in the input is ambiguous or contradicts another rule, do NOT guess: add it to "ambiguities".
"""


class LLMClient(ABC):
    """Abstraction over LLM providers so compilation is decoupled from any single SDK."""

    @abstractmethod
    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        """Returns raw JSON text from the model."""


class GeminiLLMClient(LLMClient):
    def __init__(self, api_key: str, model: str = "gemini-2.5-flash") -> None:
        self.api_key = api_key
        self.model = model

    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        resp = client.models.generate_content(
            model=self.model,
            contents=f"{system_prompt}\n\nRULES FILE:\n{user_prompt}",
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.0,
            ),
        )
        return resp.text or "{}"


class OpenAILLMClient(LLMClient):
    def __init__(self, api_key: str, model: str = "gpt-4o-mini") -> None:
        self.api_key = api_key
        self.model = model

    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        from openai import OpenAI

        client = OpenAI(api_key=self.api_key)
        resp = client.chat.completions.create(
            model=self.model,
            temperature=0.0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        return resp.choices[0].message.content or "{}"


def get_llm_client() -> Optional[LLMClient]:
    """Selects an available LLM client from environment variables."""
    if os.environ.get("GEMINI_API_KEY"):
        return GeminiLLMClient(os.environ["GEMINI_API_KEY"])
    if os.environ.get("GOOGLE_API_KEY"):
        return GeminiLLMClient(os.environ["GOOGLE_API_KEY"])
    if os.environ.get("OPENAI_API_KEY"):
        return OpenAILLMClient(os.environ["OPENAI_API_KEY"])
    return None


class AIRuleCompiler:
    """Compiles plain-English rules once, caches by SHA-256 in SQLite, and flags ambiguities."""

    def __init__(self, db: DatabaseManager, llm_client: Optional[LLMClient] = None) -> None:
        self.db = db
        self.llm_client = llm_client if llm_client is not None else get_llm_client()

    @staticmethod
    def hash_rules(rules_text: str) -> str:
        return hashlib.sha256(rules_text.encode("utf-8")).hexdigest()

    def compile(self, rules_text: str) -> tuple[str, dict[str, Any], list[dict[str, str]]]:
        """Returns (rule_hash, compiled_ast, ambiguities)."""
        rule_hash = self.hash_rules(rules_text)
        cached = self.db.get_compiled_ruleset(rule_hash)
        if cached is not None:
            return (
                rule_hash,
                json.loads(cached["compiled_json"]),
                json.loads(cached["ambiguities_json"]),
            )

        if self.llm_client is not None:
            raw_json = self.llm_client.complete_json(COMPILER_SYSTEM_PROMPT, rules_text)
            compiled = self._normalize_compiled_ast(self._parse_json_safe(raw_json))
        else:
            compiled = self._normalize_compiled_ast(self._fallback_compile(rules_text))

        ambiguities = compiled.pop("ambiguities", [])
        if not isinstance(ambiguities, list):
            ambiguities = []

        self.db.save_compiled_ruleset(
            rule_hash=rule_hash,
            rules_text=rules_text,
            compiled_json=json.dumps(compiled, indent=2),
            ambiguities_json=json.dumps(ambiguities, indent=2),
        )
        return rule_hash, compiled, ambiguities

    @staticmethod
    def _parse_json_safe(raw: str) -> dict[str, Any]:
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        return json.loads(text)

    @staticmethod
    def _normalize_compiled_ast(compiled: dict[str, Any]) -> dict[str, Any]:
        """Normalizes minor schema variations from live LLM outputs into the canonical AST."""
        cats = compiled.get("categories") or []
        norm_cats: list[dict[str, Any]] = []
        for idx, c in enumerate(cats, start=1):
            if not isinstance(c, dict):
                continue
            pts = c.get("party_types") or ([c["party_type"]] if c.get("party_type") else [])
            dts = c.get("doc_types") or ([c["doc_type"]] if c.get("doc_type") else [])
            vts = c.get("voucher_types") or ([c["voucher_type"]] if c.get("voucher_type") else [])
            norm_cats.append({
                "id": c.get("id") or f"CAT_{idx:02d}",
                "category": c.get("category") or c.get("name") or "Uncategorized",
                "sources": c.get("sources") or ["sap", "tally", "bank"],
                "doc_types": dts,
                "voucher_types": vts,
                "party_types": pts,
                "keywords": c.get("keywords") or [],
            })

        ref_rules = compiled.get("reference_rules") or {}
        if isinstance(ref_rules, list):
            ref_rules = ref_rules[0] if ref_rules else {}
        norm_ref = {
            "id": ref_rules.get("id", "REF_01"),
            "validate_against_party_sap": bool(ref_rules.get("validate_against_party_sap", True)),
            "resolve_party_bill_numbers": bool(ref_rules.get("resolve_party_bill_numbers", True)),
            "separator": ref_rules.get("separator", ";"),
            "sort": bool(ref_rules.get("sort", True)),
        }

        flags = compiled.get("flag_rules") or []
        norm_flags: list[dict[str, Any]] = []
        for idx, f in enumerate(flags, start=1):
            if not isinstance(f, dict):
                continue
            entry: dict[str, Any] = {
                "id": f.get("id") or f"FLAG_{idx:02d}",
                "flag": f.get("flag") or f.get("flag_name") or f.get("name") or "FLAGGED",
                "sources": f.get("sources") or ["sap", "tally", "bank"],
            }
            if "all_of" in f:
                entry["all_of"] = f["all_of"]
            elif "any_of" in f:
                entry["any_of"] = f["any_of"]
            elif "conditions" in f:
                entry["all_of"] = f["conditions"]
            elif "field" in f:
                entry["all_of"] = [{"field": f["field"], "op": f.get("op", "=="), "value": f.get("value")}]
            norm_flags.append(entry)

        return {
            "categories": norm_cats,
            "reference_rules": norm_ref,
            "flag_rules": norm_flags,
            "default_category": compiled.get("default_category", "Uncategorized"),
            "ambiguities": compiled.get("ambiguities") or [],
        }

    @staticmethod
    def _fallback_compile(rules_text: str) -> dict[str, Any]:
        """
        Structural offline compiler used when no LLM API key is configured.
        Parses natural-language rules into the same AST produced by the LLM compiler.
        """
        categories: list[dict[str, Any]] = []
        flag_rules: list[dict[str, Any]] = []
        cat_idx = 0
        flag_idx = 0

        def next_cat_id() -> str:
            nonlocal cat_idx
            cat_idx += 1
            return f"CAT_{cat_idx:02d}"

        def next_flag_id() -> str:
            nonlocal flag_idx
            flag_idx += 1
            return f"FLAG_{flag_idx:02d}"

        # Synonym expansions for construction/accounting terms when no LLM is present
        synonym_map = {
            "ready-mix concrete": ["ready mix concrete", "rmc"],
            "transport": ["roadlines", "road lines", "logistics", "transport"],
            "fuel": ["diesel", "diesels", "fuel", "petrol"],
            "testing labs": ["testing", "labs", "laboratories"],
            "earthwork contractors": ["earth work", "earthworks", "earthwork"],
            "labour": ["labour"],
            "painting": ["painting", "painters"],
            "bank charges": ["bank charges", "chgs", "charges", "sms"],
            "interest": ["interest", "fd int", "sweep fd int"],
            "pf/esi": ["pf & esi", "pf and esi", "epfo", "pf"],
            "loan instalments": ["loan", "emi"],
            "office rent": ["rent"],
            "salaries": ["salary", "salaries", "sal"],
            "tds": ["tds", "cbdt", "itns281", "tax pmt"],
        }

        def expand_kw_phrase(desc_text: str) -> list[str]:
            # Split on commas, "and", "such as"
            cleaned = re.sub(r"\b(suppliers of|hire of|such as|including)\b", "", desc_text, flags=re.I)
            parts = re.split(r",|\band\b", cleaned)
            kws: list[str] = []
            for p in parts:
                tok = p.strip(" .").lower()
                tok = re.sub(r"\s+(items|goods|services)$", "", tok).strip()
                if not tok or len(tok) < 2:
                    continue
                kws.append(tok)
                for src_k, syns in synonym_map.items():
                    if src_k in tok or tok in src_k:
                        kws.extend(syns)
            return list(dict.fromkeys(kws))

        # Check for prose rules like: 'Sales invoices are "Revenue".'
        if re.search(r'sales\s+invoices\s+are\s+"([^"]+)"', rules_text, re.I):
            m = re.search(r'sales\s+invoices\s+are\s+"([^"]+)"', rules_text, re.I)
            categories.append({
                "id": next_cat_id(),
                "category": m.group(1),
                "sources": ["sap"],
                "doc_types": ["Sales"],
                "voucher_types": [],
                "party_types": [],
                "keywords": [],
            })
        if re.search(r'money\s+received\s+from\s+customers\s+is\s+"([^"]+)"', rules_text, re.I):
            m = re.search(r'money\s+received\s+from\s+customers\s+is\s+"([^"]+)"', rules_text, re.I)
            categories.append({
                "id": next_cat_id(),
                "category": m.group(1),
                "sources": ["tally", "bank"],
                "doc_types": [],
                "voucher_types": [],
                "party_types": ["Customer"],
                "keywords": [],
            })

        # Parse quoted category definitions like: - "Materials": suppliers of ...
        current_section = ""
        _non_cat_sections = {"one record each", "direction", "amount", "party", "reference", "flags"}
        _non_cat_labels = {"tally", "bank", "sap", "customer invoices", "vendor bills", "in", "out"}

        for line in rules_text.splitlines():
            clean = line.strip().lstrip("-* ").strip()
            if not clean:
                continue

            m_sec = re.match(r"^\d+\.\s*\*\*([^*]+?)\.?\*\*", clean)
            if m_sec:
                current_section = m_sec.group(1).strip().lower()

            # Pattern 1: "CategoryName": description
            m_qcat = re.match(r'^"([^"]+)"\s*:\s*(.+)$', clean)
            if m_qcat and current_section not in _non_cat_sections:
                cat_name = m_qcat.group(1).strip()
                desc_part = m_qcat.group(2).strip()
                kws = expand_kw_phrase(desc_part)
                # Ensure electrical contractors doesn't get shadowed by electrical goods
                if "contractor" in desc_part.lower() and "electrical" in kws:
                    kws = [k if k != "electrical" else "electrical contractor" for k in kws]
                categories.append({
                    "id": next_cat_id(),
                    "category": cat_name,
                    "sources": ["sap", "tally", "bank"],
                    "doc_types": [],
                    "voucher_types": [],
                    "party_types": [],
                    "keywords": kws,
                })
                continue

            # Pattern 2: Category: Name -> kw1, kw2
            cat_line = re.sub(r"^Category\s*:\s*", "", clean, flags=re.I)
            m_cat = re.match(r"^([A-Za-z &]+?)\s*(?:->|:)\s*(.+)$", cat_line, re.I)
            if (
                m_cat
                and current_section not in _non_cat_sections
                and m_cat.group(1).strip().lower() not in _non_cat_labels
                and "flag" not in clean.lower()
                and not re.search(r"(?<!-)[<>]=?", clean)
            ):
                kws = [k.strip().lower() for k in m_cat.group(2).split(",") if k.strip()]
                if kws:
                    categories.append({
                        "id": next_cat_id(),
                        "category": m_cat.group(1).strip(),
                        "sources": ["sap", "tally", "bank"],
                        "doc_types": [],
                        "voucher_types": [],
                        "party_types": [],
                        "keywords": kws,
                    })
                continue

            # Pattern 3: Non-SAP prose categories like 'Salaries are "Payroll". GST, TDS ... are "Statutory".'
            if current_section not in _non_cat_sections:
                for m_prose in re.finditer(r'([A-Za-z0-9 ,/&]+?)\s+(?:are|is)\s+"([^"]+)"', clean, re.I):
                    subj = m_prose.group(1).strip()
                    cat_name = m_prose.group(2).strip()
                    if cat_name.lower() in _non_cat_labels or any(c["category"] == cat_name for c in categories):
                        continue
                    kws = expand_kw_phrase(subj)
                    if kws:
                        categories.append({
                            "id": next_cat_id(),
                            "category": cat_name,
                            "sources": ["tally", "bank"],
                            "doc_types": [],
                            "voucher_types": [],
                            "party_types": [],
                            "keywords": kws,
                        })

            # Pattern 4: Flag rules
            m_flag_amt = re.search(
                r'(?:flag\s+)?["`]?([A-Za-z0-9_]+)["`]?\s+(?:when|if)\s+(?:the\s+)?amount\s*(?:is\s*)?(>=|<=|>|<|₹)?\s*₹?\s*([\d,]+(?:\.\d+)?)\s*(or\s+more)?',
                clean,
                re.I,
            )
            if m_flag_amt:
                op = ">=" if m_flag_amt.group(4) else (m_flag_amt.group(2) if m_flag_amt.group(2) in (">", ">=", "<", "<=") else ">=")
                flag_rules.append({
                    "id": next_flag_id(),
                    "flag": m_flag_amt.group(1),
                    "sources": ["sap", "tally", "bank"],
                    "all_of": [{"field": "amount", "op": op, "value": float(m_flag_amt.group(3).replace(",", ""))}],
                })
                continue

            m_flag_q = re.match(r'^"([^"]+)"\s+(when|for)\s+(.+)$', clean, re.I)
            if m_flag_q:
                fname = m_flag_q.group(1).strip()
                cond_text = m_flag_q.group(3).lower()
                if "amount" in cond_text and re.search(r"[\d,]+", cond_text):
                    num_m = re.search(r"([\d,]+(?:\.\d+)?)", cond_text)
                    op = ">=" if ("or more" in cond_text or "at least" in cond_text) else ">"
                    flag_rules.append({
                        "id": next_flag_id(),
                        "flag": fname,
                        "sources": ["sap", "tally", "bank"],
                        "all_of": [{"field": "amount", "op": op, "value": float(num_m.group(1).replace(",", ""))}],
                    })
                elif "no reference" in cond_text and ("customer or vendor" in cond_text or "party" in cond_text):
                    flag_rules.append({
                        "id": next_flag_id(),
                        "flag": fname,
                        "sources": ["tally", "bank"],
                        "all_of": [
                            {"field": "party_id", "op": "is_not_empty"},
                            {"field": "reference", "op": "is_empty"},
                            {"field": "voucher_type", "op": "!=", "value": "Journal"},
                        ],
                    })
                elif "cheque" in cond_text:
                    flag_rules.append({
                        "id": next_flag_id(),
                        "flag": fname,
                        "sources": ["tally", "bank"],
                        "any_of": [
                            {"field": "description", "op": "regex", "value": r"\b(?:chq|cheque|clg)\b"},
                        ],
                    })

        # Ensure specific categories take precedence over generic ones (e.g. Bank charges before Statutory GST)
        _priority = {
            "Revenue": 0,
            "Collections": 0,
            "Subcontract": 1,
            "Bank charges": 1,
            "Interest income": 1,
        }
        categories.sort(key=lambda c: _priority.get(c["category"], 2))

        validate_party_sap = bool(re.search(r"matches\s+an\s+invoice\s+of\s+the\s+same\s+party", rules_text, re.I))
        return {
            "categories": categories,
            "reference_rules": {
                "id": "REF_01",
                "validate_against_party_sap": validate_party_sap,
                "resolve_party_bill_numbers": True,
                "separator": ";",
                "sort": True,
            },
            "flag_rules": flag_rules,
            "default_category": "Uncategorized",
            "ambiguities": [],
        }
