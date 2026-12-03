import json

import frappe
from frappe import _
from frappe.utils import flt

from kartoza_2026.utils.sales_team import preview_employee_amounts
from kartoza_2026.utils.target_currency import without_error_logs
from kartoza_2026.utils.validation import calculate_commission

PREVIEW_DOCTYPES = ("Sales Order", "Sales Invoice")


@frappe.whitelist(methods=["POST"])
def get_line_commission(doc: str):
	"""Commission of every line and the totals of an unsaved Sales Order / Sales Invoice, for the form."""
	data = parse_document(doc)
	check_access(data)
	document = frappe.get_doc(data)
	for row in document.items:
		# the Item Group comes from the Item, never from what the browser sent
		if row.item_code:
			row.item_group = frappe.get_cached_value("Item", row.item_code, "item_group")
	with without_error_logs():
		calculate_commission(document, throw=False)
		preview_employee_amounts(document)
	return {
		"lines": [
			{
				"name": row.name,
				"commission_classification": row.commission_classification or "",
				"commission_percent": flt(row.commission_percent),
				"commission_factor": flt(row.commission_factor),
				"classification_not_applicable": row.get("classification_not_applicable") or 0,
				"commission_amount": flt(row.commission_amount),
				"base_commission_amount": flt(row.base_commission_amount),
				"target_multiplier": row.target_multiplier or "",
			}
			for row in document.items
		],
		"incentives": [flt(row.incentives) for row in document.get("sales_team") or []],
		"team": [
			{
				"allocated_amount": flt(row.allocated_amount),
				"sales_net_total": flt(row.sales_net_total),
				"sales_incentives": flt(row.sales_incentives),
				"employee_net_total": flt(row.employee_net_total),
				"employee_incentives": flt(row.employee_incentives),
			}
			for row in document.get("sales_team") or []
		],
		"total_commission_amount": flt(document.total_commission_amount),
		"base_total_commission_amount": flt(document.base_total_commission_amount),
	}


def parse_document(doc):
	data = json.loads(doc)
	if not isinstance(data, dict) or data.get("doctype") not in PREVIEW_DOCTYPES:
		frappe.throw(
			_("Commission can only be previewed for a Sales Order or a Sales Invoice."),
			title=_("Not Allowed"),
		)
	for field in ("customer", "company"):
		if data.get(field) is not None and not isinstance(data[field], str):
			frappe.throw(_("<b>{0}</b> must be text.").format(field.title()), title=_("Not Allowed"))
	check_rows(data)
	# a preview is of an unsaved draft: the name and the status the browser sends decide nothing
	data.pop("name", None)
	data["docstatus"] = 0
	return data


def check_rows(data):
	for field in ("items", "sales_team"):
		rows = data.get(field) or []
		if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
			frappe.throw(_("<b>{0}</b> must be a list of rows.").format(field), title=_("Not Allowed"))
	for row in data.get("sales_team") or []:
		# a row the user has just added has no salesperson yet
		if row.get("sales_person") is not None and not isinstance(row["sales_person"], str):
			frappe.throw(_("A salesperson must be a name."), title=_("Not Allowed"))


def check_access(data):
	frappe.has_permission(data["doctype"], "read", throw=True)
	for doctype, field in (("Customer", "customer"), ("Company", "company")):
		if data.get(field):
			frappe.has_permission(doctype, "read", doc=data[field], throw=True)
	for row in data.get("sales_team") or []:
		if row.get("sales_person"):
			frappe.has_permission("Sales Person", "read", doc=row["sales_person"], throw=True)
