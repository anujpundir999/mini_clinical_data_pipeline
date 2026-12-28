"""Bad input tests covering all seven adversarial cases in the test plan."""

from __future__ import annotations

from pathlib import Path

import duckdb
from fastapi.testclient import TestClient

from src.api import create_app
from src.pipeline import run_pipeline
from src.schema import REFUSAL_MESSAGE
from tests.helpers import make_patient, write_dataset


def test_all_seven_bad_inputs(tmp_path: Path) -> None:
    known_id = "30000000-0000-0000-0000-000000000001"
    unknown_id = "99999999-9999-9999-9999-999999999999"

    patients = [make_patient(known_id, birthdate="1990-05-10", ssn="333-44-5555", first="Jordan", last="Unique")]
    conditions = [
        # Valid diabetes diagnosis
        {"START": "2015-01-01", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
        # Bad input 3: impossible date 2023-02-30
        {"START": "2023-02-30", "PATIENT": known_id, "ENCOUNTER": "e2", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
        # Bad input 4: event before patient's birth
        {"START": "1985-01-01", "PATIENT": known_id, "ENCOUNTER": "e3", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
        # Bad input 5: record for an unknown patient
        {"START": "2018-01-01", "PATIENT": unknown_id, "ENCOUNTER": "e4", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
    ]
    medications = [
        {
            "START": "2018-01-01T09:00:00Z",
            "STOP": "",
            "PATIENT": known_id,
            "PAYER": "pay1",
            "ENCOUNTER": "e1",
            "CODE": "860975",
            "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        }
    ]
    observations = [
        # Bad input 1: HbA1c of 39 mmol/mol -> converted to 5.72%
        {"DATE": "2018-02-01T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "4548-4", "DESCRIPTION": "HbA1c", "VALUE": "39", "UNITS": "mmol/mol", "TYPE": "numeric"},
        # Bad input 2: HbA1c with unknown unit -> rejected and logged
        {"DATE": "2018-02-02T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "4548-4", "DESCRIPTION": "HbA1c", "VALUE": "6.0", "UNITS": "mg/dL", "TYPE": "numeric"},
        # Globulin in g/L with normal g/dL range (2.8) -> relabelled, not divided by 10
        {"DATE": "2018-02-03T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "10834-0", "DESCRIPTION": "Globulin", "VALUE": "2.8", "UNITS": "g/L", "TYPE": "numeric"},
        # Globulin in true g/L range (28.0) -> divided by 10 to 2.8 g/dL
        {"DATE": "2018-02-04T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "10834-0", "DESCRIPTION": "Globulin", "VALUE": "28.0", "UNITS": "g/L", "TYPE": "numeric"},
    ]

    data_dir = write_dataset(tmp_path / "data", patients, conditions, medications, observations)
    result = run_pipeline(data_dir, tmp_path / "out", key_file=tmp_path / "k.key")
    assert result["leak_check"]["passed"] is True

    con = duckdb.connect(result["out_db_path"], read_only=True)
    try:
        # 1. 39 mmol/mol -> 5.72 %
        hba1c = con.execute("SELECT value_num, unit FROM observation WHERE code = '4548-4'").fetchall()
        assert hba1c == [(5.72, "%")]

        # Globulin range-aware normalization
        glob = sorted(con.execute("SELECT value_num, unit FROM observation WHERE code = '10834-0'").fetchall())
        assert glob == [(2.8, "g/dL"), (2.8, "g/dL")]

        # 2-5. Verify exact rules logged and NO raw unknown ID in reject_log.
        rules = {
            (r[0], r[1], r[2])
            for r in con.execute("SELECT source_file, action, rule FROM reject_log").fetchall()
        }
        assert ("observations.csv", "normalize", "unit_converted_mmol_mol") in rules
        assert ("observations.csv", "reject", "unknown_hba1c_unit") in rules
        assert ("conditions.csv", "reject", "invalid_start_date") in rules
        assert ("conditions.csv", "reject", "event_before_birth") in rules
        assert ("conditions.csv", "reject", "unknown_patient") in rules

        log_dump = str(con.execute("SELECT * FROM reject_log").fetchall())
        assert unknown_id not in log_dump
        assert known_id not in log_dump
    finally:
        con.close()

    # Bad input 6: query matching exactly 1 patient -> refused.
    client = TestClient(create_app(result["out_db_path"]))
    r_one = client.post("/count", json={"diagnosis_code": "44054006"})
    assert r_one.status_code == 200
    assert r_one.json() == {"suppressed": True, "count": None, "message": REFUSAL_MESSAGE}

    # Bad input 7: unknown filter / SQL injection -> refused.
    r_bad = client.post("/count", json={"diagnosis_code": "44054006", "drop": "DROP TABLE patient"})
    assert r_bad.status_code == 422
