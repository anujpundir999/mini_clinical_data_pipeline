"""Validated, count-only query engine with cell suppression (< 10)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .schema import MIN_CELL_SIZE, REFUSAL_MESSAGE

LabOperator = Literal[">", ">=", "<", "<=", "="]

_SAFE_OPS: dict[str, str] = {
    ">": ">",
    ">=": ">=",
    "<": "<",
    "<=": "<=",
    "=": "=",
}

_CODE_PATTERN = r"^[A-Za-z0-9\-]+$"
_INGREDIENT_PATTERN = r"^[A-Za-z0-9\s\-]+$"


class LabFilter(BaseModel):
    """Filter on a LOINC observation code, comparison operator, and numeric threshold."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=_CODE_PATTERN, max_length=32)
    op: LabOperator
    value: float = Field(..., ge=-10000.0, le=100000.0)
    after_first_drug: bool = False

    @field_validator("value")
    @classmethod
    def check_one_decimal(cls, v: float) -> float:
        if round(v, 1) != v:
            raise ValueError("Lab threshold supports at most one decimal place.")
        return v


class CountQueryRequest(BaseModel):
    """Structured count-only cohort query. Unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    diagnosis_code: str | None = Field(default=None, pattern=_CODE_PATTERN, max_length=32)
    drug_ingredient: str | None = Field(default=None, pattern=_INGREDIENT_PATTERN, max_length=64)
    lab: LabFilter | None = None
    min_age_at_first_drug: int | None = Field(default=None, ge=0, le=130)

    @field_validator("drug_ingredient")
    @classmethod
    def normalize_ingredient(cls, v: str | None) -> str | None:
        return v.strip().lower() if v is not None else None

    @model_validator(mode="after")
    def validate_dependencies(self) -> "CountQueryRequest":
        if self.diagnosis_code is None and self.drug_ingredient is None and self.lab is None:
            raise ValueError("Provide at least one filter: diagnosis_code, drug_ingredient, or lab.")
        if self.min_age_at_first_drug is not None and self.drug_ingredient is None:
            raise ValueError("min_age_at_first_drug requires drug_ingredient.")
        if self.lab is not None and self.lab.after_first_drug and self.drug_ingredient is None:
            raise ValueError("lab.after_first_drug requires drug_ingredient.")
        return self


class CountQueryResponse(BaseModel):
    """Count-only response; returns the exact same refusal for any count < 10 (including 0)."""

    suppressed: bool
    count: int | None = None
    message: str | None = None


def execute_count_query(
    db_path: Path | str,
    query: CountQueryRequest,
    min_cell_size: int = MIN_CELL_SIZE,
) -> CountQueryResponse:
    """Execute a parameterised patient-count query against the clean DuckDB database."""
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        ctes: list[str] = ["cohort AS (SELECT pid, birth_date FROM patient)"]
        params: list[object] = []
        last_cte = "cohort"

        if query.diagnosis_code is not None:
            ctes.append(
                f"""
                diag_cohort AS (
                    SELECT DISTINCT c.pid, c.birth_date
                    FROM {last_cte} c
                    JOIN condition cond ON cond.pid = c.pid
                    WHERE cond.code = ?
                )
                """
            )
            params.append(query.diagnosis_code)
            last_cte = "diag_cohort"

        if query.drug_ingredient is not None:
            # Match exact ingredient token inside " / "-delimited combination strings.
            ctes.append(
                f"""
                drug_cohort AS (
                    SELECT
                        c.pid,
                        c.birth_date,
                        min(m.start_date) AS first_drug_date
                    FROM {last_cte} c
                    JOIN medication m ON m.pid = c.pid
                    WHERE list_contains(string_split(lower(m.ingredient), ' / '), ?)
                    GROUP BY c.pid, c.birth_date
                )
                """
            )
            params.append(query.drug_ingredient)
            last_cte = "drug_cohort"

            if query.min_age_at_first_drug is not None:
                # Leap-year-safe integer-year offset on shifted birth_date.
                ctes.append(
                    f"""
                    age_cohort AS (
                        SELECT pid, birth_date, first_drug_date
                        FROM {last_cte}
                        WHERE first_drug_date >= (birth_date + to_years(CAST(? AS INTEGER)))
                    )
                    """
                )
                params.append(int(query.min_age_at_first_drug))
                last_cte = "age_cohort"

        if query.lab is not None:
            op_sql = _SAFE_OPS[query.lab.op]
            after_clause = "AND o.obs_date > c.first_drug_date" if query.lab.after_first_drug else ""
            ctes.append(
                f"""
                lab_cohort AS (
                    SELECT DISTINCT c.pid
                    FROM {last_cte} c
                    JOIN observation o ON o.pid = c.pid
                    WHERE o.code = ?
                      AND o.value_num IS NOT NULL
                      AND o.value_num {op_sql} ?
                      {after_clause}
                )
                """
            )
            params.extend([query.lab.code, float(query.lab.value)])
            last_cte = "lab_cohort"

        sql = f"WITH {', '.join(ctes)} SELECT count(DISTINCT pid) FROM {last_cte}"
        count = int(con.execute(sql, params).fetchone()[0])

        if count < min_cell_size:
            return CountQueryResponse(suppressed=True, count=None, message=REFUSAL_MESSAGE)
        return CountQueryResponse(suppressed=False, count=count, message=None)
    finally:
        con.close()
