import frappe
from erpnext import get_company_currency
from frappe.query_builder.functions import Min
from frappe.utils import cint, flt

from kartoza_2026.utils.advance_source import AdvanceSource
from kartoza_2026.utils.escalator import employee_counted
from kartoza_2026.utils.expected import ExpectedEntries
from kartoza_2026.utils.ledger_rows import employee_at_rate, follow_ratio, row_key
from kartoza_2026.utils.line_fields import has_stored_commission
from kartoza_2026.utils.order_links import SHOPPING_CART
from kartoza_2026.utils.poster import LedgerPoster
from kartoza_2026.utils.rate_prefetch import RatePrefetch
from kartoza_2026.utils.refunds import stamp_refunds
from kartoza_2026.utils.standalone import StandaloneNoteEntries
from kartoza_2026.utils.target_currency import forget_missing_rates

SYNCED_DOCTYPES = ("Sales Order", "Sales Invoice")
FILL_PAGE = 100
FILL_RETRIES = 3


def sync_on_change(doc, method=None):
	"""Sales Order / Sales Invoice on_change: refresh the commission ledger in the same request."""
	if doc.docstatus == 0:
		return
	if doc.doctype == "Sales Invoice" and doc.is_return:
		if doc.return_against and (
			has_commission(doc) or has_ledger_rows("Sales Invoice", doc.return_against)
		):
			sync_document("Sales Invoice", doc.return_against)
		if has_commission(doc) or has_ledger_rows("Sales Invoice", doc.name):
			sync_document("Sales Invoice", doc.name, doc)
	elif has_commission(doc) or has_ledger_rows(doc.doctype, doc.name):
		sync_document(doc.doctype, doc.name, doc)
		if doc.doctype == "Sales Invoice":
			# an advance reconciled later moves off the order without any event on the order
			sync_on_invoice(doc)


def sync_on_advance(doc, method=None):
	"""Advance Payment Ledger Entry on_update: an advance moved or changed on a Sales Order."""
	if doc.against_voucher_type == "Sales Order" and has_ledger_rows("Sales Order", doc.against_voucher_no):
		sync_document("Sales Order", doc.against_voucher_no)


def sync_on_payment(doc, method=None):
	"""Payment Entry on_submit / on_cancel: all its ledger rows exist now, so the commission is final."""
	for row in doc.get("references") or []:
		if row.reference_doctype in SYNCED_DOCTYPES:
			sync_named(row.reference_doctype, row.reference_name)


def sync_on_invoice(doc, method=None):
	"""Sales Invoice on_submit / on_cancel: advances moved between its orders and the invoice."""
	for order in {row.sales_order for row in doc.items if row.get("sales_order")}:
		sync_named("Sales Order", order)


def sync_on_reconciliation(doc, method=None):
	"""Journal Entry (Credit Note type) on_submit / on_cancel: a credit note settled against an invoice."""
	if doc.voucher_type != "Credit Note":
		return
	for row in doc.get("accounts") or []:
		if row.reference_type == "Sales Invoice":
			sync_named("Sales Invoice", row.reference_name)


def sync_named(doctype, name):
	if flt(frappe.db.get_value(doctype, name, "total_commission_amount")) or has_ledger_rows(doctype, name):
		sync_document(doctype, name)


def has_commission(doc):
	return doc.total_commission_amount or 0


def has_ledger_rows(doctype, name):
	return bool(frappe.db.exists("Commission Ledger", {"reference_doctype": doctype, "reference_name": name}))


def sync_document(doctype, name, doc=None):
	"""Post what the document has earned now. A failure is logged and undone, so the save goes on."""
	savepoint = "commission_sync"
	frappe.db.savepoint(savepoint)
	try:
		DocumentSync(doctype, name, doc).run()
		frappe.db.release_savepoint(savepoint)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		# the database gave up on a lock: the payment fails cleanly and is tried again, not half posted
		raise
	except Exception:
		error = frappe.get_traceback(with_context=True)
		reference = {"reference_doctype": doctype, "reference_name": name}
		try:
			frappe.db.rollback(save_point=savepoint)
		except Exception:
			# the original error still gets its log below
			frappe.log_error(title=f"Commission sync could not roll back for {doctype} {name}", **reference)
		frappe.log_error(title=f"Commission sync failed for {doctype} {name}", message=error, **reference)


