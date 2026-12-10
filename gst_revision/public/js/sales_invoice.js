frappe.provide("gst_revision");

frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		if (frm.doc.docstatus === 1 && !frm.doc.is_return && !frm.doc.is_pos) {
			frm.add_custom_button(__("Revise GST (Same Invoice No.)"), () => gst_revision.open_dialog(frm));
		}
		if (frm.doc.docstatus === 0 && !frm.is_new()) {
			frm.add_custom_button(__("Recalculate GST"), () => frm.save());
		}
	},
});

gst_revision.address_query = (frm) => () => ({
	query: "frappe.contacts.doctype.address.address.address_query",
	filters: { link_doctype: "Customer", link_name: frm.doc.customer },
});

gst_revision.money = (v) => format_currency(v, frappe.boot.sysdefaults.currency);

gst_revision.compare_html = (r) => {
	const taxes = (list) => list.map((t) => `${frappe.utils.escape_html(t.description)}: ${gst_revision.money(t.amount)}`).join("<br>");
	const col = (title, s) => `
		<td style="vertical-align:top;padding:8px 12px">
			<b>${title}</b><br>
			<span class="text-muted">${__("Place of supply")}:</span> ${frappe.utils.escape_html(s.place_of_supply || "")}<br>
			<span class="text-muted">${__("Net total")}:</span> ${gst_revision.money(s.net_total)}<br>
			${taxes(s.taxes)}<br>
			<b>${__("Grand total")}: ${gst_revision.money(s.grand_total)}</b>
		</td>`;
	return `<table class="table table-bordered" style="margin:0"><tr>${col(__("Now"), r.before)}${col(__("After revision"), r.after)}</tr></table>`;
};

gst_revision.open_dialog = async function (frm) {
	const info = (await frappe.call("gst_revision.api.get_revision_info", { invoice: frm.doc.name })).message;

	if (!info.enabled) {
		frappe.msgprint(__("GST Revision is disabled. Enable it in GST Revision Settings."));
		return;
	}
	if (info.blockers.length) {
		frappe.msgprint({ title: __("Cannot revise"), message: info.blockers.join("<br>"), indicator: "red" });
		return;
	}

	const fields = [];
	if (info.irn_active) {
		fields.push(
			{ fieldtype: "HTML", fieldname: "irn_warning", options: `<div class="alert alert-danger small">
				<b>${__("An e-Invoice (IRN) is active for this invoice.")}</b><br>
				${__("The invoice in ERPNext will be updated, but the e-Invoice on the IRP and the data that auto-fills GSTR-1 will still show the OLD values. You must correct GSTR-1 / GSTR-1A yourself.")}
			</div>` },
			{ fieldtype: "Check", fieldname: "confirm_irn", label: __("I understand the IRP e-Invoice will not change") },
		);
	}
	fields.push(
		{ fieldtype: "Section Break", label: __("Address") },
		{ fieldname: "customer_address", fieldtype: "Link", options: "Address", label: __("Billing Address"),
			default: frm.doc.customer_address, get_query: gst_revision.address_query(frm) },
		{ fieldtype: "Column Break" },
		{ fieldname: "shipping_address_name", fieldtype: "Link", options: "Address", label: __("Shipping Address"),
			default: frm.doc.shipping_address_name, get_query: gst_revision.address_query(frm) },
		{ fieldtype: "Section Break", label: __("Items") },
		{ fieldname: "items", fieldtype: "Table", label: __("Items"), in_place_edit: true,
			cannot_add_rows: !!info.update_stock, cannot_delete_rows: !!info.update_stock,
			data: info.items,
			fields: [
				{ fieldname: "row_name", fieldtype: "Data", hidden: 1 },
				{ fieldname: "item_code", fieldtype: "Link", options: "Item", label: __("Item"), in_list_view: 1, reqd: 1 },
				{ fieldname: "qty", fieldtype: "Float", label: __("Qty"), in_list_view: 1, reqd: 1, default: 1 },
				{ fieldname: "rate", fieldtype: "Currency", label: __("Rate (blank = price list)"), in_list_view: 1 },
			] },
		{ fieldtype: "Section Break" },
		{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason (saved in audit trail)"), reqd: 1 },
		{ fieldtype: "Section Break", label: __("Preview") },
		{ fieldname: "preview", fieldtype: "HTML" },
	);

	const d = new frappe.ui.Dialog({
		title: __("Revise {0} (invoice number stays the same)", [frm.doc.name]),
		size: "extra-large",
		fields,
		secondary_action_label: __("Preview GST"),
		secondary_action() {
			const v = d.get_values(true);
			frappe.call({
				method: "gst_revision.api.preview_revision",
				args: { invoice: frm.doc.name, customer_address: v.customer_address,
					shipping_address_name: v.shipping_address_name, items: v.items || [] },
				freeze: true,
				callback: (r) => r.message && d.fields_dict.preview.$wrapper.html(gst_revision.compare_html(r.message)),
			});
		},
		primary_action_label: __("Update Invoice"),
		primary_action(v) {
			if (info.irn_active && !v.confirm_irn) {
				frappe.msgprint(__("Tick the e-Invoice confirmation to continue."));
				return;
			}
			frappe.confirm(
				__("Update {0} in place and repost its accounting entries?", [frm.doc.name]),
				() => frappe.call({
					method: "gst_revision.api.revise_submitted_invoice",
					freeze: true,
					freeze_message: __("Updating invoice and reposting ledger..."),
					args: { invoice: frm.doc.name, reason: v.reason, confirm_irn: v.confirm_irn || 0,
						customer_address: v.customer_address, shipping_address_name: v.shipping_address_name,
						items: v.items || [] },
					callback(r) {
						if (!r.message) return;
						d.hide();
						frappe.show_alert({ indicator: "green", message: __("{0} updated: {1} → {2}",
							[r.message.name, gst_revision.money(r.message.old_total), gst_revision.money(r.message.new_total)]) });
						frm.reload_doc();
					},
				}),
			);
		},
	});
	d.show();
};
