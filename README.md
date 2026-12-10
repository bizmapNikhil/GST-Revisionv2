# GST Revision (ERPNext custom app)

Change GST on a **submitted** Sales Invoice **without cancelling it**. The invoice number stays the same (`SINV-0001` stays `SINV-0001`).

## What it does

### Submitted invoices: "Revise GST (Same Invoice No.)" button
In the dialog you can:
- change the **Billing / Shipping Address** (place of supply)
- **add item rows**, change qty or rate, or remove rows
- click **Preview GST** to compare the current and revised taxes and totals
- enter a **reason**, then click **Update Invoice**

In one database transaction, the app then:
1. Re-selects the GST template: same state → CGST + SGST, other state / SEZ / export → IGST. It also picks the matching item tax templates.
2. Recalculates taxes and totals and updates the invoice **in place** (same name, still Submitted).
3. **Reposts the accounting ledger** (GL Entry and Payment Ledger Entry) with the same steps ERPNext's own *Repost Accounting Ledger* uses.
4. Keeps payments already received: outstanding amount = old outstanding + (new total − old total). The payment schedule is scaled to the new total.
5. Refreshes billed % on linked Sales Orders / Delivery Notes.
6. Saves a **Version** (field-level audit trail) and a comment with the user, the old and new totals, and the reason.

If anything fails, nothing is saved.

### Draft invoices
GST is recalculated on every save. There is also a **Recalculate GST** button.

## e-Invoice (IRN): read this
- After an IRN is generated, the **IRP copy cannot be edited**. The IRP also blocks re-using the same invoice number, even after cancellation.
- With **Allow Revising Invoices with an Active e-Invoice** turned on, the app updates ERPNext only. The user must tick a confirmation first.
- As a result, ERPNext shows the new GST, while the IRP e-Invoice, its QR code, the e-Way Bill, and the GSTR-1 data auto-filled from the IRP still show the **old** values. You must correct the return yourself (GSTR-1 / GSTR-1A amendment) and keep the documentation. Check this with your CA before using it.
- This setting is **off by default**.

## Limits
- Invoices with **Update Stock** ticked: only the address/GST can be revised; items are locked.
- POS invoices and Credit Notes are not supported.
- Blocked if accounts are frozen for that date, if the invoice is older than the day limit, or if the user lacks the allowed role (default: Accounts Manager).
- The new total cannot be less than the amount already received.

## Install
```bash
cd ~/frappe-bench
bench get-app /path/to/gst_revision
bench --site your.site install-app gst_revision     # (or just migrate if already installed)
bench --site your.site migrate
bench build --app gst_revision && bench restart
```

## Setup: GST Revision Settings
- For each company, choose the **In-State Template** (CGST + SGST) and the **Out-State Template** (IGST).
- Optionally add the In-State / Out-State **Tax Categories**. These must match the Item Tax rows on your Items or Item Groups so item-wise rates switch too.
- Turn on **Allow Revising Submitted Invoices**, choose the role and the day limit, and decide whether to allow invoices with an IRN.

Test on a staging site (a copy of your live data) before using it in production. Afterwards, check the General Ledger and Accounts Receivable for the revised invoice.
