import json

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

MODULE = "Kartoza 2026"
CLASSIFICATION_OPTIONS = "\nNew\nRenewal"
COMPANY_CURRENCY = "Company:company:default_currency"
# a line of a group that is not classified shows neither field
CLASSIFIED_ONLY = "eval:!doc.classification_not_applicable"


def line_fields(insert_after):
	"""Per-line commission on Sales Order Item / Sales Invoice Item. Hidden on print."""
	common = {"read_only": 1, "no_copy": 1, "print_hide": 1}
	return [
		{
			"fieldname": "commission_section",
			"label": "Commission",
			"fieldtype": "Section Break",
			"insert_after": insert_after,
			"collapsible": 1,
			# an item without Grant Commission earns nothing, so its line shows no Commission section
			"depends_on": "eval:doc.grant_commission",
		},
		{
			**common,
			# editable: the system suggests New or Renewal, the user may change it
			"read_only": 0,
			"fieldname": "commission_classification",
			"label": "Classification",
			"fieldtype": "Select",
			"options": CLASSIFICATION_OPTIONS,
			"depends_on": CLASSIFIED_ONLY,
			"insert_after": "commission_section",
		},
		{
			# set by the form when the user picks the classification (also blank); never copied
			"fieldname": "classification_by_user",
			"label": "Classification Chosen by User",
			"fieldtype": "Check",
			"hidden": 1,
			"no_copy": 1,
			"print_hide": 1,
			"insert_after": "commission_classification",
		},
		{
			# set by the server when the line's Item Group is not classified: factor 1, no classification
			"fieldname": "classification_not_applicable",
			"label": "Classification Not Applicable",
			"fieldtype": "Check",
			"read_only": 1,
			"hidden": 1,
			"no_copy": 1,
			"print_hide": 1,
			"insert_after": "classification_by_user",
		},
		{
			**common,
			"fieldname": "commission_percent",
			"label": "Commission %",
			"fieldtype": "Percent",
			"insert_after": "commission_classification",
		},
		{
			**common,
			"fieldname": "commission_factor",
			"label": "Classification Factor",
			"fieldtype": "Float",
			"depends_on": CLASSIFIED_ONLY,
			"insert_after": "commission_percent",
		},
		{
			"fieldname": "commission_column_break",
			"fieldtype": "Column Break",
			"insert_after": "commission_factor",
		},
		{
			**common,
			"fieldname": "commission_amount",
			"label": "Commission Amount",
			"fieldtype": "Currency",
			"options": "currency",
			"insert_after": "commission_column_break",
		},
		{
			**common,
			"fieldname": "base_commission_amount",
			"label": "Estimated Commission",
			"fieldtype": "Currency",
			"options": COMPANY_CURRENCY,
			"insert_after": "commission_amount",
		},
		{
			**common,
			"fieldname": "target_multiplier",
			"label": "Annual Target Escalator",
			"fieldtype": "Data",
			"insert_after": "base_commission_amount",
		},
	]


def team_fields():
	"""Net total and commission of every Sales Team row in transaction, company and employee currency.

	Row detail in two columns. Only the rows of an order or invoice show it. ERPNext's Contribution and
	Incentives form the company currency section."""
	only_documents = "eval:in_list(['Sales Order','Sales Invoice'], doc.parenttype)"
	common = {
		"read_only": 1,
		"no_copy": 1,
		"allow_on_submit": 1,
		"print_hide": 1,
		"depends_on": only_documents,
	}
	section = {"fieldtype": "Section Break", "depends_on": only_documents}
	column = {"fieldtype": "Column Break"}
	amount = {**common, "fieldtype": "Currency"}
	return [
		{**column, "fieldname": "sales_person_column", "insert_after": "contact_no"},
		{
			**section,
			"fieldname": "sales_currency_section",
			"label": "Transaction Currency",
			"insert_after": "allocated_percentage",
		},
		{
			**amount,
			"fieldname": "sales_net_total",
			"label": "Net Total",
			"options": "currency",
			"insert_after": "sales_currency_section",
		},
		{**column, "fieldname": "sales_currency_column", "insert_after": "sales_net_total"},
		{
			**amount,
			"fieldname": "sales_incentives",
			"label": "Commission",
			"options": "currency",
			"insert_after": "sales_currency_column",
		},
		{
			**section,
			"fieldname": "company_currency_section",
			"label": "Company Currency",
			"insert_after": "sales_incentives",
		},
		{**column, "fieldname": "company_currency_column", "insert_after": "allocated_amount"},
		{
			**section,
			"fieldname": "employee_currency_section",
			"label": "Employee Currency",
			"insert_after": "incentives",
		},
		{
			**common,
			"fieldname": "employee_currency",
			"label": "Employee Currency",
			"fieldtype": "Link",
			"options": "Currency",
			"insert_after": "employee_currency_section",
		},
		{
			**amount,
			"fieldname": "employee_net_total",
			"label": "Employee Net Total",
			"options": "employee_currency",
			"insert_after": "employee_currency",
		},
		{**column, "fieldname": "employee_currency_column", "insert_after": "employee_net_total"},
		{
			**common,
			# the user may type the rate while the document is a draft; it is frozen on submit
			"read_only": 0,
			"read_only_depends_on": "eval:parent.docstatus != 0",
			"fieldname": "employee_exchange_rate",
			"label": "Employee Exchange Rate",
			"fieldtype": "Float",
			"precision": "9",
			"insert_after": "employee_currency_column",
			"description": "",
		},
		{
			**amount,
			"fieldname": "employee_incentives",
			"label": "Employee Commission",
			"options": "employee_currency",
			"insert_after": "employee_exchange_rate",
		},
		{
			**amount,
			# what the annual target counts: invoice lines made from an order are counted on the order
			"fieldname": "employee_counted_total",
			"label": "Employee Net Total Counted for Target",
			"options": "employee_currency",
			"hidden": 1,
			"insert_after": "employee_incentives",
		},
		{
			**common,
			"read_only": 0,
			# set by the form when the user types the rate; that rate is then kept
			"fieldname": "employee_rate_by_user",
			"label": "Exchange Rate Typed by User",
			"fieldtype": "Check",
			"hidden": 1,
			"insert_after": "employee_counted_total",
		},
	]


