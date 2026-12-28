"""Shared schema definitions and clinical normalization rules."""

REQUIRED_FILES = {
    "patients": "patients.csv",
    "conditions": "conditions.csv",
    "medications": "medications.csv",
    "observations": "observations.csv",
}

REQUIRED_COLUMNS = {
    "patients": [
        "Id",
        "BIRTHDATE",
        "DEATHDATE",
        "SSN",
        "DRIVERS",
        "PASSPORT",
        "FIRST",
        "LAST",
        "GENDER",
        "ADDRESS",
    ],
    "conditions": ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"],
    "medications": [
        "START",
        "STOP",
        "PATIENT",
        "PAYER",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
    ],
    "observations": [
        "DATE",
        "PATIENT",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
        "VALUE",
        "UNITS",
        "TYPE",
    ],
}

# Raw identifier columns scanned by the automated leak check (when non-empty).
PII_COLUMNS_TO_CHECK = {
    "Id": "patient_id",
    "SSN": "ssn",
    "DRIVERS": "drivers",
    "PASSPORT": "passport",
    "ADDRESS": "address",
    "FIRST": "first_name",
    "LAST": "last_name",
}

# Canonical units and equivalence/conversion rules per LOINC code.
# UCUM synonyms map directly to a single canonical label.
UNIT_SYNONYMS = {
    "1742-6": {"[iU]/L": "U/L", "U/L": "U/L"},
    "1920-8": {"[iU]/L": "U/L", "U/L": "U/L"},
    "6768-6": {"[iU]/L": "U/L", "U/L": "U/L"},
    # In this schema, 33914-3 DESCRIPTION explicitly states "1.73 sq M".
    "33914-3": {"mL/min": "mL/min/{1.73_m2}", "mL/min/{1.73_m2}": "mL/min/{1.73_m2}"},
}

CANONICAL_LAB_UNITS = {
    "4548-4": "%",
    "10834-0": "g/dL",
    "1742-6": "U/L",
    "1920-8": "U/L",
    "6768-6": "U/L",
    "33914-3": "mL/min/{1.73_m2}",
}

# Plausibility bounds for HbA1c (%) after conversion.
HBA1C_LOINC = "4548-4"
HBA1C_MIN_PCT = 2.0
HBA1C_MAX_PCT = 20.0

# Minimum cohort size returned by the query API.
MIN_CELL_SIZE = 10
REFUSAL_MESSAGE = "Query refused: result cannot be disclosed (count below minimum threshold)."
