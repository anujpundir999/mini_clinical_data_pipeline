"""Automated leak check: verify no raw identifiers appear in DB, report, logs, or API responses."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import duckdb

from .schema import PII_COLUMNS_TO_CHECK

SSN_REGEX = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
UUID_REGEX = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def _collect_raw_identifiers(con: duckdb.DuckDBPyConnection) -> dict[str, set[str]]:
    """Collect raw identifier values from in-memory raw_patients table (minimum length >= 4)."""
    secrets_by_type: dict[str, set[str]] = {label: set() for label in PII_COLUMNS_TO_CHECK.values()}
    cols = [r[0] for r in con.execute("DESCRIBE raw_patients").fetchall()]
    for col, label in PII_COLUMNS_TO_CHECK.items():
        if col not in cols:
            continue
        rows = con.execute(
            f'SELECT DISTINCT trim("{col}") FROM raw_patients WHERE "{col}" IS NOT NULL AND trim("{col}") <> \'\''
        ).fetchall()
        for (val,) in rows:
            if not val:
                continue
            # Require length >= 4 for names/addresses to avoid false positives on short substrings.
            if label in {"first_name", "last_name"} and len(val) < 4:
                continue
            secrets_by_type[label].add(val)
    return secrets_by_type


def _scan_text(text: str, raw_ids: dict[str, set[str]]) -> list[str]:
    """Scan an arbitrary text payload (log/JSON/API body) for leaked raw identifiers or SSN/UUID patterns."""
    findings: list[str] = []
    if SSN_REGEX.search(text):
        findings.append("pattern:ssn")
    if UUID_REGEX.search(text):
        findings.append("pattern:uuid")
    for label, vals in raw_ids.items():
        if label in {"first_name", "last_name"}:
            # Word-boundary match for names to avoid matching drug/medical words.
            for v in vals:
                if re.search(rf"\b{re.escape(v)}\b", text):
                    findings.append(f"raw:{label}")
                    break
        else:
            for v in vals:
                if v in text:
                    findings.append(f"raw:{label}")
                    break
    return sorted(set(findings))


def run_leak_check(
    mem_con: duckdb.DuckDBPyConnection,
    out_db_path: Path,
    extra_texts: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Check the written DuckDB database and any extra text artifacts for raw PII leaks.

    Returns a summary dict with `passed: bool` and `findings` (never containing raw PII values).
    """
    raw_ids = _collect_raw_identifiers(mem_con)
    findings: list[dict[str, str]] = []

    out_con = duckdb.connect(str(out_db_path), read_only=True)
    try:
        tables = [r[0] for r in out_con.execute("SHOW TABLES").fetchall()]
        # 1. Verify no forbidden raw table or raw PII column exists in output DB.
        forbidden_tables = {t for t in tables if t.startswith("raw_") or t.startswith("stg_")}
        for t in sorted(forbidden_tables):
            findings.append({"location": f"table:{t}", "issue": "raw_or_staging_table_present"})

        forbidden_cols = {
            "id",
            "ssn",
            "drivers",
            "passport",
            "first",
            "last",
            "maiden",
            "address",
            "city",
            "county",
            "zip",
            "lat",
            "lon",
            "birthplace",
            "race",
            "ethnicity",
            "healthcare_expenses",
            "healthcare_coverage",
            "base_cost",
            "totalcost",
        }
        for table in tables:
            col_names = [r[0] for r in out_con.execute(f'DESCRIBE "{table}"').fetchall()]
            for col in col_names:
                if col.lower() in forbidden_cols:
                    findings.append({"location": f"{table}.{col}", "issue": "forbidden_raw_column"})

        # 2. Scan every VARCHAR column in output DB for raw IDs, SSNs, UUIDs, names, addresses.
        id_sets_exact = {
            label: raw_ids[label]
            for label in ("patient_id", "ssn", "drivers", "passport", "address")
            if raw_ids.get(label)
        }
        for table in tables:
            desc = out_con.execute(f'DESCRIBE "{table}"').fetchall()
            varchar_cols = [r[0] for r in desc if "VARCHAR" in str(r[1]).upper()]
            for col in varchar_cols:
                vals = out_con.execute(
                    f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL'
                ).fetchall()
                for (val,) in vals:
                    s = str(val)
                    if SSN_REGEX.search(s):
                        findings.append({"location": f"{table}.{col}", "issue": "pattern:ssn"})
                        break
                    if UUID_REGEX.search(s):
                        findings.append({"location": f"{table}.{col}", "issue": "pattern:uuid"})
                        break
                    leaked = False
                    for label, vset in id_sets_exact.items():
                        if s in vset:
                            findings.append({"location": f"{table}.{col}", "issue": f"raw:{label}"})
                            leaked = True
                            break
                    if leaked:
                        break
    finally:
        out_con.close()

    # 3. Scan extra text outputs (e.g., pipeline report JSON, logs, API responses).
    if extra_texts:
        for loc, payload in extra_texts:
            for issue in _scan_text(payload, raw_ids):
                findings.append({"location": loc, "issue": issue})

    return {
        "passed": len(findings) == 0,
        "findings": findings,
    }


def scan_api_response(mem_con: duckdb.DuckDBPyConnection, response_body: dict[str, Any] | str) -> list[str]:
    """Scan an API response payload for any leaked raw identifiers."""
    raw_ids = _collect_raw_identifiers(mem_con)
    text = response_body if isinstance(response_body, str) else json.dumps(response_body)
    return _scan_text(text, raw_ids)
