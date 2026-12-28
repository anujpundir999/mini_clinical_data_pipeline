#!/usr/bin/env python3
"""Interactive Rich terminal console for the Mini Clinical Data Platform.

Default mode routes queries through FastAPI in-process (TestClient) so real
HTTP status codes (200/422) and strict Pydantic validation are exercised with
zero background server setup. Pass --api-url to target a live uvicorn server.
"""

from __future__ import annotations

import argparse
import json
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any

import duckdb
import httpx
from fastapi.testclient import TestClient
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from src.api import create_app
from src.ingest import load_raw_tables
from src.leak_check import run_leak_check
from src.pipeline import run_pipeline
from src.privacy import make_token, patient_date_shift_days, shift_date_iso
from src.schema import MIN_CELL_SIZE
from tests.helpers import make_patient, write_dataset

DEFAULT_DB = Path("out/clinical_clean.duckdb")
DEFAULT_REPORT = Path("out/pipeline_report.json")

REFERENCE_QUERY: dict[str, Any] = {
    "diagnosis_code": "44054006",
    "drug_ingredient": "metformin",
    "min_age_at_first_drug": 18,
    "lab": {"code": "4548-4", "op": ">", "value": 5.7, "after_first_drug": True},
}


class ApiGateway:
    """Thin wrapper over either in-process FastAPI TestClient or a live HTTP URL."""

    def __init__(self, db_path: Path, api_url: str | None = None) -> None:
        self.db_path = db_path
        self.api_url = api_url.rstrip("/") if api_url else None
        self._client: TestClient | None = None
        if self.api_url is None and db_path.is_file():
            self._client = TestClient(create_app(db_path))

    @property
    def mode_label(self) -> str:
        return f"HTTP {self.api_url}" if self.api_url else "FastAPI in-process"

    def available(self) -> bool:
        return self.api_url is not None or self._client is not None

    def post_count(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.api_url is not None:
            resp = httpx.post(f"{self.api_url}/count", json=payload, timeout=15.0)
            return resp.status_code, resp.json()
        if self._client is None:
            raise RuntimeError(f"Database not found: {self.db_path}")
        resp = self._client.post("/count", json=payload)
        return resp.status_code, resp.json()


def _load_report(report_path: Path) -> dict[str, Any] | None:
    if not report_path.is_file():
        return None
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _db_stats(db_path: Path) -> dict[str, int] | None:
    if not db_path.is_file():
        return None
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
        return {
            t: int(con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0])
            for t in tables
        }
    finally:
        con.close()


def render_header(
    console: Console,
    db_path: Path,
    report: dict[str, Any] | None,
    gateway: ApiGateway,
) -> None:
    stats = _db_stats(db_path)
    title = Text("MINI CLINICAL DATA PLATFORM", style="bold cyan")
    subtitle = Text("  De-identified · Count-Only · Suppression-Enforced", style="dim white")

    badges = Table.grid(expand=True, padding=(0, 2))
    badges.add_column()
    badges.add_column()

    db_badge = (
        f"[bold green]DB READY[/] ({stats.get('patient', 0):,} pts)"
        if stats is not None
        else "[bold red]DB MISSING[/] (run run.py)"
    )
    leak_ok = report.get("leak_check", {}).get("passed") if report else None
    leak_badge = (
        "[bold green]LEAK CHECK: PASS[/]"
        if leak_ok is True
        else ("[bold red]LEAK CHECK: FAIL[/]" if leak_ok is False else "[yellow]LEAK CHECK: N/A[/]")
    )
    shift_badge = (
        "[bold cyan]DATE SHIFT: ON[/]"
        if report and report.get("date_shift_enabled")
        else "[dim]DATE SHIFT: —[/]"
    )
    api_badge = f"[bold cyan]API:[/] {gateway.mode_label} · min cell >= {MIN_CELL_SIZE}"
    badges.add_row(db_badge, leak_badge)
    badges.add_row(shift_badge, api_badge)

    header_body = Text.assemble(title, subtitle, "\n\n")
    grid = Table.grid(expand=True)
    grid.add_row(header_body)
    grid.add_row(badges)

    console.print(Panel(grid, border_style="cyan", box=box.ROUNDED, padding=(1, 2)))


