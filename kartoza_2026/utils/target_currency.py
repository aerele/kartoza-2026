from contextlib import contextmanager

import frappe
from erpnext import get_company_currency
from erpnext.setup.utils import get_exchange_rate
from frappe import _
from frappe.utils import flt, formatdate, getdate
from frappe.utils.caching import request_cache

MISS_PREFIX = "kartoza_2026:rate_miss"
MISS_SECONDS = 600
NO_LOG_FLAG = "kartoza_2026_no_rate_log"


def fill_target_currency(doc, method=None):
	"""Sales Person validate: target rows take the Employee's pay currency, every row when the Employee changed."""
	if doc.employee and not frappe.has_permission("Employee", "read", doc.employee):
		return  # the user may not read that Employee: the rows stay as they were
	currency = employee_pay_currency(doc.employee)
	if not currency:
		return
	new_employee = not doc.is_new() and doc.has_value_changed("employee")
	for row in doc.get("targets") or []:
		if new_employee or not row.get("target_currency"):
			row.target_currency = currency


def fill_existing_sales_persons():
	"""After migrate: empty target rows of every Sales Person take its Employee's pay currency."""
	people = frappe.get_all("Sales Person", filters={"employee": ("is", "set")}, fields=["name", "employee"])
	for person in people:
		empty = {"parenttype": "Sales Person", "parent": person.name, "target_currency": ("is", "not set")}
		rows = frappe.get_all("Target Detail", filters=empty, pluck="name")
		currency = rows and employee_pay_currency(person.employee)
		for row in rows if currency else []:
			frappe.db.set_value("Target Detail", row, "target_currency", currency, update_modified=False)


@frappe.whitelist(methods=["POST"])
def get_payroll_currency(employee: str):
	"""Currency the form puts on the target rows when the Employee is chosen or a row is added."""
	if not isinstance(employee, str):
		frappe.throw(_("Employee must be a name."), title=_("Invalid Employee"))
	frappe.has_permission("Sales Person", "write", throw=True)
	frappe.has_permission("Employee", "read", employee, throw=True)
	return employee_pay_currency(employee)


@frappe.whitelist(methods=["POST"])
def get_employee_rate(sales_person: str, company: str, date: str):
	"""Employee currency and rate the form shows as soon as a salesperson is chosen on an order or invoice.

	The rate ERPNext finds, like the save; a missing rate comes back as 0 and the save says what to add."""
	for value in (sales_person, company, date):
		if not isinstance(value, str) or not value:
			frappe.throw(_("Sales person, company and date must be given."), title=_("Invalid Request"))
	frappe.has_permission("Sales Person", "read", sales_person, throw=True)
	currency = person_currency(sales_person, company)
	return {"currency": currency, "rate": latest_rate(currency, get_company_currency(company), getdate(date))}


def employee_pay_currency(employee):
	"""Currency the Employee is paid in: the payroll bank account's, else the Employee's company currency."""
	if not employee:
		return None
	company = frappe.db.get_value("Employee", employee, "company")
	return payroll_currency(employee) or (company and get_company_currency(company)) or None


def payroll_currency(employee):
	"""Employee > Payroll Payable Bank Account > company account > account currency, or None."""
	if not employee or not frappe.get_meta("Employee").has_field("payroll_payable_account"):
		return None
	bank_account = frappe.db.get_value("Employee", employee, "payroll_payable_account")
	account = bank_account and frappe.db.get_value("Bank Account", bank_account, "account")
	return (account and frappe.db.get_value("Account", account, "account_currency")) or None


@request_cache
def person_currency(sales_person, company):
	"""Currency the Sales Person's Employee is paid in (payroll bank account), else the company currency."""
	employee = frappe.db.get_value("Sales Person", sales_person, "employee")
	return payroll_currency(employee) or get_company_currency(company)


def pays_in_company_currency(sales_person, company):
	"""Such a salesperson's rate is always 1, whatever a user types."""
	return person_currency(sales_person, company) == get_company_currency(company)


def employee_rate(sales_person, company, date, throw=True, reference=None):
	"""(employee currency, company currency per unit of it) of the person on the date."""
	currency = person_currency(sales_person, company)
	rate = rate_to_company(currency, get_company_currency(company), date, throw, sales_person, reference)
	return currency, rate


