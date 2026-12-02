import json

import frappe
from erpnext import get_company_currency
from erpnext.accounts.utils import get_fiscal_year
from frappe.query_builder.functions import Coalesce, Sum
from frappe.utils import flt, getdate, now_datetime

from kartoza_2026.utils.escalator import annual_target, split_at_target
from kartoza_2026.utils.target_currency import employee_rate, pays_in_company_currency, person_currency

SPLIT_FIELD = "commission_target_split"
NO_SPLIT = [(1.0, 1.0)]


def freeze_split(doc, method=None):
	"""Sales Order / Sales Invoice before_submit: keep the x1 / escalator split of each salesperson."""
	if doc.get("is_return"):
		return
	people = dict.fromkeys(r.sales_person for r in doc.get("sales_team") or [] if r.sales_person)
	doc.set(SPLIT_FIELD, json.dumps({person: document_split(doc, person) for person in people}))


def stored_split(doc, sales_person):
	"""The split frozen on a submitted document, or None when it has none (submitted before the field)."""
	return read_split(doc.get(SPLIT_FIELD), sales_person)


def order_split(sales_order, sales_person):
	"""The split of a Sales Order, which its invoice lines and advances follow."""
	split = read_split(frappe.db.get_value("Sales Order", sales_order, SPLIT_FIELD), sales_person)
	if split is None:
		split = document_split(frappe.get_doc("Sales Order", sales_order), sales_person, throw=False)
	return split


def read_split(value, sales_person):
	if not value:
		return None
	parts = json.loads(value).get(sales_person)
	if not parts:
		return NO_SPLIT
	return [(flt(multiplier), flt(share)) for multiplier, share in parts]


def document_split(doc, sales_person, throw=True):
	"""(multiplier, share) of the document's sales: within the annual target at 1, above it at the escalator.

	A missing exchange rate stops the save when throw is set. Otherwise it is logged and nothing escalates."""
	year = fiscal_year(doc)
	multiplier = flt(frappe.get_cached_doc("Commission Settings").escalator_multiplier) or 1.0
	if not year or not sales_person or multiplier == 1:
		return NO_SPLIT
	company, date = doc.get("company"), document_date(doc)
	reference = (doc.doctype, doc.name) if doc.name else None
	target = annual_target(sales_person, year[0], company, date, throw, reference)
	if not target:
		return NO_SPLIT
	rate = typed_rate(doc, sales_person) or employee_rate(sales_person, company, date, throw, reference)[1]
	if not rate:
		return NO_SPLIT
	before = sales_before(doc, sales_person, year, rate)
	parts = split_at_target(before, document_sales(doc, sales_person, rate), target, multiplier)
	total = sum(amount for _m, amount in parts)
	if total <= 0:
		return [(parts[0][0], 1.0)]
	return [(m, amount / total) for m, amount in parts]


def typed_rate(doc, sales_person):
	"""Employee Exchange Rate the user typed on the person's row, until the split is frozen, or 0."""
	# Frappe sets docstatus 1 before validate on submit, so the split is not frozen yet at that moment
	if doc.docstatus != 0 and doc.get(SPLIT_FIELD):
		return 0
	if pays_in_company_currency(sales_person, doc.get("company")):
		return 0
	for row in doc.get("sales_team") or []:
		if row.sales_person == sales_person and row.get("employee_rate_by_user"):
			return flt(row.employee_exchange_rate)
	return 0


def document_sales(doc, sales_person, rate):
	"""Net sales the document counts towards the person's annual target, in the person's employee currency."""
	percent = sum(
		flt(r.allocated_percentage) for r in doc.get("sales_team") or [] if r.sales_person == sales_person
	)
	return counted_net(doc) * percent / 100 / rate


def counted_net(doc, raw_returns=False):
	"""Net of the lines the document counts, in company currency. A return counts raw when asked."""
	lines = doc.get("items") or []
	if doc.get("is_return") and not raw_returns and not credit_notes_count():
		lines = []
	elif doc.doctype == "Sales Invoice" and not doc.get("is_return"):
		# invoice lines made from an order are counted on that order
		lines = [r for r in lines if not r.get("sales_order")]
	return sum(flt(r.get("base_net_amount")) for r in lines)


def sales_before(doc, sales_person, year, rate):
	"""Net sales in employee currency of the person's submitted orders and invoices before the document."""
	date = getdate(document_date(doc))
	creation = doc.get("creation") or now_datetime()
	window = (year[1], date, creation, doc.name or "")
	company = doc.get("company")
	currency = person_currency(sales_person, company)
	total = stamped_sales(sales_person, window, currency, rate)
	if currency == get_company_currency(company):
		# records from before the employee currency existed are in company currency
		total += unstamped_sales(sales_person, window)
	return flt(total, 2)


def stamped_sales(sales_person, window, currency, rate):
	"""Stamped Sales Team rows in employee currency, other currencies converted at today's rate."""
	total = 0.0
	for row_currency, net, in_company in stamped_orders(sales_person, window) + stamped_invoices(
		sales_person, window
	):
		total += flt(net) if row_currency == currency else flt(in_company) / rate
	return total


