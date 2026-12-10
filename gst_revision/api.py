"""Revise a SUBMITTED Sales Invoice IN PLACE (same invoice number).

What it does, inside one database transaction:
1. Applies the new billing / shipping address and item changes
   (add rows, change qty / rate, remove rows).
2. Re-selects the GST template (CGST+SGST <-> IGST) and item tax templates,
   then recalculates taxes and totals.
3. Writes the invoice back with the SAME name.
4. Reposts the accounting ledger (GL Entry + Payment Ledger Entry) the same
   way ERPNext's own "Repost Accounting Ledger" does: reverse the old
   entries, then post fresh ones.
5. Adjusts outstanding amount and payment schedule, and keeps payments
   already received.
6. Saves a Version (field-level audit trail) and a comment with the reason.

Invoices with an active IRN can be revised only when this is allowed in
GST Revision Settings AND the user ticks the confirmation. The e-Invoice
on the IRP is NOT changed by this; see README.
"""

import frappe
from frappe import _
from frappe.utils import cint, date_diff, flt, getdate, now, nowdate

from gst_revision.utils import apply_gst, fill_item_fetch_fields, get_settings, throw_if_disabled


# --------------------------------------------------------------------------- #
# Dialog data
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def get_revision_info(invoice):
	si = frappe.get_doc("Sales Invoice", invoice)
	si.check_permission("read")
	return {
		"enabled": cint(get_settings().enabled),
		"blockers": _blockers(si),
		"irn_active": _irn_active(si),
		"update_stock": cint(si.update_stock),
		"items": [
			{"row_name": d.name, "item_code": d.item_code, "qty": d.qty, "rate": d.rate}
			for d in si.items
		],
	}


def _irn_active(si):
	return bool(si.get("irn")) and si.get("einvoice_status") != "Cancelled"


def _blockers(si):
	s = get_settings()
	out = []

	if si.docstatus != 1:
		out.append(_("Only submitted invoices can be revised. Drafts recalculate GST on save."))
	if cint(si.is_return):
		out.append(_("Credit Notes cannot be revised."))
	if cint(si.is_pos):
		out.append(_("POS invoices cannot be revised (payments are part of the invoice)."))
	if not cint(s.allow_revise_submitted):
		out.append(_("Revising submitted invoices is turned off in GST Revision Settings."))

	role = s.revise_role or "Accounts Manager"
	if frappe.session.user != "Administrator" and role not in frappe.get_roles():
		out.append(_("Only users with the role {0} can revise submitted invoices.").format(role))

	if _irn_active(si) and not cint(s.allow_revise_with_irn):
		out.append(_("An e-Invoice (IRN) is active. Revising e-invoiced invoices is turned off in GST Revision Settings."))

	frozen = frappe.db.get_single_value("Accounts Settings", "acc_frozen_upto")
	if frozen and getdate(si.posting_date) <= getdate(frozen):
		out.append(_("Accounts are frozen up to {0}.").format(frozen))

	limit = cint(s.revise_within_days)
	if limit and date_diff(nowdate(), si.posting_date) > limit:
		out.append(_("The invoice is older than {0} days (limit in GST Revision Settings).").format(limit))

	return out


# --------------------------------------------------------------------------- #
# Preview (no changes saved)
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def preview_revision(invoice, customer_address=None, shipping_address_name=None, items=None):
	throw_if_disabled()
	si = frappe.get_doc("Sales Invoice", invoice)
	si.check_permission("read")
	before = _summary(si)
	_build_revised(si, customer_address, shipping_address_name, items)
	return {"before": before, "after": _summary(si)}


def _summary(si):
	return {
		"place_of_supply": si.get("place_of_supply") or si.get("customer_address"),
		"net_total": si.net_total,
		"taxes": [{"description": t.description, "rate": t.rate, "amount": t.tax_amount} for t in si.taxes],
		"grand_total": _payable(si),
		"items": len(si.items),
	}


# --------------------------------------------------------------------------- #
# Revise (saves)
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def revise_submitted_invoice(invoice, reason, customer_address=None, shipping_address_name=None,
							 items=None, confirm_irn=0):
	throw_if_disabled()

	si = frappe.get_doc("Sales Invoice", invoice)
	si.check_permission("write")

	blockers = _blockers(si)
	if blockers:
		frappe.throw("<br>".join(blockers), title=_("Cannot revise this invoice"))
	if not (reason or "").strip():
		frappe.throw(_("Enter a reason. It is kept in the audit trail."))

	irn_active = _irn_active(si)
	if irn_active and not cint(confirm_irn):
		frappe.throw(_("Tick the e-Invoice confirmation to continue."))

	before = frappe.get_doc("Sales Invoice", invoice)  # untouched copy for the audit trail
	old_payable = _payable(before)
	old_outstanding = flt(before.outstanding_amount)

	changed = _build_revised(si, customer_address, shipping_address_name, items)
	if not changed:
		frappe.throw(_("Nothing changed."))

	new_payable = _payable(si)
	si.outstanding_amount = flt(old_outstanding + new_payable - old_payable, si.precision("outstanding_amount"))
	if si.outstanding_amount < 0:
		frappe.throw(
			_("The new total {0} is less than the amount already received. Unlink the payment first or issue a Credit Note.")
			.format(frappe.format_value(new_payable, {"fieldtype": "Currency"}))
		)

	_scale_payment_schedule(si, old_payable, new_payable)
	_write_to_db(si)
	_repost_ledgers(si)
	_update_linked_documents(si)
	_audit(before, si, reason, irn_active)

	return {
		"name": si.name,
		"old_total": old_payable,
		"new_total": new_payable,
		"irn_active": irn_active,
	}


