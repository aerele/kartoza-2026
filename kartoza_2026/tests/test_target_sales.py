import json

import frappe
from erpnext.accounts.utils import get_fiscal_year
from erpnext.controllers.accounts_controller import update_child_qty_rate
from erpnext.setup.utils import get_exchange_rate
from frappe.utils import add_days, flt, fmt_money, getdate

from kartoza_2026.tests import helpers as h
from kartoza_2026.tests import payment_helpers as p
from kartoza_2026.utils.line_fields import line_multiplier
from kartoza_2026.utils.preview import get_line_commission
from kartoza_2026.utils.target_currency import (
	fill_existing_sales_persons,
	fill_target_currency,
	get_employee_rate,
	latest_rate,
	miss_key,
)


class TestTargetSales(h.CommissionTestCase):
	"""The annual target counts the person's submitted orders and invoices, not the money received."""

	def setUp(self):
		super().setUp()
		h.set_settings(factors=(1.0, 1.0))
		self.person = h.make_sales_person()
		self.team = [(self.person, 100)]
		self.group = h.make_group()
		self.customer = h.make_customer()
		self.item = h.make_item(self.group, percent=10)
		self.day = 0

	def next_date(self):
		self.day += 1
		return add_days(h.date_in(0, "04-01"), self.day)

	def target(self, amount):
		h.set_target(self.person, h.fiscal_year_of(h.date_in(0, "04-01")), amount)

	def order(self, amount, date=None, submit=True):
		return h.make_order(
			self.customer,
			[(self.item, 1, amount)],
			team=self.team,
			date=date or self.next_date(),
			submit=submit,
		)

	def multipliers(self, rows):
		return [(flt(r.multiplier), flt(r.commission_amount)) for r in rows]

	def test_commission_is_worked_out_once_a_salesperson_is_added(self):
		self.target(1000)
		self.order(1000)
		draft = h.make_order(self.customer, [(self.item, 1, 500)], date=self.next_date(), submit=False)
		line = draft.items[0]
		# classification, % and factor show at once; the amount waits for the salesperson
		self.assertEqual(
			(line.commission_classification, flt(line.commission_percent), flt(line.commission_factor)),
			("Renewal", 10, 1),
		)
		self.assertEqual((flt(line.commission_amount), line.target_multiplier), (0, ""))
		self.assertEqual(flt(draft.total_commission_amount), 0)
		draft.append("sales_team", {"sales_person": self.person, "allocated_percentage": 100})
		draft.save()
		line = draft.items[0]
		self.assertEqual((line.target_multiplier, flt(line.commission_amount)), ("1.5", 75))
		self.assertEqual(flt(draft.sales_team[0].incentives), 75)

	def test_unpaid_submitted_order_counts_towards_the_target(self):
		self.target(1000)
		self.order(1000)
		second = self.order(500)
		self.assertEqual(line_multiplier(second.items[0]), 1.5)
		self.assertEqual(flt(second.items[0].commission_amount), 75)

	def test_deleted_draft_does_not_count(self):
		self.target(1000)
		draft = self.order(5000, submit=False)
		frappe.delete_doc("Sales Order", draft.name, ignore_permissions=True)
		order = self.order(500)
		self.assertEqual(line_multiplier(order.items[0]), 1)
		self.assertEqual(order.items[0].target_multiplier, "1")

	def test_split_is_frozen_when_the_order_is_submitted(self):
		self.target(1000)
		self.order(800)
		order = self.order(400)
		self.assertEqual(order.items[0].target_multiplier, f"1 ({money(200)}), 1.5 ({money(200)})")
		person = frappe.get_doc("Sales Person", self.person)
		person.targets[0].target_amount = 5000
		person.save(ignore_permissions=True)
		p.pay(order, 400, date=order.transaction_date)
		# the target changed after the order was submitted: its payment keeps the split it had then
		self.assertEqual(self.multipliers(h.ledger(order.name)), [(1, 20), (1.5, 30)])
		later = self.order(400)
		self.assertEqual(later.items[0].target_multiplier, "1")

	def test_back_dated_order_does_not_change_a_submitted_order(self):
		self.target(1000)
		first = self.order(800, date=add_days(h.date_in(0, "04-01"), 10))
		back_dated = self.order(800, date=add_days(h.date_in(0, "04-01"), 5))
		self.assertEqual(line_multiplier(back_dated.items[0]), 1)
		p.pay(first, 800, date=first.transaction_date)
		self.assertEqual(self.multipliers(h.ledger(first.name)), [(1, 80)])
		after_both = self.order(500, date=add_days(h.date_in(0, "04-01"), 11))
		self.assertEqual(line_multiplier(after_both.items[0]), 1.5)

	def test_invoice_made_from_an_order_is_not_counted_twice(self):
		self.target(1000)
		order = self.order(800)
		p.invoice_from_order(order, date=self.next_date())
		later = self.order(300)
		# 800 counted once: 200 left within the target, 100 above it
		self.assertEqual(later.items[0].target_multiplier, f"1 ({money(200)}), 1.5 ({money(100)})")

	def test_invoice_lines_from_an_order_follow_the_order_split(self):
		self.target(1000)
		self.order(800)
		order = self.order(400)
		self.order(2000)
		invoice = p.invoice_from_order(order, date=self.next_date())
		self.assertEqual(invoice.items[0].target_multiplier, order.items[0].target_multiplier)
		self.assertEqual(flt(invoice.items[0].commission_amount), flt(order.items[0].commission_amount))
		p.pay(invoice, 400, date=invoice.posting_date)
		self.assertEqual(self.multipliers(h.ledger(invoice.name)), [(1, 20), (1.5, 30)])

	def test_invoice_without_an_order_counts_only_its_own_lines(self):
		self.target(1000)
		order = self.order(600)
		invoice = p.invoice_from_order(order, date=self.next_date(), submit=False)
		invoice.append("items", {**h.item_rows([(self.item, 1, 300)])[0]})
		invoice.save()
		invoice.submit()
		later = self.order(300)
		# 600 from the order plus the invoice's own 300 line: 100 left within the target
		self.assertEqual(later.items[0].target_multiplier, f"1 ({money(100)}), 1.5 ({money(200)})")

	def test_credit_note_counts_only_when_the_setting_is_ticked(self):
		self.target(1000)
		invoice = h.make_invoice(self.customer, [(self.item, 2, 600)], team=self.team, date=self.next_date())
		p.make_credit_note(invoice, {0: 1}, date=self.next_date())
		h.set_settings(include_commission_for_credit_note=1)
		self.assertEqual(line_multiplier(self.order(200, submit=False).items[0]), 1)
		h.set_settings(include_commission_for_credit_note=0)
		self.assertEqual(line_multiplier(self.order(200, submit=False).items[0]), 1.5)

	def test_credit_note_is_counted_once_when_the_setting_is_ticked(self):
		self.target(1000)
		invoice = h.make_invoice(self.customer, [(self.item, 2, 600)], team=self.team, date=self.next_date())
		p.make_credit_note(invoice, {0: 1}, date=self.next_date())
		h.set_settings(include_commission_for_credit_note=1)
		# 1200 sold and 600 taken back: 400 left within the target, never 1000 from a note counted twice
		later = self.order(500, submit=False)
		self.assertEqual(later.items[0].target_multiplier, f"1 ({money(400)}), 1.5 ({money(100)})")

	def test_target_in_another_currency_is_converted_on_the_document_date(self):
		first, second, third = self.next_date(), self.next_date(), self.next_date()
		h.set_exchange_rate("USD", first, 20)
		h.set_exchange_rate("USD", third, 10)
		# 50 USD is 1000 ZAR at 20
		h.set_target(self.person, h.fiscal_year_of(first), 50, currency="USD")
		self.order(1000, date=first)
		self.assertEqual(line_multiplier(self.order(500, date=second).items[0]), 1.5)
		# at 10 the target is 500 ZAR, already passed on the third day
		self.assertEqual(line_multiplier(self.order(100, date=third, submit=False).items[0]), 1.5)
		h.set_exchange_rate("USD", third, 40)
		# at 40 the target is 2000 ZAR: 1500 sold, 500 room left
		later = self.order(600, date=third)
		self.assertEqual(later.items[0].target_multiplier, f"1 ({money(500)}), 1.5 ({money(100)})")

	def test_target_without_an_exchange_rate_stops_the_save(self):
		frappe.db.set_single_value("Currency Exchange Settings", "disabled", 1)
		self.addCleanup(frappe.db.set_single_value, "Currency Exchange Settings", "disabled", 0)
		date = self.next_date()
		h.set_target(self.person, h.fiscal_year_of(date), 50, currency="EUR")
		with self.assertRaisesRegex(frappe.ValidationError, "no exchange rate from EUR to ZAR"):
			self.order(500, date=date)

	def test_target_currency_is_filled_from_the_payroll_bank_account_and_stays_editable(self):
		if not frappe.get_meta("Employee").has_field("payroll_payable_account"):
			self.skipTest("the kartoza app adds Payroll Payable Bank Account")
		employee = frappe.db.get_value("Sales Person", self.person, "employee")
		h.set_payroll_bank_account(employee, "USD")
		year = h.fiscal_year_of(self.next_date())
		person = h.set_target(self.person, year, 50)
		self.assertEqual(person.targets[0].target_currency, "USD")
		person.targets[0].target_currency = "EUR"
		person.save(ignore_permissions=True)
		self.assertEqual(frappe.get_doc("Sales Person", self.person).targets[0].target_currency, "EUR")
		# a new bank account of the same Employee leaves the rows already set alone
		h.set_payroll_bank_account(employee, "GBP" if frappe.db.exists("Currency", "GBP") else "USD")
		person = frappe.get_doc("Sales Person", self.person)
		person.save(ignore_permissions=True)
		self.assertEqual(person.targets[0].target_currency, "EUR")

	def test_changing_the_employee_sets_every_target_row_to_the_new_currency(self):
		if not frappe.get_meta("Employee").has_field("payroll_payable_account"):
			self.skipTest("the kartoza app adds Payroll Payable Bank Account")
		h.set_payroll_bank_account(frappe.db.get_value("Sales Person", self.person, "employee"), "USD")
		person = h.set_target(self.person, h.fiscal_year_of(self.next_date()), 50)
		self.assertEqual(person.targets[0].target_currency, "USD")
		other = h.make_employee()
		h.set_payroll_bank_account(other, "EUR")
		person.employee = other
		person.save(ignore_permissions=True)
		self.assertEqual(person.targets[0].target_currency, "EUR")

	def test_employee_without_a_payroll_bank_account_is_paid_in_the_company_currency(self):
		person = h.set_target(self.person, h.fiscal_year_of(self.next_date()), 50)
		self.assertEqual(person.targets[0].target_currency, "ZAR")

	def test_migrate_fills_sales_persons_saved_before_the_field(self):
		if not frappe.get_meta("Employee").has_field("payroll_payable_account"):
			self.skipTest("the kartoza app adds Payroll Payable Bank Account")
		h.set_target(self.person, h.fiscal_year_of(self.next_date()), 50)
		employee = frappe.db.get_value("Sales Person", self.person, "employee")
		h.set_payroll_bank_account(employee, "USD")
		# as saved before the feature: nothing filled
		frappe.db.set_value("Target Detail", {"parent": self.person}, "target_currency", None)
		fill_existing_sales_persons()
		person = frappe.get_doc("Sales Person", self.person)
		self.assertEqual(person.targets[0].target_currency, "USD")

	def test_migrate_removes_the_old_payroll_currency_field(self):
		self.assertFalse(frappe.get_meta("Sales Person").has_field("payroll_currency"))


