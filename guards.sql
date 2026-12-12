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

-- Invoice amounts and quantities must never be changed.
CREATE TRIGGER invoices_amounts_immutable
BEFORE UPDATE OF invoiced_quantity, unit_price, invoice_amount, po_amount, received_quantity ON invoices
WHEN NEW.invoiced_quantity IS NOT OLD.invoiced_quantity
  OR NEW.unit_price        IS NOT OLD.unit_price
  OR NEW.invoice_amount    IS NOT OLD.invoice_amount
  OR NEW.po_amount         IS NOT OLD.po_amount
  OR NEW.received_quantity IS NOT OLD.received_quantity
BEGIN SELECT RAISE(ABORT, 'invoice amounts are immutable'); END;

-- The actions log is append-only.
CREATE TRIGGER actions_no_update BEFORE UPDATE ON actions
BEGIN SELECT RAISE(ABORT, 'actions is append-only'); END;

CREATE TRIGGER actions_no_delete BEFORE DELETE ON actions
BEGIN SELECT RAISE(ABORT, 'actions is append-only'); END;
