"""Shared synthetic CSV fixtures for unit, integration, and bad-input tests."""

from __future__ import annotations

import csv
from pathlib import Path

PATIENT_HEADERS = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT", "PREFIX",
    "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL", "RACE", "ETHNICITY",
    "GENDER", "BIRTHPLACE", "ADDRESS", "CITY", "STATE", "COUNTY", "ZIP",
    "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE",
]
CONDITION_HEADERS = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
MEDICATION_HEADERS = [
    "START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION",
    "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION",
]
OBSERVATION_HEADERS = [
    "DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE",
]


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            full = {h: "" for h in headers}
            full.update(row)
            writer.writerow(full)


def make_patient(
    pid: str,
    birthdate: str = "1980-05-10",
    deathdate: str = "",
    ssn: str = "111-22-3333",
    first: str = "Alex",
    last: str = "Sample",
    address: str = "123 Synthetic Way",
    gender: str = "F",
) -> dict[str, str]:
    return {
        "Id": pid,
        "BIRTHDATE": birthdate,
        "DEATHDATE": deathdate,
        "SSN": ssn,
        "DRIVERS": f"D{pid[-4:]}",
        "PASSPORT": f"P{pid[-4:]}",
        "FIRST": first,
        "LAST": last,
        "GENDER": gender,
        "ADDRESS": address,
        "CITY": "Testville",
        "ZIP": "00001",
    }


def write_dataset(
    folder: Path,
    patients: list[dict[str, str]],
    conditions: list[dict[str, str]] | None = None,
    medications: list[dict[str, str]] | None = None,
    observations: list[dict[str, str]] | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    _write_csv(folder / "patients.csv", PATIENT_HEADERS, patients)
    _write_csv(folder / "conditions.csv", CONDITION_HEADERS, conditions or [])
    _write_csv(folder / "medications.csv", MEDICATION_HEADERS, medications or [])
    _write_csv(folder / "observations.csv", OBSERVATION_HEADERS, observations or [])
    return folder
