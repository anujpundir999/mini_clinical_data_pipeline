"""Smoke tests for the interactive Rich terminal console."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from rich.console import Console

import console as cli_console
from src.pipeline import run_pipeline
from tests.helpers import make_patient, write_dataset


def test_console_tour_runs_cleanly_on_synthetic_db(tmp_path: Path) -> None:
    patients = [
        make_patient(f"70000000-0000-0000-0000-0000000000{i:02d}", birthdate="1980-01-01", ssn=f"777-88-{i:04d}")
        for i in range(12)
    ]
    conditions = [
        {"START": "2010-01-01", "PATIENT": p["Id"], "ENCOUNTER": f"e-{i}", "CODE": "44054006", "DESCRIPTION": "Diabetes"}
        for i, p in enumerate(patients)
    ]
    medications = [
        {
            "START": "2015-01-01T09:00:00Z",
            "PATIENT": p["Id"],
            "PAYER": "pay-1",
            "ENCOUNTER": f"e-{i}",
            "CODE": "860975",
            "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        }
        for i, p in enumerate(patients)
    ]
    observations = [
        {
            "DATE": "2015-01-02T09:00:00Z",
            "PATIENT": p["Id"],
            "ENCOUNTER": f"e-{i}",
            "CODE": "4548-4",
            "DESCRIPTION": "HbA1c",
            "VALUE": "6.8",
            "UNITS": "%",
            "TYPE": "numeric",
        }
        for i, p in enumerate(patients)
    ]
    data_dir = write_dataset(tmp_path / "data", patients, conditions, medications, observations)
    res = run_pipeline(data_dir, tmp_path / "out", key_file=tmp_path / "k.key")

    buf = StringIO()
    rich_out = Console(file=buf, width=110, no_color=True)
    db_path = Path(res["out_db_path"])
    report = cli_console._load_report(Path(res["report_path"]))
    gateway = cli_console.ApiGateway(db_path)

    cli_console.render_header(rich_out, db_path, report, gateway)
    cli_console.run_tour(rich_out, db_path, report, gateway, auto_delay=0)

    output = buf.getvalue()
    assert "MINI CLINICAL DATA PLATFORM" in output
    assert "Matching patients: 12" in output
    assert "SUPPRESSED" in output
    assert "CAUGHT (FAILED)" in output
    assert "INVARIANT" in output
    assert "777-88-0000" not in output


def test_console_main_tour_flag_exits_zero(tmp_path: Path) -> None:
    rc = cli_console.main([
        "--db", str(tmp_path / "missing.duckdb"),
        "--report", str(tmp_path / "missing.json"),
        "--tour",
        "--auto-delay", "0",
    ])
    assert rc == 0
