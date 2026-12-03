from kartoza_2026.setup.custom_fields import create_commission_fields
from kartoza_2026.utils.sales_person_title import fill_employee_names


def execute():
	"""Sales Persons get the name of their Employee without stray spaces; run again to clean existing names."""
	# custom fields are made after patches on migrate; the new column must exist first
	create_commission_fields()
	fill_employee_names()