def stamped_orders(sales_person, window):
	order, team = frappe.qb.DocType("Sales Order"), frappe.qb.DocType("Sales Team")
	query = (
		frappe.qb.from_(order)
		.join(team)
		.on((team.parent == order.name) & (team.parenttype == "Sales Order"))
		.where(order.docstatus == 1)
	)
	return stamped_rows(earlier(query, order, order.transaction_date, window), team, sales_person)


def stamped_invoices(sales_person, window):
	invoice, team = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Sales Team")
	query = (
		frappe.qb.from_(invoice)
		.join(team)
		.on((team.parent == invoice.name) & (team.parenttype == "Sales Invoice"))
		.where(invoice.docstatus == 1)
	)
	if not credit_notes_count():
		query = query.where(invoice.is_return == 0)
	return stamped_rows(earlier(query, invoice, invoice.posting_date, window), team, sales_person)


def stamped_rows(query, team, sales_person):
	"""(currency, net total, net total in company currency) of the person's stamped rows per currency."""
	return (
		query.select(
			team.employee_currency,
			Sum(team.employee_counted_total),
			Sum(team.employee_counted_total * team.employee_exchange_rate),
		)
		.where(team.sales_person == sales_person)
		.where(team.employee_exchange_rate > 0)
		.groupby(team.employee_currency)
		.run()
	)


def unstamped_sales(sales_person, window):
	"""Company currency sales of submitted records saved before the employee currency existed."""
	total = order_sales(sales_person, window) + invoice_sales(sales_person, window)
	if credit_notes_count():
		total += return_sales(sales_person, window)
	return total


def order_sales(sales_person, window):
	order, team = frappe.qb.DocType("Sales Order"), frappe.qb.DocType("Sales Team")
	query = (
		frappe.qb.from_(order)
		.join(team)
		.on((team.parent == order.name) & (team.parenttype == "Sales Order"))
		.select(Sum(order.base_net_total * team.allocated_percentage / 100))
		.where(order.docstatus == 1)
		.where(team.sales_person == sales_person)
		.where(team.employee_exchange_rate == 0)
	)
	return total_of(earlier(query, order, order.transaction_date, window))


def invoice_sales(sales_person, window):
	invoice, item = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Sales Invoice Item")
	team = frappe.qb.DocType("Sales Team")
	query = (
		frappe.qb.from_(invoice)
		.join(item)
		.on(item.parent == invoice.name)
		.join(team)
		.on((team.parent == invoice.name) & (team.parenttype == "Sales Invoice"))
		.select(Sum(item.base_net_amount * team.allocated_percentage / 100))
		.where(invoice.docstatus == 1)
		.where(invoice.is_return == 0)
		.where(Coalesce(item.sales_order, "") == "")
		.where(team.sales_person == sales_person)
		.where(team.employee_exchange_rate == 0)
	)
	return total_of(earlier(query, invoice, invoice.posting_date, window))


def return_sales(sales_person, window):
	invoice, team = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Sales Team")
	query = (
		frappe.qb.from_(invoice)
		.join(team)
		.on((team.parent == invoice.name) & (team.parenttype == "Sales Invoice"))
		.select(Sum(invoice.base_net_total * team.allocated_percentage / 100))
		.where(invoice.docstatus == 1)
		.where(invoice.is_return == 1)
		.where(team.sales_person == sales_person)
		.where(team.employee_exchange_rate == 0)
	)
	return total_of(earlier(query, invoice, invoice.posting_date, window))


def earlier(query, table, date_field, window):
	"""Documents of the fiscal year dated before the document, or on its date and created before it."""
	start, date, creation, name = window
	return (
		query.where(date_field >= start)
		.where((date_field < date) | ((date_field == date) & (table.creation < creation)))
		.where(table.name != name)
	)


def total_of(query):
	result = query.run()
	return flt(result[0][0] if result else 0)


def fiscal_year(doc):
	"""(name, start date) of the document's fiscal year, or None when its date has none."""
	try:
		year = get_fiscal_year(getdate(document_date(doc)), company=doc.get("company"))
	except frappe.ValidationError:
		return None
	return (year[0], year[1])


def document_date(doc):
	return doc.get("transaction_date") or doc.get("posting_date")


def credit_notes_count():
	return bool(frappe.get_cached_doc("Commission Settings").include_commission_for_credit_note)


class DocumentSplits:
	"""The split a document's payments follow: its own, or its order's for invoice lines made from one."""

	def __init__(self, doctype, name):
		self.doctype = doctype
		self.name = name
		self.doc = None
		self.cache = {}

	def shares(self, entry):
		if not entry.sales_person:
			return NO_SPLIT
		order = self.order_of(entry)
		key = (order, entry.sales_person)
		if key not in self.cache:
			self.cache[key] = (
				order_split(order, entry.sales_person) if order else self.own(entry.sales_person)
			)
		return self.cache[key]

	def own(self, sales_person):
		if self.doc is None:
			self.doc = frappe.get_doc(self.doctype, self.name)
		split = stored_split(self.doc, sales_person)
		return document_split(self.doc, sales_person, throw=False) if split is None else split

	def order_of(self, entry):
		if self.doctype != "Sales Invoice" or not entry.get("source_row"):
			return None
		return frappe.db.get_value("Sales Order Item", entry.source_row, "parent")
