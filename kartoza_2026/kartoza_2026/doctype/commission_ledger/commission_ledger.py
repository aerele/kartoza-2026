# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from kartoza_2026.utils.ledger_status import status_of


class CommissionLedger(Document):
	@property
	def employee_net_amount(self):
		"""Net Amount (Company Currency) in employee currency at the row's rate; shown, never stored."""
		rate = flt(self.employee_exchange_rate)
		return flt(self.base_net_amount) / rate if rate else 0

	def before_insert(self):
		self.status = status_of(self)
		# the sales this row adds to the year: its share of the sale, which the commission is worked out on
		self.eligible_amount = flt(flt(self.running_total_after) - flt(self.running_total_before), 2)

	def validate(self):
		if not self.is_new():
			self.block_change()

	def on_trash(self):
		self.block_change()

	def block_change(self):
		frappe.throw(
			_("Commission Ledger entries cannot be changed. Cancel or correct the source document instead."),
			title=_("Ledger Entry Locked"),
		)


def on_doctype_update():
	frappe.db.add_index("Commission Ledger", ["reference_doctype", "reference_name"])
	frappe.db.add_index("Commission Ledger", ["sales_person", "fiscal_year"])
	# the year-to-date read takes the last entry of a person and year: one row, locked
	frappe.db.add_index("Commission Ledger", ["sales_person", "fiscal_year", "creation"])
	# the rows that wait for an exchange rate
	frappe.db.add_index("Commission Ledger", ["employee_exchange_rate", "employee_currency"])
