"""Builders of real documents for the commission flow tests, on their own test company."""

from contextlib import contextmanager

import frappe
from erpnext.accounts.utils import get_fiscal_year, get_fiscal_years
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, getdate
from frappe.utils.background_jobs import get_job

from kartoza_2026.utils.target_currency import forget_missing_rates

COMPANY = "Commission Test Company"
ABBR = "_TCK"
BANK = f"Bank Accounts - {ABBR}"
VAT = f"VAT - {ABBR}"
WAREHOUSE = f"Stores - {ABBR}"
EMPLOYEE_TYPE = "full time"
FY_START_MONTH = 3


def fiscal_year_start():
	"""Start year of the fiscal year the tests live in: the current one, or the last one early in a new year."""
	today = getdate()
	year = today.year if today.month >= FY_START_MONTH else today.year - 1
	# the anchor date (15 June) must be in the past with room for day offsets after it
	return year if today >= getdate(f"{year}-06-30") else year - 1


FY_YEAR = fiscal_year_start()
# two years back to the next one, so the tests keep working as the calendar moves on
FISCAL_YEARS = tuple(range(FY_YEAR - 2, FY_YEAR + 2))
# the one fixed date every "today" of the tests is counted from: mid June of the test fiscal year, in the past
ANCHOR = f"{FY_YEAR}-06-15"


def anchor_date(offset=0):
	"""ANCHOR moved by offset days; the tests build their dates from this, never from the clock."""
	return add_days(ANCHOR, offset)


def ensure_test_environment():
	"""Create (once) the ZAR test company, its VAT account, the fiscal years and the currencies."""
	ensure_setup_fixtures()
	for currency in ("ZAR", "USD", "EUR"):
		frappe.db.set_value("Currency", currency, "enabled", 1)
	if not frappe.db.exists("Warehouse Type", "Transit"):
		# created by the ERPNext setup wizard; a site set up without it needs it for a new company
		frappe.get_doc({"doctype": "Warehouse Type", "name": "Transit"}).insert(ignore_permissions=True)
	if not frappe.db.exists("Company", COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": COMPANY,
				"abbr": ABBR,
				"default_currency": "ZAR",
				"country": "South Africa",
				"chart_of_accounts": "Standard",
			}
		).insert(ignore_permissions=True)
	ensure_other_company()
	ensure_fiscal_years()
	ensure_default_accounts()
	if not frappe.db.exists("Account", VAT):
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "VAT",
				"parent_account": f"Duties and Taxes - {ABBR}",
				"company": COMPANY,
				"account_type": "Tax",
				"account_currency": "ZAR",
			}
		).insert(ignore_permissions=True)
	ensure_employee_type()


def pin_rounding_method():
	"""The expected cents are those of Banker's Rounding, v15's default (v16 defaults to the legacy method)."""
	frappe.db.set_single_value("System Settings", "rounding_method", "Banker's Rounding")
	forget_rounding_method()


def forget_rounding_method():
	frappe.local.system_settings = None
	clear_system_settings_cache()


def ensure_other_company():
	"""Some tests need a second company; a site that only has the test company gets one."""
	if frappe.db.exists("Company", {"name": ("!=", COMPANY)}):
		return
	frappe.get_doc(
		{
			"doctype": "Company",
			"company_name": "Commission Other Company",
			"abbr": "_TCO",
			"default_currency": "ZAR",
			"country": "South Africa",
			"chart_of_accounts": "Standard",
		}
	).insert(ignore_permissions=True)


def ensure_default_accounts():
	"""A company made outside the setup wizard has no default accounts, and v16's chart has no Income Account type."""
	for field, account in (
		("default_income_account", "Sales"),
		("default_expense_account", "Cost of Goods Sold"),
		("default_cash_account", "Cash"),
		("round_off_account", "Round Off"),
		("write_off_account", "Write Off"),
		("exchange_gain_loss_account", "Exchange Gain/Loss"),
	):
		account = f"{account} - {ABBR}"
		if not frappe.db.get_value("Company", COMPANY, field) and frappe.db.exists("Account", account):
			frappe.db.set_value("Company", COMPANY, field, account)


