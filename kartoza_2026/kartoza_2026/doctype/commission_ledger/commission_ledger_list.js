const STATUS_COLORS = {
	Advance: "blue",
	"Moved to Invoice": "gray",
	Earned: "orange",
	"To Deduct": "orange",
	Paid: "green",
	Deducted: "green",
	Cancelled: "red",
};

// the employee amounts of a row posted without an exchange rate are filled when the rate is added
function waits_for_rate(doc) {
	const company_currency = doc.company && erpnext.get_currency(doc.company);
	return (
		doc.employee_currency &&
		doc.employee_currency !== company_currency &&
		!parseFloat(doc.employee_exchange_rate)
	);
}

frappe.listview_settings["Commission Ledger"] = {
	add_fields: ["status", "company", "employee_currency", "employee_exchange_rate"],
	get_indicator(doc) {
		if (waits_for_rate(doc)) {
			return [__("Waiting for Rate"), "orange", "employee_exchange_rate,=,0"];
		}
		return [__(doc.status), STATUS_COLORS[doc.status], `status,=,${doc.status}`];
	},
};
