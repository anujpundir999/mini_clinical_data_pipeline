"""Pipeline orchestrator: raw CSVs -> clean de-identified DuckDB + report + leak check."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb

from .ingest import load_raw_tables
from .leak_check import run_leak_check
from .normalize import build_clean_tables
from .privacy import load_or_create_key

CLEAN_TABLES = ("patient", "condition", "medication", "observation", "reject_log")


def _write_clean_db(mem_con: duckdb.DuckDBPyConnection, out_db_path: Path) -> None:
    """Copy ONLY the clean tables into a brand-new DuckDB file on disk."""
    out_db_path.parent.mkdir(parents=True, exist_ok=True)
    if out_db_path.exists():
        out_db_path.unlink()
    wal = Path(f"{out_db_path}.wal")
    if wal.exists():
        wal.unlink()

    mem_con.execute(f"ATTACH ? AS out_db", [str(out_db_path)])
    try:
        for table in CLEAN_TABLES:
            mem_con.execute(f"CREATE TABLE out_db.{table} AS SELECT * FROM main.{table}")
    finally:
        mem_con.execute("DETACH out_db")


def run_pipeline(
    data_dir: Path,
    out_dir: Path,
    key_file: Path | None = None,
    enable_date_shift: bool = True,
    verify_leaks: bool = True,
) -> dict[str, Any]:
    """Run the end-to-end clinical data pipeline and write clean artifacts to `out_dir`.

    Raw CSV data is staged exclusively in memory so deleted identifiers never
    persist inside the output database file.
    """
    data_dir = Path(data_dir).expanduser().resolve()
    out_dir = Path(out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    key, resolved_key_file = load_or_create_key(key_file=key_file, out_dir=out_dir)
    out_db_path = out_dir / "clinical_clean.duckdb"
    report_path = out_dir / "pipeline_report.json"

    mem_con = duckdb.connect(":memory:")
    try:
        raw_counts = load_raw_tables(mem_con, data_dir)
        summary = build_clean_tables(
            mem_con,
            raw_counts=raw_counts,
            key=key,
            enable_date_shift=enable_date_shift,
        )
        _write_clean_db(mem_con, out_db_path)

        report: dict[str, Any] = {
            "date_shift_enabled": enable_date_shift,
            "key_file_outside_output": True,
            "output_db": out_db_path.name,
            **summary,
        }
        report_json = json.dumps(report, indent=2)

        if verify_leaks:
            leak_result = run_leak_check(
                mem_con,
                out_db_path,
                extra_texts=[("pipeline_report.json", report_json)],
            )
            report["leak_check"] = leak_result
            report_json = json.dumps(report, indent=2)
            if not leak_result["passed"]:
                raise RuntimeError(f"Automated leak check failed: {leak_result['findings']}")

        report_path.write_text(report_json + "\n", encoding="utf-8")
        return {
            **report,
            "out_db_path": str(out_db_path),
            "report_path": str(report_path),
            "key_file": str(resolved_key_file),
        }
    finally:
        mem_con.close()
