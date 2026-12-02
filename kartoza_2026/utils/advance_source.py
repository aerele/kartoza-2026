import frappe
from frappe.utils import flt

from kartoza_2026.utils.ledger_rows import follow_ratio
from kartoza_2026.utils.payroll import latest_slip


class AdvanceSource:
	"""The Sales Order rows that earned an advance, which the invoice row moving it copies."""

	def __init__(self, rows):
		self.rows = rows

	@classmethod
	def of(cls, payment_name, sales_person, source_row=None):
		"""The Earned rows of the order that the payment paid for the person, and the order line if known."""
		filters = {
			"reference_doctype": "Sales Order",
			"payment_name": payment_name,
			"sales_person": sales_person,
			"entry_type": "Earned",
			"is_cancelled": 0,
		}
		if source_row:
			filters["reference_row"] = source_row
		return cls(
			frappe.get_all(
				"Commission Ledger",
				filters=filters,
				fields=[
					"multiplier",
					"fiscal_year",
					"salary_slip",
					"running_total_before",
					"running_total_after",
					"commission_amount",
					"employee_commission_amount",
					"employee_currency",
					"employee_exchange_rate",
				],
				order_by="creation asc, name asc",
			)
		)

	def copy_to(self, row):
		"""Moving an advance keeps its year (the multipliers via shares_of) and its slip when the order's row was paid."""
		row.fiscal_year = self.rows[-1].fiscal_year
		row.salary_slip = latest_slip(r.salary_slip for r in self.rows)

	def employee_for(self, multiplier, zar):
		"""(currency, rate, amount) in the ratio the order's rows of that multiplier hold, else None.

		None when the order rows hold no employee currency (earned before it existed) or no company
		currency: the row then looks up its own rate."""
		currency = self.rows[-1].employee_currency
		same = [r for r in self.rows if flt(r.multiplier, 6) == flt(multiplier, 6)] or self.rows
		found = currency and follow_ratio(
			zar,
			sum(flt(r.commission_amount) for r in same),
			sum(flt(r.employee_commission_amount) for r in same),
			same[-1].employee_exchange_rate,
		)
		return (currency, *found) if found else None
