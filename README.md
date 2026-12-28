# Mini Clinical Data Platform

A single-command pipeline that ingests the four Coherent Data Set CSV files into an in-memory staging store, validates and normalizes every record with full audit logging, de-identifies patient identifiers with keyed HMAC tokens and deterministic date shifting, writes a clean DuckDB database, verifies there are no raw PII leaks, and exposes a suppression-enforced, count-only FastAPI query API.

> **Data attribution:** Built for the [Coherent Data Set](https://synthea.mitre.org/downloads) (MITRE, CC BY 4.0). No raw data, keys, or generated databases are included in this repository.

## Terminal Console Preview

Captured directly from `python console.py --tour` (aggregate counts and 100% synthetic test records only):

![Query Builder and Pipeline Accounting](docs/images/query_and_accounting.svg)

![Bad-Input Attack Lab](docs/images/bad_input_lab.svg)

![Privacy Inspector and Date Shift Proof](docs/images/privacy_and_dateshift.svg)

## Setup

Requires Python 3.11+ (tested on Python 3.13).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## One-Command Pipeline Run

Point `--data` at any folder containing `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv`:

```bash
python run.py --data /path/to/coherent-clinical-data-csv --out out --run-research-query
```

What this does:
1. Validates required files and columns, failing fast with a clear error message if anything is missing.
2. Loads all four CSVs as text into an **in-memory** DuckDB staging connection (so deleted PII never persists in the output database file).
3. Deduplicates exact duplicate rows, verifies patient foreign keys, parses/normalizes dates (first 10 chars, calendar dates as written), normalizes lab units (one canonical unit per LOINC code), and extracts generic drug ingredient names (supporting combination drugs).
4. Logs every rejection, deduplication, unit normalization, and flag to `reject_log` (`source_file`, `row_number`, `rule`, `action`) — never logging raw IDs or clinical values.
5. Replaces names, addresses, IDs (SSN, driver's license, passport, patient ID, encounter, payer) with keyed HMAC-SHA256 tokens (key generated outside `--out` on first run and never committed), drops unnecessary demographic/cost/free-text columns, and shifts each patient's dates by the same deterministic integer-day offset across all four files (pass `--no-date-shift` to verify invariance).
6. Writes **only** the clean tables (`patient`, `condition`, `medication`, `observation`, `reject_log`) to `out/clinical_clean.duckdb` and a summary to `out/pipeline_report.json`.
7. Runs an automated leak check scanning output tables, columns, strings, and report JSON for raw IDs, SSNs, UUIDs, names, and addresses.

### Latest Run Summary (Coherent Data Set)

| File | Rows In | Rows Kept | Rejected | Deduped | Balanced |
| --- | ---: | ---: | ---: | ---: | :---: |
| `patients.csv` | 3,539 | 3,539 | 0 | 0 | OK |
| `conditions.csv` | 35,874 | 35,874 | 0 | 0 | OK |
| `medications.csv` | 371,210 | 371,210 | 0 | 0 | OK |
| `observations.csv` | 1,480,409 | 1,479,160 | 0 | 1,249 | OK |

Key logged rules:
- `observations.csv`: `1,249` exact duplicates removed; `2,081` post-death observations kept & flagged; `12,773` globulin `g/L` rows with values in normal `g/dL` range (2.0–3.5) relabelled to `g/dL` & flagged; `14,670` UCUM synonym units standardized (`[iU]/L` → `U/L`, `mL/min` → `mL/min/{1.73_m2}`).
- `medications.csv`: `70` rows with `STOP < START` had `STOP` cleared & flagged (`invalid_stop_before_start`); `141` post-death prescriptions kept & flagged; `164` raw descriptions normalized to `131` canonical generic ingredients (`0` unparsed).
- **Research question answer:** **66** patients aged ≥ 18 at first metformin, with type 2 diabetes (`44054006`), had at least one HbA1c (`4548-4`) `> 5.7%` on a strictly later calendar day. (Verified identically with date shifting enabled/disabled and by the independent pure-Python script `scripts/crosscheck.py`.)

## Query API

Start the FastAPI server against the clean DuckDB file:

```bash
CLINICAL_DB_PATH=out/clinical_clean.duckdb uvicorn src.api:app --reload
```

Send a structured count-only query to `POST /count`:

```bash
curl -X POST http://127.0.0.1:8000/count \
  -H "Content-Type: application/json" \
  -d '{
    "diagnosis_code": "44054006",
    "drug_ingredient": "metformin",
    "min_age_at_first_drug": 18,
    "lab": {"code": "4548-4", "op": ">", "value": 5.7, "after_first_drug": true}
  }'
```

Response:
```json
{"suppressed": false, "count": 66, "message": null}
```

Any count strictly below `10` (including `0`) returns the exact same refusal message:
```json
{"suppressed": true, "count": null, "message": "Query refused: result cannot be disclosed (count below minimum threshold)."}
```

Unknown filter fields, SQL injection strings, invalid operators, and lab thresholds with more than one decimal place are rejected with HTTP `422`.

## Interactive Terminal Console (Demo & Live Exploration)

Launch the Rich terminal console (routes queries through FastAPI in-process by default; pass `--api-url` to connect to a live `uvicorn` server):

```bash
python console.py

# Hands-free guided tour through all 5 workflows (great for demo recording)
python console.py --tour --auto-delay 2
```

Includes: Research Query Builder (reference or custom cohort), Pipeline Report & Accounting Viewer, Bad-Input Attack Lab (all 7 adversarial cases), Privacy & Leak Check Inspector (synthetic raw→token diff + planted-leak proof), and Before/After Date Shift Proof.

## Demo, Cross-Check, and Tests

```bash
# Answer the research question via API + run all bad-input resilience demos
python demo.py

# Independent pure-Python verifier reading raw CSVs directly (no DuckDB/pipeline code)
python scripts/crosscheck.py --data /path/to/coherent-clinical-data-csv

# Automated unit, integration, API, leak-check, and bad-input test suite
pytest -v
```

## Project Layout

```
run.py                  One-command pipeline CLI
console.py              Interactive Rich terminal console + guided demo tour
demo.py                 Research question + bad-input demo
src/
  schema.py             Required columns, unit rules, and suppression constants
  ingest.py             Folder validation and in-memory CSV staging
  drugs.py              Generic ingredient parser, overrides, and combo splitting
  normalize.py          Dedup, date/orphan/unit rules, reject_log, accounting summary
  privacy.py            HMAC-SHA256 key management, tokenization, date shifting
  leak_check.py         Automated PII leak scanner across DB, reports, and API responses
  pipeline.py           End-to-end orchestrator writing clean DuckDB + JSON report
  query.py              Strict Pydantic + parameterized DuckDB count-only query engine
  api.py                FastAPI wrapper exposing GET /health and POST /count
scripts/crosscheck.py   Independent pure-Python CSV cross-check
tests/                  Pytest suite (pipeline, API, leak check, 7 bad inputs)
```
