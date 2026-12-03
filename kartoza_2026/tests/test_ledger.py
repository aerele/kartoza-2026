import json
from itertools import pairwise

import frappe
from erpnext.controllers.accounts_controller import update_child_qty_rate
from frappe.utils import flt

from kartoza_2026.tests import helpers as h
from kartoza_2026.tests import payment_helpers as p
from kartoza_2026.utils.advance_source import AdvanceSource
from kartoza_2026.utils.escalator import Escalator, last_entry_totals
from kartoza_2026.utils.ledger_rows import employee_part, follow_ratio, multiplier_groups
from kartoza_2026.utils.preview import get_line_commission
from kartoza_2026.utils.sync import EmployeeFill, fill_waiting_rows, sync_document


def raise_lock_timeout(doc, method=None):
	"""Doc event of the lock tests: the database gives up waiting for a lock."""
	raise frappe.QueryTimeoutError("Lock wait timeout exceeded")


FAIL_FOR = set()


def raise_lock_timeout_for_marked(doc, method=None):
	"""Doc event of the fill job test: the database gives up on the documents named in FAIL_FOR."""
	if doc.reference_name in FAIL_FOR:
		raise frappe.QueryTimeoutError("Lock wait timeout exceeded")


def raise_value_error(doc, method=None):
	raise ValueError("a bug in the posting")


