import frappe
from frappe.utils import cint

from gst_revision.utils import apply_gst, get_company_map, get_settings


def before_validate(doc, method=None):
	"""On draft invoices, re-apply the right GST whenever the address,
	place of supply or items change (runs on every save)."""
	if doc.docstatus != 0 or doc.flags.ignore_gst_revision:
		return

	settings = get_settings()
	if not cint(settings.enabled) or not cint(settings.auto_recalculate_on_draft):
		return

	# Credit notes must keep the tax of the original invoice
	if cint(doc.get("is_return")) and not cint(doc.get("is_debit_note")):
		return

	if not get_company_map(doc.company):
		return

	if apply_gst(doc):
		frappe.msgprint(
			frappe._("GST recalculated as per place of supply ({0}).").format(
				doc.get("place_of_supply") or doc.get("taxes_and_charges")
			),
			alert=True,
			indicator="blue",
		)
