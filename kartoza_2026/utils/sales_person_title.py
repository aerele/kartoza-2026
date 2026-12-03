import frappe
from frappe import _


def validate_employee(doc, method=None):
	"""Sales Person validate: a salesperson (not a group) has an Employee. The form rule is client side only."""
	if not doc.is_group and not doc.employee:
		message = _("Employee is required for Sales Person <b>{0}</b>. Select the Employee or tick Is Group.")
		frappe.throw(message.format(doc.name), title=_("Employee Missing"), exc=frappe.MandatoryError)


def sync_employee_name(doc, method=None):
	"""Employee on_update: the Sales Persons of this Employee take the new full name."""
	if not doc.has_value_changed("employee_name"):
		return
	frappe.db.set_value(
		"Sales Person", {"employee": doc.name}, "employee_name", doc.employee_name, update_modified=False
	)


def fill_employee_names():
	"""Every Sales Person with an Employee takes the Employee's full name, in one query."""
	# raw SQL: the query builder leaves employee_name in SET unqualified, which both tables have
	frappe.db.sql(
		"""
		UPDATE `tabSales Person` sp
		JOIN `tabEmployee` e ON e.name = sp.employee
		SET sp.employee_name = e.employee_name
		WHERE sp.employee_name IS NULL OR sp.employee_name != e.employee_name
		"""
	)
