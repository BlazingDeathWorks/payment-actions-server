#!/usr/bin/env python3
"""Rebuild payables.db from the vendor master and invoice batch CSVs.

Usage: python3 load.py [--db payables.db]
       python3 load.py --add BATCH.csv

The database file is deleted and recreated, unless --add is given: that adds
a batch's invoices to the existing database and leaves everything else alone.
"""
import argparse
import csv
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENDORS_CSV = ROOT / "Payables Vendor Master.csv"
INVOICES_CSV = ROOT / "November Supplier Invoice Batch (120-invoice sample).csv"

# Loaded verbatim as text: never stripped, cleaned or converted.
BANK_COLUMNS = {
    "bank_account_on_file",
    "routing_number_on_file",
    "remit_bank_account",
    "remit_routing_number",
}


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return reader.fieldnames, list(reader)


def prepare(row):
    # Bank fields pass through untouched; other blanks become NULL.
    return {
        k: v if k in BANK_COLUMNS else (v if v != "" else None)
        for k, v in row.items()
    }


def insert(conn, table, fields, rows):
    cols = ", ".join(fields)
    marks = ", ".join(f":{f}" for f in fields)
    conn.executemany(
        f"INSERT INTO {table} ({cols}) VALUES ({marks})",
        (prepare(r) for r in rows),
    )


def verify_bank_fields(conn, table, key, rows):
    cols = [c for c in BANK_COLUMNS if c in rows[0]]
    for r in rows:
        stored = conn.execute(
            f"SELECT {', '.join(cols)}, {', '.join(f'typeof({c})' for c in cols)} "
            f"FROM {table} WHERE {key} = ?",
            (r[key],),
        ).fetchone()
        values, types = stored[: len(cols)], stored[len(cols):]
        for c, v, t in zip(cols, values, types):
            if v != r[c] or t != "text":
                raise SystemExit(f"{table}.{c} mismatch for {r[key]}: {r[c]!r} -> {v!r} ({t})")


def build(db_path):
    db_path = Path(db_path)
    if db_path.exists():
        db_path.unlink()

    v_fields, vendors = read_csv(VENDORS_CSV)
    i_fields, invoices = read_csv(INVOICES_CSV)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        conn.executescript((ROOT / "schema.sql").read_text())
        insert(conn, "vendors", v_fields, vendors)
        insert(conn, "invoices", i_fields, invoices)
        conn.executescript((ROOT / "guards.sql").read_text())

    verify_bank_fields(conn, "vendors", "vendor_id", vendors)
    verify_bank_fields(conn, "invoices", "invoice_id", invoices)
    return conn


def add_batch(db_path, csv_path):
    """Add a batch's invoices as open. All or nothing: a repeated invoice_id adds none."""
    fields, invoices = read_csv(csv_path)
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=rw", uri=True)
    with conn:
        insert(conn, "invoices", fields, invoices)
    verify_bank_fields(conn, "invoices", "invoice_id", invoices)
    return conn


def report(conn):
    print("Row counts")
    for table in ("vendors", "invoices", "actions"):
        (n,) = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        print(f"  {table:<9} {n}")

    orphans = conn.execute(
        """
        SELECT i.invoice_id, i.vendor_id, i.vendor_name, i.invoice_amount
        FROM invoices i
        LEFT JOIN vendors v ON v.vendor_id = i.vendor_id
        WHERE v.vendor_id IS NULL
        ORDER BY i.invoice_id
        """
    ).fetchall()
    print(f"\nInvoices with no matching vendor: {len(orphans)}")
    for inv, vid, name, amt in orphans:
        print(f"  {inv}  vendor_id={vid}  {name}  {amt:,.2f}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default=str(ROOT / "payables.db"))
    p.add_argument("--add", metavar="CSV", help="add this invoice batch to the existing database")
    args = p.parse_args()
    conn = add_batch(args.db, args.add) if args.add else build(args.db)
    report(conn)
    conn.close()


if __name__ == "__main__":
    main()
