#!/usr/bin/env python3
"""Independent pure-Python CSV verifier for the reference research question.

Does NOT import any pipeline module or DuckDB — reads the raw CSV files directly
with the standard library `csv` module and computes the exact answer.
"""

from __future__ import annotations

import argparse
import csv
from datetime import date
from pathlib import Path

DIABETES_CODE = "44054006"
HBA1C_CODE = "4548-4"
HBA1C_THRESHOLD = 5.7


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        # Leap-day birth (Feb 29) -> Mar 1 on non-leap year.
        return d.replace(year=d.year + years, month=3, day=1)


def compute_independent_answer(data_dir: Path) -> int:
    # 1. Load patient birth dates.
    births: dict[str, date] = {}
    with (data_dir / "patients.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            pid = row["Id"].strip()
            b = row["BIRTHDATE"].strip()[:10]
            if pid and b:
                births[pid] = date.fromisoformat(b)

    # 2. Diabetes (SNOMED 44054006) patients from any date.
    diabetes_pids: set[str] = set()
    with (data_dir / "conditions.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["CODE"].strip() == DIABETES_CODE:
                diabetes_pids.add(row["PATIENT"].strip())

    # 3. Earliest metformin START date per patient (calendar date as written).
    first_met: dict[str, date] = {}
    with (data_dir / "medications.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if "metformin" not in row["DESCRIPTION"].lower():
                continue
            pid = row["PATIENT"].strip()
            start_str = row["START"].strip()[:10]
            if not start_str:
                continue
            try:
                start_d = date.fromisoformat(start_str)
            except ValueError:
                continue
            if pid not in first_met or start_d < first_met[pid]:
                first_met[pid] = start_d

    # 4. Eligible cohort: diabetes AND metformin AND age >= 18 on first metformin date.
    eligible: dict[str, date] = {}
    for pid, met_date in first_met.items():
        if pid not in diabetes_pids or pid not in births:
            continue
        if met_date >= _add_years(births[pid], 18):
            eligible[pid] = met_date

    # 5. At least one HbA1c (4548-4) > 5.7% on a strictly later calendar day.
    matched: set[str] = set()
    with (data_dir / "observations.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            pid = row["PATIENT"].strip()
            if pid not in eligible or pid in matched:
                continue
            if row["CODE"].strip() != HBA1C_CODE:
                continue
            obs_str = row["DATE"].strip()[:10]
            try:
                obs_d = date.fromisoformat(obs_str)
            except ValueError:
                continue
            if obs_d <= eligible[pid]:
                continue
            unit = row["UNITS"].strip()
            try:
                val = float(row["VALUE"].strip())
            except ValueError:
                continue
            if unit.lower() == "mmol/mol":
                val = round((val * 0.09148) + 2.152, 2)
            elif unit != "%":
                continue
            if val > HBA1C_THRESHOLD:
                matched.add(pid)

    return len(matched)


def main() -> int:
    parser = argparse.ArgumentParser(description="Independent pure-Python cross-check.")
    parser.add_argument("--data", type=Path, required=True, help="Folder containing the 4 raw CSVs.")
    args = parser.parse_args()
    answer = compute_independent_answer(args.data)
    print(f"Independent CSV cross-check answer: {answer}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