class TestLedgerAndSafety(h.CommissionTestCase):
	def paid_invoice(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)], team=[(h.make_sales_person(), 100)])
		p.pay(invoice, 1000)
		return invoice

	def test_ledger_rows_cannot_be_changed_or_deleted(self):
		row = frappe.get_doc("Commission Ledger", h.ledger(self.paid_invoice().name)[0].name)
		row.commission_amount = 1
		with self.assertRaises(frappe.ValidationError) as changed:
			row.save(ignore_permissions=True)
		self.assertIn("Commission Ledger entries cannot be changed", str(changed.exception))
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Commission Ledger", row.name, force=True)
		self.assertEqual(flt(frappe.db.get_value("Commission Ledger", row.name, "commission_amount")), 100)

	def test_cancelled_order_can_be_deleted_and_keeps_its_history(self):
		item = h.make_item(h.make_group(), percent=10)
		order = h.make_order(h.make_customer(), [(item, 1, 1000)], team=[(h.make_sales_person(), 100)])
		payment = p.pay(order, 1000)
		payment.cancel()
		order.reload().cancel()
		# ERPNext's own advance rows would block the delete, our ledger must not
		frappe.db.delete("Advance Payment Ledger Entry", {"against_voucher_no": order.name})
		frappe.delete_doc("Sales Order", order.name)
		self.assertEqual(len(h.ledger(order.name, is_cancelled=1)), 2)

	def test_failed_sync_is_logged_and_never_blocks_the_save(self):
		person = h.make_sales_person()
		# a Sales Person pointing at a missing Employee makes every ledger insert fail
		frappe.db.set_value("Sales Person", person, "employee", "NO-SUCH-EMPLOYEE")
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)], team=[(person, 100)])
		payment = p.pay(invoice, 1000)
		self.assertEqual(payment.docstatus, 1)
		self.assertEqual(h.ledger(invoice.name), [])
		title = f"Commission sync failed for Sales Invoice {invoice.name}"
		self.assertTrue(frappe.db.exists("Error Log", {"method": title}))

	def test_sales_and_payment_dates_on_earned_row(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(
			h.make_customer(),
			[(item, 1, 1000)],
			date=h.date_in(0, "03-10"),
			team=[(h.make_sales_person(), 100)],
		)
		p.pay(invoice, 1000, date=h.date_in(0, "04-02"))
		row = h.ledger(invoice.name)[0]
		self.assertEqual(str(row.sales_date), h.date_in(0, "03-10"))
		self.assertEqual(str(row.payment_date), h.date_in(0, "04-02"))
		self.assertEqual(str(row.posting_date), h.date_in(0, "04-02"))

	def test_sales_and_payment_dates_on_advance_row(self):
		item = h.make_item(h.make_group(), percent=10)
		order = h.make_order(
			h.make_customer(),
			[(item, 1, 1000)],
			date=h.date_in(0, "03-10"),
			team=[(h.make_sales_person(), 100)],
		)
		p.pay(order, 1000, date=h.date_in(0, "03-12"))
		invoice = p.invoice_from_order(order, date=h.date_in(0, "03-20"), submit=False)
		invoice.set_advances()
		invoice.save()
		invoice.submit()
		row = next(r for r in h.ledger(invoice.name) if r.entry_type == "Advance Adjustment")
		self.assertEqual(str(row.sales_date), h.date_in(0, "03-20"))
		self.assertEqual(str(row.payment_date), h.date_in(0, "03-12"))

	def test_credit_note_deduction_has_no_payment_date(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(
			h.make_customer(),
			[(item, 2, 1000)],
			date=h.date_in(0, "03-10"),
			team=[(h.make_sales_person(), 100)],
		)
		p.pay(invoice, 2000, date=h.date_in(0, "03-15"))
		p.make_credit_note(invoice, {0: 1}, date=h.date_in(0, "03-25"))
		row = next(r for r in h.ledger(invoice.name) if r.entry_type == "Credit Note Deduction")
		self.assertEqual(str(row.sales_date), h.date_in(0, "03-25"))
		self.assertIsNone(row.payment_date)

	def test_paid_invoice_row_holds_the_line_net_amount(self):
		invoice = self.paid_invoice()
		line = invoice.items[0]
		row = h.ledger(invoice.name)[0]
		self.assertEqual(flt(row.net_amount), 1000)
		self.assertEqual(flt(row.net_amount), flt(line.net_amount))
		self.assertEqual(flt(row.base_net_amount), flt(line.base_net_amount))

	def test_foreign_invoice_row_holds_net_amount_in_both_currencies(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(
			h.make_customer("USD"),
			[(item, 1, 1000)],
			team=[(h.make_sales_person(), 100)],
			currency="USD",
			rate=17,
		)
		p.pay(invoice, 1000, rate=17)
		row = h.ledger(invoice.name)[0]
		self.assertEqual(flt(row.net_amount), 1000)
		self.assertEqual(flt(row.base_net_amount), 17000)

	def test_credit_note_deduction_row_holds_the_note_line_net_amount(self):
		item = h.make_item(h.make_group(), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 2, 1000)], team=[(h.make_sales_person(), 100)])
		p.pay(invoice, 2000)
		note = p.make_credit_note(invoice, {0: 1})
		row = next(r for r in h.ledger(invoice.name) if r.entry_type == "Credit Note Deduction")
		self.assertEqual(row.credit_note, note.name)
		self.assertEqual(flt(row.net_amount), -1000)
		self.assertEqual(flt(row.base_net_amount), flt(note.items[0].base_net_amount))

	def test_advance_row_holds_the_invoice_line_net_amount(self):
		item = h.make_item(h.make_group(), percent=10)
		order = h.make_order(h.make_customer(), [(item, 1, 1000)], team=[(h.make_sales_person(), 100)])
		p.pay(order, 1000)
		advance = next(r for r in h.ledger(order.name))
		self.assertEqual(flt(advance.net_amount), flt(order.items[0].net_amount))
		self.assertEqual(flt(advance.base_net_amount), flt(order.items[0].base_net_amount))
		invoice = p.invoice_from_order(order, submit=False)
		invoice.set_advances()
		invoice.save()
		invoice.submit()
		row = next(r for r in h.ledger(invoice.name) if r.entry_type == "Advance Adjustment")
		self.assertEqual(flt(row.net_amount), 1000)

	def test_sales_person_without_employee_is_blocked(self):
		item = h.make_item(h.make_group(), percent=10)
		person = h.make_sales_person(employee=False)
		for make in (h.make_order, h.make_invoice):
			with self.assertRaises(frappe.ValidationError) as blocked:
				make(h.make_customer(), [(item, 1, 1000)], team=[(person, 100)], submit=False)
			self.assertIn(f"Sales Person <b>{person}</b> has no Employee", str(blocked.exception))

	def preview_args(self, customer, doctype="Sales Order"):
		item = h.make_item(h.make_group(), percent=10)
		doc = {
			"doctype": doctype,
			"customer": customer,
			"company": h.COMPANY,
			"transaction_date": h.ANCHOR,
			"items": [
				{
					"doctype": f"{doctype} Item",
					"name": "row1",
					"item_code": item,
					"item_group": frappe.db.get_value("Item", item, "item_group"),
					"grant_commission": 1,
					"net_amount": 100,
					"base_net_amount": 100,
				}
			],
			"sales_team": [{"sales_person": h.make_sales_person(), "allocated_percentage": 100}],
		}
		return json.dumps(doc)

	def test_preview_without_a_salesperson_shows_the_rates_but_no_amount(self):
		args = json.loads(self.preview_args(h.make_customer()))
		args["sales_team"] = []
		result = get_line_commission(json.dumps(args))
		line = result["lines"][0]
		self.assertEqual((line["commission_classification"], line["commission_percent"]), ("New", 10))
		self.assertEqual(line["commission_amount"], 0)
		self.assertEqual(result["total_commission_amount"], 0)

	def test_preview_returns_lines_and_totals_worked_out_by_the_server(self):
		result = get_line_commission(self.preview_args(h.make_customer()))
		line = result["lines"][0]
		self.assertEqual((line["commission_classification"], line["commission_percent"]), ("New", 10))
		self.assertEqual((line["commission_amount"], line["base_commission_amount"]), (10, 10))
		self.assertEqual(
			(result["total_commission_amount"], result["base_total_commission_amount"]), (10, 10)
		)

	def test_preview_of_an_unclassified_line_shows_factor_one_and_the_flag(self):
		h.set_settings(factors=(2.0, 0.5))
		args = json.loads(self.preview_args(h.make_customer()))
		item = h.make_item(h.make_group(applicable=0), percent=10)
		args["items"][0]["item_code"] = item
		args["items"][0]["classification_by_user"] = 1
		args["items"][0]["commission_classification"] = "New"
		result = get_line_commission(json.dumps(args))
		line = result["lines"][0]
		self.assertEqual((line["commission_classification"], line["classification_not_applicable"]), ("", 1))
		self.assertEqual((line["commission_factor"], line["commission_amount"]), (1, 10))
		self.assertEqual(result["total_commission_amount"], 10)

	def test_preview_takes_the_item_group_from_the_item(self):
		args = json.loads(self.preview_args(h.make_customer()))
		args["items"][0]["item_group"] = "All Item Groups"
		line = get_line_commission(json.dumps(args))["lines"][0]
		self.assertEqual(line["commission_percent"], 10)

	def test_preview_rejects_customer_and_company_that_are_not_text(self):
		for field in ("customer", "company"):
			args = json.loads(self.preview_args(h.make_customer()))
			args[field] = ["a", "b"]
			with self.assertRaises(frappe.ValidationError):
				get_line_commission(json.dumps(args))

	def test_preview_line_without_grant_commission_earns_nothing(self):
		args = json.loads(self.preview_args(h.make_customer()))
		args["items"][0]["grant_commission"] = 0
		line = get_line_commission(json.dumps(args))["lines"][0]
		self.assertEqual((line["commission_classification"], line["commission_amount"]), ("", 0))

	def test_preview_only_for_orders_and_invoices(self):
		for bad in (self.preview_args(h.make_customer(), "Quotation"), json.dumps([1, 2])):
			with self.assertRaises(frappe.ValidationError):
				get_line_commission(bad)

	def test_preview_is_post_only(self):
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[get_line_commission], ["POST"])

	def test_preview_checks_access_to_every_salesperson(self):
		own, other = h.make_sales_person(), h.make_sales_person()
		email = f"{frappe.generate_hash(length=8)}@commission.test"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Seller",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales User"}],
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{"doctype": "User Permission", "user": email, "allow": "Sales Person", "for_value": own}
		).insert(ignore_permissions=True)
		frappe.set_user(email)
		args = json.loads(self.preview_args(h.make_customer()))
		args["sales_team"] = [{"sales_person": own, "allocated_percentage": 50}]
		self.assertTrue(get_line_commission(json.dumps(args))["lines"])
		args["sales_team"].append({"sales_person": other, "allocated_percentage": 50})
		with self.assertRaises(frappe.PermissionError):
			get_line_commission(json.dumps(args))

	def test_preview_rejects_items_and_team_that_are_not_lists_of_rows(self):
		for field, bad in (
			("items", {"a": 1}),
			("items", ["row"]),
			("sales_team", "x"),
			("sales_team", [1]),
			("sales_team", [{"sales_person": ["a"]}]),
		):
			args = json.loads(self.preview_args(h.make_customer()))
			args[field] = bad
			with self.assertRaises(frappe.ValidationError):
				get_line_commission(json.dumps(args))

	def test_preview_ignores_the_name_the_browser_sends(self):
		customer = h.make_customer()
		group = h.make_group()
		earlier = h.make_order(customer, [(h.make_item(group, percent=10), 1, 500)], date=h.anchor_date(-3))
		args = json.loads(self.preview_args(customer))
		args["items"][0].update(item_group=group, item_code=h.make_item(group, percent=10))
		args["transaction_date"] = h.anchor_date(0)
		for name in (None, earlier.name):
			args["name"] = name
			line = get_line_commission(json.dumps(args))["lines"][0]
			# the order the browser names is no excuse to leave it out of the history
			self.assertEqual(line["commission_classification"], "Renewal")

	def test_preview_checks_access_to_the_customer(self):
		allowed, other = h.make_customer(), h.make_customer()
		email = f"{frappe.generate_hash(length=8)}@commission.test"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Seller",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales User"}],
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{"doctype": "User Permission", "user": email, "allow": "Customer", "for_value": allowed}
		).insert(ignore_permissions=True)
		frappe.set_user(email)
		self.assertTrue(get_line_commission(self.preview_args(allowed))["lines"])
		with self.assertRaises(frappe.PermissionError):
			get_line_commission(self.preview_args(other))

	def test_preview_checks_access_to_the_company(self):
		other = next(c for c in frappe.get_all("Company", pluck="name") if c != h.COMPANY)
		email = f"{frappe.generate_hash(length=8)}@commission.test"
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Seller",
				"send_welcome_email": 0,
				"roles": [{"role": "Sales User"}],
			}
		).insert(ignore_permissions=True)
		permission = {"doctype": "User Permission", "user": email, "allow": "Company"}
		frappe.get_doc({**permission, "for_value": h.COMPANY}).insert(ignore_permissions=True)
		frappe.set_user(email)
		self.assertTrue(get_line_commission(self.preview_args(h.make_customer()))["lines"])
		frappe.set_user("Administrator")
		frappe.db.delete("User Permission", {"user": email})
		frappe.get_doc({**permission, "for_value": other}).insert(ignore_permissions=True)
		frappe.set_user(email)
		with self.assertRaises(frappe.PermissionError):
			get_line_commission(self.preview_args(h.make_customer()))

	def test_payment_on_an_unclassified_line_posts_commission_without_a_factor(self):
		h.set_settings(factors=(2.0, 0.5))
		item = h.make_item(h.make_group(applicable=0), percent=10)
		invoice = h.make_invoice(h.make_customer(), [(item, 1, 1000)], team=[(h.make_sales_person(), 100)])
		p.pay(invoice, 1000)
		row = h.ledger(invoice.name)[0]
		self.assertEqual((row.classification or "", row.classification_not_applicable), ("", 1))
		self.assertEqual((flt(row.commission_factor), flt(row.commission_amount)), (1, 100))


