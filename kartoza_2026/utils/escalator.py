import frappe
from erpnext import get_company_currency
from erpnext.accounts.utils import get_fiscal_year
from frappe.query_builder import Order
from frappe.utils import flt

from kartoza_2026.utils.target_currency import person_currency, rate_to_company


class Escalator:
	"""Sets the fiscal year and the year-to-date paid sales before and after each new ledger row."""

	def __init__(self):
		self.totals = {}  # (sales person, fiscal year): [company currency, employee currency]

	def set_fiscal_year(self, entry):
		"""The fiscal year of the row's posting date, which its year-to-date sales belong to."""
		entry.fiscal_year = get_fiscal_year(entry.posting_date, company=entry.company)[0]

	def stamp(self, row, recognised):
		"""Year-to-date sales before and after the row; the difference is what the row counts."""
		before = 0.0
		if row.sales_person and row.fiscal_year:
			before = self.running_total(row.sales_person, row.fiscal_year)
		row.running_total_before = before
		row.running_total_after = flt(before + flt(recognised), 2)

	def stamp_employee(self, row):
		"""The same in employee currency once the row's rate is known: each payment counts at its own rate."""
		before = 0.0
		if row.sales_person and row.fiscal_year:
			before = self.employee_running_total(row.sales_person, row.fiscal_year)
		row.employee_running_total_before = before
		row.employee_running_total_after = flt(before + employee_counted(row), 2)

	def running_total(self, sales_person, fiscal_year):
		return self.year_totals(sales_person, fiscal_year)[0]

	def employee_running_total(self, sales_person, fiscal_year):
		return self.year_totals(sales_person, fiscal_year)[1]

	def year_totals(self, sales_person, fiscal_year):
		"""Read once per person and year in a sync, then carried forward row by row."""
		key = (sales_person, fiscal_year)
		if key not in self.totals:
			# the row lock makes two payments of one person count one after the other
			frappe.db.get_value("Sales Person", sales_person, "name", for_update=True)
			self.totals[key] = list(last_entry_totals(sales_person, fiscal_year))
		return self.totals[key]

	def add(self, row):
		"""A row posted in this sync moves the running totals of its person and year."""
		totals = self.totals.get((row.sales_person, row.fiscal_year))
		if totals:
			totals[0] = flt(totals[0] + counted(row), 2)
			totals[1] = flt(totals[1] + employee_counted(row), 2)

	def forget(self):
		"""Rows were cancelled, so the totals are read again when needed."""
		self.totals = {}


def split_at_target(before, amount, target, multiplier):
	"""(multiplier, amount) parts of sales added after `before`: within the target at 1, above it at the multiplier."""
	# no target means no escalator, never a multiplier on a 0 target
	if not target or multiplier == 1:
		return [(1.0, amount)]
	if before >= target:
		return [(multiplier, amount)]
	room = flt(target - before, 2)
	if amount <= room:
		return [(1.0, amount)]
	return [(1.0, room), (multiplier, flt(amount - room, 2))]


def shares_of(rows):
	"""(multiplier, share) of the rows by the sales each counted, so a top-up or a moved advance follows the split."""
	weights = {}
	for row in rows:
		weight = flt(row.running_total_after) - flt(row.running_total_before)
		weights[flt(row.multiplier, 6)] = weights.get(flt(row.multiplier, 6), 0) + weight
	total = sum(weights.values())
	if not total:
		return [(flt(rows[-1].multiplier), 1.0)]
	return [(multiplier, weight / total) for multiplier, weight in weights.items()]


def annual_target(sales_person, fiscal_year, company, date, throw=True, reference=None):
	"""Annual target rows in the person's employee currency, via company currency. None when a rate is missing."""
	target = frappe.qb.DocType("Target Detail")
	rows = (
		frappe.qb.from_(target)
		.select(target.target_amount, target.target_currency)
		.where(target.parenttype == "Sales Person")
		.where(target.parent == sales_person)
		.where(target.fiscal_year == fiscal_year)
		.where((target.item_group.isnull()) | (target.item_group == ""))
		.run(as_dict=True)
	)
	company_currency = get_company_currency(company)
	currency = person_currency(sales_person, company)
	amounts = [
		target_in(
			row.target_amount,
			row.target_currency or currency,
			currency,
			company_currency,
			date,
			throw,
			sales_person,
			reference,
		)
		for row in rows
	]
	return None if None in amounts else sum(amounts)


def target_in(amount, from_currency, currency, company_currency, date, throw=True, who=None, reference=None):
	"""Target amount in the employee currency, through company currency. None when a rate is missing."""
	if from_currency == currency:
		return flt(amount)
	from_rate = rate_to_company(from_currency, company_currency, date, throw, who, reference)
	rate = rate_to_company(currency, company_currency, date, throw, who, reference)
	return flt(amount) * from_rate / rate if from_rate and rate else None


def counted(row):
	return flt(row.running_total_after) - flt(row.running_total_before)


def employee_counted(row):
	"""Sales the row counts, in employee currency at its own rate; nothing while its rate is missing."""
	rate = flt(row.get("employee_exchange_rate"))
	return counted(row) / rate if rate else 0.0


def year_to_date_sales(sales_person, fiscal_year):
	"""After of the person's last entry of the year: where the next entry starts."""
	return last_entry_totals(sales_person, fiscal_year)[0]


def year_to_date_employee_sales(sales_person, fiscal_year):
	"""Employee currency After of the person's last entry of the year."""
	return last_entry_totals(sales_person, fiscal_year)[1]


def last_entry_totals(sales_person, fiscal_year):
	"""(After, employee currency After) of the person's last entry of the year, else (0, 0).

	Cancelled entries count too: a cancel posts a reverse entry whose After is the total without the
	cancelled sales, so the last entry always holds the live total. One locked read of one row (index
	sales_person, fiscal_year, creation), so it is the latest committed entry even while another payment posts."""
	ledger = frappe.qb.DocType("Commission Ledger")
	rows = (
		frappe.qb.from_(ledger)
		.select(ledger.running_total_after, ledger.employee_running_total_after)
		.where(ledger.sales_person == sales_person)
		.where(ledger.fiscal_year == fiscal_year)
		.orderby(ledger.creation, order=Order.desc)
		.orderby(ledger.name, order=Order.desc)
		.limit(1)
		.for_update()
		.run()
	)
	after, employee_after = rows[0] if rows else (0.0, 0.0)
	return flt(after, 2), flt(employee_after, 2)