def _render_query_result(
    console: Console,
    title: str,
    payload: dict[str, Any],
    status: int,
    body: dict[str, Any],
) -> None:
    req_text = json.dumps(payload, indent=2)
    console.print(Panel(req_text, title=f"[cyan]POST /count · {title}[/]", border_style="dim cyan"))

    if status == 200 and body.get("suppressed") is False:
        count = body.get("count")
        console.print(
            Panel(
                f"[bold green]HTTP {status} ALLOWED[/]   Matching patients: [bold white]{count:,}[/]",
                border_style="green",
                box=box.ROUNDED,
                padding=(0, 2),
            )
        )
    elif status == 200 and body.get("suppressed") is True:
        console.print(
            Panel(
                f"[bold yellow]HTTP {status} SUPPRESSED[/]   {body.get('message')}",
                border_style="yellow",
                box=box.ROUNDED,
                padding=(0, 2),
            )
        )
    else:
        detail = body.get("detail", body)
        console.print(
            Panel(
                f"[bold red]HTTP {status} REJECTED[/]   {detail}",
                border_style="red",
                box=box.ROUNDED,
                padding=(0, 2),
            )
        )


def view_query_builder(console: Console, gateway: ApiGateway, interactive: bool = True) -> None:
    console.print(Rule("[bold cyan]1 · Research Query Builder[/]", style="cyan"))
    if not gateway.available():
        console.print("[bold red]No clean DuckDB found.[/] Run `python run.py --data <folder> --out out` first.")
        return

    if not interactive:
        status, body = gateway.post_count(REFERENCE_QUERY)
        _render_query_result(console, "Reference Research Question", REFERENCE_QUERY, status, body)
        # Also illustrate a suppressed narrow cohort and a blocked bad query live.
        suppressed_q = {"diagnosis_code": "44054006", "lab": {"code": "4548-4", "op": ">", "value": 9.5}}
        s_status, s_body = gateway.post_count(suppressed_q)
        _render_query_result(console, "Narrow Cohort (< 10 Suppression Check)", suppressed_q, s_status, s_body)
        return

    mode = Prompt.ask(
        "[cyan]Choose query mode[/]",
        choices=["r", "c", "s"],
        default="r",
        show_choices=True,
    )
    console.print("[dim](r = Reference question · c = Custom cohort · s = Rare/suppressed check)[/]")
    if mode == "r":
        payload = dict(REFERENCE_QUERY)
        title = "Reference Research Question"
    elif mode == "s":
        payload = {"diagnosis_code": "44054006", "lab": {"code": "4548-4", "op": ">", "value": 9.5}}
        title = "Rare Cohort (< 10 Suppression Check)"
    else:
        payload = {}
        diag = Prompt.ask("Diagnosis SNOMED code (blank to skip)", default="44054006").strip()
        if diag:
            payload["diagnosis_code"] = diag
        drug = Prompt.ask("Drug generic ingredient (blank to skip)", default="metformin").strip()
        if drug:
            payload["drug_ingredient"] = drug
            min_age = Prompt.ask("Minimum age at first drug (blank to skip)", default="18").strip()
            if min_age:
                try:
                    payload["min_age_at_first_drug"] = int(min_age)
                except ValueError:
                    payload["min_age_at_first_drug"] = min_age  # type: ignore[assignment]
        if Confirm.ask("Add a lab filter?", default=True):
            lab_code = Prompt.ask("  LOINC code", default="4548-4").strip()
            lab_op = Prompt.ask("  Operator", default=">").strip()
            lab_val_raw = Prompt.ask("  Threshold (max 1 decimal)", default="5.7").strip()
            try:
                lab_val: Any = float(lab_val_raw)
            except ValueError:
                lab_val = lab_val_raw
            after_drug = False
            if "drug_ingredient" in payload:
                after_drug = Confirm.ask("  Require lab strictly after first drug date?", default=True)
            payload["lab"] = {
                "code": lab_code,
                "op": lab_op,
                "value": lab_val,
                "after_first_drug": after_drug,
            }
        title = "Custom Cohort Query"

    try:
        status, body = gateway.post_count(payload)
        _render_query_result(console, title, payload, status, body)
    except Exception as exc:
        console.print(f"[bold red]Query error:[/] {exc}")