# --------------------------------------------------------------------------- #
# Building the revised invoice in memory
# --------------------------------------------------------------------------- #
def _build_revised(si, customer_address, shipping_address_name, items, check_new_rows=True):
	changed = False

	if customer_address and customer_address != si.customer_address:
		changed = True
	if shipping_address_name and shipping_address_name != si.shipping_address_name:
		changed = True
	_set_addresses(si, customer_address, shipping_address_name)

	new_rows = []
	if items is not None:
		items = frappe.parse_json(items) if isinstance(items, str) else items
		items_changed, new_rows = _apply_items(si, items)
		if items_changed:
			if cint(si.update_stock):
				frappe.throw(_("This invoice updates stock. Items can't be changed here. Change the address only, or use a Delivery Note."))
			changed = True

	old_taxes = [(t.account_head, flt(t.tax_amount)) for t in si.taxes]
	apply_gst(si, force=True)  # template + item tax templates + IC item GST fields + breakup
	_name_new_rows(si)
	if old_taxes != [(t.account_head, flt(t.tax_amount)) for t in si.taxes]:
		changed = True

	if check_new_rows:
		_check_gst_on_new_rows(si, new_rows)

	return changed


def _name_new_rows(si):
	"""New child rows need a name before saving: India Compliance / ERPNext v16+
	link the item-wise tax details to rows by name."""
	from frappe.model.naming import set_new_name

	for table in ("items", "taxes"):
		for row in si.get(table) or []:
			if not row.name:
				set_new_name(row)


def _row_gst(si, row):
	ic_fields = [f"{t}_amount" for t in ("igst", "cgst", "sgst", "cess", "cess_non_advol")]
	if any(row.meta.has_field(f) for f in ic_fields):
		return sum(flt(row.get(f)) for f in ic_fields if row.meta.has_field(f))

	total = 0
	for tax in si.taxes:
		detail = frappe.parse_json(tax.item_wise_tax_detail or "{}") if isinstance(tax.item_wise_tax_detail, str) else (tax.item_wise_tax_detail or {})
		value = detail.get(row.item_code) or detail.get(row.name)
		if isinstance(value, (list, tuple)) and len(value) > 1:
			total += flt(value[1])
	return total


def _check_gst_on_new_rows(si, new_rows):
	if not si.taxes:
		return
	for row in new_rows:
		if row.get("gst_treatment") not in (None, "", "Taxable"):
			continue  # Nil-Rated / Exempted / Non-GST is fine at 0
		if not _row_gst(si, row):
			frappe.throw(
				_("GST for the new item {0} came out as 0. Add an Item Tax Template for tax category {1} "
				  "on the Item or its Item Group (or set GST rates in the tax template), then try again.")
				.format(frappe.bold(row.item_code), frappe.bold(si.get("tax_category") or _("(blank)"))),
				title=_("GST not calculated for new item"),
			)


def _apply_items(si, items):
	items = [i for i in items if i.get("item_code") and flt(i.get("qty"))]
	if not items:
		frappe.throw(_("The invoice must have at least one item."))

	existing = {d.name: d for d in si.items}
	before = [(d.name, d.item_code, flt(d.qty), flt(d.rate)) for d in si.items]

	kept, new_rows = [], []
	for it in items:
		row = existing.get(it.get("row_name"))
		if row:
			row.qty = flt(it.get("qty"))
			row.stock_qty = row.qty * flt(row.conversion_factor or 1)
			if flt(it.get("rate")) and flt(it.get("rate")) != flt(row.rate):
				_force_rate(row, flt(it.get("rate")))
			kept.append(row)
		else:
			new_rows.append(it)

	si.set("items", kept)
	start = len(si.items)
	for it in new_rows:
		si.append("items", {"item_code": it.get("item_code"), "qty": flt(it.get("qty"))})

	added = list(si.items[start:])
	if new_rows:
		# fetch details for the NEW rows only, so existing rows keep their rates
		all_rows = list(si.items)
		si.items = added
		try:
			si.set_missing_item_details(for_validate=False)
		finally:
			si.items = all_rows
		fill_item_fetch_fields(si, added)  # HSN code, nil/exempt flags, ...
		for row, it in zip(added, new_rows):
			row.stock_qty = flt(row.qty) * flt(row.conversion_factor or 1)
			if flt(it.get("rate")):
				_force_rate(row, flt(it.get("rate")))

	for i, row in enumerate(si.items, 1):
		row.idx = i

	after = [(d.name, d.item_code, flt(d.qty), flt(d.rate)) for d in si.items]
	return before != after, added