def fill_after_rate(doc, method=None):
	"""Currency Exchange after_insert / on_update: ledger rows that waited for this rate fill themselves."""
	forget_missing_rates(doc.from_currency, doc.to_currency)
	# a new record fires both events, one job is enough
	if doc.flags.get("rate_fill_queued"):
		return
	doc.flags.rate_fill_queued = True
	enqueue_fill(doc.from_currency, doc.to_currency, start=0, after_commit=True, first=True)


def enqueue_fill(from_currency, to_currency, start, after_commit, retries=0, first=False):
	"""The job of a saved rate is queued once while it waits (same id, Frappe skips an equal one).

	A follow-up page or retry is queued by the running job under an id of its own, or Frappe would skip it
	as equal to the job that is running now."""
	pair = f"kartoza_2026:rate_fill:{from_currency}:{to_currency}"
	frappe.enqueue(
		"kartoza_2026.utils.sync.fill_waiting_rows",
		queue="short",
		enqueue_after_commit=after_commit,
		job_id=f"{pair}:{fill_generation(pair)}"
		if first
		else f"{pair}:more:{frappe.generate_hash(length=10)}",
		deduplicate=first,
		from_currency=from_currency,
		to_currency=to_currency,
		start=start,
		retries=retries,
		commit=True,
	)


def fill_generation(pair):
	"""Changes when a job starts, so a rate saved while it runs queues a job that is not skipped as equal."""
	return cint(frappe.cache.get_value(f"{pair}:generation", expires=True))


def start_new_fill_generation(from_currency, to_currency):
	pair = f"kartoza_2026:rate_fill:{from_currency}:{to_currency}"
	frappe.cache.set_value(f"{pair}:generation", fill_generation(pair) + 1, expires_in_sec=86400)


def fill_waiting_rows(from_currency, to_currency, start=0, page=FILL_PAGE, commit=False, retries=0):
	"""Background job: syncs the documents that hold rows posted without a rate for this pair, oldest first.

	One page at a time. A full page queues the next one. A document the database stopped (deadlock, lock
	timeout) is logged, the others go on, and the page is tried again a few times. The queued job passes
	commit=True and commits each document on its own; otherwise the work stays in the caller's transaction (tests)."""
	start_new_fill_generation(from_currency, to_currency)
	documents = waiting_documents(from_currency, to_currency, start, page)
	synced, failed = 0, 0
	for doctype, name in documents:
		try:
			if frappe.db.exists(doctype, name):
				sync_document(doctype, name)
				synced += 1
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			undo_stopped_document(doctype, name, commit)
			failed += 1
			continue
		if commit:
			# a background job: each document stands on its own
			frappe.db.commit()
	if failed and retries < FILL_RETRIES:
		enqueue_fill(from_currency, to_currency, start, after_commit=not commit, retries=retries + 1)
	elif len(documents) == page:
		# what is still waiting stays at the front of the queue, so only that much is skipped
		left = sum(1 for document in documents if is_waiting(document, from_currency, to_currency))
		enqueue_fill(from_currency, to_currency, start + left, after_commit=not commit)
	frappe.logger("kartoza_2026").info(
		f"Rate {from_currency} to {to_currency}: {synced} documents synced for rows waiting for it"
	)
	return synced


def undo_stopped_document(doctype, name, commit):
	"""The database gave up on this document: undo what it did so far and say so."""
	error = frappe.get_traceback(with_context=True)
	try:
		# a deadlock already rolled the transaction back; a test keeps its own transaction
		if commit:
			frappe.db.rollback()
		else:
			frappe.db.rollback(save_point="commission_sync")
	except Exception:
		frappe.log_error(title=f"Commission fill could not roll back for {doctype} {name}")
	frappe.log_error(
		title=f"Commission fill stopped by the database for {doctype} {name}",
		message=error,
		reference_doctype=doctype,
		reference_name=name,
	)
	if commit:
		frappe.db.commit()


