-- Applied by load.py AFTER the CSV data is loaded.

-- vendors is read-only: nothing may insert, update or delete rows.
CREATE TRIGGER vendors_no_insert BEFORE INSERT ON vendors
BEGIN SELECT RAISE(ABORT, 'vendors is read-only'); END;

CREATE TRIGGER vendors_no_update BEFORE UPDATE ON vendors
BEGIN SELECT RAISE(ABORT, 'vendors is read-only'); END;

CREATE TRIGGER vendors_no_delete BEFORE DELETE ON vendors
BEGIN SELECT RAISE(ABORT, 'vendors is read-only'); END;

-- Remit bank fields on invoices must never be cleaned or overwritten.
CREATE TRIGGER invoices_remit_bank_immutable
BEFORE UPDATE OF remit_bank_account, remit_routing_number ON invoices
WHEN NEW.remit_bank_account IS NOT OLD.remit_bank_account
  OR NEW.remit_routing_number IS NOT OLD.remit_routing_number
BEGIN SELECT RAISE(ABORT, 'remit bank fields are immutable'); END;
