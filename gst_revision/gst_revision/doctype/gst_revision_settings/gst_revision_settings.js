frappe.ui.form.on("GST Revision Settings", {
	setup(frm) {
		const by_company = (doctype) => (doc, cdt, cdn) => ({ filters: { company: locals[cdt][cdn].company } });
		frm.set_query("intra_state_template", "template_map", by_company());
		frm.set_query("inter_state_template", "template_map", by_company());
	},
});
