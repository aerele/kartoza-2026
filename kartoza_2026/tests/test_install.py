import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from kartoza_2026.setup.custom_fields import (
	STANDARD_COMMISSION_FIELDS,
	STANDARD_COMMISSION_SECTIONS,
	create_commission_fields,
	hide_standard_commission_fields,
	sales_team_section,
	set_sales_person_title,
	show_sales_team_section,
)
from kartoza_2026.tests import helpers as h
from kartoza_2026.utils.sales_person_title import fill_employee_names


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
			("Commission Ledger", "eligible_amount"),
			("Commission Ledger", "commission_amount"),
			("Commission Ledger", "employee_commission_amount"),
		]
		for doctype, fieldname in amounts:
			field = frappe.get_meta(doctype).get_field(fieldname)
			self.assertNotIn("Currency", field.label, f"{doctype}.{fieldname}")
			self.assertNotIn("(", field.label, f"{doctype}.{fieldname}")
		# ledger amounts that exist in more than one currency say which one, the form still adds the code
		named = {
			"net_amount": "Net Amount in Transaction Currency",
			"base_net_amount": "Net Amount in Company Currency",
			"employee_net_amount": "Net Amount in Employee Currency",
			"running_total_before": "Year-to-Date Sales Before in Company Currency",
			"running_total_after": "Year-to-Date Sales After in Company Currency",
			"employee_running_total_before": "Year-to-Date Sales Before in Employee Currency",
			"employee_running_total_after": "Year-to-Date Sales After in Employee Currency",
		}
		ledger = frappe.get_meta("Commission Ledger")
		self.assertEqual({name: ledger.get_field(name).label for name in named}, named)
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

	def test_line_commission_section_shows_only_for_items_with_grant_commission(self):
		for doctype in ("Sales Order Item", "Sales Invoice Item"):
			section = frappe.get_meta(doctype).get_field("commission_section")
			self.assertEqual(section.depends_on, "eval:doc.grant_commission", doctype)

	def test_target_currency_shows_only_on_the_sales_person_form(self):
		field = frappe.get_meta("Target Detail").get_field("target_currency")
		self.assertEqual(field.depends_on, "eval:parent.doctype == 'Sales Person'")

	def sales_person(self, **values):
		doc = {
			"doctype": "Sales Person",
			"sales_person_name": h.unique("SP"),
			"parent_sales_person": "Sales Team",
			"is_group": 0,
			**values,
		}
		return frappe.get_doc(doc)

	def test_sales_person_has_an_employee_name_field_and_is_titled_by_it(self):
		create_commission_fields()
		set_sales_person_title()
		frappe.clear_cache(doctype="Sales Person")
		meta = frappe.get_meta("Sales Person")
		field = meta.get_field("employee_name")
		self.assertEqual(
			(field.fieldtype, field.read_only, field.fetch_from), ("Data", 1, "employee.employee_name")
		)
		fieldnames = [f.fieldname for f in meta.fields]
		self.assertEqual(fieldnames.index("employee_name"), fieldnames.index("employee") + 1)
		self.assertEqual((meta.title_field, meta.show_title_field_in_link), ("employee_name", 1))
		self.assertEqual(meta.search_fields, "parent_sales_person,employee_name")
		self.assertEqual(meta.get_field("employee").mandatory_depends_on, "eval:!doc.is_group")

	def test_sales_person_takes_the_full_name_of_its_employee_on_save(self):
		employee = frappe.get_doc("Employee", h.make_employee())
		person = self.sales_person(employee=employee.name).insert(ignore_permissions=True)
		self.assertEqual(person.employee_name, employee.employee_name)
		self.assertEqual(frappe.get_doc("Sales Person", person.name).employee_name, employee.employee_name)

	def test_a_renamed_employee_renames_its_sales_persons_without_touching_the_record(self):
		employee = frappe.get_doc("Employee", h.make_employee())
		person = self.sales_person(employee=employee.name).insert(ignore_permissions=True)
		other = frappe.get_doc("Sales Person", h.make_sales_person())
		modified = frappe.db.get_value("Sales Person", person.name, "modified")
		employee.first_name = h.unique("Renamed")
		employee.save(ignore_permissions=True)
		self.assertTrue(employee.employee_name.startswith("Renamed"))
		self.assertEqual(
			frappe.db.get_value("Sales Person", person.name, "employee_name"), employee.employee_name
		)
		self.assertEqual(frappe.db.get_value("Sales Person", person.name, "modified"), modified)
		self.assertNotEqual(
			frappe.db.get_value("Sales Person", other.name, "employee_name"), employee.employee_name
		)

	def test_stray_spaces_in_an_employee_name_never_reach_its_sales_person(self):
		employee = frappe.get_doc("Employee", h.make_employee())
		first = employee.first_name
		employee.first_name = f" {first}  "
		employee.last_name = "Arunachalam "
		employee.save(ignore_permissions=True)
		self.assertEqual(employee.employee_name, f" {first}   Arunachalam ")
		clean = f"{first} Arunachalam"
		person = self.sales_person(employee=employee.name).insert(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Sales Person", person.name, "employee_name"), clean)
		# a rename reaches the Sales Person clean too
		employee.middle_name = " Devi "
		employee.save(ignore_permissions=True)
		self.assertEqual(
			frappe.db.get_value("Sales Person", person.name, "employee_name"), f"{first} Devi Arunachalam"
		)
		# the migrate patch cleans a name stored before this rule
		frappe.db.set_value("Sales Person", person.name, "employee_name", "old  name ", update_modified=False)
		fill_employee_names()
		self.assertEqual(
			frappe.db.get_value("Sales Person", person.name, "employee_name"), f"{first} Devi Arunachalam"
		)

	def test_a_salesperson_needs_an_employee_but_a_group_does_not(self):
		set_sales_person_title()
		frappe.clear_cache(doctype="Sales Person")
		with self.assertRaises(frappe.MandatoryError):
			self.sales_person().insert(ignore_permissions=True)
		group = self.sales_person(is_group=1).insert(ignore_permissions=True)
		self.assertFalse(group.employee)
