import frappe
from frappe import _
from frappe.utils import flt

from kartoza_2026.utils.line_fields import line_multiplier, plain_amount
from kartoza_2026.utils.rates import person_ratio
from kartoza_2026.utils.target_currency import employee_rate, pays_in_company_currency, person_currency
from kartoza_2026.utils.target_estimate import TargetMultipliers
from kartoza_2026.utils.target_sales import counted_net, document_date


def validate_sales_person_not_group(doc, method=None):
	"""Customer / Sales Order / Sales Invoice: a Sales Team row must name a salesperson, not a group."""
	for row in doc.get("sales_team") or []:
		if frappe.db.get_value("Sales Person", row.sales_person, "is_group"):
			message = _(
				"Row {0}: Sales Person <b>{1}</b> is a group. Select a salesperson under that group instead."
			)
			frappe.throw(message.format(row.idx, row.sales_person), title=_("Group Sales Person"))


def validate_sales_person_employee(doc, method=None):
	"""Sales Order / Sales Invoice: the commission is paid to the Employee of every salesperson."""
	validate_sales_person_not_group(doc)
	for row in doc.get("sales_team") or []:
		if not frappe.db.get_value("Sales Person", row.sales_person, "employee"):
			message = _(
				"Sales Person <b>{0}</b> has no Employee. Link the Employee on the Sales Person before saving."
			)
			frappe.throw(message.format(row.sales_person), title=_("Employee Missing"))


def sales_team(doc):
	"""(sales person, allocated %) per Sales Team row. No row means nothing is posted."""
	rows = doc.get("sales_team") or []
	return [(row.sales_person, flt(row.allocated_percentage)) for row in rows]


def incentives_by_person(doc, multipliers=None):
	"""Incentive per Sales Team row: line commission times allocated %, own rate share and target multiplier."""
	multipliers = multipliers or TargetMultipliers(doc)
	return [
		flt(
			sum(
				plain_amount(line, base=True)
				* flt(row.allocated_percentage)
				/ 100
				* person_ratio(line, row.sales_person)
				* person_factor(doc, line, row.sales_person, multipliers)
				for line in doc.items
			),
			row.precision("incentives"),
		)
		# a row whose salesperson was cleared earns nothing
		if row.sales_person
		else 0.0
		for row in doc.get("sales_team") or []
	]


def person_factor(doc, line, sales_person, multipliers):
	"""A return follows the multiplier of the invoice line it takes back, anything else the person's own."""
	if doc.get("is_return"):
		return line_multiplier(line)
	return multipliers.for_person(sales_person, line)


def set_incentives(doc, multipliers=None):
	"""Replace ERPNext's incentives with the commission this app works out per salesperson."""
	rate = flt(doc.get("conversion_rate")) or 1
	net = eligible_net(doc, base=False)
	base_net = eligible_net(doc)
	for row, incentives in zip(
		doc.get("sales_team") or [], incentives_by_person(doc, multipliers), strict=True
	):
		row.incentives = incentives
		# a row without a salesperson has no share until one is chosen
		share = flt(row.allocated_percentage) / 100 if row.sales_person else 0.0
		# ERPNext's contribution: the lines that grant commission, times the row's share
		row.allocated_amount = flt(base_net * share, row.precision("allocated_amount"))
		# the same figures in the currency of the order or invoice
		row.sales_net_total = net * share
		row.sales_incentives = flt(incentives) / rate


def preview_employee_amounts(doc):
	"""Form preview: employee figures at the rate the form holds (a rate of 0 shows 0)."""
	eligible = eligible_net(doc)
	for row in doc.get("sales_team") or []:
		rate = flt(row.employee_exchange_rate)
		share = flt(row.allocated_percentage) / 100 / rate if rate > 0 else 0
		row.employee_net_total = eligible * share
		row.employee_incentives = flt(row.incentives) / rate if rate > 0 else 0


def stamp_team(doc, after_submit=False):
	"""Employee currency, rate at the document date and net total of every Sales Team row (orders and invoices)."""
	before = doc.get_doc_before_save() if after_submit else None
	earlier = {row.name: row for row in (before.get("sales_team") if before else None) or []}
	net = (eligible_net(doc), counted_net(doc, raw_returns=True))
	for row in doc.get("sales_team") or []:
		if not row.sales_person:
			clear_stamp(row)
		elif not after_submit:
			set_stamp(row, *row_rate(doc, row), net)
		else:
			restamp(doc, row, earlier.get(row.name), net)


def restamp(doc, row, old, net):
	"""After submit a row keeps its currency and rate. A new row or a changed person gets a new stamp."""
	if not old or old.sales_person != row.sales_person:
		return set_stamp(row, *doc_rate(doc, row.sales_person), net)
	if flt(old.employee_exchange_rate) > 0:
		return set_stamp(row, old.employee_currency, flt(old.employee_exchange_rate), net)
	# saved before the employee currency existed: stays unstamped
	clear_stamp(row)


def set_stamp(row, currency, rate, net):
	"""Currency and rate of the row, its share of the document net, of the counted net and its commission."""
	eligible, counted = net
	share = flt(row.allocated_percentage) / 100 / rate
	row.employee_currency = currency
	row.employee_exchange_rate = rate
	row.employee_net_total = eligible * share
	row.employee_counted_total = counted * share
	# Incentives (company currency) are worked out before the stamp
	row.employee_incentives = flt(row.incentives) / rate


def clear_stamp(row):
	row.employee_currency, row.employee_exchange_rate = None, 0
	row.employee_net_total = row.employee_counted_total = row.employee_incentives = 0
	row.employee_rate_by_user = 0


def eligible_net(doc, base=True):
	"""Net of the lines that grant commission (ERPNext's eligible amount), in company or document currency."""
	field = "base_net_amount" if base else "net_amount"
	return sum(flt(r.get(field)) for r in doc.get("items") or [] if r.get("grant_commission"))


def document_net(doc):
	"""Net of all the lines in company currency (a return is negative)."""
	return sum(flt(r.get("base_net_amount")) for r in doc.get("items") or [])


def row_rate(doc, row):
	"""(employee currency, rate) of a draft's row: the rate the user typed, else the one of the document date."""
	typed = row.get("employee_rate_by_user") and flt(row.employee_exchange_rate) > 0
	if typed and not pays_in_company_currency(row.sales_person, doc.get("company")):
		return person_currency(row.sales_person, doc.get("company")), flt(row.employee_exchange_rate)
	row.employee_rate_by_user = 0
	return doc_rate(doc, row.sales_person)


def doc_rate(doc, sales_person):
	"""(employee currency, rate) of the person at the date of the order or invoice. Stops the save without one."""
	return employee_rate(sales_person, doc.get("company"), document_date(doc))
