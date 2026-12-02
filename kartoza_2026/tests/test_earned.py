import frappe
from frappe.utils import flt, nowdate

from kartoza_2026.tests import helpers as h
from kartoza_2026.tests import payment_helpers as p
from kartoza_2026.utils.sync import sync_document


class TestEarnedOnPayment(h.CommissionTestCase):
	def setUp(self):
		super().setUp()
		self.person = h.make_sales_person()
		self.team = [(self.person, 100)]

	def rows(self, *docs):
		return [r for doc in docs for r in h.ledger(doc.name)]

	def total(self, *docs):
		return flt(sum(r.commission_amount for r in self.rows(*docs)), 2)

	def test_vat_is_not_commissioned(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 2500)], team=self.team, taxes=h.vat_rows())
		self.assertEqual(flt(invoice.grand_total), 2875)
		self.assertEqual(flt(invoice.items[0].commission_amount), 250)
		p.pay(invoice, 2875)
		self.assertEqual(self.total(invoice), 250)

	def test_foreign_invoice_paid_at_two_rates(self):
		item = h.make_item(h.make_group(), percent=5)
		invoice = h.make_invoice(
			h.make_customer("USD"), [(item, 1, 10000)], team=self.team, currency="USD", rate=17
		)
		p.pay(invoice, 4000, rate=17)
		p.pay(invoice, 6000, rate=18)
		self.assertEqual([flt(r.commission_amount, 2) for r in self.rows(invoice)], [3400, 5400])
		self.assertEqual(self.total(invoice), 8800)

	def test_advance_moves_from_order_to_invoices(self):
		hosting = h.make_item(h.make_group(), percent=10)
		training = h.make_item(h.make_group(), percent=5)
		customer = h.make_customer()
		order = h.make_order(customer, [(hosting, 1, 5000), (training, 1, 5000)], team=self.team)
		self.assertEqual(flt(order.total_commission_amount), 750)
		p.pay(order, 5000)
		self.assertEqual(self.total(order), 375)

		first = p.invoice_from_order(order, {hosting: 1}, submit=False)
		first.set_advances()
		first.save()
		self.assertEqual(flt(first.advances[0].allocated_amount), 5000)
		first.submit()
		self.assertEqual(self.total(order), 0)
		self.assertEqual(self.total(first), 500)
		self.assertEqual({r.entry_type for r in self.rows(order, first)}, {"Earned", "Advance Adjustment"})

		second = p.invoice_from_order(order, {training: 1})
		p.pay(second, 5000)
		self.assertEqual(self.total(second), 250)
		self.assertEqual(self.total(order, first, second), 750)

	def assert_cancelled_history(self, doc, entry_types):
		"""Like GL Entries: the original row and its reverse stay, both cancelled, adding up to 0."""
		history = h.ledger(doc.name, is_cancelled=1)
		self.assertEqual([r.entry_type for r in history], entry_types)
		self.assertEqual(flt(sum(r.commission_amount for r in history), 2), 0)
		self.assertEqual(history[1].reverses_entry, history[0].name)

	def test_payment_cancelled_reverses(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)], team=self.team)
		payment = p.pay(invoice, 1000)
		self.assertEqual(self.total(invoice), 100)
		payment.cancel()
		self.assertEqual(self.rows(invoice), [])
		self.assert_cancelled_history(invoice, ["Earned", "Reversal"])

	def test_unreconciled_payment_reverses(self):
		from erpnext.accounts.doctype.unreconcile_payment.unreconcile_payment import (
			create_unreconcile_doc_for_selection,
		)

		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)], team=self.team)
		payment = p.pay(invoice, 1000)
		self.assertEqual(self.total(invoice), 100)
		selection = {
			"company": h.COMPANY,
			"voucher_type": "Payment Entry",
			"voucher_no": payment.name,
			"against_voucher_type": "Sales Invoice",
			"against_voucher_no": invoice.name,
		}
		create_unreconcile_doc_for_selection(frappe.as_json([selection]))
		self.assertEqual(self.total(invoice), 0)
		self.assertEqual(self.rows(invoice)[-1].entry_type, "Reversal")
		self.assertEqual(h.ledger(invoice.name, is_cancelled=1), [])

	def test_cancelled_order_with_advance_reverses(self):
		item = h.make_item(h.make_group(), percent=10)
		order = h.make_order(h.make_customer(), [(item, 1, 1000)], team=self.team)
		payment = p.pay(order, 1000)
		self.assertEqual(self.total(order), 100)
		payment.cancel()
		self.assertEqual(self.rows(order), [])
		self.assert_cancelled_history(order, ["Earned", "Reversal"])
		order.reload().cancel()
		self.assertEqual(self.rows(order), [])

	def test_sync_twice_posts_nothing_new(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 2, 500)], team=self.team)
		p.pay(invoice, 400)
		before = len(self.rows(invoice))
		sync_document("Sales Invoice", invoice.name)
		sync_document("Sales Invoice", invoice.name)
		self.assertEqual(len(self.rows(invoice)), before)
		self.assertEqual(self.total(invoice), 40)

	def test_no_sales_team_posts_no_ledger_rows(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)])
		p.pay(invoice, 1000)
		# no salesperson, no estimate and no ledger rows
		self.assertEqual(flt(invoice.items[0].commission_amount), 0)
		self.assertEqual(self.rows(invoice), [])

	def test_foreign_advance_is_posted_at_the_payment_rate(self):
		item = h.make_item(h.make_group(), percent=5)
		order = h.make_order(
			h.make_customer("USD"), [(item, 1, 10000)], team=self.team, currency="USD", rate=17
		)
		p.pay(order, 1000, rate=17)
		row = self.rows(order)[0]
		self.assertEqual((flt(row.exchange_rate), flt(row.commission_amount, 2)), (17, 850))
		invoice = p.invoice_from_order(order, submit=False)
		invoice.set_advances()
		invoice.save()
		invoice.submit()
		moved = [r for r in self.rows(invoice) if r.entry_type == "Advance Adjustment"]
		self.assertEqual([flt(r.exchange_rate) for r in moved], [17])
		self.assertEqual(flt(moved[0].commission_amount, 2), 850)
		self.assertEqual(self.total(order), 0)

	def test_journal_entry_is_not_a_payment(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)], team=self.team)
		p.journal_payment(invoice, 1000)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)
		self.assertEqual(self.rows(invoice), [])

	def test_one_payment_for_two_invoices_earns_each_its_share(self):
		h.set_settings(factors=(1.0, 1.0))
		item = h.make_item(h.make_group(), percent=10)
		customer = h.make_customer()
		first = h.make_invoice(customer, [(item, 1, 1000)], team=self.team)
		second = h.make_invoice(customer, [(item, 1, 2000)], team=self.team)
		p.pay_many([(first, 1000), (second, 2000)])
		self.assertEqual((self.total(first), self.total(second)), (100, 200))

	def test_payment_that_is_never_matched_earns_nothing(self):
		item = h.make_item(h.make_group(), percent=10)
		customer = h.make_customer()
		invoice = h.make_invoice(customer, [(item, 1, 1000)], team=self.team)
		p.unallocated_payment(customer, 1000)
		self.assertEqual(self.rows(invoice), [])

	def test_changed_payment_rate_posts_a_correcting_row(self):
		item = h.make_item(h.make_group(), percent=5)
		invoice = h.make_invoice(
			h.make_customer("USD"), [(item, 1, 10000)], team=self.team, currency="USD", rate=17
		)
		payment = p.pay(invoice, 10000, rate=17)
		self.assertEqual(self.total(invoice), 8500)
		# the payment is restated at another rate in the Payment Ledger
		frappe.db.sql(
			"update `tabPayment Ledger Entry` set amount = amount * 18 / 17 where voucher_no = %s",
			payment.name,
		)
		sync_document("Sales Invoice", invoice.name)
		self.assertEqual(self.total(invoice), 9000)
		rows = self.rows(invoice)
		self.assertEqual([flt(r.exchange_rate) for r in rows], [17, 18])
		self.assertEqual((rows[1].earned_amount, rows[1].entry_type), (0, "Earned"))
		sync_document("Sales Invoice", invoice.name)
		self.assertEqual(len(self.rows(invoice)), 2)


