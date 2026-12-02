import frappe
from frappe.utils import flt

from kartoza_2026.setup.custom_fields import create_commission_fields


def execute():
	"""Stamped Sales Team rows get their commission in employee currency (Incentives / rate)."""
	# custom fields are made after patches on migrate; the new column must exist first
	create_commission_fields()
	team = frappe.qb.DocType("Sales Team")
	rows = (
		frappe.qb.from_(team)
		.select(team.name, team.incentives, team.employee_exchange_rate)
		.where(team.parenttype.isin(["Sales Order", "Sales Invoice"]))
		.where(team.employee_exchange_rate > 0)
		.run(as_dict=True)
	)
	for row in rows:
		amount = flt(row.incentives) / flt(row.employee_exchange_rate)
		frappe.db.set_value("Sales Team", row.name, "employee_incentives", amount, update_modified=False)