def view_pipeline_report(console: Console, db_path: Path, report: dict[str, Any] | None) -> None:
    console.print(Rule("[bold cyan]2 · Pipeline Report & Accounting[/]", style="cyan"))
    if report is None:
        console.print("[yellow]No pipeline_report.json found.[/] Run `python run.py --data <folder> --out out` first.")
        return

    acct = Table(
        title="File Accounting (rows_in = rows_kept + rows_rejected + rows_deduped)",
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
    )
    acct.add_column("File", style="white")
    acct.add_column("Rows In", justify="right")
    acct.add_column("Kept", justify="right", style="green")
    acct.add_column("Rejected", justify="right", style="yellow")
    acct.add_column("Deduped", justify="right", style="yellow")
    acct.add_column("Balanced", justify="center")

    for filename, row in report.get("file_accounting", {}).items():
        balanced = "[bold green]OK[/]" if row["balanced"] else "[bold red]MISMATCH[/]"
        acct.add_row(
            filename,
            f"{row['rows_in']:,}",
            f"{row['rows_kept']:,}",
            f"{row['rows_rejected']:,}",
            f"{row['rows_deduped']:,}",
            balanced,
        )
    console.print(acct)

    rules = Table(
        title="Audit Log Summary (reject_log · zero raw IDs stored)",
        box=box.SIMPLE_HEAVY,
        header_style="bold cyan",
    )
    rules.add_column("Source File")
    rules.add_column("Action")
    rules.add_column("Rule")
    rules.add_column("Count", justify="right")

    action_styles = {
        "reject": "bold red",
        "dedup": "yellow",
        "flag": "cyan",
        "normalize": "green",
    }
    for entry in report.get("log_summary", []):
        style = action_styles.get(entry["action"], "white")
        rules.add_row(
            entry["source_file"],
            f"[{style}]{entry['action']}[/]",
            entry["rule"],
            f"{entry['count']:,}",
        )
    console.print(rules)

    unparsed = report.get("unparsed_drug_descriptions", [])
    stats = _db_stats(db_path)
    footer = (
        f"Unparsed drug descriptions: [bold green]{len(unparsed)}[/]"
        if not unparsed
        else f"Unparsed drug descriptions: [bold yellow]{len(unparsed)}[/]"
    )
    if stats is not None:
        footer += f"   ·   Clean DB tables: {', '.join(sorted(stats.keys()))}"
    console.print(Panel(footer, border_style="cyan", box=box.ROUNDED, padding=(0, 2)))