class TestEmployeeCurrency(h.EmployeeCurrencyCase):
	"""The target and the sales counted against it are in the employee currency."""

	def order(self, person, amount, date=None, submit=True, team=None):
		return h.make_order(
			self.customer,
			[(self.item, 1, amount)],
			team=team or [(person, 100)],
			date=date or self.next_date(),
			submit=submit,
		)

	def stamp(self, doc, index=0):
		row = frappe.get_doc(doc.doctype, doc.name).sales_team[index]
		return (row.employee_currency, flt(row.employee_exchange_rate, 9), flt(row.employee_net_total, 2))

	def multiplier(self, order):
		return order.items[0].target_multiplier

	def unstamp(self, doc):
		"""As saved before the feature: the stamp columns hold their defaults."""
		frappe.db.set_value(
			"Sales Team",
			{"parent": doc.name},
			{
				"employee_currency": None,
				"employee_exchange_rate": 0,
				"employee_net_total": 0,
				"employee_counted_total": 0,
				"employee_incentives": 0,
			},
		)

	def test_zar_salesperson_is_stamped_at_rate_one_without_any_exchange_rate(self):
		person = self.person()
		order = self.order(person, 1000)
		self.assertEqual(self.stamp(order), ("ZAR", 1, 1000))

	def test_duplicated_order_starts_unstamped_and_is_stamped_at_its_own_date(self):
		person = self.person("USD")
		first, second = self.next_date(), self.next_date()
		h.set_exchange_rate("USD", first, 20)
		h.set_exchange_rate("USD", second, 10)
		order = self.order(person, 1000, date=first)
		copy = frappe.copy_doc(frappe.get_doc("Sales Order", order.name), ignore_no_copy=False)
		copy.docstatus = 0
		copy.transaction_date = second
		copy.delivery_date = add_days(second, 30)
		self.assertFalse(copy.sales_team[0].employee_exchange_rate)
		copy.insert(ignore_permissions=True)
		self.assertEqual(self.stamp(copy), ("USD", 10, 100))

	def test_split_of_an_unstamped_order_without_a_rate_never_stops_the_ledger(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_target(person, self.year, 50)
		order = self.order(person, 1000, date=date)
		# as submitted before the feature: no frozen split, no stamp
		frappe.db.set_value("Sales Order", order.name, "commission_target_split", None)
		self.unstamp(order)
		frappe.db.delete("Currency Exchange")
		h.forget_request_cache()
		logs = frappe.db.count("Error Log", {"method": "Exchange rate missing: USD to ZAR"})
		p.pay(order, 1000, date=date)
		self.assertEqual([flt(r.commission_amount) for r in h.ledger(order.name)], [100])
		self.assertEqual(
			frappe.db.count("Error Log", {"method": "Exchange rate missing: USD to ZAR"}), logs + 1
		)
		log = frappe.get_last_doc("Error Log", {"method": "Exchange rate missing: USD to ZAR"})
		self.assertEqual((log.reference_doctype, log.reference_name), ("Sales Order", order.name))
		self.assertIn(person, log.error)

	def test_every_salesperson_row_shows_its_commission_in_its_own_currency(self):
		usd, eur = self.person("USD"), self.person("EUR")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_exchange_rate("EUR", date, 25)
		order = self.order(usd, 1000, date=date, team=[(usd, 60), (eur, 40)])
		rows = frappe.get_doc("Sales Order", order.name).sales_team
		# 10% of 1000 split 60 / 40: R60 at 20 and R40 at 25
		self.assertEqual([flt(r.incentives) for r in rows], [60, 40])
		self.assertEqual(
			[(r.employee_currency, flt(r.employee_incentives, 2)) for r in rows], [("USD", 3), ("EUR", 1.6)]
		)
		self.assertEqual([flt(r.employee_net_total, 2) for r in rows], [30, 16])

	def test_salesperson_row_shows_net_total_and_commission_in_all_three_currencies(self):
		eur = self.person("EUR")
		date = self.next_date()
		h.set_exchange_rate("EUR", date, 25)
		# sold in USD at 20 to the rand: $100 is R2,000; 10% commission is R200
		order = h.make_order(
			h.make_customer("USD"),
			[(self.item, 1, 100)],
			team=[(eur, 100)],
			date=date,
			rate=20,
			currency="USD",
		)
		row = frappe.get_doc("Sales Order", order.name).sales_team[0]
		amounts = lambda *fields: tuple(flt(row.get(f), 2) for f in fields)  # noqa: E731
		self.assertEqual(amounts("sales_net_total", "sales_incentives"), (100, 10))
		self.assertEqual(amounts("allocated_amount", "incentives"), (2000, 200))
		self.assertEqual(amounts("employee_net_total", "employee_incentives"), (80, 8))

	def test_net_totals_of_a_row_count_only_the_lines_that_grant_commission(self):
		eur, plain = self.person("EUR"), h.make_item(self.group, grant=0)
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_exchange_rate("EUR", date, 25)
		# sold in USD at 20 to the rand: the $100 line grants commission, the $50 line does not
		order = h.make_order(
			h.make_customer("USD"),
			[(self.item, 1, 100), (plain, 1, 50)],
			team=[(eur, 50), (self.person("USD"), 50)],
			date=date,
			rate=20,
			currency="USD",
		)
		row = frappe.get_doc("Sales Order", order.name).sales_team[0]
		amounts = lambda *fields: tuple(flt(row.get(f), 2) for f in fields)  # noqa: E731
		# half of the eligible $100: $50, R1,000, EUR 40
		self.assertEqual(amounts("sales_net_total", "allocated_amount", "employee_net_total"), (50, 1000, 40))
		self.assertEqual(amounts("sales_incentives", "incentives", "employee_incentives"), (5, 100, 4))

	def test_preview_returns_the_net_totals_of_the_eligible_lines_after_a_line_is_added(self):
		person = self.person("EUR")
		item = lambda name, amount, grant: {  # noqa: E731
			"doctype": "Sales Order Item",
			"name": name,
			"item_code": self.item,
			"item_group": self.group,
			"grant_commission": grant,
			"net_amount": amount,
			"base_net_amount": amount * 20,
		}
		args = {
			"doctype": "Sales Order",
			"customer": self.customer,
			"company": h.COMPANY,
			"transaction_date": h.ANCHOR,
			"currency": "USD",
			"conversion_rate": 20,
			"items": [item("row1", 100, 1)],
			"sales_team": [
				{"sales_person": person, "allocated_percentage": 100, "employee_exchange_rate": 25},
			],
		}
		first = get_line_commission(json.dumps(args))["team"][0]
		self.assertEqual(
			(first["sales_net_total"], first["allocated_amount"], first["employee_net_total"]),
			(100, 2000, 80),
		)
		args["items"] += [item("row2", 100, 1), item("row3", 70, 0)]
		second = get_line_commission(json.dumps(args))["team"][0]
		self.assertEqual(
			(second["sales_net_total"], second["allocated_amount"], second["employee_net_total"]),
			(200, 4000, 160),
		)
		self.assertEqual((second["sales_incentives"], second["employee_incentives"]), (20, 16))

	def test_a_row_whose_salesperson_is_cleared_shows_no_amounts(self):
		args = {
			"doctype": "Sales Order",
			"customer": self.customer,
			"company": h.COMPANY,
			"transaction_date": h.ANCHOR,
			"items": [
				{
					"doctype": "Sales Order Item",
					"name": "row1",
					"item_code": self.item,
					"item_group": self.group,
					"grant_commission": 1,
					"net_amount": 1000,
					"base_net_amount": 1000,
				}
			],
			"sales_team": [{"sales_person": self.person("ZAR"), "allocated_percentage": 100}],
		}
		self.assertGreater(get_line_commission(json.dumps(args))["incentives"][0], 0)
		args["sales_team"][0]["sales_person"] = ""
		result = get_line_commission(json.dumps(args))
		row = result["team"][0]
		self.assertEqual(result["incentives"], [0])
		self.assertEqual(
			(
				row["allocated_amount"],
				row["sales_net_total"],
				row["sales_incentives"],
				row["employee_net_total"],
			),
			(0, 0, 0, 0),
		)

	def test_usd_salesperson_crosses_a_usd_target_with_orders_at_their_own_rates(self):
		person = self.person("USD")
		first, second = self.next_date(), self.next_date()
		h.set_exchange_rate("USD", first, 20)
		h.set_exchange_rate("USD", second, 10)
		h.set_target(person, self.year, 100)
		one = self.order(person, 1000, date=first)
		two = self.order(person, 1000, date=second)
		self.assertEqual((self.stamp(one), self.stamp(two)), (("USD", 20, 50), ("USD", 10, 100)))
		# 50 USD sold, 100 USD target: 50 USD (500 ZAR at 10) within it, 50 USD above
		self.assertEqual(self.multiplier(two), f"1 ({money(500)}), 1.5 ({money(500)})")
		third = self.order(person, 100, date=self.next_date())
		self.assertEqual(self.multiplier(third), "1.5")

	def test_rate_is_read_like_erpnext_reads_the_customer_rate(self):
		person = self.person("USD")
		date = self.next_date()
		# only a ZAR to USD record: ERPNext v15 does not use it, v16 inverts it; the app follows ERPNext either way
		h.set_exchange_rate("USD", date, 0.05, inverse=True)
		erpnext_rate = flt(get_exchange_rate("USD", "ZAR", date, "for_selling"))
		if not erpnext_rate:
			with self.assertRaisesRegex(frappe.ValidationError, "no exchange rate"):
				self.order(person, 400, date=date)
		else:
			self.assertEqual(self.stamp(self.order(person, 400, date=date))[1], flt(erpnext_rate, 9))
		h.set_exchange_rate("USD", date, 20)
		h.forget_request_cache()
		h.set_target(person, self.year, 50)
		order = self.order(person, 800, date=date)
		self.assertEqual(self.stamp(order)[:2], ("USD", 20))

	def test_eur_target_of_a_usd_salesperson_goes_through_company_currency(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_exchange_rate("EUR", date, 25)
		# 40 EUR is 1000 ZAR is 50 USD
		h.set_target(person, self.year, 40, currency="EUR")
		self.order(person, 400, date=date)
		order = self.order(person, 800, date=date)
		self.assertEqual(self.multiplier(order), f"1 ({money(600)}), 1.5 ({money(200)})")

	def test_rate_before_the_document_date_is_used_and_a_stale_one_is_not(self):
		person = self.person("USD")
		first, later = self.next_date(), add_days(h.date_in(0, "04-01"), 9)
		h.set_exchange_rate("USD", first, 20)
		self.assertEqual(self.stamp(self.order(person, 1000, date=later)), ("USD", 20, 50))
		frappe.db.set_single_value("Accounts Settings", "allow_stale", 0)
		frappe.db.set_single_value("Accounts Settings", "stale_days", 2)
		self.addCleanup(frappe.db.set_single_value, "Accounts Settings", "allow_stale", 1)
		self.addCleanup(frappe.db.set_single_value, "Accounts Settings", "stale_days", 1)
		frappe.clear_document_cache("Accounts Settings")
		h.forget_request_cache()
		with self.assertRaisesRegex(frappe.ValidationError, "no exchange rate from USD to ZAR"):
			self.order(person, 1000, date=later)

	def typed_rate(self, doc, rate):
		"""The user types the Employee Exchange Rate of the first salesperson row and saves."""
		row = doc.sales_team[0]
		row.employee_exchange_rate = rate
		row.employee_rate_by_user = 1 if rate else 0
		doc.save(ignore_permissions=True)
		return frappe.get_doc(doc.doctype, doc.name).sales_team[0]

	def test_rate_typed_by_the_user_is_kept_and_drives_the_row(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		order = self.order(person, 1000, date=date, submit=False)
		row = self.typed_rate(order, 16)
		amounts = (
			flt(row.employee_exchange_rate),
			flt(row.employee_net_total, 2),
			flt(row.employee_incentives, 2),
		)
		self.assertEqual(amounts, (16, 62.5, 6.25))
		self.assertEqual(flt(row.employee_counted_total, 2), 62.5)
		# saved again without touching it: the typed rate stays
		order = frappe.get_doc("Sales Order", order.name)
		order.save(ignore_permissions=True)
		self.assertEqual(flt(order.sales_team[0].employee_exchange_rate), 16)

	def test_typed_rate_needs_no_currency_exchange_record(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		order = self.order(person, 1000, date=date, submit=False)
		frappe.db.delete("Currency Exchange", {"from_currency": "USD"})
		h.forget_request_cache()
		row = self.typed_rate(order, 16)
		self.assertEqual((row.employee_currency, flt(row.employee_exchange_rate)), ("USD", 16))

	def test_cleared_typed_rate_goes_back_to_the_document_date_rate(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		order = self.order(person, 1000, date=date, submit=False)
		self.typed_rate(order, 16)
		row = self.typed_rate(frappe.get_doc("Sales Order", order.name), 0)
		self.assertEqual(flt(row.employee_exchange_rate), 20)

	def test_typed_rate_is_the_rate_the_target_counts_with(self):
		person = self.person("USD")
		first, second = self.next_date(), self.next_date()
		h.set_exchange_rate("USD", first, 20)
		h.set_target(person, self.year, 100, currency="USD")
		self.order(person, 1000, date=first)  # 50 USD of the 100 USD target
		draft = self.order(person, 1000, date=second, submit=False)
		# at the record's 20 the order is another 50 USD, all within the target
		self.assertEqual(draft.items[0].target_multiplier, "1")
		self.typed_rate(draft, 10)
		draft = frappe.get_doc("Sales Order", draft.name)
		# at the typed 10 it is 100 USD: 50 within the target, 50 above it
		self.assertEqual(draft.items[0].target_multiplier, f"1 ({money(500)}), 1.5 ({money(500)})")

	def test_rate_typed_on_a_draft_is_used_when_it_is_submitted(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_target(person, self.year, 50, currency="USD")
		draft = self.order(person, 1000, date=date, submit=False)
		frappe.db.delete("Currency Exchange", {"from_currency": "USD"})
		h.forget_request_cache()
		self.typed_rate(draft, 10)
		# no Currency Exchange record: the typed rate is the only one, at submit too
		order = frappe.get_doc("Sales Order", draft.name)
		order.submit()
		row = frappe.get_doc("Sales Order", order.name).sales_team[0]
		self.assertEqual((row.employee_currency, flt(row.employee_exchange_rate)), ("USD", 10))
		# 1000 ZAR at 10 is 100 USD against a 50 USD target: half within it, half above
		frozen = json.loads(frappe.db.get_value("Sales Order", order.name, "commission_target_split"))
		self.assertEqual(frozen, {person: [[1.0, 0.5], [1.5, 0.5]]})

	def test_preview_without_a_rate_writes_no_error_log(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_target(person, self.year, 50, currency="USD")
		draft = self.order(person, 1000, date=date, submit=False)
		frappe.db.delete("Currency Exchange", {"from_currency": "USD"})
		h.forget_request_cache()
		logs = frappe.db.count("Error Log")
		result = get_line_commission(frappe.as_json(draft))
		self.assertEqual(result["lines"][0]["target_multiplier"], "1")
		self.assertEqual(frappe.db.count("Error Log"), logs)

	def test_rate_cannot_be_changed_after_submit(self):
		field = frappe.get_meta("Sales Team").get_field("employee_exchange_rate")
		self.assertFalse(field.read_only)
		self.assertEqual(field.read_only_depends_on, "eval:parent.docstatus != 0")

	def test_form_gets_the_rate_as_soon_as_the_salesperson_is_chosen(self):
		usd, zar = self.person("USD"), self.person()
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		rate = lambda person, day: get_employee_rate(person, h.COMPANY, str(day))  # noqa: E731
		self.assertEqual(rate(usd, date), {"currency": "USD", "rate": 20})
		self.assertEqual(rate(zar, date), {"currency": "ZAR", "rate": 1})
		# no record on or before the day: rate 0 and no Error Log (the save says what to add)
		logs = frappe.db.count("Error Log")
		self.assertEqual(rate(usd, add_days(h.date_in(0, "04-01"), -400)), {"currency": "USD", "rate": 0})
		self.assertEqual(frappe.db.count("Error Log"), logs)

	def test_missing_rate_stops_the_order_with_a_message_that_says_what_to_add(self):
		person = self.person("USD")
		frappe.local.message_log = []
		with self.assertRaisesRegex(frappe.ValidationError, "Add a Currency Exchange record") as error:
			self.order(person, 1000)
		self.assertIn(f"for {person}", str(error.exception))
		self.assertEqual(frappe.local.message_log[-1]["title"], "Exchange Rate Missing")

	def test_without_an_escalator_no_rate_is_looked_up_for_the_target(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_settings(escalator_multiplier=1)
		# an EUR target would need an EUR rate, which nothing needs while there is no escalator
		h.set_target(person, self.year, 40, currency="EUR")
		self.assertEqual(self.stamp(self.order(person, 1000, date=date)), ("USD", 20, 50))

	def test_target_currency_is_a_grid_column_of_the_sales_person_form_only(self):
		self.assertFalse(frappe.get_meta("Target Detail").get_field("target_currency").in_list_view)

	def test_a_user_who_cannot_read_the_employee_leaves_the_target_currency_as_it_was(self):
		person = self.person("USD")
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"sales.{frappe.generate_hash(length=6)}@example.com",
				"first_name": "Sales",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales Manager"}],
			}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.set_user, "Administrator")
		doc = frappe.get_doc("Sales Person", person)
		doc.append("targets", {"fiscal_year": h.fiscal_year_of(self.next_date()), "target_amount": 50})
		frappe.set_user(user.name)
		self.assertFalse(frappe.has_permission("Employee", "read", doc.employee))
		fill_target_currency(doc)
		self.assertFalse(doc.targets[-1].target_currency)
		frappe.set_user("Administrator")
		fill_target_currency(doc)
		self.assertEqual(doc.targets[-1].target_currency, "USD")

	def test_orders_of_the_year_before_do_not_count_towards_the_new_years_target(self):
		person = self.person("USD")
		start = get_fiscal_year(h.date_in(0, "04-01"), company=h.COMPANY)[1]
		last_day, first_day = add_days(start, -1), getdate(start)
		for date in (last_day, first_day):
			h.set_exchange_rate("USD", date, 20)
		h.set_target(person, self.year, 100)
		# 200 USD sold on the last day of the year before
		self.order(person, 4000, date=last_day)
		self.assertEqual(self.multiplier(self.order(person, 1000, date=first_day)), "1")
		order = self.order(person, 1500, date=first_day)
		# 50 USD of the new year is sold: 50 USD (1000 ZAR) left within the target
		self.assertEqual(self.multiplier(order), f"1 ({money(1000)}), 1.5 ({money(500)})")

	def test_back_dated_usd_order_counts_by_date_then_creation(self):
		person = self.person("USD")
		first = add_days(h.date_in(0, "04-01"), 10)
		back_dated = add_days(first, -5)
		for date in (back_dated, first):
			h.set_exchange_rate("USD", date, 20)
		h.set_target(person, self.year, 50)
		one = self.order(person, 800, date=first)
		early = self.order(person, 800, date=back_dated)
		# the order dated before does not count the later one, the later one is not changed
		self.assertEqual((self.multiplier(early), self.multiplier(one)), ("1", "1"))
		same_day = self.order(person, 400, date=first)
		# 40 + 40 USD sold before it, in date order: all above the 50 USD target
		self.assertEqual(self.multiplier(same_day), "1.5")
		other = self.person("USD")
		h.set_target(other, self.year, 50)
		self.order(other, 800, date=first)
		# the same date counts what was created before it: 40 USD sold, 10 USD (200 ZAR) of room
		self.assertEqual(
			self.multiplier(self.order(other, 400, date=first)), f"1 ({money(200)}), 1.5 ({money(200)})"
		)

	def test_small_rate_is_stored_exactly(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 0.001234)
		order = self.order(person, 1000, date=date)
		row = frappe.get_doc("Sales Order", order.name).sales_team[0]
		self.assertEqual(row.employee_exchange_rate, 0.001234)
		self.assertEqual(flt(row.employee_net_total, 2), flt(1000 / 0.001234, 2))

	def test_invoice_made_from_a_stamped_order_gets_its_own_rate(self):
		person = self.person("USD")
		first, third = self.next_date(), add_days(h.date_in(0, "04-01"), 5)
		h.set_exchange_rate("USD", first, 20)
		h.set_exchange_rate("USD", third, 10)
		order = self.order(person, 1000, date=first)
		invoice = p.invoice_from_order(order, date=third)
		self.assertEqual(self.stamp(order), ("USD", 20, 50))
		# the invoice shows its own net at its own rate; its lines are counted for the target on the order
		self.assertEqual(self.stamp(invoice), ("USD", 10, 100))
		counted = frappe.db.get_value("Sales Team", {"parent": invoice.name}, "employee_counted_total")
		self.assertEqual(flt(counted, 2), 0)

	def test_same_person_on_two_rows_counts_each_row_its_own_share(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		try:
			order = self.order(person, 1000, date=date, team=[(person, 60), (person, 40)])
		except frappe.ValidationError as error:
			if "is repeated in the sales team" not in str(error):
				raise
			self.skipTest("ERPNext 16 does not allow one salesperson on two rows")
		self.assertEqual((self.stamp(order, 0)[2], self.stamp(order, 1)[2]), (30, 20))

	def test_two_salespeople_count_their_own_row_share(self):
		first, second = self.person("USD"), self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		order = self.order(first, 1000, date=date, team=[(first, 60), (second, 40)])
		self.assertEqual((self.stamp(order, 0)[2], self.stamp(order, 1)[2]), (30, 20))

	def test_earlier_stamped_order_is_counted_once(self):
		person = self.person()
		h.set_target(person, self.year, 1000)
		self.order(person, 800)
		later = self.order(person, 300)
		self.assertEqual(self.multiplier(later), f"1 ({money(200)}), 1.5 ({money(100)})")

	def test_draft_is_stamped_again_at_every_save(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		draft = self.order(person, 1000, date=date, submit=False)
		self.assertEqual(self.stamp(draft), ("USD", 20, 50))
		h.set_exchange_rate("USD", date, 25)
		draft = frappe.get_doc("Sales Order", draft.name)
		draft.save()
		self.assertEqual(self.stamp(draft), ("USD", 25, 40))

	def test_update_items_on_an_order_from_before_the_feature_leaves_it_unstamped(self):
		person = self.person()
		order = self.order(person, 1000)
		self.unstamp(order)
		changes = [{"docname": order.items[0].name, "item_code": self.item, "qty": 2, "rate": 1000}]
		update_child_qty_rate("Sales Order", json.dumps(changes), order.name)
		self.assertEqual(self.stamp(order), (None, 0, 0))

	def test_stamp_is_kept_after_submit_and_its_amount_follows_update_items(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		order = self.order(person, 1000, date=date)
		h.set_exchange_rate("USD", date, 40)
		changes = [{"docname": order.items[0].name, "item_code": self.item, "qty": 2, "rate": 1000}]
		update_child_qty_rate("Sales Order", json.dumps(changes), order.name)
		self.assertEqual(self.stamp(order), ("USD", 20, 100))

	def test_sales_person_changed_after_submit_is_stamped_in_the_new_currency(self):
		usd, eur, zar = self.person("USD"), self.person("EUR"), self.person()
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_exchange_rate("EUR", date, 25)
		order = self.order(usd, 1000, date=date)
		h.set_exchange_rate("EUR", date, 50)
		for new, expected in ((eur, ("EUR", 50, 20)), (zar, ("ZAR", 1, 1000))):
			order = frappe.get_doc("Sales Order", order.name)
			order.sales_team[0].sales_person = new
			order.flags.ignore_permissions = True
			order.save()
			self.assertEqual(self.stamp(order), expected)

	def test_row_added_after_submit_is_stamped_and_the_others_keep_their_stamp(self):
		usd, eur = self.person("USD"), self.person("EUR")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		order = self.order(usd, 1000, date=date)
		h.set_exchange_rate("USD", date, 40)
		h.set_exchange_rate("EUR", date, 25)
		order = frappe.get_doc("Sales Order", order.name)
		order.sales_team[0].allocated_percentage = 50
		order.append("sales_team", {"sales_person": eur, "allocated_percentage": 50})
		order.flags.ignore_permissions = True
		order.save()
		self.assertEqual((self.stamp(order, 0), self.stamp(order, 1)), (("USD", 20, 25), ("EUR", 25, 20)))

	def test_forex_salesperson_ignores_orders_from_before_the_feature_and_zar_one_counts_them(self):
		usd, zar = self.person("USD"), self.person()
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_target(zar, self.year, 1000)
		h.set_target(usd, self.year, 50)
		for person in (usd, zar):
			self.unstamp(self.order(person, 800, date=date))
		self.assertEqual(
			self.multiplier(self.order(zar, 400, date=date)), f"1 ({money(200)}), 1.5 ({money(200)})"
		)
		self.assertEqual(self.multiplier(self.order(usd, 400, date=date)), "1")

	def test_return_stamped_with_the_setting_off_counts_once_the_setting_is_ticked(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_target(person, self.year, 50)
		invoice = h.make_invoice(self.customer, [(self.item, 2, 600)], team=[(person, 100)], date=date)
		note = p.make_credit_note(invoice, {0: 1}, date=self.next_date())
		self.assertEqual(self.stamp(note), ("USD", 20, -30))
		self.assertEqual(self.multiplier(self.order(person, 200, submit=False)), "1.5")
		h.set_settings(include_commission_for_credit_note=1)
		# 60 USD sold, 30 USD taken back: 20 USD left within the target
		self.assertEqual(self.multiplier(self.order(person, 200, submit=False)), "1")

	def test_earlier_sales_in_another_currency_are_converted_when_the_employee_currency_changes(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 20)
		h.set_exchange_rate("EUR", date, 25)
		h.set_target(person, self.year, 40, currency="EUR")
		self.order(person, 400, date=date)
		h.set_payroll_bank_account(frappe.db.get_value("Sales Person", person, "employee"), "EUR")
		order = self.order(person, 800, date=date)
		# 400 ZAR sold as 20 USD is 16 EUR, not 20: 24 EUR (600 ZAR) left within the target
		self.assertEqual(self.multiplier(order), f"1 ({money(600)}), 1.5 ({money(200)})")

	def online_rates_for_a_user_who_may_not_ask(self):
		"""The online provider is on, no record exists, and the user is no system user (ERPNext refuses them)."""
		frappe.db.set_single_value("Currency Exchange Settings", "disabled", 0)
		email = f"{frappe.generate_hash(length=8)}@commission.test"
		roles = [{"role": role} for role in ("Sales User", "Sales Manager", "Accounts User")]
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Seller",
				"send_welcome_email": 0,
				"roles": roles,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("User", email, "user_type", "Website User")
		self.addCleanup(frappe.set_user, "Administrator")
		return email

	def zar_price_list(self):
		"""ERPNext asks for the rate of the price list's currency too, which would not be the salesperson's."""
		name = "Commission Test ZAR List"
		if not frappe.db.exists("Price List", name):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": name,
					"enabled": 1,
					"selling": 1,
					"currency": "ZAR",
				}
			).insert(ignore_permissions=True)
		return name

	def test_a_user_who_may_not_ask_the_online_provider_sees_exchange_rate_missing(self):
		person = self.person("USD")
		date = self.next_date()
		user = self.online_rates_for_a_user_who_may_not_ask()
		frappe.set_user(user)
		frappe.local.message_log = []
		with self.assertRaisesRegex(frappe.ValidationError, "Add a Currency Exchange record"):
			h.make_order(
				self.customer,
				[(self.item, 1, 1000)],
				team=[(person, 100)],
				date=date,
				submit=False,
				selling_price_list=self.zar_price_list(),
			)
		shown = " ".join(m["message"] for m in frappe.local.message_log)
		self.assertNotIn("Only system users", shown)
		self.assertEqual(frappe.local.message_log[-1]["title"], "Exchange Rate Missing")

	def test_the_form_rate_of_a_user_who_may_not_ask_the_provider_is_0_and_says_nothing(self):
		person = self.person("USD")
		user = self.online_rates_for_a_user_who_may_not_ask()
		frappe.set_user(user)
		frappe.local.message_log = []
		self.assertEqual(
			get_employee_rate(person, h.COMPANY, str(self.next_date())), {"currency": "USD", "rate": 0}
		)
		self.assertEqual(frappe.local.message_log, [])

	def test_a_missing_rate_is_remembered_and_a_saved_record_makes_it_found(self):
		date = getdate(self.next_date())
		self.assertEqual(latest_rate("USD", "ZAR", date), 0)
		self.assertTrue(frappe.cache.get_value(miss_key("USD", "ZAR", date), expires=True))
		# a record that did not come through the form is not seen while the miss is remembered
		record = frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"from_currency": "USD",
				"to_currency": "ZAR",
				"date": date,
				"exchange_rate": 20,
				"for_buying": 1,
				"for_selling": 1,
			}
		)
		record.set_new_name()
		record.db_insert()
		h.clear_request_cache()
		self.assertEqual(latest_rate("USD", "ZAR", date), 0)
		# saving it the usual way forgets the miss
		h.set_exchange_rate("USD", date, 20)
		self.assertEqual(latest_rate("USD", "ZAR", date), 20)
		self.assertFalse(frappe.cache.get_value(miss_key("USD", "ZAR", date), expires=True))

	def test_a_refusal_for_a_user_who_may_not_ask_the_provider_is_not_remembered_for_everyone(self):
		user = self.online_rates_for_a_user_who_may_not_ask()
		date = getdate(self.next_date())
		frappe.set_user(user)
		self.assertEqual(latest_rate("USD", "ZAR", date), 0)
		frappe.set_user("Administrator")
		self.assertFalse(frappe.cache.get_value(miss_key("USD", "ZAR", date), expires=True))

	def test_saving_the_exchange_settings_forgets_the_remembered_misses(self):
		date = getdate(self.next_date())
		for doctype in ("Currency Exchange Settings", "Accounts Settings"):
			h.clear_request_cache()
			latest_rate("USD", "ZAR", date)
			self.assertTrue(frappe.cache.get_value(miss_key("USD", "ZAR", date), expires=True), doctype)
			frappe.get_doc(doctype).save(ignore_permissions=True)
			self.assertFalse(frappe.cache.get_value(miss_key("USD", "ZAR", date), expires=True), doctype)

	def test_a_rate_of_another_value_is_used_not_a_fixed_one(self):
		person = self.person("USD")
		date = self.next_date()
		h.set_exchange_rate("USD", date, 12.5)
		self.assertEqual(self.stamp(self.order(person, 1000, date=date)), ("USD", 12.5, 80))

	def test_missing_rate_message_says_which_record_to_add(self):
		person = self.person("USD")
		with self.assertRaises(frappe.ValidationError) as error:
			self.order(person, 1000)
		self.assertIn("For Selling ticked", str(error.exception))
		self.assertIn("on or before", str(error.exception))

	def test_a_typed_rate_is_ignored_for_a_salesperson_paid_in_the_company_currency(self):
		person = self.person()
		order = self.order(person, 1000, submit=False)
		row = self.typed_rate(order, 5)
		self.assertEqual((row.employee_currency, flt(row.employee_exchange_rate)), ("ZAR", 1))
		self.assertFalse(row.employee_rate_by_user)
		self.assertEqual(flt(row.employee_net_total), 1000)


def money(amount):
	return fmt_money(amount, currency="ZAR")
