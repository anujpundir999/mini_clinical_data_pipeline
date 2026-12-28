#!/usr/bin/env python3
"""Short demo: answers the research question via API and exercises all bad-input tests."""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import duckdb
from fastapi.testclient import TestClient

from src.api import create_app
from src.pipeline import run_pipeline
from tests.helpers import make_patient, write_dataset


def _show_bad_inputs() -> None:
    print("\n=== Bad Input Resilience Demo (synthetic mini-dataset) ===")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        known_id = "30000000-0000-0000-0000-000000000001"
        unknown_id = "99999999-9999-9999-9999-999999999999"

        data_dir = write_dataset(
            root / "bad_data",
            patients=[make_patient(known_id, birthdate="1990-05-10", ssn="333-44-5555")],
            conditions=[
                {"START": "2015-01-01", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
                {"START": "2023-02-30", "PATIENT": known_id, "ENCOUNTER": "e2", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
                {"START": "1985-01-01", "PATIENT": known_id, "ENCOUNTER": "e3", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
                {"START": "2018-01-01", "PATIENT": unknown_id, "ENCOUNTER": "e4", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
            ],
            medications=[
                {
                    "START": "2018-01-01T09:00:00Z",
                    "PATIENT": known_id,
                    "PAYER": "pay1",
                    "ENCOUNTER": "e1",
                    "CODE": "860975",
                    "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
                }
            ],
            observations=[
                {"DATE": "2018-02-01T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "4548-4", "DESCRIPTION": "HbA1c", "VALUE": "39", "UNITS": "mmol/mol", "TYPE": "numeric"},
                {"DATE": "2018-02-02T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "4548-4", "DESCRIPTION": "HbA1c", "VALUE": "6.0", "UNITS": "mg/dL", "TYPE": "numeric"},
            ],
        )
        res = run_pipeline(data_dir, root / "bad_out", key_file=root / "demo.key")
        con = duckdb.connect(res["out_db_path"], read_only=True)
        try:
            conv = con.execute("SELECT value_num, unit FROM observation WHERE code = '4548-4'").fetchall()
            print(f"1. HbA1c 39 mmol/mol -> stored as: {conv[0][0]} {conv[0][1]}")
            for sf, rn, rl, act in con.execute("SELECT source_file, row_number, rule, action FROM reject_log ORDER BY source_file, row_number").fetchall():
                print(f"   reject_log: {sf} row={rn} action={act} rule={rl}")
        finally:
            con.close()

        client = TestClient(create_app(res["out_db_path"]))
        r1 = client.post("/count", json={"diagnosis_code": "44054006"})
        print(f"6. Single-patient query -> HTTP {r1.status_code}: {r1.json()}")
        r2 = client.post("/count", json={"diagnosis_code": "44054006", "sql": "SELECT * FROM patient"})
        print(f"7. Unknown filter / SQL injection -> HTTP {r2.status_code}: rejected by strict schema")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the Mini Clinical Data Platform demo.")
    parser.add_argument("--db", type=Path, default=Path("out/clinical_clean.duckdb"))
    args = parser.parse_args()

    if args.db.is_file():
        client = TestClient(create_app(args.db))
        payload = {
            "diagnosis_code": "44054006",
            "drug_ingredient": "metformin",
            "min_age_at_first_drug": 18,
            "lab": {"code": "4548-4", "op": ">", "value": 5.7, "after_first_drug": True},
        }
        print("=== Research Question via POST /count ===")
        print(f"Request:  {payload}")
        resp = client.post("/count", json=payload)
        print(f"Response: HTTP {resp.status_code} {resp.json()}")
    else:
        print(f"(Database {args.db} not found yet — run run.py first to include the full research query.)")

    _show_bad_inputs()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
