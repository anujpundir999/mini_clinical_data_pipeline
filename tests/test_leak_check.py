"""Verify the automated leak check catches planted raw PII leaks."""

from __future__ import annotations

from pathlib import Path

import duckdb

from src.ingest import load_raw_tables
from src.leak_check import run_leak_check
from src.pipeline import run_pipeline
from tests.helpers import make_patient, write_dataset


def test_planted_leak_fails_leak_check(tmp_path: Path) -> None:
    raw_id = "40000000-0000-0000-0000-000000000099"
    raw_ssn = "444-55-6666"
    data_dir = write_dataset(tmp_path / "data", [make_patient(raw_id, ssn=raw_ssn, first="Taylor", last="Leaktest")])
    result = run_pipeline(data_dir, tmp_path / "out", key_file=tmp_path / "k.key")
    assert result["leak_check"]["passed"] is True

    # Plant a raw SSN into the clean DuckDB file and verify leak_check catches it.
    out_con = duckdb.connect(result["out_db_path"])
    out_con.execute("UPDATE patient SET flags = ?", [f"leaked:{raw_ssn}"])
    out_con.close()

    mem_con = duckdb.connect(":memory:")
    try:
        load_raw_tables(mem_con, data_dir)
        check = run_leak_check(mem_con, Path(result["out_db_path"]))
        assert check["passed"] is False
        issues = {f["issue"] for f in check["findings"]}
        assert "pattern:ssn" in issues
    finally:
        mem_con.close()


def test_planted_name_leak_in_log_fails(tmp_path: Path) -> None:
    data_dir = write_dataset(
        tmp_path / "data",
        [make_patient("50000000-0000-0000-0000-000000000001", first="Bartholomew", last="Secretname")],
    )
    result = run_pipeline(data_dir, tmp_path / "out", key_file=tmp_path / "k.key")
    mem_con = duckdb.connect(":memory:")
    try:
        load_raw_tables(mem_con, data_dir)
        check = run_leak_check(
            mem_con,
            Path(result["out_db_path"]),
            extra_texts=[("demo.log", "Rejected row for patient Bartholomew")],
        )
        assert check["passed"] is False
        assert any(f["issue"] == "raw:first_name" for f in check["findings"])
    finally:
        mem_con.close()
