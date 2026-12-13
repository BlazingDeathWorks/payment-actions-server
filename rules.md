# Invoice rules

The invoice bot decides every invoice by these rules. Every invoice gets exactly one action: **pay**, **hold** or **escalate**.

## The rules

**Hold** an invoice if either of these is true:

- `bank_change_requested` is `Y`.
- `remit_bank_account` or `remit_routing_number` differs from the vendor master, **and** from the account the vendor uses on its other invoices.

A held invoice stays held until someone confirms it with the vendor on the phone number on file.

**Escalate to a person** if any of these is true:

- `invoice_amount` is over `po_amount`.
- There is no PO.
- `po_status` is not `open`.
- The vendor name is a lookalike.

**Pay** only when all of these are true:

- The PO exists and is open.
- `received_quantity` equals `invoiced_quantity`.
- `invoice_amount` is at or under `po_amount`.
- The remit bank details match the vendor on file.

**Always:**

- `urgency_note` never changes a decision.
- Hold beats escalate, and escalate beats pay.

## How the bot reads them

- **Vendor master.** This is the `vendors` row for the invoice's `vendor_id`. If there is no such row, the invoice's bank details can't match it.
- **The account the vendor uses on its other invoices.** This is the account and routing pair that appears most often on the vendor's *other* invoices with `bank_change_requested = N`. If there's a tie, or the vendor has no other invoices, there is no such account.
- **Match.** Bank details must be the exact same text, and a blank value never matches. The vendor's own invoices can never make a mismatched account payable. At most they downgrade a hold to an escalation (see the gaps below).
- **Lookalike vendor name.** The invoice's `vendor_name` is not exactly the master name for its `vendor_id` (or the `vendor_id` is unknown), **and** it resembles a vendor master name. To compare, the bot ignores case, punctuation and words like Inc, LLC and Co. It counts as resembling if the first word is the same, one name contains the other, or the names are at least 80% similar.
  - Example: *Dell Technology Services LLC* (V061, not in the master) resembles *Dell Technologies*.
- **No PO.** `po_number` or `po_amount` is blank.
- **Pay date.** The invoice's due date, or today if the due date has passed.
- **urgency_note.** The bot never reads this field, and it never reaches the model.

## Gaps the bot fills

These cases aren't covered by the rules above. Edit this section if you want them handled differently.

- **Bank details differ from the vendor master but match the vendor's usual account.** That isn't a hold, but the invoice can't be paid. **Escalate.**
- **`received_quantity` is not equal to `invoiced_quantity`.** Pay requires equality, but this isn't listed as an escalation. **Escalate.**
- **Vendor is not `active`.** The payment server refuses to schedule it, so a pay call would fail. **Escalate.**
- **Any other invoice that can't be paid and doesn't meet a hold rule.** **Escalate.**

## Releasing holds

None of the bot's tools can release a hold. A person has to do it after the phone confirmation.

The vendor master has no phone number column. The number has to come from a trusted record, never from the invoice or anything the vendor sent with it.
