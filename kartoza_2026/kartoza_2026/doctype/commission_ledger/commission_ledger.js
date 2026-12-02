// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

// Amount labels carry the currency they are in, like ERPNext: the sale's, the company's and the employee's.
const LEDGER_CURRENCY_FIELDS = {
	sale: ["net_amount", "earned_amount"],
	company: [
		"base_net_amount",
		"eligible_amount",
		"base_commission",
		"commission_amount",
		"running_total_before",
		"running_total_after",
	],
	employee: [
		"employee_net_amount",
		"employee_commission_amount",
		"employee_running_total_before",
		"employee_running_total_after",
	],
};

frappe.ui.form.on("Commission Ledger", {
	refresh(frm) {
		frm.disable_save();
		const company = frm.doc.company && erpnext.get_currency(frm.doc.company);
		frm.set_currency_labels(LEDGER_CURRENCY_FIELDS.sale, frm.doc.currency);
		frm.set_currency_labels(LEDGER_CURRENCY_FIELDS.company, company);
		frm.set_currency_labels(LEDGER_CURRENCY_FIELDS.employee, frm.doc.employee_currency);
	},
});
