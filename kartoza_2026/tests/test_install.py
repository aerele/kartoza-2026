import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from kartoza_2026.setup.custom_fields import (
	STANDARD_COMMISSION_FIELDS,
	STANDARD_COMMISSION_SECTIONS,
	hide_standard_commission_fields,
	sales_team_section,
	show_sales_team_section,
)
from kartoza_2026.tests import helpers as h


class TestInstall(h.CommissionTestCase):
	def test_sales_team_section_is_shown_again_after_another_app_hides_it(self):
		for doctype in ("Sales Order", "Sales Invoice"):
			make_property_setter(doctype, sales_team_section(doctype), "hidden", 1, "Check")
		show_sales_team_section()
		for doctype in ("Sales Order", "Sales Invoice"):
			frappe.clear_cache(doctype=doctype)
			section = frappe.get_meta(doctype).get_field(sales_team_section(doctype))
			self.assertEqual(section.hidden, 0, doctype)

	def test_erpnext_commission_section_is_hidden_and_the_sales_team_stays_visible(self):
		hide_standard_commission_fields()
		show_sales_team_section()
		for doctype, section in STANDARD_COMMISSION_SECTIONS.items():
			frappe.clear_cache(doctype=doctype)
			meta = frappe.get_meta(doctype)
			self.assertEqual(meta.get_field(section).hidden, 1, doctype)
			self.assertEqual({meta.get_field(f).hidden for f in STANDARD_COMMISSION_FIELDS}, {1}, doctype)
			self.assertEqual(meta.get_field(sales_team_section(doctype)).hidden, 0, doctype)

	def test_sales_commission_totals_section_is_hidden(self):
		for doctype in ("Sales Order", "Sales Invoice"):
			meta = frappe.get_meta(doctype)
			section = next(f for f in meta.fields if f.label == "Sales Commission")
			self.assertEqual(section.hidden, 1, doctype)
			for fieldname in ("total_commission_amount", "base_total_commission_amount"):
				self.assertEqual(meta.get_field(fieldname).hidden, 1, doctype)

	def test_amount_labels_name_no_currency_and_fields_carry_no_description(self):
		"""The form adds the currency code to amount labels, like ERPNext; the labels themselves name none."""
		amounts = [
			("Sales Order Item", "base_commission_amount"),
			("Sales Order", "base_total_commission_amount"),
			("Sales Team", "employee_net_total"),
			("Sales Team", "employee_incentives"),
			("Commission Ledger", "base_net_amount"),
			("Commission Ledger", "eligible_amount"),
			("Commission Ledger", "commission_amount"),
			("Commission Ledger", "running_total_before"),
			("Commission Ledger", "employee_commission_amount"),
			("Commission Ledger", "employee_running_total_after"),
		]
		for doctype, fieldname in amounts:
			field = frappe.get_meta(doctype).get_field(fieldname)
			self.assertNotIn("Currency", field.label, f"{doctype}.{fieldname}")
			self.assertNotIn("(", field.label, f"{doctype}.{fieldname}")
		for doctype, fieldname in (
			("Commission Ledger", "eligible_amount"),
			("Sales Order", "commission_target_split"),
		):
			self.assertFalse(
				frappe.get_meta(doctype).get_field(fieldname).description, f"{doctype}.{fieldname}"
			)

	def test_ledger_has_the_indexes_the_year_to_date_and_the_rate_fill_read_by(self):
		columns = {}
		for row in frappe.db.sql("show index from `tabCommission Ledger`", as_dict=True):
			columns.setdefault(row.Key_name, []).append(row.Column_name)
		self.assertIn(["sales_person", "fiscal_year", "creation"], columns.values())
		self.assertIn(["employee_exchange_rate", "employee_currency"], columns.values())

	def test_sales_team_row_form_has_three_currency_sections_in_two_columns_each(self):
		blocks = []
		for field in frappe.get_meta("Sales Team").fields:
			if field.fieldtype == "Section Break":
				blocks.append([field.label or "", 1])
			elif field.fieldtype == "Column Break":
				blocks[-1][1] += 1
			elif not blocks:
				blocks.append(["", 1])
		self.assertEqual(
			blocks,
			[
				["", 2],
				["Transaction Currency", 2],
				["Company Currency", 2],
				["Employee Currency", 2],
			],
		)

	def test_sales_team_currency_fields_show_only_on_orders_and_invoices(self):
		meta = frappe.get_meta("Sales Team")
		shown = "eval:in_list(['Sales Order','Sales Invoice'], doc.parenttype)"
		for fieldname in (
			"sales_currency_section",
			"sales_net_total",
			"sales_incentives",
			"company_currency_section",
			"employee_currency_section",
			"employee_currency",
			"employee_net_total",
			"employee_exchange_rate",
			"employee_incentives",
		):
			self.assertEqual(meta.get_field(fieldname).depends_on, shown, fieldname)

	def test_target_currency_shows_only_on_the_sales_person_form(self):
		field = frappe.get_meta("Target Detail").get_field("target_currency")
		self.assertEqual(field.depends_on, "eval:parent.doctype == 'Sales Person'")
