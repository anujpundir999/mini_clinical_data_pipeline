"""Ingestion: validate folder layout and load all four CSVs as text into memory."""

from __future__ import annotations

from pathlib import Path
import duckdb

from .schema import REQUIRED_COLUMNS, REQUIRED_FILES


class IngestionError(ValueError):
    """Raised when required CSV files or columns are missing."""


def validate_data_folder(data_dir: Path) -> dict[str, Path]:
    """Verify the folder exists and contains all four required CSV files."""
    if not data_dir.exists() or not data_dir.is_dir():
        raise IngestionError(f"Data folder not found: {data_dir}")

    paths: dict[str, Path] = {}
    missing: list[str] = []
    for table, filename in REQUIRED_FILES.items():
        path = data_dir / filename
        if not path.is_file():
            missing.append(filename)
        else:
            paths[table] = path

    if missing:
        raise IngestionError(
            f"Missing required CSV file(s) in {data_dir}: {', '.join(missing)}"
        )
    return paths


def load_raw_tables(con: duckdb.DuckDBPyConnection, data_dir: Path) -> dict[str, int]:
    """Load all four CSVs into raw_<name> tables as VARCHAR with 1-based row_number.

    Row number matches the CSV line number after the header (first data row = 1).
    Raw tables live only in the caller's in-memory connection and are never written
    to the output database.
    """
    paths = validate_data_folder(data_dir)
    row_counts: dict[str, int] = {}

    for table, path in paths.items():
        raw_name = f"raw_{table}"
        con.execute(
            f"""
            CREATE TABLE {raw_name} AS
            SELECT
                row_number() OVER () AS _row_num,
                *
            FROM read_csv(
                ?,
                header = true,
                all_varchar = true,
                strict_mode = false,
                ignore_errors = false,
                nullstr = ''
            )
            """,
            [str(path)],
        )
        cols = [
            row[0]
            for row in con.execute(f"DESCRIBE {raw_name}").fetchall()
            if row[0] != "_row_num"
        ]
        missing_cols = [c for c in REQUIRED_COLUMNS[table] if c not in cols]
        if missing_cols:
            raise IngestionError(
                f"Missing required column(s) in {path.name}: {', '.join(missing_cols)}"
            )
        count = con.execute(f"SELECT count(*) FROM {raw_name}").fetchone()[0]
        row_counts[table] = int(count)

    return row_counts
