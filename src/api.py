"""FastAPI count-only Query API for the clean de-identified DuckDB store."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException

from .query import CountQueryRequest, CountQueryResponse, execute_count_query


def create_app(db_path: Path | str | None = None) -> FastAPI:
    """Create the FastAPI application bound to a clean DuckDB database."""
    resolved_db = Path(
        db_path or os.environ.get("CLINICAL_DB_PATH", "out/clinical_clean.duckdb")
    )

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        description="Count-only, suppression-enforced query API over de-identified synthetic clinical data.",
        version="1.0.0",
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        if not resolved_db.is_file():
            raise HTTPException(status_code=503, detail="Clean database not found.")
        return {"status": "ok"}

    @app.post("/count", response_model=CountQueryResponse)
    def count_patients(request: CountQueryRequest) -> CountQueryResponse:
        if not resolved_db.is_file():
            raise HTTPException(status_code=503, detail="Clean database not found.")
        return execute_count_query(resolved_db, request)

    return app


app = create_app()
