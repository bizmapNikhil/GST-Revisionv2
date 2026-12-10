app_name = "gst_revision"
app_title = "GST Revision"
app_publisher = "Your Company"
app_description = "Revise GST on Sales Invoices after address or item changes"
app_email = "admin@example.com"
app_license = "mit"

required_apps = ["erpnext"]

# Adds the "Revise GST" and "Recalculate GST" buttons to Sales Invoice
doctype_js = {"Sales Invoice": "public/js/sales_invoice.js"}

# Runs BEFORE ERPNext / India Compliance validations, so the corrected
# CGST+SGST / IGST split is in place before they check it.
doc_events = {
	"Sales Invoice": {
		"before_validate": "gst_revision.overrides.sales_invoice.before_validate",
	}
}
