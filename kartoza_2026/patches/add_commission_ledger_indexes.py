import frappe

from kartoza_2026.kartoza_2026.doctype.commission_ledger.commission_ledger import on_doctype_update


def execute():
	"""Indexes for the year-to-date read and the rate fill: on_doctype_update only runs when the doctype changes."""
	frappe.reload_doc("kartoza_2026", "doctype", "commission_ledger")
	on_doctype_update()
