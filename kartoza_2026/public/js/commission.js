// Live commission on Sales Order and Sales Invoice forms. The server works every figure out, the form only shows them.
(function () {
	const DATE_FIELD = { "Sales Order": "transaction_date", "Sales Invoice": "posting_date" };
	const LINE_FIELDS = [
		"commission_classification",
		"commission_percent",
		"commission_factor",
		"classification_not_applicable",
		"commission_amount",
		"base_commission_amount",
		"target_multiplier",
	];
	const TOTAL_FIELDS = ["total_commission_amount", "base_total_commission_amount"];
	const DEBOUNCE_MS = 400;

	function show_line(frm, line) {
		const row = (locals[frm.doc.doctype + " Item"] || {})[line.name];
		if (!row) return;
		const grid = frm.fields_dict.items.grid;
		const grid_row = grid.grid_rows_by_docname && grid.grid_rows_by_docname[row.name];
		LINE_FIELDS.forEach((field) => {
			row[field] = line[field];
			if (grid_row) grid_row.refresh_field(field);
		});
	}

	function show_incentives(frm, incentives, team) {
		const rows = frm.doc.sales_team || [];
		const grid = frm.fields_dict.sales_team && frm.fields_dict.sales_team.grid;
		rows.forEach((row, index) => {
			if (index >= incentives.length) return;
			// the same figures in the currency of the order or invoice
			const values = { incentives: incentives[index], ...((team || [])[index] || {}) };
			const grid_row =
				grid && grid.grid_rows_by_docname && grid.grid_rows_by_docname[row.name];
			Object.keys(values).forEach((field) => {
				row[field] = values[field];
				if (grid_row) grid_row.refresh_field(field);
			});
		});
	}

	function show_result(frm, result) {
		(result.lines || []).forEach((line) => show_line(frm, line));
		// the answer belongs to the rows that were sent, a changed team makes it stale
		if ((result.incentives || []).length === (frm.doc.sales_team || []).length) {
			show_incentives(frm, result.incentives, result.team);
			show_employee_amounts(frm);
		}
		TOTAL_FIELDS.forEach((field) => {
			frm.doc[field] = result[field];
			frm.refresh_field(field);
		});
	}

	function run_preview(frm) {
		if (frm.doc.docstatus !== 0 || !(frm.doc.items || []).some((r) => r.item_code)) return;
		const docname = frm.doc.name;
		const request = frm.commission_request;
		frappe.call({
			method: "kartoza_2026.utils.preview.get_line_commission",
			args: { doc: frm.doc },
			silent: true,
			callback: (r) => {
				// a newer request, another document or a saved one makes this answer stale
				if (
					request !== frm.commission_request ||
					frm.doc.name !== docname ||
					frm.doc.docstatus !== 0
				)
					return;
				show_result(frm, r.message || {});
			},
			error: (error) => console.error("Commission preview failed", error),
		});
	}

	function request_preview(frm) {
		// any change makes an answer still on its way stale, so it cannot overwrite what the user just chose
		frm.commission_request = (frm.commission_request || 0) + 1;
		if (!frm.commission_debounced)
			frm.commission_debounced = frappe.utils.debounce(() => run_preview(frm), DEBOUNCE_MS);
		frm.commission_debounced();
	}

	// run `after` once ERPNext has finished the original handler (item details arrive by ajax)
	function wrap_handler(controller, name, after) {
		const original = controller[name];
		if (!original) return;
		controller[name] = function (...args) {
			const result = original.apply(this, args);
			return Promise.resolve(result).then(() => frappe.after_ajax(after));
		};
	}

	function wrap_controller(frm) {
		const controller = frm.cscript;
		if (!controller || controller.commission_wrapped) return;
		wrap_handler(controller, "calculate_taxes_and_totals", () => request_preview(frm));
		wrap_handler(controller, "item_code", () => request_preview(frm));
		// ERPNext works incentives out from the Commission Rate, the preview is the only writer here
		controller.calculate_incentive = function () {};
		controller.commission_wrapped = true;
	}

	// every new document shows its figures when it opens (also from Create, Return and Duplicate)
	function preview_new_document(frm) {
		if (!frm.is_new() || frm.commission_previewed === frm.doc.name) return;
		frm.commission_previewed = frm.doc.name;
		// a copied or mapped document has salespeople but no rate yet
		fetch_employee_rates(frm);
		request_preview(frm);
	}

	// Sales Team row events (incl. add / remove) fire on the child doctype; Customer also uses that table
	function request_team_preview(frm) {
		if (DATE_FIELD[frm.doc.doctype]) request_preview(frm);
	}

	// Item rows: a changed item is classified again, a classification chosen by the user is worked out at once
	function make_item_handlers(doctype) {
		frappe.ui.form.on(`${doctype} Item`, {
			item_code(frm, cdt, cdn) {
				locals[cdt][cdn].commission_classification = "";
				locals[cdt][cdn].classification_by_user = 0;
				// the preview sets it again when the new item's group is not classified
				locals[cdt][cdn].classification_not_applicable = 0;
			},
			commission_classification(frm, cdt, cdn) {
				// the user's choice is kept, also a blank one; the server fills % and factor from it
				locals[cdt][cdn].classification_by_user = 1;
				request_preview(frm);
			},
		});
	}

	// Employee Net Total and Commission of every row at its rate; the server works them out again on save
	function show_employee_amounts(frm) {
		if (frm.doc.docstatus !== 0) return;
		(frm.doc.sales_team || []).forEach((row) => {
			const rate = flt(row.employee_exchange_rate);
			row.employee_net_total = rate ? flt(row.allocated_amount) / rate : 0;
			row.employee_incentives = rate ? flt(row.incentives) / rate : 0;
		});
		frm.refresh_field("sales_team");
	}

	// like ERPNext's exchange rate for the customer: the salesperson's rate on the document date, at once
	function fetch_employee_rate(frm, row) {
		const date = frm.doc[DATE_FIELD[frm.doc.doctype]];
		if (frm.doc.docstatus !== 0 || !row.sales_person || row.employee_rate_by_user) return;
		if (!date || !frm.doc.company) return;
		const asked = { sales_person: row.sales_person, company: frm.doc.company, date };
		frappe.call({
			method: "kartoza_2026.utils.target_currency.get_employee_rate",
			args: asked,
			silent: true,
			callback: (r) => show_fetched_rate(frm, row, asked, r.message || {}),
			// the save says what is wrong, the form does not stop for a lookup
			error: (error) => console.error("Employee exchange rate failed", error),
		});
	}

	function show_fetched_rate(frm, row, asked, { currency, rate }) {
		const current = (locals[row.doctype] || {})[row.name];
		// an answer for a salesperson, date or company changed since is ignored
		if (
			!current ||
			current.sales_person !== asked.sales_person ||
			current.employee_rate_by_user ||
			frm.doc.company !== asked.company ||
			frm.doc[DATE_FIELD[frm.doc.doctype]] !== asked.date
		)
			return;
		current.employee_currency = currency;
		current.employee_exchange_rate = rate;
		employee_labels(frm);
		if (!rate) {
			frappe.show_alert({
				message: __(
					"No exchange rate from {0} to {1} on {2} for {3}. Add a Currency Exchange record with For Selling ticked, dated on or before that date.",
					[
						currency,
						erpnext.get_currency(frm.doc.company),
						frappe.datetime.str_to_user(asked.date),
						asked.sales_person,
					]
				),
				indicator: "orange",
			});
		}
		show_employee_amounts(frm);
	}

	function fetch_employee_rates(frm) {
		(frm.doc.sales_team || []).forEach((row) => fetch_employee_rate(frm, row));
	}

	// a rate the user types is kept and its amounts show at once
	function typed_employee_rate(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		row.employee_rate_by_user = flt(row.employee_exchange_rate) > 0 ? 1 : 0;
		if (!row.employee_rate_by_user) {
			// cleared: back to the rate of the document date
			fetch_employee_rate(frm, row);
			return;
		}
		show_employee_amounts(frm);
	}

	function make_team_handlers() {
		frappe.ui.form.on("Sales Team", {
			employee_exchange_rate: typed_employee_rate,
			sales_person(frm, cdt, cdn) {
				// another salesperson is paid in their own currency: the typed rate no longer applies
				const row = locals[cdt][cdn];
				row.employee_rate_by_user = 0;
				row.employee_currency = "";
				row.employee_exchange_rate = 0;
				show_employee_amounts(frm);
				employee_labels(frm);
				if (DATE_FIELD[frm.doc.doctype]) fetch_employee_rate(frm, row);
				request_team_preview(frm);
			},
			allocated_percentage: request_team_preview,
			sales_team_add: request_team_preview,
			sales_team_remove: request_team_preview,
		});
	}

	// after a draft is saved, show the commission of each line so the user can check it
	// the total in the employee currency, a third column, shown only when every salesperson is paid in the same currency
	function employee_commission_fields(frm) {
		const rows = (frm.doc.sales_team || []).filter((row) => row.sales_person && row.employee_currency);
		const currencies = [...new Set(rows.map((row) => row.employee_currency))];
		if (currencies.length !== 1) return [];
		const currency = currencies[0];
		return [
			// a third column next to the two totals
			{ fieldtype: "Column Break" },
			{
				// formatted with its own currency: a dialog's Currency field would fall back to the system currency
				fieldtype: "Data",
				fieldname: "employee_commission",
				label: `${__("Commission in Employee Currency")} (${currency})`,
				default: format_currency(
					rows.reduce((total, row) => total + flt(row.employee_incentives), 0),
					currency
				),
				read_only: 1,
			},
		];
	}

	function show_commission_summary(frm) {
		if (frm.doc.docstatus !== 0 || frm.doc.is_return) return;
		// commission and the annual target belong to the salesperson, so there is nothing to show without one
		if (!(frm.doc.sales_team || []).some((row) => row.sales_person)) return;
		const lines = (frm.doc.items || [])
			.filter((row) => row.commission_classification || row.classification_not_applicable)
			.map((row) => ({
				row_no: row.idx,
				item_code: row.item_code,
				item_group: row.item_group,
				classification: row.classification_not_applicable ? "" : row.commission_classification,
				factor: row.classification_not_applicable ? null : row.commission_factor,
				commission_amount: row.commission_amount,
				currency: frm.doc.currency,
			}));
		if (!lines.length) return;
		// no line of an Item Group with classification: the Classification and Factor columns are left out
		const classified = (frm.doc.items || []).some(
			(row) => row.commission_classification && !row.classification_not_applicable
		);
		const unclassified_only = ["classification", "factor"];
		const dialog = new frappe.ui.Dialog({
			title: __("Sales Commission"),
			indicator: "blue",
			size: "extra-large",
			fields: [
				{
					fieldtype: "Table",
					fieldname: "lines",
					label: __("Commission per Item"),
					read_only: 1,
					cannot_add_rows: 1,
					cannot_delete_rows: 1,
					in_place_edit: false,
					data: lines,
					get_data: () => lines,
					fields: [
						{
							fieldtype: "Int",
							fieldname: "row_no",
							label: __("Row"),
							in_list_view: 1,
							columns: 1,
							read_only: 1,
						},
						{
							fieldtype: "Link",
							fieldname: "item_code",
							label: __("Item"),
							options: "Item",
							in_list_view: 1,
							columns: 2,
							read_only: 1,
						},
						{
							fieldtype: "Link",
							fieldname: "item_group",
							label: __("Item Group"),
							options: "Item Group",
							in_list_view: 1,
							columns: 2,
							read_only: 1,
						},
						{
							fieldtype: "Data",
							fieldname: "classification",
							label: __("Classification"),
							in_list_view: 1,
							columns: 2,
							read_only: 1,
						},
						{
							fieldtype: "Float",
							fieldname: "factor",
							label: __("Classification Factor"),
							in_list_view: 1,
							columns: 2,
							read_only: 1,
						},
						{
							fieldtype: "Currency",
							fieldname: "commission_amount",
							label: __("Commission Amount"),
							options: "currency",
							in_list_view: 1,
							columns: 1,
							read_only: 1,
						},
						{
							fieldtype: "Link",
							fieldname: "currency",
							label: __("Currency"),
							options: "Currency",
							hidden: 1,
						},
					].filter((field) => classified || !unclassified_only.includes(field.fieldname)),
				},
				{ fieldtype: "Section Break" },
				// a Currency field's options name the field that holds its currency
				{
					fieldtype: "Link",
					fieldname: "currency",
					options: "Currency",
					default: frm.doc.currency,
					hidden: 1,
				},
				{
					fieldtype: "Currency",
					fieldname: "total_commission_amount",
					label: `${__("Commission in Transaction Currency")} (${frm.doc.currency})`,
					options: "currency",
					default: frm.doc.total_commission_amount,
					read_only: 1,
				},
				{ fieldtype: "Column Break" },
				{
					fieldtype: "Currency",
					fieldname: "base_total_commission_amount",
					label: `${__("Commission in Company Currency")} (${erpnext.get_currency(frm.doc.company)})`,
					options: "Company:company:default_currency",
					default: frm.doc.base_total_commission_amount,
					read_only: 1,
				},
				...employee_commission_fields(frm),
			],
		});
		dialog.show();
		show_as_read_only(dialog.fields_dict.lines.grid);
	}

	// fixed shares of the dialog width, so the table always fits without a sideways scrollbar
	const COLUMN_SHARES = {
		row_no: 1,
		item_code: 2,
		item_group: 2,
		classification: 2,
		factor: 2,
		commission_amount: 2,
	};

	// a grid inside a dialog is always editable in Frappe: make it static and drop the row selectors
	function show_as_read_only(grid) {
		grid.static_rows = true;
		grid.refresh();
		// selector, row number, edit and column-settings cells; only the data cells carry a data-fieldname
		grid.wrapper.find(".data-row > .col").not("[data-fieldname]").hide();
		grid.wrapper
			.find(".form-grid-container, .form-grid")
			.css({ "overflow-x": "hidden", "min-width": "0" });
		grid.wrapper.find(".data-row").css({ width: "auto", "min-width": "0" });
		grid.wrapper.find(".data-row > [data-fieldname]").each((i, cell) => {
			const share = COLUMN_SHARES[cell.dataset.fieldname] || 1;
			// important: Frappe v16 forces the last column's flex-grow with !important
			cell.style.setProperty("flex", `${share} 1 0`, "important");
			$(cell).css({ width: "auto", "min-width": "0", "max-width": "none" });
		});
		grid.wrapper.find(".grid-footer").hide();
		// a summary only: clicking a row opens nothing
		(grid.grid_rows || []).forEach((row) => {
			row.toggle_view = () => row;
		});
		grid.wrapper.find(".data-row").css("cursor", "default");
	}

	// amount labels carry their currency, like ERPNext: the document's, the company's and each row's employee one
	function currency_labels(frm) {
		const sale = frm.doc.currency;
		const company = frm.doc.company && erpnext.get_currency(frm.doc.company);
		frm.set_currency_labels(["commission_amount"], sale, "items");
		frm.set_currency_labels(["base_commission_amount"], company, "items");
		frm.set_currency_labels(["total_commission_amount"], sale);
		frm.set_currency_labels(["base_total_commission_amount"], company);
		frm.set_currency_labels(["sales_net_total", "sales_incentives"], sale, "sales_team");
		frm.set_currency_labels(["allocated_amount", "incentives"], company, "sales_team");
		employee_labels(frm);
	}

	// the open salesperson row shows its own employee currency
	function employee_labels(frm) {
		const open = frm.open_grid_row && frm.open_grid_row();
		if (!open || open.doc.parentfield !== "sales_team" || !open.grid_form) return;
		const currency = open.doc.employee_currency;
		["employee_net_total", "employee_incentives"].forEach((fieldname) => {
			const control = open.grid_form.fields_dict[fieldname];
			if (!control) return;
			if (control.df._original_label === undefined) control.df._original_label = control.df.label;
			const label = __(control.df._original_label);
			control.set_label(currency ? `${label} (${currency})` : label);
		});
	}

	function make_handlers(doctype) {
		const handlers = {
			setup: wrap_controller,
			onload: wrap_controller,
			refresh(frm) {
				wrap_controller(frm);
				preview_new_document(frm);
				currency_labels(frm);
			},
			currency: currency_labels,
			sales_team_on_form_rendered: employee_labels,
			customer(frm) {
				// a new customer has its own history: suggest the classification of every line again
				(frm.doc.items || []).forEach((row) => {
					row.commission_classification = "";
					row.classification_by_user = 0;
				});
				request_preview(frm);
			},
			order_type: request_preview,
			is_return: request_preview,
			return_against: request_preview,
			after_save: show_commission_summary,
		};
		handlers.company = (frm) => {
			currency_labels(frm);
			// another company may pay the salesperson in another currency: a typed rate no longer applies
			(frm.doc.sales_team || []).forEach((row) => (row.employee_rate_by_user = 0));
			fetch_employee_rates(frm);
			request_preview(frm);
		};
		handlers[DATE_FIELD[doctype]] = (frm) => {
			fetch_employee_rates(frm);
			request_preview(frm);
		};
		frappe.ui.form.on(doctype, handlers);
	}

	// hooks load this file for Sales Order and for Sales Invoice; frappe.ui.form.on adds handlers, so bind once
	frappe.provide("kartoza_2026");
	if (kartoza_2026.commission_bound) return;
	kartoza_2026.commission_bound = true;
	Object.keys(DATE_FIELD).forEach(make_handlers);
	Object.keys(DATE_FIELD).forEach(make_item_handlers);
	make_team_handlers();
})();