def header_fields(insert_after):
	"""Order / invoice commission totals, kept for the app's own use and hidden from the form and print."""
	totals = {"read_only": 1, "no_copy": 1, "print_hide": 1, "hidden": 1}
	return [
		{
			"fieldname": "sales_commission_section",
			"label": "Sales Commission",
			"fieldtype": "Section Break",
			"hidden": 1,
			"insert_after": insert_after,
			"collapsible": 1,
		},
		{
			"fieldname": "commission_column_break",
			"fieldtype": "Column Break",
			"insert_after": "sales_commission_section",
		},
		{
			**totals,
			"fieldname": "total_commission_amount",
			"label": "Total Commission Amount",
			"fieldtype": "Currency",
			"options": "currency",
			"insert_after": "commission_column_break",
		},
		{
			**totals,
			"fieldname": "base_total_commission_amount",
			"label": "Total Commission Amount",
			"fieldtype": "Currency",
			"options": COMPANY_CURRENCY,
			"insert_after": "total_commission_amount",
		},
		{
			**totals,
			"fieldname": "commission_target_split",
			"label": "Annual Target Split",
			"fieldtype": "Small Text",
			"hidden": 1,
			"insert_after": "base_total_commission_amount",
			"description": "",
		},
	]


CUSTOM_FIELDS = {
	"Sales Order": header_fields("sales_team"),
	"Sales Invoice": header_fields("sales_team"),
	"Sales Order Item": line_fields("gross_profit"),
	"Sales Invoice Item": line_fields("base_net_amount"),
	"Sales Team": team_fields(),
	"Target Detail": [
		{
			"fieldname": "target_currency",
			"label": "Target Currency",
			"fieldtype": "Link",
			"options": "Currency",
			"insert_after": "target_amount",
			"in_list_view": 0,
			"columns": 0,
			"depends_on": "eval:parent.doctype == 'Sales Person'",
			"description": "",
		}
	],
	"Sales Person": [
		{
			"fieldname": "employee_name",
			"label": "Employee Name",
			"fieldtype": "Data",
			"fetch_from": "employee.employee_name",
			"read_only": 1,
			"in_list_view": 1,
			"insert_after": "employee",
		}
	],
	"Item Group": [
		{
			"fieldname": "classification_applicable",
			"label": "Is Classification Factor Applicable",
			"fieldtype": "Check",
			"default": "0",
			"insert_after": "is_group",
		}
	],
	"Item": [
		{
			"fieldname": "commission_percent",
			"label": "Commission %",
			"fieldtype": "Percent",
			"insert_after": "grant_commission",
			"depends_on": "eval:doc.grant_commission",
		}
	],
}


def create_commission_fields():
	create_custom_fields(with_module(CUSTOM_FIELDS), update=True)
	set_sales_team_field_order()


# ERPNext 16 moves a custom Section or Column Break past the standard fields that follow its anchor, so the
# row form of a Sales Team would lose its Company Currency section. This fixed order is what Frappe sorts by first.
SALES_TEAM_ORDER = [
	"sales_person",
	"contact_no",
	"sales_person_column",
	"allocated_percentage",
	"sales_currency_section",
	"sales_net_total",
	"sales_currency_column",
	"sales_incentives",
	"company_currency_section",
	"allocated_amount",
	"company_currency_column",
	"commission_rate",
	"incentives",
	"employee_currency_section",
	"employee_currency",
	"employee_net_total",
	"employee_currency_column",
	"employee_exchange_rate",
	"employee_incentives",
	"employee_counted_total",
	"employee_rate_by_user",
]


def set_sales_team_field_order():
	"""Sales Team: the row form keeps its three currency sections of two columns each."""
	name = "Sales Team-main-field_order"
	if frappe.db.get_value("Property Setter", name, "value") == json.dumps(SALES_TEAM_ORDER):
		return
	make_property_setter(
		"Sales Team", None, "field_order", json.dumps(SALES_TEAM_ORDER), "Code", for_doctype=True
	)
	frappe.db.set_value("Property Setter", name, "module", MODULE)


