"""Core GST logic: work out place of supply, decide intra/inter-state,
and re-apply the right tax template + item tax templates."""

import json

import frappe
from frappe import _
from frappe.utils import cint, getdate, nowdate

# India Compliance fields that must never be copied to a new document
EINVOICE_FIELDS = (
	"irn",
	"ack_no",
	"ack_date",
	"signed_einvoice",
	"signed_qr_code",
	"einvoice_status",
	"ewaybill",
	"e_waybill_status",
	"eway_bill_validity",
	"qrcode_image",
)

# Categories that are always treated as inter-state (IGST)
ALWAYS_INTER_STATE = ("SEZ", "Overseas", "Deemed Export")


def get_settings():
	return frappe.get_cached_doc("GST Revision Settings")


def get_company_map(company):
	for row in get_settings().template_map or []:
		if row.company == company:
			return row
	return None


def get_state_from_address(address):
	"""Return (state_code, state_name) for an Address, or (None, None)."""
	if not address:
		return None, None

	meta = frappe.get_meta("Address")
	fields = ["state"] + [f for f in ("gstin", "gst_state_number", "gst_state") if meta.has_field(f)]
	addr = frappe.db.get_value("Address", address, fields, as_dict=True)
	if not addr:
		return None, None

	state_name = addr.get("gst_state") or addr.get("state")
	gstin = (addr.get("gstin") or "").strip().upper()
	if len(gstin) >= 2 and gstin[:2].isdigit():
		return gstin[:2], state_name
	if addr.get("gst_state_number"):
		return str(addr.gst_state_number).zfill(2), state_name
	return None, state_name


def get_company_state(doc):
	gstin = (doc.get("company_gstin") or "").strip()
	if len(gstin) >= 2 and gstin[:2].isdigit():
		return gstin[:2]
	return get_state_from_address(doc.get("company_address"))[0]


def get_place_of_supply(doc):
	"""Return (state_code, state_name) of the customer's place of supply."""
	basis = get_settings().place_of_supply_basis or "Shipping Address"
	if basis == "Shipping Address":
		candidates = [doc.get("shipping_address_name"), doc.get("customer_address")]
	else:
		candidates = [doc.get("customer_address")]

	for address in candidates:
		code, name = get_state_from_address(address)
		if code:
			return code, name

	gstin = (doc.get("billing_address_gstin") or "").strip()
	if len(gstin) >= 2 and gstin[:2].isdigit():
		return gstin[:2], None
	return None, None


def is_intra_state(doc):
	"""True = CGST+SGST, False = IGST, None = can't determine."""
	if doc.get("gst_category") in ALWAYS_INTER_STATE:
		return False
	company_state = get_company_state(doc)
	pos_code, _name = get_place_of_supply(doc)
	if not company_state or not pos_code:
		return None
	return company_state == pos_code


def _item_tax_template_for(item_code, category, doc, current=None, row=None):
	"""Item Tax Template for this item + tax category.

	Uses ERPNext's own resolver (Item -> Item Group hierarchy, valid-from dates,
	rate ranges), so it matches what ERPNext picks on a normal save."""
	args = {
		"item_code": item_code,
		"tax_category": category,
		"company": doc.company,
		"posting_date": doc.get("posting_date") or nowdate(),
		"net_rate": (row.get("net_rate") or row.get("rate")) if row else 0,
		"base_net_rate": (row.get("base_net_rate") or row.get("base_rate")) if row else 0,
		"item_tax_template": current,
	}
	try:
		from erpnext.stock.get_item_details import get_item_tax_template
	except ImportError:
		return None
	return get_item_tax_template(frappe._dict(args))


def _item_tax_rate_json(template, company):
	try:
		from erpnext.stock.get_item_details import _get_item_tax_map

		return _get_item_tax_map(company, template, as_json=True)
	except ImportError:
		rows = frappe.get_all(
			"Item Tax Template Detail",
			filters={"parenttype": "Item Tax Template", "parent": template},
			fields=["tax_type", "tax_rate"],
		)
		return json.dumps({r.tax_type: r.tax_rate for r in rows})


def update_item_tax_templates(doc, category):
	for item in doc.get("items") or []:
		if not item.item_code:
			continue
		template = _item_tax_template_for(item.item_code, category, doc, item.get("item_tax_template"), item)
		if template:
			item.item_tax_template = template
		if item.get("item_tax_template"):
			# always refresh, so new rows get the template's rates
			item.item_tax_rate = _item_tax_rate_json(item.item_tax_template, doc.company)


def fill_item_fetch_fields(doc, rows):
	"""Fill 'fetch from Item' fields (HSN code, nil/exempt flags, ...) on new rows."""
	child_meta = frappe.get_meta(doc.meta.get_field("items").options)
	for df in child_meta.fields:
		fetch = (df.fetch_from or "").split(".")
		if len(fetch) != 2 or fetch[0] != "item_code":
			continue
		for row in rows:
			if row.item_code and not row.get(df.fieldname):
				value = frappe.get_cached_value("Item", row.item_code, fetch[1])
				if value is not None:
					row.set(df.fieldname, value)


def _ic(fn_name, doc):
	"""Call an India Compliance transaction function if the app is installed."""
	try:
		from india_compliance.gst_india.overrides import transaction
	except ImportError:
		return
	fn = getattr(transaction, fn_name, None)
	if fn:
		fn(doc)


def finalize_taxes(doc):
	"""Recalculate totals in the same order India Compliance uses on save,
	then rebuild the item-wise GST breakup table."""
	_ic("set_gst_tax_type", doc)  # mark CGST / SGST / IGST rows
	doc.calculate_taxes_and_totals()  # tax amounts + item-wise tax detail
	_ic("update_item_gst_treatment", doc)  # Taxable / Nil-Rated / Exempted per item
	_ic("update_taxable_values", doc)  # taxable value per item
	_ic("update_item_gst_details", doc)  # cgst/sgst/igst rate + amount per item

	if doc.meta.get_field("other_charges_calculation"):
		from erpnext.controllers.taxes_and_totals import get_itemised_tax_breakup_html

		doc.other_charges_calculation = get_itemised_tax_breakup_html(doc)


def apply_gst(doc, force=False):
	"""Pick the intra/inter-state template for the invoice and rebuild taxes.

	force=False -> only replace tax rows if the template actually needs to change.
	Returns True if the template / category changed.
	"""
	row = get_company_map(doc.company)
	intra = is_intra_state(doc) if row else None
	changed = False

	if row and intra is not None:
		template = row.intra_state_template if intra else row.inter_state_template
		category = row.intra_state_tax_category if intra else row.inter_state_tax_category

		if doc.meta.has_field("place_of_supply"):
			code, name = get_place_of_supply(doc)
			if code:
				doc.place_of_supply = f"{code}-{name}" if name else code

		if category and doc.meta.has_field("tax_category") and doc.tax_category != category:
			doc.tax_category = category
			changed = True

		update_item_tax_templates(doc, category or doc.get("tax_category"))

		if template and (force or doc.get("taxes_and_charges") != template):
			from erpnext.controllers.accounts_controller import get_taxes_and_charges

			doc.taxes_and_charges = template
			doc.set("taxes", [])
			for tax in get_taxes_and_charges("Sales Taxes and Charges Template", template):
				doc.append("taxes", tax)
			changed = True
	else:
		update_item_tax_templates(doc, doc.get("tax_category"))

	finalize_taxes(doc)
	return changed


def is_enabled():
	return cint(get_settings().enabled)


def throw_if_disabled():
	if not is_enabled():
		frappe.throw(_("GST Revision is disabled. Enable it in GST Revision Settings."))
