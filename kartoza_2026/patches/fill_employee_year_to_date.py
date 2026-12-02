import frappe
from erpnext import get_company_currency
from frappe.utils import flt

from kartoza_2026.utils.escalator import employee_counted
from kartoza_2026.utils.target_currency import person_currency


def execute():
	"""Commission Ledger rows get their year-to-date sales in employee currency, each payment at its own rate."""
	frappe.reload_doc("kartoza_2026", "doctype", "commission_ledger")
	give_company_currency_rows_their_rate()
	rows = frappe.get_all(
		"Commission Ledger",
		fields=[
			"name",
			"sales_person",
			"fiscal_year",
			"running_total_before",
			"running_total_after",
			"employee_exchange_rate",
		],
		order_by="creation asc, name asc",
	)
	# all rows in the order they were posted: a cancelled row and its cancelling reverse net out
	totals = {}
	for row in rows:
		key = (row.sales_person, row.fiscal_year)
		before = totals.get(key, 0.0)
		after = flt(before + employee_counted(row), 2)
		totals[key] = after
		values = {"employee_running_total_before": before, "employee_running_total_after": after}
		frappe.db.set_value("Commission Ledger", row.name, values, update_modified=False)


def give_company_currency_rows_their_rate():
	"""Rows from before the feature of a salesperson paid in the company currency: rate 1, the same amount.

	Rows of a salesperson paid in another currency stay as they are, they have no rate to work with."""
	ledger = frappe.qb.DocType("Commission Ledger")
	pairs = (
		frappe.qb.from_(ledger)
		.select(ledger.sales_person, ledger.company)
		.where(ledger.sales_person.isnotnull())
		.where((ledger.employee_currency.isnull()) | (ledger.employee_currency == ""))
		.where(ledger.employee_exchange_rate == 0)
		.distinct()
		.run()
	)
	for sales_person, company in pairs:
		currency = get_company_currency(company)
		if person_currency(sales_person, company) != currency:
			continue
		(
			frappe.qb.update(ledger)
			.set(ledger.employee_currency, currency)
			.set(ledger.employee_exchange_rate, 1)
			.set(ledger.employee_commission_amount, ledger.commission_amount)
			.where(ledger.sales_person == sales_person)
			.where(ledger.company == company)
			.where((ledger.employee_currency.isnull()) | (ledger.employee_currency == ""))
			.where(ledger.employee_exchange_rate == 0)
			.run()
		)