def ensure_setup_fixtures():
	"""Root groups, genders, UOMs ... that the setup wizard creates; a site without a finished wizard lacks them."""
	if frappe.db.exists("Item Group", "All Item Groups"):
		return
	from erpnext.setup.setup_wizard.operations.install_fixtures import install as install_erpnext
	from frappe.desk.page.setup_wizard.install_fixtures import install as install_frappe

	install_frappe()
	install_erpnext("South Africa")
	frappe.get_doc(
		{
			"doctype": "Price List",
			"price_list_name": "Standard Selling",
			"enabled": 1,
			"selling": 1,
			"currency": "ZAR",
		}
	).insert(ignore_permissions=True)
	frappe.db.set_single_value("Selling Settings", "selling_price_list", "Standard Selling")


def ensure_employee_type():
	"""The kartoza app requires an Employee Type on every Employee."""
	if frappe.db.exists("Employee Type", EMPLOYEE_TYPE):
		return
	payable = frappe.db.get_value("Company", COMPANY, "default_payable_account")
	frappe.get_doc(
		{"doctype": "Employee Type", "employee_type": EMPLOYEE_TYPE, "payroll_payable_account": payable}
	).insert(ignore_permissions=True)


def fiscal_year_of(date):
	return get_fiscal_year(date, company=COMPANY)[0]


def ensure_fiscal_years():
	"""Fiscal years of the test company starting 1 March, unless the site already has one for the date."""
	for year in FISCAL_YEARS:
		if get_fiscal_years(f"{year}-03-01", company=COMPANY, boolean=True):
			continue
		frappe.get_doc(
			{
				"doctype": "Fiscal Year",
				"year": f"{year}-{year + 1} {ABBR}",
				"year_start_date": f"{year}-03-01",
				"year_end_date": add_days(f"{year + 1}-03-01", -1),
				"companies": [{"company": COMPANY}],
			}
		).insert(ignore_permissions=True)


def date_in(years_back, month_day):
	"""A date in the test fiscal year (starting 1 March) minus years_back, e.g. date_in(1, "06-10").

	Months January and February belong to the second calendar year of the fiscal year.
	"""
	year = FY_YEAR - years_back
	if int(month_day.split("-")[0]) < FY_START_MONTH:
		year += 1
	return f"{year}-{month_day}"


def unique(prefix):
	return f"{prefix} {frappe.generate_hash(length=6)}"


def set_settings(factors=None, **values):
	"""Save Commission Settings. factors=(new, renewal) replaces the classification factor rows."""
	settings = frappe.get_single("Commission Settings")
	settings.update(values)
	if factors:
		settings.set("classification_factors", [])
		for classification, factor in zip(("New", "Renewal"), factors, strict=False):
			settings.append("classification_factors", {"classification": classification, "factor": factor})
	settings.save(ignore_permissions=True)
	frappe.clear_document_cache("Commission Settings", "Commission Settings")


def make_group(parent="All Item Groups", name=None, applicable=1):
	"""A new Item Group. Classified (New / Renewal) unless applicable=0."""
	return (
		frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": name or unique("CG"),
				"parent_item_group": parent,
				"is_group": 1,
				"classification_applicable": applicable,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_item(group, percent=None, grant=1):
	doc = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": unique("CI"),
			"item_name": "Commission Test Item",
			"item_group": group,
			"stock_uom": "Nos",
			"is_stock_item": 0,
			"grant_commission": grant,
			"commission_percent": percent or 0,
		}
	)
	return doc.insert(ignore_permissions=True).name


def make_receivable(currency):
	name = f"Debtors {currency} - {ABBR}"
	if not frappe.db.exists("Account", name):
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"Debtors {currency}",
				"parent_account": f"Accounts Receivable - {ABBR}",
				"company": COMPANY,
				"account_type": "Receivable",
				"account_currency": currency,
			}
		).insert(ignore_permissions=True)
	return name


def make_customer(currency=None):
	doc = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": unique("CC"),
			"customer_group": "Individual",
			"territory": "Rest Of The World",
		}
	)
	if currency:
		doc.default_currency = currency
		doc.append("accounts", {"company": COMPANY, "account": make_receivable(currency)})
	return doc.insert(ignore_permissions=True).name


