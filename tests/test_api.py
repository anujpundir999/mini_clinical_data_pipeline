"""Query API tests: suppression at 9 vs 10, zero refusal parity, unknown fields, SQL injection."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from src.api import create_app
from src.pipeline import run_pipeline
from src.schema import REFUSAL_MESSAGE
from tests.helpers import make_patient, write_dataset


def _build_api_client(tmp_path: Path) -> TestClient:
    patients = [
        make_patient(f"20000000-0000-0000-0000-0000000000{i:02d}", birthdate="1980-01-01", ssn=f"222-33-{i:04d}")
        for i in range(10)
    ]
    conditions = [
        {"START": "2010-01-01", "PATIENT": p["Id"], "ENCOUNTER": f"e-{i}", "CODE": "44054006", "DESCRIPTION": "Diabetes"}
        for i, p in enumerate(patients)
    ]
    # 9 of 10 patients have a second rare condition "99999999".
    for i, p in enumerate(patients[:9]):
        conditions.append(
            {"START": "2010-01-01", "PATIENT": p["Id"], "ENCOUNTER": f"e-{i}", "CODE": "99999999", "DESCRIPTION": "Rare"}
        )
    data_dir = write_dataset(tmp_path / "data", patients, conditions)
    res = run_pipeline(data_dir, tmp_path / "out", key_file=tmp_path / "k.key")
    return TestClient(create_app(res["out_db_path"]))


def test_suppression_boundary_9_vs_10_and_zero(tmp_path: Path) -> None:
    client = _build_api_client(tmp_path)

    r10 = client.post("/count", json={"diagnosis_code": "44054006"})
    assert r10.status_code == 200
    assert r10.json() == {"suppressed": False, "count": 10, "message": None}

    r9 = client.post("/count", json={"diagnosis_code": "99999999"})
    assert r9.status_code == 200
    assert r9.json() == {"suppressed": True, "count": None, "message": REFUSAL_MESSAGE}

    r0 = client.post("/count", json={"diagnosis_code": "11111111"})
    assert r0.status_code == 200
    assert r0.json() == {"suppressed": True, "count": None, "message": REFUSAL_MESSAGE}


def test_unknown_field_sql_injection_and_decimal_limit_refused(tmp_path: Path) -> None:
    client = _build_api_client(tmp_path)

    # Unknown filter field.
    assert client.post("/count", json={"diagnosis_code": "44054006", "sql": "SELECT * FROM patient"}).status_code == 422
    # SQL injection attempt inside diagnosis_code.
    assert client.post("/count", json={"diagnosis_code": "44054006' OR '1'='1"}).status_code == 422
    # More than one decimal place on threshold.
    assert client.post(
        "/count",
        json={"lab": {"code": "4548-4", "op": ">", "value": 5.75}},
    ).status_code == 422