def with_module(custom_fields):
	"""Every field belongs to the app's module, so uninstalling the app removes them."""
	return {
		doctype: [{**field, "module": MODULE} for field in fields]
		for doctype, fields in custom_fields.items()
	}


# Section holding the Sales Partner commission fields (Sales Invoice moved it in v16)
STANDARD_COMMISSION_SECTIONS = {
	"Sales Order": "sales_team_section_break",
	"Sales Invoice": "commission_section",
}
# ERPNext's own commission figures; the app works commission out itself
STANDARD_COMMISSION_FIELDS = ("amount_eligible_for_commission", "commission_rate", "total_commission")


def hide_standard_commission_fields():
	"""Hide ERPNext's Commission section with Sales Partner; the app works commission out itself."""
	for doctype, section in STANDARD_COMMISSION_SECTIONS.items():
		set_hidden(doctype, section, 1)
		for fieldname in STANDARD_COMMISSION_FIELDS:
			set_hidden(doctype, fieldname, 1)


def set_hidden(doctype, fieldname, hidden):
	make_property_setter(doctype, fieldname, "hidden", hidden, "Check")
	frappe.db.set_value("Property Setter", f"{doctype}-{fieldname}-hidden", "module", MODULE)


def show_sales_team_section():
	"""Other apps hide the Sales Team section of orders and invoices; commission needs it visible."""
	for doctype in ("Sales Order", "Sales Invoice"):
		section = sales_team_section(doctype)
		if section:
			set_hidden(doctype, section, 0)


def sales_team_section(doctype):
	"""The section break that holds the Sales Team table (its field name differs between versions)."""
	section = None
	for field in frappe.get_meta(doctype).fields:
		if field.fieldname == "sales_team":
			return section
		if field.fieldtype == "Section Break":
			section = field.fieldname
	return None


def make_target_distribution_optional():
	"""Sales Person Targets: the annual target needs no Monthly Distribution."""
	name = "Target Detail-distribution_id-reqd"
	if frappe.db.get_value("Property Setter", name, "value") == "0":
		return
	make_property_setter("Target Detail", "distribution_id", "reqd", 0, "Check")
	frappe.db.set_value("Property Setter", name, "module", MODULE)


def narrow_target_qty_column():
	"""Sales Person Targets: Target Qty takes one grid column so Target Currency fits next to it."""
	name = "Target Detail-target_qty-columns"
	if frappe.db.get_value("Property Setter", name, "value") == "1":
		return
	make_property_setter("Target Detail", "target_qty", "columns", 1, "Int")
	frappe.db.set_value("Property Setter", name, "module", MODULE)


def hide_sales_team_commission_rate():
	"""Sales Team: the Commission Rate column is not used, the incentives come from the line commission."""
	for property_name in ("hidden", "in_list_view"):
		name = f"Sales Team-commission_rate-{property_name}"
		value = "1" if property_name == "hidden" else "0"
		if frappe.db.get_value("Property Setter", name, "value") == value:
			continue
		make_property_setter("Sales Team", "commission_rate", property_name, int(value), "Check")
		frappe.db.set_value("Property Setter", name, "module", MODULE)


# The header section keeps its field name when the app is renamed; copies made under the app name are deleted
# (field, property, value, type): the Sales Person shows its Employee's full name wherever it is linked
SALES_PERSON_PROPERTIES = [
	(None, "title_field", "employee_name", "Data"),
	(None, "show_title_field_in_link", 1, "Check"),
	(None, "search_fields", "parent_sales_person,employee_name", "Data"),
	("employee", "mandatory_depends_on", "eval:!doc.is_group", "Data"),
]


def set_sales_person_title():
	"""Sales Person: titled by the Employee's name (the record id stays) and the Employee required, except on groups."""
	for fieldname, property_name, value, property_type in SALES_PERSON_PROPERTIES:
		name = f"Sales Person-{fieldname or 'main'}-{property_name}"
		if frappe.db.get_value("Property Setter", name, "value") == str(value):
			continue
		make_property_setter(
			"Sales Person", fieldname, property_name, value, property_type, for_doctype=not fieldname
		)
		frappe.db.set_value("Property Setter", name, "module", MODULE)


REMOVED_FIELDS = {
	"Sales Order Item": ["commission_note"],
	"Sales Invoice Item": ["commission_note"],
	"Sales Order": ["kartuza_2026_section", "kartoza_2026_section"],
	"Sales Invoice": ["kartuza_2026_section", "kartoza_2026_section"],
	# the currency is kept on each target row (Target Currency) instead
	"Sales Person": ["payroll_currency"],
}


def remove_old_fields():
	"""Delete fields the app no longer uses from sites that still have them."""
	for doctype, fieldnames in REMOVED_FIELDS.items():
		for fieldname in fieldnames:
			name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": fieldname})
			if name:
				frappe.delete_doc("Custom Field", name, ignore_permissions=True)
