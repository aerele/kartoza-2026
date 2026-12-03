import frappe
from frappe import _


def validate_employee(doc, method=None):
	"""Sales Person validate: a salesperson (not a group) has an Employee. The form rule is client side only."""
	if not doc.is_group and not doc.employee:
		message = _("Employee is required for Sales Person <b>{0}</b>. Select the Employee or tick Is Group.")
		frappe.throw(message.format(doc.name), title=_("Employee Missing"), exc=frappe.MandatoryError)


def clean_name(name: str | None) -> str | None:
	"""One space between the parts of a name and none at the ends."""
	# ERPNext joins First, Middle and Last Name as typed, so "Sowmya " + "Arunachalam" has two spaces
	return " ".join((name or "").split()) or None


def clean_employee_name(doc, method=None):
	"""Sales Person validate: the fetched Employee name is shown without stray spaces."""
	doc.employee_name = clean_name(doc.employee_name)


def sync_employee_name(doc, method=None):
	"""Employee on_update: the Sales Persons of this Employee take the new full name."""
	if not doc.has_value_changed("employee_name"):
		return
	frappe.db.set_value(
		"Sales Person",
		{"employee": doc.name},
		"employee_name",
		clean_name(doc.employee_name),
		update_modified=False,
	)


def fill_employee_names():
	"""Every Sales Person with an Employee takes the Employee's full name without stray spaces."""
	person = frappe.qb.DocType("Sales Person")
	employee = frappe.qb.DocType("Employee")
	rows = (
		frappe.qb.from_(person)
		.join(employee)
		.on(employee.name == person.employee)
		.select(person.name, person.employee_name, employee.employee_name.as_("full_name"))
		.run(as_dict=True)
	)
	for row in rows:
		name = clean_name(row.full_name)
		if row.employee_name != name:
			frappe.db.set_value("Sales Person", row.name, "employee_name", name, update_modified=False)
