"""Validation, deduplication, normalization, and de-identification in DuckDB memory.

All raw tables remain strictly in memory. The reject_log records only
(source_file, row_number, rule, action) and never raw IDs or clinical values.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import duckdb

from .drugs import normalize_drug_name
from .privacy import make_token, patient_date_shift_days, shift_date_iso
from .schema import HBA1C_LOINC, HBA1C_MAX_PCT, HBA1C_MIN_PCT, UNIT_SYNONYMS


def _init_reject_log(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE reject_log (
            source_file VARCHAR,
            row_number BIGINT,
            rule VARCHAR,
            action VARCHAR
        )
        """
    )


def _log_sql(con: duckdb.DuckDBPyConnection, query: str) -> None:
    con.execute(f"INSERT INTO reject_log (source_file, row_number, rule, action) {query}")


def build_clean_tables(
    con: duckdb.DuckDBPyConnection,
    raw_counts: dict[str, int],
    key: bytes,
    enable_date_shift: bool = True,
) -> dict[str, Any]:
    """Transform raw_* tables into clean de-identified tables inside `con`.

    Returns a summary dictionary containing per-file accounting invariants,
    rule counts, unit conversion counts, and unparsed drug names.
    """
    _init_reject_log(con)
    rule_counts: dict[str, Counter[str]] = {
        "patients": Counter(),
        "conditions": Counter(),
        "medications": Counter(),
        "observations": Counter(),
    }

    # --- 1. PATIENTS ---
    _log_sql(
        con,
        """
        SELECT 'patients.csv', _row_num, 'missing_patient_id', 'reject'
        FROM raw_patients
        WHERE Id IS NULL OR trim(Id) = ''
        """,
    )
    con.execute(
        """
        CREATE TEMP TABLE stg_patients_nonempty AS
        SELECT *, row_number() OVER (PARTITION BY trim(Id) ORDER BY _row_num) AS _id_rn
        FROM raw_patients
        WHERE Id IS NOT NULL AND trim(Id) <> ''
        """
    )
    _log_sql(
        con,
        """
        SELECT 'patients.csv', _row_num, 'duplicate_patient_id', 'dedup'
        FROM stg_patients_nonempty
        WHERE _id_rn > 1
        """,
    )
    con.execute(
        """
        CREATE TEMP TABLE stg_patients_dedup AS
        SELECT
            _row_num,
            trim(Id) AS raw_id,
            CASE WHEN length(trim(BIRTHDATE)) >= 10 THEN substr(trim(BIRTHDATE), 1, 10) END AS birth_raw,
            try_strptime(
                CASE WHEN length(trim(BIRTHDATE)) >= 10 THEN substr(trim(BIRTHDATE), 1, 10) END,
                '%Y-%m-%d'
            )::DATE AS birth_date_raw,
            CASE WHEN DEATHDATE IS NOT NULL AND trim(DEATHDATE) <> '' AND length(trim(DEATHDATE)) >= 10
                 THEN substr(trim(DEATHDATE), 1, 10) END AS death_raw,
            try_strptime(
                CASE WHEN DEATHDATE IS NOT NULL AND trim(DEATHDATE) <> '' AND length(trim(DEATHDATE)) >= 10
                     THEN substr(trim(DEATHDATE), 1, 10) END,
                '%Y-%m-%d'
            )::DATE AS death_date_raw,
            SSN, DRIVERS, PASSPORT, FIRST, LAST, ADDRESS, GENDER
        FROM stg_patients_nonempty
        WHERE _id_rn = 1
        """
    )
    _log_sql(
        con,
        """
        SELECT 'patients.csv', _row_num, 'invalid_or_missing_birthdate', 'reject'
        FROM stg_patients_dedup
        WHERE birth_date_raw IS NULL
        """,
    )
    _log_sql(
        con,
        """
        SELECT 'patients.csv', _row_num, 'invalid_deathdate_cleared', 'flag'
        FROM stg_patients_dedup
        WHERE birth_date_raw IS NOT NULL
          AND DEATHDATE_PRESENT IS NOT NULL
        """.replace(
            "DEATHDATE_PRESENT IS NOT NULL",
            "death_raw IS NOT NULL AND death_date_raw IS NULL",
        ),
    )
    _log_sql(
        con,
        """
        SELECT 'patients.csv', _row_num, 'death_before_birth_cleared', 'flag'
        FROM stg_patients_dedup
        WHERE birth_date_raw IS NOT NULL
          AND death_date_raw IS NOT NULL
          AND death_date_raw < birth_date_raw
        """,
    )

    con.execute(
        """
        CREATE TEMP TABLE stg_patients_valid AS
        SELECT
            raw_id,
            birth_date_raw,
            CASE
                WHEN death_date_raw IS NOT NULL AND death_date_raw >= birth_date_raw
                THEN death_date_raw
                ELSE NULL
            END AS death_date_raw,
            concat_ws(' ', nullif(trim(FIRST), ''), nullif(trim(LAST), '')) AS full_name,
            ADDRESS,
            SSN,
            DRIVERS,
            PASSPORT,
            upper(nullif(trim(GENDER), '')) AS gender,
            concat_ws('|',
                CASE WHEN death_raw IS NOT NULL AND death_date_raw IS NULL THEN 'invalid_deathdate_cleared' END,
                CASE WHEN death_date_raw IS NOT NULL AND death_date_raw < birth_date_raw THEN 'death_before_birth_cleared' END
            ) AS flags
        FROM stg_patients_dedup
        WHERE birth_date_raw IS NOT NULL
        """
    )

    # Build deterministic token & shift lookup for valid patients (in Python, only ~3.5k rows).
    patient_rows = con.execute(
        """
        SELECT raw_id, birth_date_raw, death_date_raw, full_name, ADDRESS, SSN, DRIVERS, PASSPORT, gender, flags
        FROM stg_patients_valid
        ORDER BY raw_id
        """
    ).fetchall()

    map_patient_rows = []
    clean_patient_rows = []
    for raw_id, birth_dt, death_dt, full_name, address, ssn, drivers, passport, gender, flags in patient_rows:
        pid = make_token(key, "pt", raw_id)
        shift_days = patient_date_shift_days(key, raw_id, enabled=enable_date_shift)
        birth_iso = shift_date_iso(birth_dt.isoformat(), shift_days)
        death_iso = shift_date_iso(death_dt.isoformat(), shift_days) if death_dt else None
        id_tokens = "|".join(
            tok
            for tok in [
                f"ssn:{make_token(key, 'ssn', ssn)}" if make_token(key, "ssn", ssn) else None,
                f"drv:{make_token(key, 'drv', drivers)}" if make_token(key, "drv", drivers) else None,
                f"ppt:{make_token(key, 'ppt', passport)}" if make_token(key, "ppt", passport) else None,
            ]
            if tok
        ) or None
        map_patient_rows.append((raw_id, pid, shift_days, birth_dt, death_dt))
        clean_patient_rows.append(
            (
                pid,
                make_token(key, "nm", full_name),
                make_token(key, "ad", address),
                id_tokens,
                gender,
                birth_iso,
                death_iso,
                flags or None,
            )
        )

    con.execute(
        """
        CREATE TEMP TABLE patient_map (
            raw_id VARCHAR,
            pid VARCHAR,
            shift_days INTEGER,
            birth_date_raw DATE,
            death_date_raw DATE
        )
        """
    )
    if map_patient_rows:
        con.executemany("INSERT INTO patient_map VALUES (?, ?, ?, ?, ?)", map_patient_rows)

    con.execute(
        """
        CREATE TABLE patient (
            pid VARCHAR,
            name_token VARCHAR,
            address_token VARCHAR,
            id_tokens VARCHAR,
            gender VARCHAR,
            birth_date DATE,
            death_date DATE,
            flags VARCHAR
        )
        """
    )
    if clean_patient_rows:
        con.executemany(
            "INSERT INTO patient VALUES (?, ?, ?, ?, ?, CAST(? AS DATE), CAST(? AS DATE), ?)",
            clean_patient_rows,
        )

    # Helper: build token mapping tables for encounters and payers (small cardinality).
    def _build_token_map(table_name: str, namespace: str, union_sql: str) -> None:
        con.execute(f"CREATE TEMP TABLE {table_name} (raw_val VARCHAR, token VARCHAR)")
        vals = [r[0] for r in con.execute(union_sql).fetchall() if r[0] is not None and r[0].strip() != ""]
        if vals:
            con.executemany(
                f"INSERT INTO {table_name} VALUES (?, ?)",
                [(v, make_token(key, namespace, v)) for v in vals],
            )

    _build_token_map(
        "encounter_map",
        "enc",
        """
        SELECT DISTINCT trim(ENCOUNTER) FROM raw_conditions WHERE ENCOUNTER IS NOT NULL AND trim(ENCOUNTER) <> ''
        UNION
        SELECT DISTINCT trim(ENCOUNTER) FROM raw_medications WHERE ENCOUNTER IS NOT NULL AND trim(ENCOUNTER) <> ''
        UNION
        SELECT DISTINCT trim(ENCOUNTER) FROM raw_observations WHERE ENCOUNTER IS NOT NULL AND trim(ENCOUNTER) <> ''
        """,
    )
    _build_token_map(
        "payer_map",
        "pay",
        "SELECT DISTINCT trim(PAYER) FROM raw_medications WHERE PAYER IS NOT NULL AND trim(PAYER) <> ''",
    )

    # --- 2. CONDITIONS ---
    cond_cols = [r[0] for r in con.execute("DESCRIBE raw_conditions").fetchall() if r[0] != "_row_num"]
    cond_part = ", ".join(f'"{c}"' for c in cond_cols)
    con.execute(
        f"""
        CREATE TEMP TABLE stg_cond_dedup AS
        SELECT *, row_number() OVER (PARTITION BY {cond_part} ORDER BY _row_num) AS _dup_rn
        FROM raw_conditions
        """
    )
    _log_sql(
        con,
        "SELECT 'conditions.csv', _row_num, 'exact_duplicate', 'dedup' FROM stg_cond_dedup WHERE _dup_rn > 1",
    )
    con.execute(
        """
        CREATE TEMP TABLE stg_cond_parsed AS
        SELECT
            c._row_num,
            pm.pid,
            pm.shift_days,
            pm.birth_date_raw,
            pm.death_date_raw,
            em.token AS encounter_token,
            trim(c.CODE) AS code,
            trim(c.DESCRIPTION) AS description,
            length(trim(c.START)) > 10 AS start_truncated,
            try_strptime(substr(trim(c.START), 1, 10), '%Y-%m-%d')::DATE AS start_raw,
            CASE WHEN c.STOP IS NOT NULL AND trim(c.STOP) <> '' THEN substr(trim(c.STOP), 1, 10) END AS stop_str,
            try_strptime(
                CASE WHEN c.STOP IS NOT NULL AND trim(c.STOP) <> '' THEN substr(trim(c.STOP), 1, 10) END,
                '%Y-%m-%d'
            )::DATE AS stop_raw
        FROM stg_cond_dedup c
        LEFT JOIN patient_map pm ON trim(c.PATIENT) = pm.raw_id
        LEFT JOIN encounter_map em ON trim(c.ENCOUNTER) = em.raw_val
        WHERE c._dup_rn = 1
        """
    )
    _log_sql(con, "SELECT 'conditions.csv', _row_num, 'unknown_patient', 'reject' FROM stg_cond_parsed WHERE pid IS NULL")
    _log_sql(con, "SELECT 'conditions.csv', _row_num, 'invalid_start_date', 'reject' FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw IS NULL")
    _log_sql(con, "SELECT 'conditions.csv', _row_num, 'event_before_birth', 'reject' FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw < birth_date_raw")
    _log_sql(con, "SELECT 'conditions.csv', _row_num, 'invalid_stop_date_cleared', 'flag' FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND stop_str IS NOT NULL AND stop_raw IS NULL")
    _log_sql(con, "SELECT 'conditions.csv', _row_num, 'stop_before_start_cleared', 'flag' FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND stop_raw IS NOT NULL AND stop_raw < start_raw")
    _log_sql(con, "SELECT 'conditions.csv', _row_num, 'event_after_death', 'flag' FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND death_date_raw IS NOT NULL AND start_raw > death_date_raw")

    rule_counts["conditions"]["date_timestamp_truncated"] = con.execute(
        "SELECT count(*) FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw >= birth_date_raw AND start_truncated"
    ).fetchone()[0]
    rule_counts["conditions"]["blank_stop_kept_ongoing"] = con.execute(
        "SELECT count(*) FROM stg_cond_parsed WHERE pid IS NOT NULL AND start_raw >= birth_date_raw AND stop_str IS NULL"
    ).fetchone()[0]

    con.execute(
        """
        CREATE TABLE condition AS
        SELECT
            pid,
            encounter_token,
            code,
            description,
            (start_raw + shift_days)::DATE AS start_date,
            CASE
                WHEN stop_raw IS NOT NULL AND stop_raw >= start_raw
                THEN (stop_raw + shift_days)::DATE
                ELSE NULL
            END AS stop_date,
            nullif(concat_ws('|',
                CASE WHEN stop_str IS NOT NULL AND stop_raw IS NULL THEN 'invalid_stop_date_cleared' END,
                CASE WHEN stop_raw IS NOT NULL AND stop_raw < start_raw THEN 'invalid_stop_before_start' END,
                CASE WHEN death_date_raw IS NOT NULL AND start_raw > death_date_raw THEN 'after_death' END
            ), '') AS flags
        FROM stg_cond_parsed
        WHERE pid IS NOT NULL
          AND start_raw IS NOT NULL
          AND start_raw >= birth_date_raw
        """
    )

    # --- 3. MEDICATIONS ---
    med_descs = [
        r[0]
        for r in con.execute("SELECT DISTINCT DESCRIPTION FROM raw_medications").fetchall()
    ]
    drug_map_rows = []
    unparsed_drugs: list[str] = []
    for raw_desc in med_descs:
        ingredient, status = normalize_drug_name(raw_desc)
        drug_map_rows.append((raw_desc, ingredient, status))
        if status == "unparsed":
            unparsed_drugs.append(raw_desc if raw_desc is not None else "<blank>")
    con.execute("CREATE TEMP TABLE drug_map (raw_desc VARCHAR, ingredient VARCHAR, status VARCHAR)")
    if drug_map_rows:
        con.executemany("INSERT INTO drug_map VALUES (?, ?, ?)", drug_map_rows)

    med_cols = [r[0] for r in con.execute("DESCRIBE raw_medications").fetchall() if r[0] != "_row_num"]
    med_part = ", ".join(f'"{c}"' for c in med_cols)
    con.execute(
        f"""
        CREATE TEMP TABLE stg_med_dedup AS
        SELECT *, row_number() OVER (PARTITION BY {med_part} ORDER BY _row_num) AS _dup_rn
        FROM raw_medications
        """
    )
    _log_sql(
        con,
        "SELECT 'medications.csv', _row_num, 'exact_duplicate', 'dedup' FROM stg_med_dedup WHERE _dup_rn > 1",
    )
    con.execute(
        """
        CREATE TEMP TABLE stg_med_parsed AS
        SELECT
            m._row_num,
            pm.pid,
            pm.shift_days,
            pm.birth_date_raw,
            pm.death_date_raw,
            em.token AS encounter_token,
            py.token AS payer_token,
            trim(m.CODE) AS code,
            coalesce(dm.ingredient, 'unknown') AS ingredient,
            coalesce(dm.status, 'unparsed') AS drug_status,
            length(trim(m.START)) > 10 AS start_truncated,
            try_strptime(substr(trim(m.START), 1, 10), '%Y-%m-%d')::DATE AS start_raw,
            CASE WHEN m.STOP IS NOT NULL AND trim(m.STOP) <> '' THEN substr(trim(m.STOP), 1, 10) END AS stop_str,
            try_strptime(
                CASE WHEN m.STOP IS NOT NULL AND trim(m.STOP) <> '' THEN substr(trim(m.STOP), 1, 10) END,
                '%Y-%m-%d'
            )::DATE AS stop_raw
        FROM stg_med_dedup m
        LEFT JOIN patient_map pm ON trim(m.PATIENT) = pm.raw_id
        LEFT JOIN encounter_map em ON trim(m.ENCOUNTER) = em.raw_val
        LEFT JOIN payer_map py ON trim(m.PAYER) = py.raw_val
        LEFT JOIN drug_map dm ON m.DESCRIPTION IS NOT DISTINCT FROM dm.raw_desc
        WHERE m._dup_rn = 1
        """
    )
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'unknown_patient', 'reject' FROM stg_med_parsed WHERE pid IS NULL")
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'invalid_start_date', 'reject' FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw IS NULL")
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'event_before_birth', 'reject' FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw < birth_date_raw")
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'invalid_stop_date_cleared', 'flag' FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND stop_str IS NOT NULL AND stop_raw IS NULL")
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'stop_before_start_cleared', 'flag' FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND stop_raw IS NOT NULL AND stop_raw < start_raw")
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'event_after_death', 'flag' FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND death_date_raw IS NOT NULL AND start_raw > death_date_raw")
    _log_sql(con, "SELECT 'medications.csv', _row_num, 'drug_name_unparsed', 'flag' FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw IS NOT NULL AND start_raw >= birth_date_raw AND drug_status = 'unparsed'")

    rule_counts["medications"]["date_timestamp_truncated"] = con.execute(
        "SELECT count(*) FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw >= birth_date_raw AND start_truncated"
    ).fetchone()[0]
    rule_counts["medications"]["blank_stop_kept_ongoing"] = con.execute(
        "SELECT count(*) FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw >= birth_date_raw AND stop_str IS NULL"
    ).fetchone()[0]
    rule_counts["medications"]["drug_name_override"] = con.execute(
        "SELECT count(*) FROM stg_med_parsed WHERE pid IS NOT NULL AND start_raw >= birth_date_raw AND drug_status = 'override'"
    ).fetchone()[0]

    con.execute(
        """
        CREATE TABLE medication AS
        SELECT
            pid,
            encounter_token,
            payer_token,
            code,
            ingredient,
            (start_raw + shift_days)::DATE AS start_date,
            CASE
                WHEN stop_raw IS NOT NULL AND stop_raw >= start_raw
                THEN (stop_raw + shift_days)::DATE
                ELSE NULL
            END AS stop_date,
            nullif(concat_ws('|',
                CASE WHEN stop_str IS NOT NULL AND stop_raw IS NULL THEN 'invalid_stop_date_cleared' END,
                CASE WHEN stop_raw IS NOT NULL AND stop_raw < start_raw THEN 'invalid_stop_before_start' END,
                CASE WHEN death_date_raw IS NOT NULL AND start_raw > death_date_raw THEN 'after_death' END,
                CASE WHEN drug_status = 'unparsed' THEN 'drug_name_unparsed' END
            ), '') AS flags
        FROM stg_med_parsed
        WHERE pid IS NOT NULL
          AND start_raw IS NOT NULL
          AND start_raw >= birth_date_raw
        """
    )

    # --- 4. OBSERVATIONS ---
    obs_cols = [r[0] for r in con.execute("DESCRIBE raw_observations").fetchall() if r[0] != "_row_num"]
    obs_part = ", ".join(f'"{c}"' for c in obs_cols)
    con.execute(
        f"""
        CREATE TEMP TABLE stg_obs_dedup AS
        SELECT *, row_number() OVER (PARTITION BY {obs_part} ORDER BY _row_num) AS _dup_rn
        FROM raw_observations
        """
    )
    _log_sql(
        con,
        "SELECT 'observations.csv', _row_num, 'exact_duplicate', 'dedup' FROM stg_obs_dedup WHERE _dup_rn > 1",
    )

    # Build UCUM synonym lookup table.
    syn_rows = [
        (code, src_unit, dst_unit)
        for code, mapping in UNIT_SYNONYMS.items()
        for src_unit, dst_unit in mapping.items()
    ]
    con.execute("CREATE TEMP TABLE unit_synonym (code VARCHAR, src_unit VARCHAR, dst_unit VARCHAR)")
    con.executemany("INSERT INTO unit_synonym VALUES (?, ?, ?)", syn_rows)

    con.execute(
        """
        CREATE TEMP TABLE stg_obs_base AS
        SELECT
            o._row_num,
            pm.pid,
            pm.shift_days,
            pm.birth_date_raw,
            pm.death_date_raw,
            em.token AS encounter_token,
            trim(o.CODE) AS code,
            length(trim(o.DATE)) > 10 AS date_truncated,
            try_strptime(substr(trim(o.DATE), 1, 10), '%Y-%m-%d')::DATE AS obs_date_raw,
            trim(o.VALUE) AS val_str,
            try_cast(trim(o.VALUE) AS DOUBLE) AS val_num_raw,
            nullif(trim(o.UNITS), '') AS unit_raw,
            lower(coalesce(nullif(trim(o.TYPE), ''), 'text')) AS obs_type,
            us.dst_unit AS syn_unit
        FROM stg_obs_dedup o
        LEFT JOIN patient_map pm ON trim(o.PATIENT) = pm.raw_id
        LEFT JOIN encounter_map em ON trim(o.ENCOUNTER) = em.raw_val
        LEFT JOIN unit_synonym us ON trim(o.CODE) = us.code AND nullif(trim(o.UNITS), '') = us.src_unit
        WHERE o._dup_rn = 1
        """
    )

    # For any non-configured LOINC code with multiple units on a new folder,
    # determine its majority unit so minority mismatched units are rejected (never guessed).
    con.execute(
        f"""
        CREATE TEMP TABLE inferred_majority_unit AS
        SELECT code, unit_raw AS majority_unit
        FROM (
            SELECT
                code,
                unit_raw,
                count(*) AS cnt,
                row_number() OVER (PARTITION BY code ORDER BY count(*) DESC, unit_raw ASC) AS rn
            FROM stg_obs_base
            WHERE pid IS NOT NULL
              AND obs_date_raw IS NOT NULL
              AND obs_date_raw >= birth_date_raw
              AND unit_raw IS NOT NULL
              AND code NOT IN ('{HBA1C_LOINC}', '10834-0', '1742-6', '1920-8', '6768-6', '33914-3')
            GROUP BY code, unit_raw
        )
        WHERE rn = 1
        """
    )

    con.execute(
        f"""
        CREATE TEMP TABLE stg_obs_norm AS
        SELECT
            b.*,
            imu.majority_unit,
            CASE
                -- HbA1c normalization
                WHEN b.code = '{HBA1C_LOINC}' AND b.unit_raw = '%' THEN '%'
                WHEN b.code = '{HBA1C_LOINC}' AND lower(b.unit_raw) = 'mmol/mol' THEN '%'
                -- Globulin (10834-0): values < 10 labeled g/L are mislabeled g/dL in Coherent; >= 10 convert by /10
                WHEN b.code = '10834-0' AND b.unit_raw IN ('g/dL', 'g/L') THEN 'g/dL'
                -- Configured UCUM synonyms
                WHEN b.syn_unit IS NOT NULL THEN b.syn_unit
                -- Text / missing units stay null
                WHEN b.unit_raw IS NULL THEN NULL
                -- Unconfigured codes: keep majority unit only
                ELSE b.unit_raw
            END AS unit_norm,
            CASE
                WHEN b.code = '{HBA1C_LOINC}' AND lower(b.unit_raw) = 'mmol/mol' AND b.val_num_raw IS NOT NULL
                THEN round((b.val_num_raw * 0.09148) + 2.152, 2)
                WHEN b.code = '10834-0' AND b.unit_raw = 'g/L' AND b.val_num_raw IS NOT NULL AND b.val_num_raw >= 10.0
                THEN round(b.val_num_raw / 10.0, 2)
                WHEN b.obs_type = 'numeric' THEN b.val_num_raw
                ELSE NULL
            END AS value_num_norm,
            CASE
                WHEN b.obs_type <> 'numeric' OR b.val_num_raw IS NULL THEN b.val_str
                ELSE NULL
            END AS value_text_norm,
            CASE
                WHEN b.pid IS NULL THEN 'unknown_patient'
                WHEN b.obs_date_raw IS NULL THEN 'invalid_date'
                WHEN b.obs_date_raw < b.birth_date_raw THEN 'event_before_birth'
                WHEN b.code = '{HBA1C_LOINC}' AND b.unit_raw IS NULL THEN 'unknown_hba1c_unit'
                WHEN b.code = '{HBA1C_LOINC}' AND lower(b.unit_raw) NOT IN ('%', 'mmol/mol') THEN 'unknown_hba1c_unit'
                WHEN b.code = '{HBA1C_LOINC}' AND b.val_num_raw IS NULL THEN 'invalid_numeric_value'
                WHEN b.code = '{HBA1C_LOINC}' AND (
                    (CASE WHEN lower(b.unit_raw) = 'mmol/mol' THEN round((b.val_num_raw * 0.09148) + 2.152, 2) ELSE b.val_num_raw END) < {HBA1C_MIN_PCT}
                    OR (CASE WHEN lower(b.unit_raw) = 'mmol/mol' THEN round((b.val_num_raw * 0.09148) + 2.152, 2) ELSE b.val_num_raw END) > {HBA1C_MAX_PCT}
                ) THEN 'hba1c_out_of_range'
                WHEN b.code = '10834-0' AND b.unit_raw IS NOT NULL AND b.unit_raw NOT IN ('g/dL', 'g/L') THEN 'unexpected_unit_for_loinc'
                WHEN b.code IN ('1742-6', '1920-8', '6768-6', '33914-3') AND b.unit_raw IS NOT NULL AND b.syn_unit IS NULL THEN 'unexpected_unit_for_loinc'
                WHEN imu.majority_unit IS NOT NULL AND b.unit_raw IS NOT NULL AND b.unit_raw <> imu.majority_unit THEN 'unexpected_unit_for_loinc'
                ELSE NULL
            END AS reject_rule,
            CASE
                WHEN b.code = '{HBA1C_LOINC}' AND lower(b.unit_raw) = 'mmol/mol' THEN 'unit_converted_mmol_mol'
                WHEN b.code = '10834-0' AND b.unit_raw = 'g/L' AND b.val_num_raw IS NOT NULL AND b.val_num_raw >= 10.0 THEN 'unit_converted_gl_to_gdl'
                WHEN b.code = '10834-0' AND b.unit_raw = 'g/L' AND b.val_num_raw IS NOT NULL AND b.val_num_raw < 10.0 THEN 'unit_relabelled_from_gl_to_gdl'
                WHEN b.syn_unit IS NOT NULL AND b.unit_raw <> b.syn_unit THEN 'unit_synonym_standardized'
                ELSE NULL
            END AS unit_action
        FROM stg_obs_base b
        LEFT JOIN inferred_majority_unit imu ON b.code = imu.code
        """
    )

    _log_sql(
        con,
        "SELECT 'observations.csv', _row_num, reject_rule, 'reject' FROM stg_obs_norm WHERE reject_rule IS NOT NULL",
    )
    _log_sql(
        con,
        """
        SELECT 'observations.csv', _row_num, unit_action, 'normalize'
        FROM stg_obs_norm
        WHERE reject_rule IS NULL AND unit_action IS NOT NULL
        """,
    )
    _log_sql(
        con,
        """
        SELECT 'observations.csv', _row_num, 'missing_unit_numeric', 'flag'
        FROM stg_obs_norm
        WHERE reject_rule IS NULL AND obs_type = 'numeric' AND unit_raw IS NULL
        """,
    )
    _log_sql(
        con,
        """
        SELECT 'observations.csv', _row_num, 'event_after_death', 'flag'
        FROM stg_obs_norm
        WHERE reject_rule IS NULL AND death_date_raw IS NOT NULL AND obs_date_raw > death_date_raw
        """,
    )

    rule_counts["observations"]["date_timestamp_truncated"] = con.execute(
        "SELECT count(*) FROM stg_obs_norm WHERE reject_rule IS NULL AND date_truncated"
    ).fetchone()[0]
    rule_counts["observations"]["blank_unit_text_kept"] = con.execute(
        "SELECT count(*) FROM stg_obs_norm WHERE reject_rule IS NULL AND obs_type <> 'numeric' AND unit_raw IS NULL"
    ).fetchone()[0]
    rule_counts["observations"]["blank_encounter_kept"] = con.execute(
        "SELECT count(*) FROM stg_obs_norm WHERE reject_rule IS NULL AND encounter_token IS NULL"
    ).fetchone()[0]

    con.execute(
        """
        CREATE TABLE observation AS
        SELECT
            pid,
            encounter_token,
            code,
            (obs_date_raw + shift_days)::DATE AS obs_date,
            value_num_norm AS value_num,
            value_text_norm AS value_text,
            unit_norm AS unit,
            nullif(concat_ws('|',
                CASE WHEN death_date_raw IS NOT NULL AND obs_date_raw > death_date_raw THEN 'after_death' END,
                CASE WHEN obs_type = 'numeric' AND unit_raw IS NULL THEN 'missing_unit_numeric' END,
                CASE WHEN unit_action = 'unit_relabelled_from_gl_to_gdl' THEN 'unit_relabelled_gl_to_gdl' END
            ), '') AS flags
        FROM stg_obs_norm
        WHERE reject_rule IS NULL
        """
    )

    # --- 5. BUILD SUMMARY & CHECK INVARIANTS ---
    table_map = {
        "patients": ("patients.csv", "patient"),
        "conditions": ("conditions.csv", "condition"),
        "medications": ("medications.csv", "medication"),
        "observations": ("observations.csv", "observation"),
    }
    file_accounting: dict[str, dict[str, int]] = {}
    for key_name, (filename, out_table) in table_map.items():
        rows_in = raw_counts[key_name]
        rows_kept = con.execute(f"SELECT count(*) FROM {out_table}").fetchone()[0]
        rows_rejected = con.execute(
            "SELECT count(*) FROM reject_log WHERE source_file = ? AND action = 'reject'",
            [filename],
        ).fetchone()[0]
        rows_deduped = con.execute(
            "SELECT count(*) FROM reject_log WHERE source_file = ? AND action = 'dedup'",
            [filename],
        ).fetchone()[0]
        balanced = rows_in == (rows_kept + rows_rejected + rows_deduped)
        file_accounting[filename] = {
            "rows_in": int(rows_in),
            "rows_kept": int(rows_kept),
            "rows_rejected": int(rows_rejected),
            "rows_deduped": int(rows_deduped),
            "balanced": balanced,
        }
        if not balanced:
            raise RuntimeError(
                f"Accounting mismatch in {filename}: in={rows_in}, kept={rows_kept}, "
                f"rejected={rows_rejected}, deduped={rows_deduped}"
            )

    log_summary_rows = con.execute(
        """
        SELECT source_file, action, rule, count(*) AS cnt
        FROM reject_log
        GROUP BY source_file, action, rule
        ORDER BY source_file, action, rule
        """
    ).fetchall()
    log_summary = [
        {"source_file": sf, "action": act, "rule": rl, "count": int(cnt)}
        for sf, act, rl, cnt in log_summary_rows
    ]

    info_counts = {
        t: {k: int(v) for k, v in sorted(counter.items()) if v > 0}
        for t, counter in rule_counts.items()
    }

    return {
        "file_accounting": file_accounting,
        "log_summary": log_summary,
        "normalization_info": info_counts,
        "unparsed_drug_descriptions": sorted(set(unparsed_drugs)),
    }