def view_bad_input_lab(console: Console) -> None:
    console.print(Rule("[bold cyan]3 · Bad-Input Attack Lab (synthetic sandbox)[/]", style="cyan"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        known_id = "30000000-0000-0000-0000-000000000001"
        unknown_id = "99999999-9999-9999-9999-999999999999"

        data_dir = write_dataset(
            root / "bad_data",
            patients=[make_patient(known_id, birthdate="1990-05-10", ssn="333-44-5555")],
            conditions=[
                {"START": "2015-01-01", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
                {"START": "2023-02-30", "PATIENT": known_id, "ENCOUNTER": "e2", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
                {"START": "1985-01-01", "PATIENT": known_id, "ENCOUNTER": "e3", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
                {"START": "2018-01-01", "PATIENT": unknown_id, "ENCOUNTER": "e4", "CODE": "44054006", "DESCRIPTION": "Diabetes"},
            ],
            medications=[
                {
                    "START": "2018-01-01T09:00:00Z",
                    "PATIENT": known_id,
                    "PAYER": "pay1",
                    "ENCOUNTER": "e1",
                    "CODE": "860975",
                    "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
                }
            ],
            observations=[
                {"DATE": "2018-02-01T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "4548-4", "DESCRIPTION": "HbA1c", "VALUE": "39", "UNITS": "mmol/mol", "TYPE": "numeric"},
                {"DATE": "2018-02-02T09:00:00Z", "PATIENT": known_id, "ENCOUNTER": "e1", "CODE": "4548-4", "DESCRIPTION": "HbA1c", "VALUE": "6.0", "UNITS": "mg/dL", "TYPE": "numeric"},
            ],
        )
        res = run_pipeline(data_dir, root / "bad_out", key_file=root / "lab.key")
        con = duckdb.connect(res["out_db_path"], read_only=True)
        try:
            hba1c = con.execute("SELECT value_num, unit FROM observation WHERE code = '4548-4'").fetchone()
            rules = {
                (r[0], r[1], r[2])
                for r in con.execute("SELECT source_file, action, rule FROM reject_log").fetchall()
            }
            raw_id_in_log = unknown_id in str(con.execute("SELECT * FROM reject_log").fetchall())
        finally:
            con.close()

        client = TestClient(create_app(res["out_db_path"]))
        r_one = client.post("/count", json={"diagnosis_code": "44054006"})
        r_sql = client.post("/count", json={"diagnosis_code": "44054006", "sql": "SELECT * FROM patient"})

        table = Table(title="7 Adversarial Inputs & Verified Pipeline Defenses", box=box.SIMPLE_HEAVY, header_style="bold cyan")
        table.add_column("#", justify="right", style="dim")
        table.add_column("Bad Input / Attack")
        table.add_column("Outcome", style="bold green")
        table.add_column("Evidence")

        checks = [
            ("1", "HbA1c 39 mmol/mol", "NORMALIZED" if hba1c == (5.72, "%") else "FAIL", f"Converted to {hba1c[0]} {hba1c[1]}"),
            ("2", "HbA1c in unknown unit (mg/dL)", "REJECTED" if ("observations.csv", "reject", "unknown_hba1c_unit") in rules else "FAIL", "Logged: unknown_hba1c_unit"),
            ("3", "Impossible date (2023-02-30)", "REJECTED" if ("conditions.csv", "reject", "invalid_start_date") in rules else "FAIL", "Logged: invalid_start_date"),
            ("4", "Event before patient birth (1985 < 1990)", "REJECTED" if ("conditions.csv", "reject", "event_before_birth") in rules else "FAIL", "Logged: event_before_birth"),
            ("5", "Record for unknown patient ID", "REJECTED" if ("conditions.csv", "reject", "unknown_patient") in rules and not raw_id_in_log else "FAIL", "Logged without raw ID"),
            ("6", "Single-patient cohort query", "SUPPRESSED" if r_one.json().get("suppressed") else "FAIL", f"HTTP {r_one.status_code} · count=None"),
            ("7", "Unknown filter / SQL injection", "BLOCKED" if r_sql.status_code == 422 else "FAIL", f"HTTP {r_sql.status_code} · Pydantic extra=forbid"),
        ]
        for row in checks:
            table.add_row(*row)
        console.print(table)


def view_privacy_inspector(console: Console) -> None:
    console.print(Rule("[bold cyan]4 · Privacy & Leak Check Inspector (100% synthetic demo)[/]", style="cyan"))
    key = secrets.token_bytes(32)
    raw = {
        "Id": "40000000-0000-0000-0000-000000000099",
        "FIRST / LAST": "Taylor Sample",
        "SSN": "444-55-6666",
        "ADDRESS": "742 Synthetic Ave",
        "BIRTHDATE": "1988-04-12",
        "CITY / ZIP / LAT,LON": "Testville / 00001 / 42.3,-71.1",
        "HEALTHCARE_EXPENSES": "12450.00",
    }
    shift = patient_date_shift_days(key, raw["Id"], enabled=True)
    clean_map = [
        ("Id", raw["Id"], f"pid = {make_token(key, 'pt', raw['Id'])}"),
        ("FIRST / LAST", raw["FIRST / LAST"], f"name_token = {make_token(key, 'nm', raw['FIRST / LAST'])}"),
        ("SSN", raw["SSN"], f"id_tokens = ssn:{make_token(key, 'ssn', raw['SSN'])}"),
        ("ADDRESS", raw["ADDRESS"], f"address_token = {make_token(key, 'ad', raw['ADDRESS'])}"),
        ("BIRTHDATE", raw["BIRTHDATE"], f"birth_date = {shift_date_iso(raw['BIRTHDATE'], shift)} (shift {shift:+d}d)"),
        ("CITY / ZIP / LAT,LON", raw["CITY / ZIP / LAT,LON"], "[dim]DROPPED[/]"),
        ("HEALTHCARE_EXPENSES", raw["HEALTHCARE_EXPENSES"], "[dim]DROPPED[/]"),
    ]

    t = Table(title="Synthetic Raw Record -> De-identified Output Schema", box=box.SIMPLE_HEAVY, header_style="bold cyan")
    t.add_column("Source Field")
    t.add_column("Synthetic Raw Value", style="dim red")
    t.add_column("Clean Output", style="green")
    for row in clean_map:
        t.add_row(*row)
    console.print(t)

    # Live planted-leak detection proof.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data_dir = write_dataset(
            root / "data",
            [make_patient(raw["Id"], birthdate=raw["BIRTHDATE"], ssn=raw["SSN"], first="Taylor", last="Sample")],
        )
        res = run_pipeline(data_dir, root / "out", key_file=root / "priv.key")
        clean_pass = res["leak_check"]["passed"]

        # Plant a raw SSN into the clean DuckDB and re-run the scanner.
        con = duckdb.connect(res["out_db_path"])
        con.execute("UPDATE patient SET flags = ?", [f"planted:{raw['SSN']}"])
        con.close()
        mem = duckdb.connect(":memory:")
        try:
            load_raw_tables(mem, data_dir)
            planted = run_leak_check(mem, Path(res["out_db_path"]))
        finally:
            mem.close()

    leak_table = Table(title="Live Automated Leak Scanner Proof", box=box.SIMPLE_HEAVY, header_style="bold cyan")
    leak_table.add_column("Scenario")
    leak_table.add_column("Scanner Result")
    leak_table.add_column("Detected Issue")
    leak_table.add_row(
        "Clean pipeline output DB",
        "[bold green]PASSED[/]" if clean_pass else "[bold red]FAILED[/]",
        "0 raw identifiers / patterns found",
    )
    issues = ", ".join(sorted({f["issue"] for f in planted["findings"]})) or "none"
    leak_table.add_row(
        "Output DB with planted SSN",
        "[bold green]CAUGHT (FAILED)[/]" if not planted["passed"] else "[bold red]MISSED[/]",
        issues,
    )
    console.print(leak_table)


def view_date_shift_proof(console: Console, gateway: ApiGateway) -> None:
    console.print(Rule("[bold cyan]5 · Before/After Date Shift Proof[/]", style="cyan"))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        patients = [
            make_patient(f"60000000-0000-0000-0000-0000000000{i:02d}", birthdate="1985-06-15", ssn=f"666-77-{i:04d}")
            for i in range(12)
        ]
        conditions = [
            {"START": "2010-01-01", "PATIENT": p["Id"], "ENCOUNTER": f"e-{i}", "CODE": "44054006", "DESCRIPTION": "Diabetes"}
            for i, p in enumerate(patients)
        ]
        medications = [
            {
                "START": "2015-06-15T10:00:00Z",
                "PATIENT": p["Id"],
                "PAYER": "pay-1",
                "ENCOUNTER": f"e-{i}",
                "CODE": "860975",
                "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            }
            for i, p in enumerate(patients)
        ]
        observations = [
            {
                "DATE": "2015-06-16T08:00:00Z",
                "PATIENT": p["Id"],
                "ENCOUNTER": f"e-{i}",
                "CODE": "4548-4",
                "DESCRIPTION": "HbA1c",
                "VALUE": "6.5",
                "UNITS": "%",
                "TYPE": "numeric",
            }
            for i, p in enumerate(patients)
        ]
        data_dir = write_dataset(root / "shift_data", patients, conditions, medications, observations)
        key_file = root / "shift.key"
        res_on = run_pipeline(data_dir, root / "out_on", key_file=key_file, enable_date_shift=True)
        res_off = run_pipeline(data_dir, root / "out_off", key_file=key_file, enable_date_shift=False)

        c_on = duckdb.connect(res_on["out_db_path"], read_only=True)
        c_off = duckdb.connect(res_off["out_db_path"], read_only=True)
        try:
            r_on = c_on.execute("SELECT pid, birth_date FROM patient ORDER BY pid").fetchall()
            r_off = c_off.execute("SELECT pid, birth_date FROM patient ORDER BY pid").fetchall()
            same_tokens = sum(1 for a, b in zip(r_on, r_off) if a[0] == b[0])
            deltas = [(a[1] - b[1]).days for a, b in zip(r_on, r_off)]
            shifted_cnt = sum(1 for d in deltas if d != 0)
        finally:
            c_on.close()
            c_off.close()

        cnt_on = TestClient(create_app(res_on["out_db_path"])).post("/count", json=REFERENCE_QUERY).json()["count"]
        cnt_off = TestClient(create_app(res_off["out_db_path"])).post("/count", json=REFERENCE_QUERY).json()["count"]

    t = Table(title="Synthetic Cohort Invariance (Date Shift ON vs OFF)", box=box.SIMPLE_HEAVY, header_style="bold cyan")
    t.add_column("Metric")
    t.add_column("Shift OFF", justify="right")
    t.add_column("Shift ON", justify="right")
    t.add_column("Status", justify="center")
    t.add_row("Stable patient tokens", f"{len(r_off)}", f"{same_tokens}", "[bold green]MATCH[/]" if same_tokens == len(r_off) else "[bold red]FAIL[/]")
    t.add_row("Patients with shifted dates", "0", f"{shifted_cnt}/{len(r_on)}", "[bold green]SHIFTED[/]" if shifted_cnt == len(r_on) else "[bold red]FAIL[/]")
    t.add_row("Day-offset range (min / max)", "0d / 0d", f"{min(deltas):+d}d / {max(deltas):+d}d", "[cyan][-180, +180][/]")
    t.add_row("Research query count", f"{cnt_off}", f"{cnt_on}", "[bold green]INVARIANT[/]" if cnt_on == cnt_off else "[bold red]FAIL[/]")
    console.print(t)

    if gateway.available():
        status, body = gateway.post_count(REFERENCE_QUERY)
        if status == 200 and not body.get("suppressed"):
            console.print(
                Panel(
                    f"[bold cyan]Active shifted DB check:[/] Reference query returns [bold green]{body['count']}[/] matching patients.",
                    border_style="cyan",
                    box=box.ROUNDED,
                    padding=(0, 2),
                )
            )


def run_tour(
    console: Console,
    db_path: Path,
    report: dict[str, Any] | None,
    gateway: ApiGateway,
    auto_delay: float | None,
) -> None:
    def _pause() -> None:
        if auto_delay is None:
            Prompt.ask("\n[dim]Press Enter for next section[/]", default="")
        elif auto_delay > 0:
            time.sleep(auto_delay)

    steps = [
        lambda: view_query_builder(console, gateway, interactive=False),
        lambda: view_pipeline_report(console, db_path, report),
        lambda: view_bad_input_lab(console),
        lambda: view_privacy_inspector(console),
        lambda: view_date_shift_proof(console, gateway),
    ]
    console.print(Panel("[bold cyan]Guided Demo Tour[/] — stepping through all 5 workflows.", border_style="cyan"))
    for idx, step in enumerate(steps):
        step()
        if idx < len(steps) - 1:
            _pause()
    console.print(Panel("[bold green]Tour complete.[/] Ready for live questions!", border_style="green", box=box.ROUNDED))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Interactive Rich terminal console for Mini Clinical Data Platform.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to clean DuckDB database.")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT, help="Path to pipeline_report.json.")
    parser.add_argument("--api-url", type=str, default=None, help="Optional live FastAPI base URL (e.g. http://127.0.0.1:8000).")
    parser.add_argument("--tour", action="store_true", help="Run the guided 5-step demo tour and exit.")
    parser.add_argument(
        "--auto-delay",
        type=float,
        default=None,
        help="Seconds to pause between tour sections (omit to wait for Enter; 0 for instant).",
    )
    args = parser.parse_args(argv)

    console = Console()
    report = _load_report(args.report)
    gateway = ApiGateway(args.db, api_url=args.api_url)

    render_header(console, args.db, report, gateway)

    if args.tour:
        run_tour(console, args.db, report, gateway, auto_delay=args.auto_delay)
        return 0

    menu = Table(box=box.SIMPLE, show_header=False, padding=(0, 2))
    menu.add_column("Key", style="bold cyan", width=5)
    menu.add_column("Workflow", style="white")
    menu.add_row("[1]", "Research Query Builder (reference or custom cohort)")
    menu.add_row("[2]", "Pipeline Report & Accounting Viewer")
    menu.add_row("[3]", "Bad-Input Attack Lab (all 7 adversarial tests)")
    menu.add_row("[4]", "Privacy & Leak Check Inspector (synthetic diff + planted leak)")
    menu.add_row("[5]", "Before/After Date Shift Proof")
    menu.add_row("[T]", "Guided Demo Tour (all 5 workflows)")
    menu.add_row("[Q]", "Quit")

    while True:
        console.print(Panel(menu, title="[bold cyan]Select Workflow[/]", border_style="dim cyan", box=box.ROUNDED))
        choice = Prompt.ask("[bold cyan]>[/]", default="T").strip().lower()
        if choice == "q":
            console.print("[dim]Bye.[/]")
            return 0
        if choice == "1":
            view_query_builder(console, gateway, interactive=True)
        elif choice == "2":
            view_pipeline_report(console, args.db, report)
        elif choice == "3":
            view_bad_input_lab(console)
        elif choice == "4":
            view_privacy_inspector(console)
        elif choice == "5":
            view_date_shift_proof(console, gateway)
        elif choice == "t":
            run_tour(console, args.db, report, gateway, auto_delay=args.auto_delay)
        else:
            console.print("[yellow]Unknown option.[/] Enter 1–5, T, or Q.")


if __name__ == "__main__":
    raise SystemExit(main())
