import frappe
from frappe import _
from frappe.model.document import Document


class GSTRevisionSettings(Document):
	def validate(self):
		seen = set()
		for row in self.template_map:
			if row.company in seen:
				frappe.throw(_("Row {0}: Company {1} is listed twice.").format(row.idx, row.company))
			seen.add(row.company)

			for field in ("intra_state_template", "inter_state_template"):
				template = row.get(field)
				if template and frappe.db.get_value("Sales Taxes and Charges Template", template, "company") != row.company:
					frappe.throw(_("Row {0}: Template {1} does not belong to {2}.").format(row.idx, template, row.company))
