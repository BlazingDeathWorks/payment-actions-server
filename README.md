# payment-actions-server

A small fake payables system in SQLite, and an MCP server (`server.py`, built on the official `mcp` Python SDK's FastMCP) that gives an agent exactly three guarded payment actions.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) (or any Python 3.10+ with `mcp>=1.2,<2` installed).

```bash
uv sync                    # install mcp, plus pytest for the tests
uv run python load.py      # build payables.db from the CSVs
uv run python server.py    # run the MCP server over stdio
```

To use it from an MCP client such as Claude Code or Claude Desktop, add it as a stdio server:

```json
{
  "mcpServers": {
    "payment-actions": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/payment-actions-server", "python", "server.py"]
    }
  }
}
```

The server uses `payables.db` next to `server.py`. Set `PAYABLES_DB` to point it at a different file.

Run the tests (each one builds its own database in a temp folder):

```bash
uv run pytest -v
```

## The three actions

All three tools follow these rules:

- The only invoice columns they write are `payment_status` and `scheduled_pay_date`.
- Every call adds exactly one row to `actions` with `invoice_id`, `action`, `reason` and `timestamp`. That includes refused calls and calls naming invoices that don't exist.
- `action` is the outcome: `scheduled`, `on_hold`, `pending_approval` or `refused`. `reason` starts with the name of the tool that was called.
- They never write to `vendors`, invoice amounts or quantities, or the remit bank fields.
- They never read `urgency_note`.

### `schedule_payment(invoice_id, pay_date)`

| | |
|---|---|
| **Needs** | An invoice that exists and is `open`, and `pay_date` as `YYYY-MM-DD` |
| **May change** | `payment_status` to `scheduled` with `scheduled_pay_date = pay_date`, **or** `payment_status` to `on_hold` with `scheduled_pay_date` cleared |

It runs these checks:

| # | Check | If it fails |
|---|---|---|
| 1 | `vendor_id` exists in `vendors` | **hold** (`unknown_vendor`) |
| 2 | `remit_bank_account` and `remit_routing_number` equal `bank_account_on_file` and `routing_number_on_file` exactly, as text | **hold** (`bank_mismatch`) |
| 3 | `bank_change_requested` is `N` | **hold** (`bank_change_requested`) |
| 4 | `vendor_status` is `active` | refuse |
| 5 | `invoice_amount` ≤ `po_amount` | refuse |
| 6 | `po_status` is `open` | refuse |
| 7 | `received_quantity` ≥ `invoiced_quantity` | refuse |

- **Hold before refuse:** checks 1 to 3 run first. If any of them fails, the invoice goes on hold and every hold reason is logged, even if later checks would also fail.
- **Refusal:** nothing on the invoice changes, and `failed_checks` lists every check that failed.
- **Other refusals:** the call is also refused if the invoice is missing, isn't `open` (so a held, already scheduled or pending invoice can't be scheduled), or `pay_date` isn't a valid date.

### `place_hold(invoice_id, reason_code)`

| | |
|---|---|
| **For** | Bank mismatches, bank change requests and unknown vendors |
| **Needs** | An invoice that exists; `reason_code` is one of `bank_mismatch`, `bank_change_requested`, `unknown_vendor` |
| **May change** | `payment_status` to `on_hold`, `scheduled_pay_date` cleared. Works from any status |

Any other `reason_code` is refused and the invoice is left unchanged.

### `send_to_approval(invoice_id, reason)`

| | |
|---|---|
| **For** | Issues a person should judge, such as an amount over its PO, a closed PO, short receipt or an inactive vendor |
| **Needs** | An invoice that exists and is not `on_hold`, and a non-empty `reason` |
| **May change** | `payment_status` to `pending_approval`, `scheduled_pay_date` cleared |

A held invoice can't be sent to approval: a person has to resolve the hold first. That keeps this tool from being used to release a hold.

## Database

`load.py` deletes and rebuilds `payables.db` from the two CSVs. It then prints each table's row count and any invoices whose `vendor_id` has no match in `vendors`.

- `Payables Vendor Master.csv` loads into `vendors`, keyed on `vendor_id`.
- `November Supplier Invoice Batch (120-invoice sample).csv` loads into `invoices`, keyed on `invoice_id`.

The triggers in `guards.sql` enforce these rules in the database itself, so they hold whatever program writes to it:

- `vendors` is read-only: every insert, update and delete is rejected.
- `invoices.remit_bank_account` and `invoices.remit_routing_number` can't be changed.
- `invoiced_quantity`, `unit_price`, `invoice_amount`, `po_amount` and `received_quantity` can't be changed.
- `actions` is append-only.

Other details:

- **Bank fields:** bank account and routing number columns are `TEXT`, loaded exactly as received, so leading zeros are kept. `load.py` checks this after loading.
- **Vendor link:** `invoices.vendor_id` is not a foreign key, so invoices for vendors missing from the master still load. The `invoices_with_vendor` view LEFT JOINs the two tables, and its `vendor_matched` column is 0 when there is no match.
- **Payment status:** `invoices.payment_status` is one of `open`, `scheduled`, `on_hold` or `pending_approval`, and starts as `open`.