class TestAdvanceInEmployeeCurrency(h.EmployeeCurrencyCase):
	"""Advances, corrections and fills of the employee amount."""

	def test_advance_moved_from_order_to_invoice_keeps_its_employee_amount(self):
		usd = self.person("USD")
		d1, d2, d3 = self.next_date(), self.next_date(), self.next_date()
		for date, rate in ((d1, 20), (d2, 10), (d3, 5)):
			h.set_exchange_rate("USD", date, rate)
		order = h.make_order(self.customer, [(self.item, 1, 1000)], team=[(usd, 100)], date=d1)
		p.pay(order, 1000, date=d2)
		self.assertEqual([flt(r.employee_commission_amount) for r in h.ledger(order.name)], [10])
		invoice = p.invoice_from_order(order, date=d3, submit=False)
		invoice.set_advances()
		invoice.save()
		invoice.submit()
		moved = [r for r in h.ledger(invoice.name) if r.entry_type == "Advance Adjustment"]
		# the payment was at 10, not the 5 of the day it moved
		self.assertEqual([flt(r.employee_commission_amount) for r in moved], [10])
		self.assertEqual(flt(sum(r.employee_commission_amount for r in h.ledger(order.name)), 2), 0)
		self.assertEqual(flt(sum(r.commission_amount for r in h.ledger(order.name)), 2), 0)

	def restate_payment(self, payment, factor):
		"""The payment is restated at another rate in the Payment Ledger."""
		frappe.db.sql(
			"update `tabPayment Ledger Entry` set amount = amount * %s where voucher_no = %s",
			(factor, payment.name),
		)

	def usd_invoice_with_payment(self, price, invoiced, paid_on):
		usd = self.person("USD")
		invoice = h.make_invoice(
			h.make_customer("USD"),
			[(self.item, 1, price)],
			team=[(usd, 100)],
			currency="USD",
			rate=17,
			date=invoiced,
		)
		return invoice, p.pay(invoice, price, date=paid_on, rate=17)

	def test_changed_payment_rate_posts_a_correcting_row_in_employee_currency(self):
		first, paid = self.next_date(), self.next_date()
		h.set_exchange_rate("USD", first, 20)
		h.set_exchange_rate("USD", paid, 10)
		invoice, payment = self.usd_invoice_with_payment(10000, first, paid)
		self.restate_payment(payment, 18 / 17)
		sync_document("Sales Invoice", invoice.name)
		rows = h.ledger(invoice.name)
		self.assertEqual([flt(r.commission_amount) for r in rows], [17000, 1000])
		# the correction keeps the ratio of the row it corrects: 1700 USD for 17000
		self.assertEqual([flt(r.employee_commission_amount) for r in rows], [1700, 100])
		self.assertEqual((rows[1].employee_currency, flt(rows[1].employee_exchange_rate)), ("USD", 10))

	def test_correcting_row_posted_without_a_rate_is_filled_by_the_ratio_of_its_group(self):
		self.stale_rates_not_allowed()
		first, paid = self.next_date(), self.next_date()
		h.set_exchange_rate("USD", first, 20)
		# ERPNext builds the Payment Entry with the rate of today
		h.set_exchange_rate("USD", nowdate(), 17)
		invoice, payment = self.usd_invoice_with_payment(1006, first, paid)
		self.restate_payment(payment, 20 / 17)
		sync_document("Sales Invoice", invoice.name)
		self.assertEqual([flt(r.employee_commission_amount) for r in h.ledger(invoice.name)], [0, 0])
		h.set_exchange_rate("USD", paid, 13)
		sync_document("Sales Invoice", invoice.name)
		rows = h.ledger(invoice.name)
		self.assertEqual([flt(r.commission_amount) for r in rows], [1710.2, 301.8])
		# 301.8 at the ratio 131.55 / 1710.2 is 23.21, at the rate of the day 13 it would be 23.22
		self.assertEqual([flt(r.employee_commission_amount) for r in rows], [131.55, 23.21])

	def test_advance_moved_while_the_rate_was_missing_is_filled_from_the_order_rows(self):
		self.stale_rates_not_allowed()
		usd = self.person("USD")
		d1, paid, d3 = self.next_date(), self.next_date(), self.next_date()
		for date, rate in ((d1, 20), (d3, 5)):
			h.set_exchange_rate("USD", date, rate)
		order = h.make_order(self.customer, [(self.item, 1, 1000)], team=[(usd, 100)], date=d1)
		p.pay(order, 1000, date=paid)
		invoice = p.invoice_from_order(order, date=d3, submit=False)
		invoice.set_advances()
		invoice.save()
		invoice.submit()
		self.assertEqual([flt(r.employee_commission_amount) for r in h.ledger(invoice.name)], [0])
		h.set_exchange_rate("USD", paid, 10)
		sync_document("Sales Order", order.name)
		sync_document("Sales Invoice", invoice.name)
		# the payment was at 10, not the 5 of the day the advance moved
		self.assertEqual([flt(r.employee_commission_amount) for r in h.ledger(invoice.name)], [10])
		orders = h.ledger(order.name)
		self.assertEqual(flt(sum(r.employee_commission_amount for r in orders), 2), 0)
		self.assertEqual(flt(sum(r.commission_amount for r in orders), 2), 0)
