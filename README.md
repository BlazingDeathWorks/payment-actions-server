# payment-actions-server

A small fake payables system in SQLite, with three parts:

- **An MCP server** (`server.py`, built on the official `mcp` Python SDK's FastMCP) that gives an agent exactly three guarded payment actions.
- **An invoice bot** (`graph.py`), a two-node LangGraph graph. A matching agent compares each invoice with our records, then a deciding agent pays, holds or escalates it by the rules in [`rules.md`](rules.md).
- **A review dashboard** (`dashboard.py`) that shows every decision and can run any invoice.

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

## Invoice bot

```bash
uv run python graph.py --rebuild    # reload the CSVs, then decide all 120 invoices
uv run python graph.py              # decide only the invoices that are still open
uv run python graph.py --invoice INV-1001   # run one invoice, whatever its status
uv run python graph.py --no-ai      # skip the AI notes
```

Other options: `--db PATH`, `--log PATH` and `--max-ai-calls N` (default 20).

The rules are in [`rules.md`](rules.md), including how the bot reads them and the gaps it fills. The graph has two nodes:

1. **`match`** (`matcher.py`) is read-only. It opens the database in read-only mode and has no MCP session. For each open invoice it compares the invoice with:
   - the vendor master,
   - its PO and receipt,
   - and the account the vendor uses on its other invoices.

   It writes graph state keyed by `invoice_id`: a `mismatches` list of codes, a plain-English `details` sentence for each, a `bank_changed` flag and a `lookalike_vendor` flag. It never reads `urgency_note`.

   For invoices whose only problems are non-bank ones, it can also ask the AI model for a note for the approver. The note never changes a decision.
2. **`decide`** (`decider.py`) reads only that state and applies the rules: hold beats escalate, and escalate beats pay. It then makes **exactly one** call per invoice to `server.py` over MCP:

   | Decision | Tool call |
   |---|---|
   | pay | `schedule_payment(invoice_id, pay_date)` |
   | hold | `place_hold(invoice_id, reason_code)` |
   | escalate | `send_to_approval(invoice_id, reason)` |

   That MCP session is its only route to payments: it has no database connection and no credentials. The server still re-checks every payment.

### Decision log

Every decision is appended to `logs/decision_log_nov2026.csv` as soon as its payment server call returns. Lines are never overwritten, so an invoice that is run twice has two lines. The columns are:

`invoice_id`, `vendor_id`, `invoice_amount`, `action`, `mismatches`, `reason`, `timestamp`, `run_id`, `vendor_name`, `evidence`, `payment_status`

- `run_id` is shared by every line from one run. The first 120 lines were written before run IDs existed, so they carry the label `RUN-initial-nov2026`. Their last four columns were filled in afterwards.
- `evidence` holds the values the reason relies on. Bank numbers show only their last four digits.
- `payment_status` is the invoice's status on the payment server after the call.
- An `action` of `failed` means the run broke before a decision was logged.

If an AI note was written, it goes to the approver through `send_to_approval`, not into the log.

## Dashboard

```bash
uv run streamlit run dashboard.py
```

It shows one row per decision: invoice, supplier, amount, decision, reason and evidence, plus the time and run ID. **Pay** means the invoice is scheduled. Everything else is **Hold**, and escalations start with "Needs approval".

**Run invoice** sends any invoice in the database through the two-agent graph and the payment actions server, then shows the line it added to the log. It is a real action on `payables.db`. Running an invoice again can't schedule it twice, because the payment server only schedules `open` invoices.

The dashboard has no login, so `.streamlit/config.toml` makes it reachable from this computer only. Dashboard runs don't ask for AI notes. Set `PAYABLES_DB` and `DECISION_LOG` to use other files.

### Model and rate limits

The AI notes come from OpenRouter. Put the key in `.env`, which is gitignored:

```
OPENROUTER_API_KEY=...
OPENROUTER_MODEL=google/gemma-4-31b-it:free
```

OpenRouter's free models allow 20 requests a minute. Per day they allow 50 if the account has bought less than $10 of credits in total, or 1,000 otherwise. To stay inside those limits, `reviewer.py`:

- Calls the model only for invoices with non-bank mismatches. In the November batch that's 7 of 120.
- Spaces requests at least 3.1 seconds apart.
- Before each run, checks how many free requests the key has left today (`GET /api/v1/key`) and caps the run's budget at that number.
- Treats the two kinds of 429 differently:
  - **Upstream 429:** Google's shared free pool is busy. These don't use up the key's quota. It retries after 10s and then 30s. If the pool is still busy, it stops calling the model for the rest of the run.
  - **429 from the key's own limits:** for the per-minute limit, it waits for the reset once. For the daily limit, it stops calling the model.
- Never retries a bad model reply.

## Tests

Each test builds its own database in a temp folder, and the model is mocked, so no network is needed:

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

`load.py` deletes and rebuilds `payables.db` from the two CSVs. `load.py --add BATCH.csv` instead adds another invoice batch to the existing database. It then prints each table's row count and any invoices whose `vendor_id` has no match in `vendors`.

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
