import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import flt


def execute():
	"""Sales Team net totals count only the lines that grant commission, like ERPNext's contribution."""
	for doctype in ("Sales Order", "Sales Invoice"):
		eligible = eligible_by_document(doctype)
		for row in team_rows(doctype):
			net, base_net = eligible.get(row.parent, (0, 0))
			values = {"sales_net_total": net * flt(row.allocated_percentage) / 100}
			if flt(row.employee_exchange_rate) > 0:
				share = flt(row.allocated_percentage) / 100 / flt(row.employee_exchange_rate)
				values["employee_net_total"] = base_net * share
			# a value that is already right is written again unchanged, so the patch can run again
			frappe.db.set_value("Sales Team", row.name, values, update_modified=False)


def eligible_by_document(doctype):
	"""{document: (net in document currency, net in company currency)} of the lines that grant commission."""
	item = frappe.qb.DocType(f"{doctype} Item")
	rows = (
		frappe.qb.from_(item)
		.select(item.parent, Sum(item.net_amount), Sum(item.base_net_amount))
		.where(item.grant_commission == 1)
		.groupby(item.parent)
		.run()
	)
	return {parent: (flt(net), flt(base_net)) for parent, net, base_net in rows}


def team_rows(doctype):
	team = frappe.qb.DocType("Sales Team")
	return (
		frappe.qb.from_(team)
		.select(team.name, team.parent, team.allocated_percentage, team.employee_exchange_rate)
		.where(team.parenttype == doctype)
		.where(team.sales_person.isnotnull() & (team.sales_person != ""))
		.run(as_dict=True)
	)