def waiting_documents(from_currency, to_currency, start, page):
	"""(doctype, name) of the documents with rows that wait for the rate, oldest posting first."""
	ledger, company = frappe.qb.DocType("Commission Ledger"), frappe.qb.DocType("Company")
	return (
		frappe.qb.from_(ledger)
		.join(company)
		.on(company.name == ledger.company)
		.select(ledger.reference_doctype, ledger.reference_name)
		.where(ledger.employee_exchange_rate == 0)
		.where(ledger.employee_currency.isin([from_currency, to_currency]))
		.where(ledger.employee_currency != company.default_currency)
		.groupby(ledger.reference_doctype, ledger.reference_name)
		.orderby(Min(ledger.posting_date))
		.orderby(ledger.reference_name)
		.limit(page)
		.offset(start)
		.run()
	)


def is_waiting(document, from_currency, to_currency):
	doctype, name = document
	filters = {
		"reference_doctype": doctype,
		"reference_name": name,
		"employee_exchange_rate": 0,
		"employee_currency": ("in", [from_currency, to_currency]),
	}
	return bool(frappe.db.exists("Commission Ledger", filters))


class DocumentSync:
	def __init__(self, doctype, name, doc=None):
		self.doctype = doctype
		self.name = name
		self.doc = doc

	def run(self):
		doc = self.doc or frappe.get_doc(self.doctype, self.name)
		if doc.docstatus == 0 or self.is_cart(doc) or not has_stored_commission(doc):
			return
		company_currency = get_company_currency(doc.company)
		poster = LedgerPoster(self.doctype, self.name, reference_cancelled=doc.docstatus == 2)
		builder = self.entries_of(doc)
		expected = builder.build() if builder else []
		# every rate first, then every lock: no slow call runs while a salesperson is locked
		RatePrefetch(doc, expected, company_currency).run()
		lock_salespeople(self.salespeople(expected))
		poster.post(expected, builder.pending if builder else ())
		if builder:
			stamp_refunds(poster.ledger.credit_notes())
		EmployeeFill(self.doctype, self.name, company_currency).run()

	def entries_of(self, doc):
		if doc.docstatus != 1:
			return None
		return StandaloneNoteEntries(doc) if doc.get("is_return") else ExpectedEntries(doc)

	def salespeople(self, expected):
		"""Everyone the sync may write for: the expected entries and every row the document already has."""
		held = frappe.get_all(
			"Commission Ledger",
			filters={"reference_doctype": self.doctype, "reference_name": self.name},
			pluck="sales_person",
			distinct=True,
		)
		return {person for person in [*held, *(e.sales_person for e in expected)] if person}

	def is_cart(self, doc):
		return doc.doctype == "Sales Order" and doc.order_type == SHOPPING_CART


