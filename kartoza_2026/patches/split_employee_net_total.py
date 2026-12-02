import frappe
from frappe.utils import flt

from kartoza_2026.setup.custom_fields import create_commission_fields
from kartoza_2026.utils.sales_team import document_net
from kartoza_2026.utils.target_sales import counted_net


def execute():
	"""Employee Net Total shows the document net; what the target counts moves to its own field."""
	# custom fields are made after patches on migrate; the new column must exist first
	create_commission_fields()
	team = frappe.qb.DocType("Sales Team")
	rows = (
		frappe.qb.from_(team)
		.select(
			team.name, team.parenttype, team.parent, team.allocated_percentage, team.employee_exchange_rate
		)
		.where(team.parenttype.isin(["Sales Order", "Sales Invoice"]))
		.where(team.employee_exchange_rate > 0)
		.orderby(team.parent)
		.run(as_dict=True)
	)
	# both values are worked out from the document, so a row that is already split (or saved by the new
	# code before this patch) comes out the same, and the patch can run again
	current = None
	for row in rows:
		if not current or (current.doctype, current.name) != (row.parenttype, row.parent):
			current = frappe.get_doc(row.parenttype, row.parent)
		share = flt(row.allocated_percentage) / 100 / flt(row.employee_exchange_rate)
		values = {
			"employee_net_total": document_net(current) * share,
			"employee_counted_total": counted_net(current, raw_returns=True) * share,
		}
		frappe.db.set_value("Sales Team", row.name, values, update_modified=False)