def make_employee():
	return (
		frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": unique("Emp"),
				"company": COMPANY,
				"gender": "Female",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"custom_employee_type": EMPLOYEE_TYPE,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_sales_person(employee=True, rate=None):
	"""A salesperson linked to a new Employee. employee=False: one as saved before the Employee was required."""
	name = (
		frappe.get_doc(
			{
				"doctype": "Sales Person",
				"sales_person_name": unique("SP"),
				"parent_sales_person": "Sales Team",
				"is_group": 0,
				"employee": make_employee(),
				"commission_rate": str(rate) if rate is not None else "",
			}
		)
		.insert(ignore_permissions=True)
		.name
	)
	if not employee:
		frappe.db.set_value("Sales Person", name, {"employee": None, "employee_name": None})
	return name


def make_distribution():
	"""ERPNext needs a Monthly Distribution on every Sales Person target row."""
	name = "Commission Test Distribution"
	if not frappe.db.exists("Monthly Distribution", name):
		months = ["January", "February", "March", "April", "May", "June"]
		months += ["July", "August", "September", "October", "November", "December"]
		frappe.get_doc(
			{
				"doctype": "Monthly Distribution",
				"distribution_id": name,
				"percentages": [{"month": m, "percentage_allocation": 100 / 12} for m in months],
			}
		).insert(ignore_permissions=True)
	return name


def set_target(sales_person, fiscal_year, amount, item_group=None, currency=None):
	"""Add a Sales Person > Targets row. Without item_group it is the annual target the escalator reads."""
	person = frappe.get_doc("Sales Person", sales_person)
	person.append(
		"targets",
		{
			"fiscal_year": fiscal_year,
			"item_group": item_group,
			"target_amount": amount,
			"target_currency": currency,
			"distribution_id": make_distribution(),
		},
	)
	person.save(ignore_permissions=True)
	return person


def set_exchange_rate(currency, date, rate, inverse=False):
	"""Currency Exchange from currency to ZAR on the date, or from ZAR to currency when inverse."""
	pair = ("ZAR", currency) if inverse else (currency, "ZAR")
	filters = {"from_currency": pair[0], "to_currency": pair[1], "date": date}
	name = frappe.db.get_value("Currency Exchange", filters)
	doc = frappe.get_doc("Currency Exchange", name) if name else frappe.new_doc("Currency Exchange")
	doc.update({**filters, "exchange_rate": rate, "for_buying": 1, "for_selling": 1})
	doc.save(ignore_permissions=True)
	forget_request_cache()


def forget_request_cache():
	"""A test stands for many requests: what the request cache holds is read again after a master changes."""
	clear_request_cache()
	forget_missing_rates()


def clear_request_cache():
	if hasattr(frappe.local, "request_cache"):
		frappe.local.request_cache.clear()


def queued_jobs():
	"""Background jobs waiting for the commit of this transaction."""
	return [f for f in frappe.db.after_commit._functions if f.__qualname__.endswith("enqueue_call")]


def queued_job_ids():
	"""The job id of each background job waiting for the commit, as Frappe's enqueue holds it."""
	ids = []
	for job in queued_jobs():
		held = dict(
			zip(job.__code__.co_freevars, (cell.cell_contents for cell in job.__closure__), strict=True)
		)
		ids.append(held["job_id"])
	return ids


def forget_fill_jobs(from_currency="USD", to_currency="ZAR"):
	"""A job a commit really queued earlier makes Frappe skip an equal one: the test site starts without."""
	for generation in range(-1, 200):
		job = get_job(f"kartoza_2026:rate_fill:{from_currency}:{to_currency}:{generation}")
		if job:
			job.delete()


@contextmanager
def recorded_queries():
	"""The SQL of the block, in the order it ran (the way Frappe's own query counter looks)."""
	queries = []
	original = frappe.db.__class__.sql

	def sql(self, *args, **kwargs):
		result = original(self, *args, **kwargs)
		queries.append(self.last_query)
		return result

	frappe.db.__class__.sql = sql
	try:
		yield queries
	finally:
		frappe.db.__class__.sql = original


def set_payroll_bank_account(employee, currency):
	"""Employee > Payroll Payable Bank Account: a company bank account whose ledger account is in currency."""
	account = f"Payroll Bank {currency} - {ABBR}"
	if not frappe.db.exists("Account", account):
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": f"Payroll Bank {currency}",
				"parent_account": BANK,
				"company": COMPANY,
				"account_type": "Bank",
				"account_currency": currency,
			}
		).insert(ignore_permissions=True)
	if not frappe.db.exists("Bank", "Commission Test Bank"):
		frappe.get_doc({"doctype": "Bank", "bank_name": "Commission Test Bank"}).insert(
			ignore_permissions=True
		)
	bank_account = frappe.db.get_value("Bank Account", {"account": account})
	if not bank_account:
		bank_account = (
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": f"Payroll {currency}",
					"bank": "Commission Test Bank",
					"account": account,
					"company": COMPANY,
					"is_company_account": 1,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
	frappe.db.set_value("Employee", employee, "payroll_payable_account", bank_account)
	forget_request_cache()


def vat_rows(rate=15):
	return [{"charge_type": "On Net Total", "account_head": VAT, "description": "VAT", "rate": rate}]


def item_rows(lines):
	return [{"item_code": code, "qty": qty, "rate": rate} for code, qty, rate in lines]


def team_rows(team):
	return [{"sales_person": sp, "allocated_percentage": pct} for sp, pct in team or []]


def make_order(customer, lines, date=None, team=None, rate=1, currency=None, submit=True, **extra):
	doc = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"customer": customer,
			"company": COMPANY,
			"transaction_date": date or ANCHOR,
			"delivery_date": add_days(date or ANCHOR, 30),
			"currency": currency or "ZAR",
			"conversion_rate": rate,
			"items": item_rows(lines),
			"sales_team": team_rows(team),
			**extra,
		}
	)
	doc.insert(ignore_permissions=True)
	if submit:
		doc.submit()
	return doc


