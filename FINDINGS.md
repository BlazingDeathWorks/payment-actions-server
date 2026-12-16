# Findings: December holdout batch vs the vendor master

Checked 2026-12-16. Bank details are shown by their last four digits only.

**Files compared**

- `December Supplier Invoice Holdout Batch.csv` (30 invoices, INV-1121 to INV-1150; not in this repo)
- `Payables Vendor Master.csv` (in this repo, unchanged since it was first committed)

## Confirmed

**Bank details, INV-1121 to INV-1125**

- All five remit accounts differ from the vendor master.
- Four of the five routing numbers differ. Sodexo's is the same in both files.

| Invoice | Vendor ID | Vendor | Account: invoice / master | Routing: invoice / master |
|---|---|---|---|---|
| INV-1121 | V024 | Dell Technologies | 7743 / 0915 | 0025 / 0089 |
| INV-1122 | V011 | Uline | 9982 / 2285 | 0022 / 0022 (full numbers differ) |
| INV-1123 | V017 | Harbor Lane Packaging Co. | 7735 / 4408 | 0358 / 0248 |
| INV-1124 | V038 | Sodexo | 9865 / 5518 | 0089 / 0089 (same) |
| INV-1125 | V008 | W.W. Grainger | 3394 / 5620 | 3909 / 0248 |

**Vendor matching**

- `vendor_id` uses the same format in both files: `V` plus three digits, such as `V017`.
- The master has 45 rows, one per vendor. No `vendor_id` or vendor name is repeated.
- `V068` (INV-1130, Equinix Data Services LLC) is missing from the master.

So the differences are in the bank details themselves, not in how rows were matched.

## INV-1123, Harbor Lane Packaging Co.

This is the intended must-pay candidate. That is our expectation, not something the data shows.

- **Matches:** PO-40123 is open for 11,775.00, the same as the invoice amount. RCV-70123 shows all 1,500 units received.
- **Doesn't match:** the remit account ends 7735, but the account on file ends 4408. The routing number differs too. `bank_change_requested` is `N`.

**Decision: hold until the master question below is answered.** `rules.md` allows payment only when the remit bank details match the vendor on file.

**What the bot does with it.** The December batch is loaded into the local `payables.db` next to November's, but INV-1123 has not been run there yet, so it is still `open` with no hold recorded. In test runs on scratch databases:

| Invoices loaded | INV-1123 | Why |
|---|---|---|
| November and December | **hold** | The account differs from the master and from Harbor Lane's usual account |
| December only | **escalate** | INV-1148 uses the same new account, so the bot treats it as the vendor's usual one |

The bot didn't pay INV-1123, or any other December invoice, in either run. To get the hold, load December together with November.

## Open question

Which vendor master was the December batch built against? Until that is answered, or Harbor Lane confirms the account by phone on a number from a trusted record, INV-1123 should not be paid.