def _force_rate(row, rate):
	row.rate = rate
	row.price_list_rate = rate
	row.discount_percentage = 0
	row.discount_amount = 0
	row.margin_rate_or_amount = 0
	row.rate_with_margin = 0


def _set_addresses(doc, customer_address, shipping_address_name):
	from frappe.contacts.doctype.address.address import get_address_display

	addr_meta = frappe.get_meta("Address")
	if customer_address:
		doc.customer_address = customer_address
		doc.address_display = get_address_display(customer_address)
		if doc.meta.has_field("billing_address_gstin") and addr_meta.has_field("gstin"):
			doc.billing_address_gstin = frappe.db.get_value("Address", customer_address, "gstin")
		if doc.meta.has_field("gst_category") and addr_meta.has_field("gst_category"):
			category = frappe.db.get_value("Address", customer_address, "gst_category")
			if category:
				doc.gst_category = category
	if shipping_address_name:
		doc.shipping_address_name = shipping_address_name
		doc.shipping_address = get_address_display(shipping_address_name)


def _payable(si):
	if cint(si.get("disable_rounded_total")) or not flt(si.get("rounded_total")):
		return flt(si.grand_total)
	return flt(si.rounded_total)


def _scale_payment_schedule(si, old_total, new_total):
	rows = si.get("payment_schedule") or []
	if not rows or not old_total:
		return
	factor = new_total / old_total
	running = 0
	for i, row in enumerate(rows):
		if i == len(rows) - 1:
			row.payment_amount = flt(new_total - running, row.precision("payment_amount"))
		else:
			row.payment_amount = flt(flt(row.payment_amount) * factor, row.precision("payment_amount"))
			running += row.payment_amount
		row.outstanding = flt(row.payment_amount) - flt(row.get("paid_amount"))
		if row.meta.has_field("base_payment_amount"):
			row.base_payment_amount = flt(row.payment_amount) * flt(si.conversion_rate or 1)


# --------------------------------------------------------------------------- #
# Saving
# --------------------------------------------------------------------------- #
def _write_to_db(si):
	for table in ("items", "taxes", "payment_schedule"):
		df = si.meta.get_field(table)
		if not df:
			continue
		frappe.db.delete(df.options, {"parent": si.name, "parenttype": si.doctype, "parentfield": table})
		for i, row in enumerate(si.get(table), 1):
			row.idx = i
			row.parent = si.name
			row.parenttype = si.doctype
			row.parentfield = table
			row.docstatus = 1
			row.db_insert()

	si.modified = now()
	si.modified_by = frappe.session.user
	si.db_update()

	# ERPNext v16+: item-wise tax details live in their own child table
	df = si.meta.get_field("item_wise_tax_details")
	if df:
		frappe.db.delete(df.options, {"parent": si.name, "parenttype": si.doctype})
		try:
			from erpnext.controllers.taxes_and_totals import process_item_wise_tax_details

			si.update_item_wise_tax_details = True
			process_item_wise_tax_details(si)
		except ImportError:
			pass


def _repost_ledgers(si):
	"""Same steps as ERPNext's Repost Accounting Ledger."""
	si.docstatus = 2
	si.make_gl_entries_on_cancel()
	si.docstatus = 1
	try:
		si.make_gl_entries(from_repost=True)
	except TypeError:
		si.make_gl_entries()


def _update_linked_documents(si):
	"""Refresh billed % on linked Sales Orders / Delivery Notes and the invoice status."""
	for method in ("update_prevdoc_status", "update_billing_status_in_dn"):
		if hasattr(si, method):
			try:
				getattr(si, method)()
			except Exception:
				frappe.log_error(title=f"GST Revision: {method} failed for {si.name}")
	si.reload()
	si.set_status(update=True)


def _audit(before, si, reason, irn_active):
	after = frappe.get_doc(si.doctype, si.name)
	version = frappe.new_doc("Version")
	if version.update_version_info(before, after) is not False:
		version.insert(ignore_permissions=True)

	msg = _("GST revised in place by {0}. Total {1} → {2}. Reason: {3}").format(
		frappe.session.user,
		frappe.format_value(_payable(before), {"fieldtype": "Currency"}),
		frappe.format_value(_payable(after), {"fieldtype": "Currency"}),
		frappe.bold(reason),
	)
	if irn_active:
		msg += "<br>" + _("Warning: an e-Invoice (IRN) was active. The IRP copy was NOT changed.")
	after.add_comment("Info", msg)
