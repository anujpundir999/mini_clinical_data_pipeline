#!/usr/bin/env python3
"""One-command CLI to ingest, clean, de-identify, verify, and query clinical CSVs."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src.ingest import IngestionError
from src.pipeline import run_pipeline
from src.query import CountQueryRequest, LabFilter, execute_count_query


def _print_summary(result: dict) -> None:
    print("\n=== File Accounting (in = kept + rejected + deduped) ===")
    for filename, stats in result["file_accounting"].items():
        status = "OK" if stats["balanced"] else "MISMATCH"
        print(
            f"  {filename:18s} in={stats['rows_in']:>9,}  kept={stats['rows_kept']:>9,}  "
            f"rejected={stats['rows_rejected']:>6,}  deduped={stats['rows_deduped']:>6,}  [{status}]"
        )

    print("\n=== Reject / Dedup / Normalize / Flag Log Summary ===")
    for entry in result["log_summary"]:
        print(
            f"  {entry['source_file']:18s} {entry['action']:9s} {entry['rule']:32s} {entry['count']:>9,}"
        )

    if result.get("unparsed_drug_descriptions"):
        print(f"\nUnparsed drug descriptions ({len(result['unparsed_drug_descriptions'])}):")
        for d in result["unparsed_drug_descriptions"]:
            print(f"  - {d}")
    else:
        print("\nUnparsed drug descriptions: 0")

    leak = result.get("leak_check")
    if leak is not None:
        print(f"Automated leak check: {'PASSED' if leak['passed'] else 'FAILED'}")

    print(f"Date shifting: {'ENABLED' if result['date_shift_enabled'] else 'DISABLED'}")
    print(f"Clean DuckDB:  {result['out_db_path']}")
    print(f"Report JSON:   {result['report_path']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mini Clinical Data Platform: build a clean, de-identified DuckDB store."
    )
    parser.add_argument("--data", type=Path, required=True, help="Folder containing the 4 CSV files.")
    parser.add_argument("--out", type=Path, required=True, help="Output folder for clean DuckDB and report.")
    parser.add_argument("--key-file", type=Path, default=None, help="HMAC key path (outside --out).")
    parser.add_argument(
        "--no-date-shift",
        action="store_true",
        help="Disable per-patient date shifting (useful for verifying invariance).",
    )
    parser.add_argument(
        "--run-research-query",
        action="store_true",
        help="Run the reference research question through the suppression-enforced query engine.",
    )
    args = parser.parse_args(argv)

    try:
        result = run_pipeline(
            data_dir=args.data,
            out_dir=args.out,
            key_file=args.key_file,
            enable_date_shift=not args.no_date_shift,
        )
    except IngestionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover
        print(f"PIPELINE FAILED: {exc}", file=sys.stderr)
        return 1

    _print_summary(result)

    if args.run_research_query:
        query = CountQueryRequest(
            diagnosis_code="44054006",
            drug_ingredient="metformin",
            min_age_at_first_drug=18,
            lab=LabFilter(code="4548-4", op=">", value=5.7, after_first_drug=True),
        )
        resp = execute_count_query(result["out_db_path"], query)
        print("\n=== Research Question Result (via Count-Only Query Layer) ===")
        if resp.suppressed:
            print(f"  {resp.message}")
        else:
            print(f"  Matching patients: {resp.count}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