def rate_to_company(currency, company_currency, date, throw=True, who=None, reference=None):
	"""Company currency per unit of currency on the date, the rate ERPNext finds for a sale.

	A missing rate stops the save when throw is set. Otherwise it is logged once and 0 comes back.
	who: the salesperson it is for. reference: (doctype, name) of the document waiting for it."""
	rate = latest_rate(currency, company_currency, getdate(date))
	if rate:
		return rate
	if throw:
		for_whom = _(" for {0}").format(who) if who else ""
		frappe.throw(
			_(
				"There is no exchange rate from {0} to {1} on {2}{3}. Add a Currency Exchange record "
				"with For Selling ticked, dated on or before {2}, then save again."
			).format(currency, company_currency, formatdate(date), for_whom),
			title=_("Exchange Rate Missing"),
		)
	if not frappe.flags.get(NO_LOG_FLAG):
		log_missing_rate(currency, company_currency, getdate(date), who, reference)
	return 0.0


@request_cache
def log_missing_rate(currency, company_currency, date, who, reference):
	"""One Error Log per request, and per document when it is known, naming the pair to add."""
	title = f"Exchange rate missing: {currency} to {company_currency}"
	doctype, name = reference or (None, None)
	if doctype and frappe.db.exists(
		"Error Log", {"method": title, "reference_doctype": doctype, "reference_name": name}
	):
		return
	frappe.log_error(
		title=title,
		message=(
			f"No Currency Exchange record from {currency} to {company_currency} on or before {date}"
			f"{f' for {who}' if who else ''}. Add the Currency Exchange record: the ledger fills itself."
		),
		reference_doctype=doctype,
		reference_name=name,
	)


@request_cache
def latest_rate(currency, company_currency, date):
	"""Rate on the date as ERPNext's own get_exchange_rate finds it (also for the customer's rate on an order).

	Currency Exchange 'For Selling' records on or before the date (stale days as set), else the online
	provider of Currency Exchange Settings when it is enabled. 0 when there is none, remembered for a few
	minutes so that saves, previews and syncs do not ask the provider again."""
	if currency == company_currency:
		return 1.0
	key = miss_key(currency, company_currency, date)
	# expires: a key that runs out must not be kept for the whole request by Frappe's local copy
	if frappe.cache.get_value(key, expires=True):
		return 0.0
	rate = ask_erpnext(currency, company_currency, date)
	if rate is None:
		return 0.0  # a refusal for this user says nothing about what the provider would tell another
	if not rate:
		frappe.cache.set_value(key, 1, expires_in_sec=MISS_SECONDS)
	return rate


def ask_erpnext(currency, company_currency, date):
	"""ERPNext's rate, None when this user may not ask the provider. What it tells the user on the way is not for us to show."""
	shown = len(frappe.local.message_log)
	try:
		return flt(get_exchange_rate(currency, company_currency, date, "for_selling"))
	except frappe.PermissionError:
		# only system users may ask the online provider; for anyone else the rate counts as missing
		return None
	finally:
		del frappe.local.message_log[shown:]


def miss_key(currency, company_currency, date):
	return f"{MISS_PREFIX}:{currency}:{company_currency}:{date}"


def forget_missing_rates(from_currency=None, to_currency=None):
	"""A record for the pair (either direction, ERPNext 16 inverts one) makes the remembered misses stale."""
	if not (from_currency and to_currency):
		return frappe.cache.delete_keys(f"{MISS_PREFIX}:")
	for pair in ((from_currency, to_currency), (to_currency, from_currency)):
		frappe.cache.delete_keys(f"{MISS_PREFIX}:{pair[0]}:{pair[1]}:")


def forget_all_missing_rates(doc, method=None):
	"""Currency Exchange Settings / Accounts Settings on_update: stale days or the provider changed."""
	forget_missing_rates()


@contextmanager
def without_error_logs():
	"""A missing rate is logged for the ledger, never while a form only previews."""
	frappe.flags[NO_LOG_FLAG] = True
	try:
		yield
	finally:
		frappe.flags.pop(NO_LOG_FLAG, None)
