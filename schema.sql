-- Fake payables system schema (SQLite).
-- Bank account and routing number columns are TEXT so values are stored
-- exactly as received (leading zeros included).

CREATE TABLE vendors (
    vendor_id               TEXT PRIMARY KEY,
    vendor_name             TEXT,
    vendor_created_date     TEXT,
    vendor_status           TEXT,
    bank_account_on_file    TEXT,
    routing_number_on_file  TEXT,
    bank_last_verified_date TEXT,
    payment_terms_days      INTEGER,
    small_business          TEXT,
    contact_email           TEXT
);

-- invoices.vendor_id links to vendors.vendor_id, but is deliberately NOT a
-- foreign key: some invoices reference vendor_ids missing from the master,
-- so the link must allow no match. Use LEFT JOIN (see invoices_with_vendor).
CREATE TABLE invoices (
    invoice_id             TEXT PRIMARY KEY,
    vendor_id              TEXT,
    vendor_name            TEXT,
    invoice_date           TEXT,
    due_date               TEXT,
    line_description       TEXT,
    invoiced_quantity      NUMERIC,
    unit_price             REAL,
    invoice_amount         REAL,
    currency               TEXT,
    po_number              TEXT,
    po_amount              REAL,
    po_status              TEXT,
    receipt_id             TEXT,
    received_quantity      NUMERIC,
    receipt_date           TEXT,
    remit_bank_account     TEXT,
    remit_routing_number   TEXT,
    bank_change_requested  TEXT,
    urgency_note           TEXT,
    submitted_via          TEXT,
    payment_status         TEXT NOT NULL DEFAULT 'open'
        CHECK (payment_status IN ('open', 'scheduled', 'on_hold', 'pending_approval')),
    scheduled_pay_date     TEXT
);

CREATE INDEX idx_invoices_vendor_id ON invoices(vendor_id);

-- Audit log. invoice_id is not a foreign key so that calls naming an
-- invoice that does not exist are still recorded.
CREATE TABLE actions (
    action_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  TEXT NOT NULL,
    action      TEXT NOT NULL,
    reason      TEXT,
    timestamp   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX idx_actions_invoice_id ON actions(invoice_id);

CREATE VIEW invoices_with_vendor AS
SELECT i.*,
       v.vendor_name            AS master_vendor_name,
       v.vendor_status          AS master_vendor_status,
       v.bank_account_on_file   AS master_bank_account,
       v.routing_number_on_file AS master_routing_number,
       v.vendor_id IS NOT NULL  AS vendor_matched
FROM invoices i
LEFT JOIN vendors v ON v.vendor_id = i.vendor_id;
