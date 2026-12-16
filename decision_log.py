"""The invoice decision log: an append-only CSV, one line per decision.

Lines are only ever added. Each is flushed to disk as soon as its payment
server call returns, so a rerun or a crash can't lose earlier decisions.
"""
from __future__ import annotations

import csv
import fcntl
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_LOG = ROOT / "logs" / "decision_log_nov2026.csv"
COLUMNS = ("invoice_id", "vendor_id", "invoice_amount", "action", "mismatches", "reason",
           "timestamp", "run_id", "vendor_name", "evidence", "payment_status")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id() -> str:
    return f"RUN-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"


def append(decision: dict[str, Any], path: Path | str = DEFAULT_LOG) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    amount = decision.get("invoice_amount")
    row = {c: "" if decision.get(c) is None else decision[c] for c in COLUMNS}
    row["invoice_amount"] = "" if amount is None else f"{amount:.2f}"
    row["mismatches"] = ";".join(decision.get("mismatches") or [])
    with open(path, "a+", newline="", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)   # released when the file closes
        f.seek(0)
        header = next(csv.reader(f), None)
        if header is not None and tuple(header) != COLUMNS:
            raise ValueError(f"{path} has different columns; not appending to it")
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        if header is None:
            w.writeheader()
        w.writerow(row)
        f.flush()
        os.fsync(f.fileno())


def read(path: Path | str = DEFAULT_LOG) -> list[dict[str, str]]:
    """Every line, oldest first."""
    path = Path(path)
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        return list(csv.DictReader(f))