class TestEmployeeLedger(h.EmployeeCurrencyCase):
	"""Every ledger row also holds the commission in the employee currency at the rate of its payment date."""

	def setUp(self):
		super().setUp()
		self.usd = self.person("USD")
		self.d1, self.d2, self.d3 = self.next_date(), self.next_date(), self.next_date()
		for date, rate in ((self.d1, 20), (self.d2, 10), (self.d3, 5)):
			h.set_exchange_rate("USD", date, rate)

	def invoice(self, lines=None, person=None):
		lines = lines or [(self.item, 1, 1000)]
		return h.make_invoice(self.customer, lines, team=[(person or self.usd, 100)], date=self.d1)

	def sums(self, doc, **filters):
		"""(company currency, employee currency) sums of every row of the document, cancelled ones too."""
		rows = h.ledger(doc.name, is_cancelled=("in", (0, 1)), **filters)
		return (
			flt(sum(r.commission_amount for r in rows), 2),
			flt(sum(r.employee_commission_amount for r in rows), 2),
		)

	def error_logs(self):
		return frappe.db.count("Error Log", {"method": "Exchange rate missing: USD to ZAR"})

	def ytd(self, row):
		return tuple(
			flt(row[f], 2)
			for f in (
				"running_total_before",
				"running_total_after",
				"employee_running_total_before",
				"employee_running_total_after",
			)
		)

	def test_year_to_date_sales_in_employee_currency_count_each_payment_at_its_own_rate(self):
		invoice = self.invoice()
		p.pay(invoice, 500, date=self.d2)
		p.pay(invoice, 500, date=self.d3)
		first, second = h.ledger(invoice.name)
		for row in (first, second):
			zar_before, zar_after, before, after = self.ytd(row)
			self.assertAlmostEqual(
				after - before, (zar_after - zar_before) / flt(row.employee_exchange_rate), 2
			)
		# the second payment starts where the first ended, though its rate differs
		self.assertNotEqual(flt(first.employee_exchange_rate), flt(second.employee_exchange_rate))
		self.assertEqual(self.ytd(second)[2], self.ytd(first)[3])

	def test_each_entry_starts_from_the_last_entry_of_the_salesperson(self):
		invoice = self.invoice()
		first = p.pay(invoice, 300, date=self.d2)
		p.pay(invoice, 300, date=self.d3)
		first.cancel()
		p.pay(invoice, 400, date=self.d3)
		rows = frappe.get_all(
			"Commission Ledger",
			filters={"sales_person": self.usd},
			fields=["*"],
			order_by="creation asc, name asc",
		)
		self.assertGreater(len(rows), 1)
		for previous, row in pairwise(rows):
			self.assertEqual(self.ytd(row)[0], self.ytd(previous)[1])
			self.assertEqual(self.ytd(row)[2], self.ytd(previous)[3])

	def test_zar_employee_year_to_date_sales_equal_the_company_currency_ones(self):
		invoice = self.invoice(person=self.person())
		p.pay(invoice, 1000, date=self.d2)
		zar_before, zar_after, before, after = self.ytd(h.ledger(invoice.name)[0])
		self.assertEqual((before, after), (zar_before, zar_after))

	def test_cancelled_payment_takes_its_sales_off_the_employee_year_to_date(self):
		invoice = self.invoice()
		first = p.pay(invoice, 500, date=self.d2)
		p.pay(invoice, 500, date=self.d3)
		first.cancel()
		reverse = h.ledger(invoice.name, is_cancelled=1)[-1]
		_zar_before, _zar_after, before, after = self.ytd(reverse)
		counted = sum(
			(flt(r.running_total_after) - flt(r.running_total_before)) / flt(r.employee_exchange_rate)
			for r in h.ledger(invoice.name, is_cancelled=1, payment_name=first.name)
			if r.name != reverse.name
		)
		self.assertAlmostEqual(before - after, counted, 2)

	def test_zar_employee_rows_have_rate_one_and_equal_amounts(self):
		zar = self.person()
		invoice = self.invoice(person=zar)
		p.pay(invoice, 1000, date=self.d2)
		row = h.ledger(invoice.name)[0]
		self.assertEqual((row.employee_currency, flt(row.employee_exchange_rate)), ("ZAR", 1))
		self.assertEqual(flt(row.employee_commission_amount), flt(row.commission_amount))

	def test_usd_employee_row_is_worked_out_at_the_rate_of_the_payment_date(self):
		invoice = self.invoice()
		p.pay(invoice, 1000, date=self.d2)
		row = h.ledger(invoice.name)[0]
		self.assertEqual((row.employee_currency, flt(row.employee_exchange_rate)), ("USD", 10))
		self.assertEqual((flt(row.commission_amount), flt(row.employee_commission_amount)), (100, 10))
		# the net amount is shown in employee currency too: worked out, not stored
		entry = frappe.get_doc("Commission Ledger", row.name)
		self.assertEqual(flt(entry.base_net_amount), 1000)
		self.assertEqual(flt(entry.as_dict().employee_net_amount, 2), 100)

	def test_two_payments_at_different_rates_then_both_cancelled_net_to_zero(self):
		invoice = self.invoice()
		first, second = p.pay(invoice, 500, date=self.d2), p.pay(invoice, 500, date=self.d3)
		self.assertEqual([flt(r.employee_commission_amount) for r in h.ledger(invoice.name)], [5, 10])
		first.cancel()
		self.assertEqual(self.sums(invoice, payment_name=first.name), (0, 0))
		second.cancel()
		self.assertEqual(self.sums(invoice), (0, 0))
		self.assertEqual(h.ledger(invoice.name), [])

	def test_line_removed_after_it_was_paid_is_taken_back_in_both_currencies(self):
		other = h.make_item(self.group, percent=10)
		order = h.make_order(
			self.customer, [(self.item, 1, 1000), (other, 1, 1000)], team=[(self.usd, 100)], date=self.d1
		)
		p.pay(order, 2000, date=self.d2)
		removed = order.items[1].name
		changes = [{"docname": order.items[0].name, "item_code": self.item, "qty": 1, "rate": 1000}]
		update_child_qty_rate("Sales Order", json.dumps(changes), order.name)
		rows = h.ledger(order.name, reference_row=removed)
		self.assertEqual([r.entry_type for r in rows], ["Earned", "Reversal"])
		self.assertEqual(self.sums(order, reference_row=removed), (0, 0))

	def test_payment_with_no_rate_is_posted_in_company_currency_and_filled_after_the_rate_is_added(self):
		self.stale_rates_not_allowed()
		day = self.next_date()
		invoice = self.invoice()
		logs = self.error_logs()
		payment = p.pay(invoice, 1000, date=day)
		self.assertEqual(payment.docstatus, 1)
		row = h.ledger(invoice.name)[0]
		self.assertEqual((flt(row.commission_amount), flt(row.employee_commission_amount)), (100, 0))
		self.assertEqual((row.employee_currency, flt(row.employee_exchange_rate)), ("USD", 0))
		self.assertEqual(self.error_logs(), logs + 1)
		log = frappe.get_last_doc("Error Log", {"method": "Exchange rate missing: USD to ZAR"})
		self.assertEqual((log.reference_doctype, log.reference_name), ("Sales Invoice", invoice.name))
		self.assertIn(self.usd, log.error)
		self.assertIn("the ledger fills itself", log.error)
		h.set_exchange_rate("USD", day, 10)
		sync_document("Sales Invoice", invoice.name)
		row = h.ledger(invoice.name)[0]
		self.assertEqual((flt(row.employee_exchange_rate), flt(row.employee_commission_amount)), (10, 10))
		# a second sync changes nothing, and a cancel still nets to zero
		sync_document("Sales Invoice", invoice.name)
		self.assertEqual(self.sums(invoice), (100, 10))
		payment.cancel()
		self.assertEqual(self.sums(invoice), (0, 0))

	def test_payment_cancelled_before_the_rate_exists_is_filled_and_nets_to_zero(self):
		self.stale_rates_not_allowed()
		day = self.next_date()
		invoice = self.invoice()
		payment = p.pay(invoice, 1000, date=day)
		payment.cancel()
		self.assertEqual(self.sums(invoice), (0, 0))
		h.set_exchange_rate("USD", day, 10)
		sync_document("Sales Invoice", invoice.name)
		earned = [r for r in h.ledger(invoice.name, is_cancelled=1) if r.entry_type == "Earned"]
		self.assertEqual([flt(r.employee_commission_amount) for r in earned], [10])
		self.assertEqual(self.sums(invoice), (0, 0))

	def test_second_sync_changes_no_ledger_row(self):
		self.stale_rates_not_allowed()
		day = self.next_date()
		invoice = self.invoice()
		p.pay(invoice, 1000, date=day)
		h.set_exchange_rate("USD", day, 10)
		sync_document("Sales Invoice", invoice.name)

		def snapshot():
			return frappe.get_all(
				"Commission Ledger", filters={"reference_name": invoice.name}, fields=["*"], order_by="name"
			)

		first = snapshot()
		self.assertEqual(flt(first[0].employee_commission_amount), 10)
		sync_document("Sales Invoice", invoice.name)
		self.assertEqual(snapshot(), first)

	def test_rate_added_later_fills_the_waiting_rows_by_itself(self):
		self.stale_rates_not_allowed()
		day = self.next_date()
		invoice = self.invoice()
		payment = p.pay(invoice, 1000, date=day)
		self.assertEqual(self.sums(invoice), (100, 0))
		hooks = frappe.get_hooks("doc_events")["Currency Exchange"]
		self.assertEqual(hooks["after_insert"], hooks["on_update"])
		h.set_exchange_rate("USD", day, 10)
		# what the queued job runs after the record is saved
		# the tests of a class share a transaction: rows another test left waiting are synced too
		self.assertGreaterEqual(fill_waiting_rows("USD", "ZAR"), 1)
		self.assertEqual(self.sums(invoice), (100, 10))
		payment.cancel()
		self.assertEqual(self.sums(invoice), (0, 0))

	def fail_ledger_inserts_with(self, handler):
		"""Every Commission Ledger insert runs this doc event (a real hook, set for this test only)."""
		frappe.local.doc_events_hooks = None
		hooks = frappe.get_doc_hooks()
		hooks.setdefault("Commission Ledger", {})["before_insert"] = [
			f"kartoza_2026.tests.test_ledger.{handler}"
		]
		self.addCleanup(setattr, frappe.local, "doc_events_hooks", None)

	def test_a_lock_timeout_stops_the_payment_instead_of_being_logged(self):
		invoice = self.invoice()
		self.fail_ledger_inserts_with("raise_lock_timeout")
		with self.assertRaises(frappe.QueryTimeoutError):
			p.pay(invoice, 1000, date=self.d2)

	def test_any_other_error_is_logged_and_the_payment_goes_on(self):
		invoice = self.invoice()
		self.fail_ledger_inserts_with("raise_value_error")
		payment = p.pay(invoice, 1000, date=self.d2)
		self.assertEqual(payment.docstatus, 1)
		self.assertEqual(h.ledger(invoice.name), [])
		log = frappe.get_last_doc(
			"Error Log", {"method": f"Commission sync failed for Sales Invoice {invoice.name}"}
		)
		self.assertEqual((log.reference_doctype, log.reference_name), ("Sales Invoice", invoice.name))

	def test_the_rate_of_the_payment_date_is_looked_up_before_the_salesperson_is_locked(self):
		self.stale_rates_not_allowed()
		day = self.next_date()
		invoice = self.invoice()
		h.forget_request_cache()
		with h.recorded_queries() as queries:
			p.pay(invoice, 1000, date=day)
		text = [q.lower() for q in queries]
		lookup = next(i for i, q in enumerate(text) if "`tabcurrency exchange`" in q and "'usd'" in q)
		lock = next(i for i, q in enumerate(text) if "for update" in q and "`tabsales person`" in q)
		self.assertLess(lookup, lock)

	def test_year_to_date_totals_are_read_with_one_locked_query_and_kept(self):
		invoice = self.invoice()
		p.pay(invoice, 500, date=self.d2)
		row = h.ledger(invoice.name)[-1]
		escalator = Escalator()
		with h.recorded_queries() as queries:
			total = escalator.running_total(self.usd, row.fiscal_year)
			employee = escalator.employee_running_total(self.usd, row.fiscal_year)
		self.assertEqual(len([q for q in queries if "`tabCommission Ledger`" in q]), 1)
		self.assertEqual(
			(total, employee), (flt(row.running_total_after, 2), flt(row.employee_running_total_after, 2))
		)
		self.assertEqual(
			last_entry_totals(self.usd, row.fiscal_year),
			(row.running_total_after, row.employee_running_total_after),
		)

	def test_the_salespeople_of_a_payment_are_locked_in_name_order(self):
		first, second = sorted([self.person("USD"), self.person("USD")])
		invoice = h.make_invoice(
			self.customer, [(self.item, 1, 1000)], team=[(second, 50), (first, 50)], date=self.d1
		)
		with h.recorded_queries() as queries:
			p.pay(invoice, 1000, date=self.d2)
		locked = [
			next(name for name in (first, second) if f"'{name}'" in q)
			for q in queries
			if "for update" in q.lower() and "`tabSales Person`" in q
		]
		self.assertEqual(locked[:2], [first, second])

	def test_a_rate_saved_queues_one_fill_job(self):
		h.forget_fill_jobs()
		before = len(h.queued_jobs())
		h.set_exchange_rate("USD", self.next_date(), 11)
		# a new record fires after_insert and on_update
		self.assertEqual(len(h.queued_jobs()) - before, 1)

	def waiting(self, day):
		"""A USD invoice paid on a day that has no rate yet."""
		invoice = self.invoice()
		p.pay(invoice, 1000, date=day)
		return invoice

	def test_the_fill_job_goes_oldest_first_page_by_page_and_leaves_company_currency_rows_alone(self):
		self.stale_rates_not_allowed()
		# the tests of a class share a transaction: rows another test left waiting are not part of this one
		frappe.db.delete("Commission Ledger", {"employee_exchange_rate": 0, "employee_currency": "USD"})
		early, late = self.next_date(), self.next_date()
		older, newer = self.waiting(early), self.waiting(late)
		legacy = self.invoice(person=self.person())
		p.pay(legacy, 1000, date=self.d2)
		frappe.db.set_value("Commission Ledger", {"reference_name": legacy.name}, "employee_exchange_rate", 0)
		for day in (early, late):
			h.set_exchange_rate("USD", day, 10)
		h.forget_fill_jobs()
		before = len(h.queued_jobs())
		self.assertEqual(fill_waiting_rows("USD", "ZAR", page=1), 1)
		self.assertEqual(len(h.queued_jobs()) - before, 1)  # a full page: the next one is queued
		self.assertEqual(self.sums(older), (100, 10))
		self.assertEqual(self.sums(newer), (100, 0))
		self.assertEqual(fill_waiting_rows("USD", "ZAR", page=5), 1)
		self.assertEqual(len(h.queued_jobs()) - before, 1)  # a page that is not full queues nothing
		self.assertEqual(self.sums(newer), (100, 10))
		self.assertEqual(fill_waiting_rows("USD", "ZAR"), 0)

	def test_every_follow_up_page_job_has_an_id_of_its_own(self):
		self.stale_rates_not_allowed()
		frappe.db.delete("Commission Ledger", {"employee_exchange_rate": 0, "employee_currency": "USD"})
		early, late = self.next_date(), self.next_date()
		self.waiting(early), self.waiting(late)
		for day in (early, late):
			h.set_exchange_rate("USD", day, 10)
		h.forget_fill_jobs()
		before = len(h.queued_job_ids())
		hook_id = h.queued_job_ids()[-1] if before else None
		# each page fills its one document completely, so what is left to skip is 0 for the next page
		fill_waiting_rows("USD", "ZAR", page=1)
		fill_waiting_rows("USD", "ZAR", page=1)
		follow_ups = h.queued_job_ids()[before:]
		self.assertEqual(len(follow_ups), 2)
		self.assertEqual(len(set(follow_ups)), 2)
		self.assertNotIn(hook_id, follow_ups)

	def test_a_rate_saved_while_the_fill_job_runs_queues_a_new_job(self):
		h.forget_fill_jobs()
		before = len(h.queued_job_ids())
		h.set_exchange_rate("USD", self.next_date(), 11)
		h.set_exchange_rate("USD", self.next_date(), 12)
		first, second = h.queued_job_ids()[before:]
		# two rates saved before the job starts are one job
		self.assertEqual(first, second)
		fill_waiting_rows("USD", "ZAR")  # the job starts
		h.set_exchange_rate("USD", self.next_date(), 13)
		self.assertNotEqual(h.queued_job_ids()[-1], first)

	def test_a_lock_timeout_on_one_document_does_not_stop_the_fill_job(self):
		self.stale_rates_not_allowed()
		frappe.db.delete("Commission Ledger", {"employee_exchange_rate": 0, "employee_currency": "USD"})
		early, late = self.next_date(), self.next_date()
		older = self.invoice()
		p.pay(older, 500, date=early)
		p.pay(older, 500, date=self.d2)
		# the older invoice lost a row, so syncing it posts that row again, which the failpoint stops
		frappe.db.delete(
			"Commission Ledger", {"reference_name": older.name, "employee_exchange_rate": (">", 0)}
		)
		newer = self.waiting(late)
		for day in (early, late):
			h.set_exchange_rate("USD", day, 10)
		FAIL_FOR.add(older.name)
		self.addCleanup(FAIL_FOR.clear)
		self.fail_ledger_inserts_with("raise_lock_timeout_for_marked")
		before = len(h.queued_jobs())
		self.assertEqual(fill_waiting_rows("USD", "ZAR", page=5), 1)
		self.assertEqual(self.sums(newer), (100, 10))
		self.assertEqual(self.sums(older)[1], 0)
		title = f"Commission fill stopped by the database for Sales Invoice {older.name}"
		log = frappe.get_last_doc("Error Log", {"method": title})
		self.assertEqual((log.reference_doctype, log.reference_name), ("Sales Invoice", older.name))
		# the page is tried again
		self.assertEqual(len(h.queued_jobs()) - before, 1)

	def test_a_filled_row_moves_the_employee_year_to_date_of_the_rows_after_it(self):
		self.stale_rates_not_allowed()
		missing = self.next_date()
		invoice = self.invoice()
		p.pay(invoice, 500, date=missing)
		p.pay(invoice, 500, date=self.d3)
		first, second = h.ledger(invoice.name)
		self.assertEqual((self.ytd(first)[3], self.ytd(second)[2]), (0, 0))
		h.set_exchange_rate("USD", missing, 20)
		sync_document("Sales Invoice", invoice.name)
		first, second = h.ledger(invoice.name)
		# 500 ZAR at 20 is 25 USD; the second payment (500 ZAR at 5, 100 USD) starts after it
		self.assertEqual(self.ytd(first)[2:], (0, 25))
		self.assertEqual(self.ytd(second)[2:], (25, 125))

	def test_two_filled_rows_of_one_document_chain_one_after_the_other(self):
		self.stale_rates_not_allowed()
		one, two = self.next_date(), self.next_date()
		invoice = self.invoice()
		p.pay(invoice, 500, date=one)
		p.pay(invoice, 500, date=two)
		h.set_exchange_rate("USD", one, 20)
		h.set_exchange_rate("USD", two, 10)
		sync_document("Sales Invoice", invoice.name)
		first, second = h.ledger(invoice.name)
		self.assertEqual(self.ytd(first)[2:], (0, 25))
		self.assertEqual(self.ytd(second)[2:], (25, 75))

	def test_preview_never_stops_for_a_missing_rate_but_the_save_does(self):
		person = self.person("USD")
		h.set_target(person, self.year, 50)
		draft = h.make_order(
			self.customer, [(self.item, 1, 1000)], team=[(person, 100)], date=self.d1, submit=False
		)
		frappe.db.delete("Currency Exchange")
		h.forget_request_cache()
		result = get_line_commission(frappe.as_json(draft))
		self.assertEqual(result["lines"][0]["commission_amount"], 100)
		with self.assertRaisesRegex(frappe.ValidationError, "no exchange rate from USD to ZAR"):
			draft.save()

	def test_a_sum_that_nets_to_a_float_crumb_holds_nothing_to_follow(self):
		crumb = 10.10 + 20.20 - 30.30
		self.assertTrue(crumb)
		rows = [
			frappe._dict(multiplier=1, commission_amount=z, employee_commission_amount=e, earned_amount=1)
			for z, e in ((10.10, 1.01), (20.20, 2.02), (-30.30, -3.03))
		]
		group = multiplier_groups(rows)[0]
		self.assertEqual((group.zar, group.employee), (0, 0))
		self.assertEqual(employee_part(5, crumb, 1), 0)
		self.assertIsNone(follow_ratio(5, crumb, 1, 10))
		# a correction after it looks up its own rate, it does not follow a garbage ratio
		fill = EmployeeFill("Sales Invoice", "X", "ZAR")
		correction = frappe._dict(entry_type="Earned", earned_amount=0, paid_share=0, commission_amount=5)
		self.assertIsNone(fill.follow(correction, [crumb, 1.0, 10.0], [0, 0, 0]))

	def test_fill_follows_rows_only_for_corrections_reversals_and_deductions(self):
		fill = EmployeeFill("Sales Invoice", "X", "ZAR")
		group = [100.0, 10.0, 10.0]
		earning = frappe._dict(entry_type="Earned", earned_amount=50, paid_share=0, commission_amount=50)
		correction = frappe._dict(entry_type="Earned", earned_amount=0, paid_share=0, commission_amount=50)
		reversal = frappe._dict(entry_type="Reversal", earned_amount=-1, paid_share=0, commission_amount=-50)
		deduction = frappe._dict(
			entry_type="Credit Note Deduction", earned_amount=-1, paid_share=0, commission_amount=-50
		)
		# a new earning looks up the rate of its own date, whatever the group holds
		self.assertIsNone(fill.follow(earning, group, [0, 0, 0]))
		self.assertEqual(fill.follow(correction, group, [0, 0, 0]), (10, 5))
		self.assertEqual(fill.follow(reversal, group, [0, 0, 0]), (10, -5))
		# a deduction follows the payments of its line, not the credit note's own rows
		self.assertEqual(fill.follow(deduction, [0, 0, 0], group), (10, -5))
		self.assertIsNone(fill.follow(deduction, group, [0, 0, 0]))

	def test_advance_source_without_company_currency_leaves_the_part_to_look_up_its_rate(self):
		def row(zar, employee):
			return frappe._dict(
				multiplier=1,
				commission_amount=zar,
				employee_commission_amount=employee,
				employee_currency="USD",
				employee_exchange_rate=10,
			)

		self.assertIsNone(AdvanceSource([row(0, 0)]).employee_for(1, 50))
		self.assertEqual(AdvanceSource([row(100, 10)]).employee_for(1, 50), ("USD", 10, 5))