class EmployeeFill:
	"""Fills the employee amounts of rows posted while their exchange rate was missing.

	Takes the rule of the main path (see ledger_rows.follow_ratio): a row that follows rows already
	posted takes their ratio, any other looks up the rate of its posting date."""

	FIELDS = (
		"name",
		"creation",
		"company",
		"posting_date",
		"fiscal_year",
		"multiplier",
		"sales_person",
		"commission_amount",
		"earned_amount",
		"paid_share",
		"entry_type",
		"is_cancelled",
		"employee_currency",
		"employee_exchange_rate",
		"employee_commission_amount",
		"running_total_before",
		"running_total_after",
		"employee_running_total_before",
		"reference_row",
		"payment_name",
		"credit_note",
	)

	def __init__(self, doctype, name, company_currency):
		self.doctype = doctype
		self.name = name
		self.company_currency = company_currency
		self.filters = {"reference_doctype": doctype, "reference_name": name}
		self.by_key = {}  # (key, multiplier, cancelled): [company currency, employee currency, rate] before
		self.by_line = {}  # the same for the rows of a line that are not a credit note's

	def run(self):
		"""Creation order, cancelled rows too, so what was cancelled still nets to zero."""
		missing = {
			**self.filters,
			"employee_exchange_rate": 0,
			"employee_currency": ("not in", ["", self.company_currency]),
		}
		if not frappe.db.exists("Commission Ledger", missing):
			return
		rows = frappe.get_all(
			"Commission Ledger",
			filters=self.filters,
			fields=list(self.FIELDS),
			order_by="creation asc, name asc",
		)
		for row in rows:
			multiplier, cancelled = flt(row.multiplier, 6), row.is_cancelled
			key = self.by_key.setdefault((row_key(row), multiplier, cancelled), [0.0, 0.0, 0.0])
			line = self.by_line.setdefault(
				(row.reference_row, row.sales_person, multiplier, cancelled), [0.0, 0.0, 0.0]
			)
			if self.is_missing(row):
				self.fill_row(row, key, line)
			for group in (key,) if row.credit_note else (key, line):
				group[0] += flt(row.commission_amount)
				group[1] += flt(row.employee_commission_amount)
				group[2] = group[2] or flt(row.employee_exchange_rate)

	def is_missing(self, row):
		currency = row.employee_currency
		return bool(currency) and currency != self.company_currency and not row.employee_exchange_rate

	def fill_row(self, row, key, line):
		found = self.follow(row, key, line) or self.moved_advance(row) or self.look_up(row)
		rate, amount = found
		if not rate:
			return
		row.employee_exchange_rate, row.employee_commission_amount = rate, amount
		# its sales now count in the employee year-to-date, and the rows after it start from there
		sales = employee_counted(row)
		# an earlier fill of this sync may have moved the row's Before already: read it again
		before = flt(frappe.db.get_value("Commission Ledger", row.name, "employee_running_total_before"))
		values = {"employee_exchange_rate": rate, "employee_commission_amount": amount}
		values["employee_running_total_after"] = flt(before + sales, 2)
		frappe.db.set_value("Commission Ledger", row.name, values, update_modified=False)
		if sales:
			self.shift_later_rows(row, sales)

	def shift_later_rows(self, row, sales):
		"""Every later entry of the person's year moves by the sales just filled (the person is locked)."""
		ledger = frappe.qb.DocType("Commission Ledger")
		later = (ledger.creation > row.creation) | (
			(ledger.creation == row.creation) & (ledger.name > row.name)
		)
		(
			frappe.qb.update(ledger)
			.set(ledger.employee_running_total_before, ledger.employee_running_total_before + sales)
			.set(ledger.employee_running_total_after, ledger.employee_running_total_after + sales)
			.where(ledger.sales_person == row.sales_person)
			.where(ledger.fiscal_year == row.fiscal_year)
			.where(later)
			.run()
		)

	def follow(self, row, key, line):
		"""(rate, amount) in the ratio of the rows before, for the rows that follow rows: all but a new earning."""
		is_earning = row.entry_type in ("Earned", "Advance Adjustment")
		if is_earning and (flt(row.earned_amount) > 0 or flt(row.paid_share) > 0):
			return None
		group = line if row.entry_type == "Credit Note Deduction" else key
		found = follow_ratio(row.commission_amount, *group)
		if found or is_earning or row.entry_type == "Credit Note Deduction":
			return found
		return (0, 0)  # a reversal with nothing to take back from yet: nothing to fill

	def moved_advance(self, row):
		"""An invoice row that moved an advance follows the order rows that earned it."""
		if row.entry_type != "Advance Adjustment" or self.doctype != "Sales Invoice" or not row.payment_name:
			return None
		source_row = frappe.db.get_value("Sales Invoice Item", row.reference_row, "so_detail")
		source = AdvanceSource.of(row.payment_name, row.sales_person, source_row)
		found = source.rows and source.employee_for(row.multiplier, row.commission_amount)
		return found[1:] if found else None

	def look_up(self, row):
		return employee_at_rate(
			row.commission_amount,
			row.employee_currency,
			self.company_currency,
			row.posting_date,
			row.sales_person,
			(self.doctype, self.name),
		)


def lock_salespeople(names):
	"""Row locks in name order, so two payments that share salespeople never wait on each other crosswise."""
	for name in sorted(names):
		frappe.db.get_value("Sales Person", name, "name", for_update=True)
