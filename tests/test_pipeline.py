"""Core pipeline tests: ingestion errors, normalization, drug combos, date shifting, stability."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from src.drugs import normalize_drug_name
from src.ingest import IngestionError
from src.pipeline import run_pipeline
from src.query import CountQueryRequest, LabFilter, execute_count_query
from tests.helpers import make_patient, write_dataset


def test_missing_file_raises_clear_error(tmp_path: Path) -> None:
    empty_dir = tmp_path / "missing_data"
    empty_dir.mkdir()
    with pytest.raises(IngestionError, match="Missing required CSV file"):
        run_pipeline(empty_dir, tmp_path / "out", key_file=tmp_path / "k.key")


def test_missing_column_raises_clear_error(tmp_path: Path) -> None:
    data_dir = write_dataset(tmp_path / "data", [make_patient("p-0001")])
    # Overwrite conditions.csv without CODE column.
    (data_dir / "conditions.csv").write_text("START,STOP,PATIENT,ENCOUNTER,DESCRIPTION\n", encoding="utf-8")
    with pytest.raises(IngestionError, match="Missing required column"):
        run_pipeline(data_dir, tmp_path / "out", key_file=tmp_path / "k.key")


def test_drug_combo_and_overrides() -> None:
    assert normalize_drug_name("24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet") == ("metformin", "parsed")
    assert normalize_drug_name("Sitagliptin 50 MG / Metformin hydrochloride 500 MG Oral Tablet") == ("metformin / sitagliptin", "parsed")
    assert normalize_drug_name("Acetaminophen/Hydrocodone") == ("acetaminophen / hydrocodone", "parsed")
    assert normalize_drug_name("Camila 28 Day Pack") == ("norethindrone", "override")
    assert normalize_drug_name("12345") == ("12345", "unparsed")


def test_stable_tokens_and_date_shift_invariance(tmp_path: Path) -> None:
    patients = [
        make_patient(f"10000000-0000-0000-0000-0000000000{i:02d}", birthdate="1985-06-15", ssn=f"123-45-{i:04d}")
        for i in range(12)
    ]
    conditions = [
        {"START": "2010-01-01", "STOP": "", "PATIENT": p["Id"], "ENCOUNTER": f"enc-{i}", "CODE": "44054006", "DESCRIPTION": "Diabetes"}
        for i, p in enumerate(patients)
    ]
    medications = [
        {
            "START": "2015-06-15T10:00:00Z",
            "STOP": "2015-06-10T10:00:00Z",  # stop before start -> cleared + flagged
            "PATIENT": p["Id"],
            "PAYER": "pay-1",
            "ENCOUNTER": f"enc-{i}",
            "CODE": "999999",
            "DESCRIPTION": "Sitagliptin 50 MG / Metformin hydrochloride 500 MG Oral Tablet",
        }
        for i, p in enumerate(patients)
    ]
    observations = [
        {
            "DATE": "2015-06-16T08:00:00Z",
            "PATIENT": p["Id"],
            "ENCOUNTER": f"enc-{i}",
            "CODE": "4548-4",
            "DESCRIPTION": "HbA1c",
            "VALUE": "6.5",
            "UNITS": "%",
            "TYPE": "numeric",
        }
        for i, p in enumerate(patients)
    ]
    # Add exact duplicate observation.
    observations.append(dict(observations[0]))

    data_dir = write_dataset(tmp_path / "data", patients, conditions, medications, observations)
    key_file = tmp_path / "hmac.key"

    res_shifted = run_pipeline(data_dir, tmp_path / "out_shifted", key_file=key_file, enable_date_shift=True)
    res_shifted_2 = run_pipeline(data_dir, tmp_path / "out_shifted_2", key_file=key_file, enable_date_shift=True)
    res_plain = run_pipeline(data_dir, tmp_path / "out_plain", key_file=key_file, enable_date_shift=False)

    # Accounting invariant: exact duplicate removed.
    assert res_shifted["file_accounting"]["observations.csv"]["rows_deduped"] == 1
    assert res_shifted["file_accounting"]["observations.csv"]["balanced"] is True

    # Two runs with same key produce identical tokens.
    c1 = duckdb.connect(res_shifted["out_db_path"], read_only=True)
    c2 = duckdb.connect(res_shifted_2["out_db_path"], read_only=True)
    c_plain = duckdb.connect(res_plain["out_db_path"], read_only=True)
    try:
        pids1 = [r[0] for r in c1.execute("SELECT pid FROM patient ORDER BY pid").fetchall()]
        pids2 = [r[0] for r in c2.execute("SELECT pid FROM patient ORDER BY pid").fetchall()]
        assert pids1 == pids2

        # Dates actually shifted relative to unshifted run.
        b_shift = c1.execute("SELECT pid, birth_date FROM patient ORDER BY pid").fetchall()
        b_plain = c_plain.execute("SELECT pid, birth_date FROM patient ORDER BY pid").fetchall()
        assert all(s[1] != p[1] for s, p in zip(b_shift, b_plain))

        # STOP < START medication was cleared and flagged.
        flags = c1.execute("SELECT stop_date, flags FROM medication LIMIT 1").fetchone()
        assert flags == (None, "invalid_stop_before_start")
    finally:
        c1.close()
        c2.close()
        c_plain.close()

    # Research query answer identical with shifting on/off, including combo metformin & any age cutoff.
    q18 = CountQueryRequest(
        diagnosis_code="44054006",
        drug_ingredient="metformin",
        min_age_at_first_drug=18,
        lab=LabFilter(code="4548-4", op=">", value=5.7, after_first_drug=True),
    )
    q30 = CountQueryRequest(
        diagnosis_code="44054006",
        drug_ingredient="metformin",
        min_age_at_first_drug=30,
        lab=LabFilter(code="4548-4", op=">", value=5.7, after_first_drug=True),
    )
    assert execute_count_query(res_shifted["out_db_path"], q18).count == 12
    assert execute_count_query(res_plain["out_db_path"], q18).count == 12
    assert execute_count_query(res_shifted["out_db_path"], q30).count == 12
