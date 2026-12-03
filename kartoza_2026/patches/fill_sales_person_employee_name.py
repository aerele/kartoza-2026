from kartoza_2026.setup.custom_fields import create_commission_fields
from kartoza_2026.utils.sales_person_title import fill_employee_names


def execute():
	"""Sales Persons made before the Employee Name field get the name of their Employee."""
	# custom fields are made after patches on migrate; the new column must exist first
	create_commission_fields()
	fill_employee_names()
