// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

// Target rows are in the currency the Employee is paid in (Payroll Payable Bank Account); still editable.
frappe.ui.form.on("Sales Person", {
	refresh(frm) {
		// Target Detail is shared with Territory, Item Group and Sales Partner: only here it is a column
		const grid = frm.fields_dict.targets.grid;
		if (grid.get_docfield("target_currency").in_list_view) return;
		grid.update_docfield_property("target_currency", "in_list_view", 1);
		// rows already drawn keep their old columns until the grid is rebuilt
		grid.reset_grid();
	},

	employee(frm) {
		const employee = frm.doc.employee;
		if (!employee) return;
		kartoza_2026.pay_currency(employee).then((currency) => {
			// an answer for an Employee the user has since changed again is ignored
			if (!currency || frm.doc.employee !== employee) return;
			(frm.doc.targets || []).forEach((row) => {
				if (row.target_currency !== currency) {
					frappe.model.set_value(row.doctype, row.name, "target_currency", currency);
				}
			});
		});
	},
});

frappe.ui.form.on("Target Detail", {
	targets_add(frm, cdt, cdn) {
		const employee = frm.doc.employee;
		if (!employee) return;
		kartoza_2026.pay_currency(employee).then((currency) => {
			const row = locals[cdt] && locals[cdt][cdn];
			// replaces the last currency Frappe remembers for a new row
			if (!currency || !row || frm.doc.employee !== employee || row.target_currency === currency) return;
			frappe.model.set_value(cdt, cdn, "target_currency", currency);
		});
	},
});

frappe.provide("kartoza_2026");
kartoza_2026.pay_currency = (employee) =>
	frappe.xcall("kartoza_2026.utils.target_currency.get_payroll_currency", { employee });
