import frappe
from frappe.utils import flt

from kartoza_2026.patches import (
	fill_employee_incentives,
	fill_employee_year_to_date,
	fill_sales_person_employee_name,
	fill_transaction_currency_commission,
	split_employee_net_total,
	use_eligible_net_for_team_totals,
)
from kartoza_2026.tests import helpers as h
from kartoza_2026.tests import payment_helpers as p
from kartoza_2026.tests.payment_helpers import invoice_from_order

TEAM_FIELDS = [
	"name",
	"employee_currency",
	"employee_exchange_rate",
	"employee_net_total",
	"employee_counted_total",
	"employee_incentives",
	"sales_net_total",
	"sales_incentives",
]
LEDGER_FIELDS = [
	"name",
	"employee_currency",
	"employee_exchange_rate",
	"employee_commission_amount",
	"employee_running_total_before",
	"employee_running_total_after",
]


class TestPatches(h.EmployeeCurrencyCase):
	"""Each patch on rows as a site from before the feature holds them, and again on its own result."""

	def setUp(self):
		super().setUp()
		self.usd, self.zar = self.person("USD"), self.person()
		self.date = self.next_date()
		h.set_exchange_rate("USD", self.date, 20)

	def order(self, person, amount=1000):
		return h.make_order(self.customer, [(self.item, 1, amount)], team=[(person, 100)], date=self.date)

	def team_rows(self, doc):
		return frappe.get_all("Sales Team", filters={"parent": doc.name}, fields=TEAM_FIELDS)

	def ledger_rows(self, *docs):
		rows = []
		for doc in docs:
			rows += frappe.get_all(
				"Commission Ledger",
				filters={"reference_name": doc.name},
				fields=LEDGER_FIELDS,
				order_by="creation asc, name asc",
			)
		return rows

	def run_twice(self, patch, read):
		patch.execute()
		first = read()
		patch.execute()
		self.assertEqual(read(), first)
		return first

	def test_split_employee_net_total_moves_what_the_target_counts_and_runs_again_safely(self):
		order = self.order(self.usd)
		invoice = invoice_from_order(order, date=self.date)
		# as saved before: Employee Net Total held what the target counts, the new field did not exist
		frappe.db.set_value("Sales Team", {"parent": order.name}, "employee_counted_total", 0)
		frappe.db.set_value(
			"Sales Team", {"parent": invoice.name}, {"employee_counted_total": 0, "employee_net_total": 0}
		)
		both = lambda: self.team_rows(order) + self.team_rows(invoice)  # noqa: E731
		rows = self.run_twice(split_employee_net_total, both)
		of_order, of_invoice = rows[0], rows[1]
		self.assertEqual((flt(of_order.employee_net_total), flt(of_order.employee_counted_total)), (50, 50))
		# the invoice shows its own net at its own rate; its lines are counted on the order
		self.assertEqual(
			(flt(of_invoice.employee_net_total), flt(of_invoice.employee_counted_total)), (50, 0)
		)

	def test_split_employee_net_total_leaves_an_invoice_saved_with_the_new_code_alone(self):
		invoice = invoice_from_order(self.order(self.usd), date=self.date)
		before = self.team_rows(invoice)
		self.assertEqual(flt(before[0].employee_counted_total), 0)
		self.assertEqual(self.run_twice(split_employee_net_total, lambda: self.team_rows(invoice)), before)

	def test_fill_employee_incentives_works_from_the_commission_and_the_rate(self):
		order = self.order(self.usd)
		frappe.db.set_value("Sales Team", {"parent": order.name}, "employee_incentives", 0)
		row = self.run_twice(fill_employee_incentives, lambda: self.team_rows(order))[0]
		self.assertEqual(flt(row.employee_incentives, 2), 5)

	def test_fill_transaction_currency_commission_works_from_the_document(self):
		order = self.order(self.usd)
		frappe.db.set_value(
			"Sales Team", {"parent": order.name}, {"sales_net_total": 0, "sales_incentives": 0}
		)
		row = self.run_twice(fill_transaction_currency_commission, lambda: self.team_rows(order))[0]
		self.assertEqual((flt(row.sales_net_total), flt(row.sales_incentives)), (1000, 100))

	def test_fill_employee_year_to_date_gives_old_company_currency_rows_rate_one_and_builds_the_chain(self):
		zar_invoice = h.make_invoice(
			self.customer, [(self.item, 1, 1000)], team=[(self.zar, 100)], date=self.date
		)
		usd_invoice = h.make_invoice(
			self.customer, [(self.item, 1, 1000)], team=[(self.usd, 100)], date=self.date
		)
		for invoice in (zar_invoice, usd_invoice):
			p.pay(invoice, 500, date=self.date)
			p.pay(invoice, 500, date=self.date)
		legacy = {
			"employee_currency": None,
			"employee_exchange_rate": 0,
			"employee_commission_amount": 0,
			"employee_running_total_before": 0,
			"employee_running_total_after": 0,
		}
		for invoice in (zar_invoice, usd_invoice):
			frappe.db.set_value("Commission Ledger", {"reference_name": invoice.name}, legacy)
		rows = self.run_twice(
			fill_employee_year_to_date, lambda: self.ledger_rows(zar_invoice) + self.ledger_rows(usd_invoice)
		)
		first, second, usd_first, usd_second = rows
		zar = frappe.get_all(
			"Commission Ledger",
			filters={"reference_name": zar_invoice.name},
			fields=["commission_amount", "running_total_before", "running_total_after"],
			order_by="creation asc, name asc",
		)
		self.assertEqual((first.employee_currency, flt(first.employee_exchange_rate)), ("ZAR", 1))
		self.assertEqual(flt(first.employee_commission_amount), flt(zar[0].commission_amount))
		self.assertEqual(
			(flt(second.employee_running_total_before), flt(second.employee_running_total_after)),
			(flt(zar[1].running_total_before), flt(zar[1].running_total_after)),
		)
		# a legacy row of a salesperson paid in another currency has no rate to work with
		for row in (usd_first, usd_second):
			self.assertFalse(row.employee_currency)
			self.assertEqual((flt(row.employee_exchange_rate), flt(row.employee_commission_amount)), (0, 0))
			self.assertEqual(flt(row.employee_running_total_after), 0)

	def test_fill_sales_person_employee_name_gives_every_salesperson_its_employee_name_and_runs_again_safely(
		self,
	):
		names = lambda: frappe.get_all(  # noqa: E731
			"Sales Person", filters={"name": ("in", [self.usd, self.zar])}, fields=["name", "employee_name"]
		)
		frappe.db.set_value("Sales Person", {"name": ("in", [self.usd, self.zar])}, "employee_name", None)
		rows = self.run_twice(fill_sales_person_employee_name, names)
		for row in rows:
			employee = frappe.db.get_value("Sales Person", row.name, "employee")
			self.assertEqual(row.employee_name, frappe.db.get_value("Employee", employee, "employee_name"))

	def test_use_eligible_net_for_team_totals_counts_only_lines_that_grant_commission(self):
		plain = h.make_item(self.group, grant=0)
		order = h.make_order(
			self.customer, [(self.item, 1, 1000), (plain, 1, 500)], team=[(self.usd, 100)], date=self.date
		)
		# as saved before: the net of every line
		frappe.db.set_value(
			"Sales Team",
			{"parent": order.name},
			{"sales_net_total": 1500, "employee_net_total": 75, "employee_counted_total": 75},
		)
		row = self.run_twice(use_eligible_net_for_team_totals, lambda: self.team_rows(order))[0]
		self.assertEqual((flt(row.sales_net_total), flt(row.employee_net_total)), (1000, 50))
		# what the target counts and the commission are not touched
		self.assertEqual((flt(row.employee_counted_total), flt(row.employee_incentives)), (75, 5))

	def test_use_eligible_net_for_team_totals_leaves_a_row_without_a_rate_unstamped(self):
		order = self.order(self.zar)
		frappe.db.set_value(
			"Sales Team", {"parent": order.name}, {"employee_exchange_rate": 0, "employee_net_total": 7}
		)
		row = self.run_twice(use_eligible_net_for_team_totals, lambda: self.team_rows(order))[0]
		self.assertEqual((flt(row.sales_net_total), flt(row.employee_net_total)), (1000, 7))
