# payment-actions-server

A small fake payables system in SQLite, built from two CSVs:

- `Payables Vendor Master.csv` → `vendors` (key `vendor_id`, read-only)
- `November Supplier Invoice Batch (120-invoice sample).csv` → `invoices` (key `invoice_id`)

## Rebuild the database

```bash
python3 load.py            # writes payables.db (deleted and recreated each run)
```

It prints each table's row count and any invoices whose `vendor_id` has no match in `vendors`.

## Rules the database enforces

- `vendors` is read-only: triggers in `guards.sql` reject every insert, update and delete.
- Bank account and routing number columns are `TEXT`, loaded exactly as received (leading zeros kept); `load.py` checks this after loading.
- `invoices.remit_bank_account` and `invoices.remit_routing_number` can never be changed.
- `invoices.vendor_id` is not a foreign key, so invoices for vendors missing from the master still load. The `invoices_with_vendor` view LEFT JOINs the two (`vendor_matched` is 0 when there is no match).
- `invoices.payment_status` is one of `open`, `scheduled`, `on_hold`, `pending_approval` (starts `open`), with `scheduled_pay_date`.
- `actions` logs `invoice_id`, `action`, `reason` and `timestamp`.
