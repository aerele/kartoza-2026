import frappe
from frappe.utils import flt

from kartoza_2026.setup.custom_fields import create_commission_fields


def execute():
	"""Sales Team rows of orders and invoices get their net total and commission in the transaction currency."""
	# custom fields are made after patches on migrate; the new columns must exist first
	create_commission_fields()
	for doctype in ("Sales Order", "Sales Invoice"):
		parent, team = frappe.qb.DocType(doctype), frappe.qb.DocType("Sales Team")
		rows = (
			frappe.qb.from_(team)
			.join(parent)
			.on((parent.name == team.parent) & (team.parenttype == doctype))
			.select(
				team.name,
				team.allocated_percentage,
				team.incentives,
				parent.net_total,
				parent.conversion_rate,
			)
			.run(as_dict=True)
		)
		for row in rows:
			values = {
				"sales_net_total": flt(row.net_total) * flt(row.allocated_percentage) / 100,
				"sales_incentives": flt(row.incentives) / (flt(row.conversion_rate) or 1),
			}
			frappe.db.set_value("Sales Team", row.name, values, update_modified=False)
