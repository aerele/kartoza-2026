import frappe
from frappe.utils import getdate

from kartoza_2026.utils.target_currency import latest_rate, person_currency


class RatePrefetch:
	"""Asks for every exchange rate a sync will need, before it locks a salesperson.

	A rate can mean a call to the online provider, which must never run while a row lock is held."""

	def __init__(self, doc, entries, company_currency):
		self.doc = doc
		self.entries = entries
		self.company_currency = company_currency

	def run(self):
		for currency, date in sorted(self.pairs(), key=str):
			latest_rate(currency, self.company_currency, date)

	def pairs(self):
		found = self.entry_pairs() | self.waiting_pairs()
		return {
			(currency, date) for currency, date in found if currency and currency != self.company_currency
		}

	def entry_pairs(self):
		"""(currency, date) of every posting the document is about to make."""
		doc = self.doc
		document_date = getdate(doc.get("transaction_date") or doc.get("posting_date"))
		pairs = set()
		for entry in self.entries:
			if not entry.sales_person:
				continue
			currency = person_currency(entry.sales_person, doc.company)
			dates = {entry.date, entry.get("adjusted_on"), document_date}
			dates |= {part.get("date") for part in entry.get("parts") or []}
			pairs |= {(currency, getdate(date)) for date in dates if date}
		return pairs

	def waiting_pairs(self):
		"""(currency, date) of the rows of this document that still wait for a rate."""
		rows = frappe.get_all(
			"Commission Ledger",
			filters={
				"reference_doctype": self.doc.doctype,
				"reference_name": self.doc.name,
				"employee_exchange_rate": 0,
				"employee_currency": ("not in", ["", self.company_currency]),
			},
			fields=["employee_currency", "posting_date"],
			distinct=True,
		)
		return {(row.employee_currency, getdate(row.posting_date)) for row in rows}