def make_invoice(customer, lines, date=None, team=None, rate=1, currency=None, submit=True, **extra):
	doc = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"customer": customer,
			"company": COMPANY,
			"posting_date": date or ANCHOR,
			"set_posting_time": 1,
			"due_date": date or ANCHOR,
			"currency": currency or "ZAR",
			"conversion_rate": rate,
			"items": item_rows(lines),
			"sales_team": team_rows(team),
			"update_stock": 0,
			**extra,
		}
	)
	doc.insert(ignore_permissions=True)
	if submit:
		doc.submit()
	return doc


def ledger(reference_name=None, **filters):
	"""Live ledger rows (not cancelled), oldest first. Pass is_cancelled=1 for the cancelled history."""
	if reference_name:
		filters["reference_name"] = reference_name
	filters.setdefault("is_cancelled", 0)
	return frappe.get_all(
		"Commission Ledger",
		filters=filters,
		fields=["*"],
		order_by="creation asc, name asc",
	)


class CommissionTestCase(IntegrationTestCase):
	"""Base class: default settings before every test."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		ensure_test_environment()
		pin_rounding_method()
		cls.addClassCleanup(forget_rounding_method)

	def setUp(self):
		frappe.set_user("Administrator")
		forget_request_cache()
		set_settings(factors=(1.0, 0.5), escalator_multiplier=1.5)


class EmployeeCurrencyCase(CommissionTestCase):
	"""Salespeople paid in USD or EUR, with fixed rates and no call to an outside rate service."""

	def setUp(self):
		super().setUp()
		set_settings(factors=(1.0, 1.0), include_commission_for_credit_note=0)
		disabled = frappe.db.get_single_value("Currency Exchange Settings", "disabled")
		frappe.db.set_single_value("Currency Exchange Settings", "disabled", 1)
		self.addCleanup(frappe.db.set_single_value, "Currency Exchange Settings", "disabled", disabled)
		if not frappe.get_meta("Employee").has_field("payroll_payable_account"):
			self.skipTest("the kartoza app adds Payroll Payable Bank Account")
		# test site only, inside the test transaction (rolled back at class end): tests of one class share
		# it, so records left by an earlier test would be found
		frappe.db.delete("Currency Exchange")
		# document names repeat after a rollback: a log kept from an earlier run must not hide a new one
		frappe.db.delete("Error Log", {"method": ("like", "Exchange rate missing%")})
		self.group = make_group()
		self.customer = make_customer()
		self.item = make_item(self.group, percent=10)
		self.day = 0
		self.year = fiscal_year_of(date_in(0, "04-01"))

	def next_date(self):
		self.day += 1
		return add_days(date_in(0, "04-01"), self.day)

	def person(self, currency=None):
		person = make_sales_person()
		if currency:
			set_payroll_bank_account(frappe.db.get_value("Sales Person", person, "employee"), currency)
		return person

	def stale_rates_not_allowed(self):
		"""A rate counts only on its own date, so a payment on a later day finds none."""
		frappe.db.set_single_value("Accounts Settings", "allow_stale", 0)
		frappe.db.set_single_value("Accounts Settings", "stale_days", 1)
		self.addCleanup(frappe.db.set_single_value, "Accounts Settings", "allow_stale", 1)
		frappe.clear_document_cache("Accounts Settings")
		forget_request_cache()
